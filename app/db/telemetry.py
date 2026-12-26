"""Metadata-only SQLite telemetry persistence, aggregations, and retention purge."""

import math
from collections import defaultdict
from datetime import datetime, timedelta

import aiosqlite

from app.db.base import DatabaseBase
from app.db.models import (
    ActiveUsersStats,
    FlowTelemetryStats,
    OnboardingFunnelStats,
    TelemetryWindowStats,
    iso,
    utc_now,
)

_ALLOWED_STATUSES = frozenset({"ok", "error", "retry_queued", "fallback"})
_LIFECYCLE_EVENTS = frozenset({"retry_queued", "retry_recovered", "retry_failed"})
_LEGACY_TIMEOUT_LATENCY_MS = 30_000


def _percentile(sorted_values: list[int], pct: float) -> int | None:
    """Compute a nearest-rank integer percentile from a pre-sorted non-empty list."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_values)))
    idx = min(rank - 1, len(sorted_values) - 1)
    return sorted_values[idx]


class TelemetryMixin(DatabaseBase):
    """Privacy-safe, metadata-only telemetry storage and admin ``/stats`` queries.

    Intent:
        Track onboarding conversion, feature usage, latency percentiles, error
        and retry rates, and AI token efficiency without storing prompts,
        responses, health data, media paths, or credentials.

    Constraints:
        - Never persist user content or secrets in ``telemetry_events``.
        - ``status`` must be one of ``ok``, ``error``, ``retry_queued``, ``fallback``.
        - All rows referencing a user cascade-delete on ``/revoke`` or ``/delete_data``.
    """

    async def record_telemetry_event(
        self,
        *,
        telegram_user_id: int | None,
        event_type: str,
        status: str,
        latency_ms: int | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        error_kind: str | None = None,
        created_at: datetime | None = None,
    ) -> None:
        """Insert a single metadata-only telemetry event row into SQLite."""
        cleaned_event = event_type.strip()
        if not cleaned_event:
            raise ValueError("event_type must not be empty.")
        cleaned_status = status.strip()
        if cleaned_status not in _ALLOWED_STATUSES:
            raise ValueError(f"Unsupported telemetry status '{cleaned_status}'.")
        safe_latency = max(int(latency_ms), 0) if latency_ms is not None else None
        safe_in_tokens = max(int(input_tokens), 0) if input_tokens is not None else None
        safe_out_tokens = max(int(output_tokens), 0) if output_tokens is not None else None
        ts = iso(created_at or utc_now())

        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO telemetry_events (
                    telegram_user_id, event_type, status, latency_ms,
                    provider, model_name, input_tokens, output_tokens,
                    error_kind, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    telegram_user_id,
                    cleaned_event[:64],
                    cleaned_status,
                    safe_latency,
                    provider.strip()[:32] if provider else None,
                    model_name.strip()[:128] if model_name else None,
                    safe_in_tokens,
                    safe_out_tokens,
                    error_kind.strip()[:64] if error_kind else None,
                    ts,
                ),
            )
            await conn.commit()

    async def get_onboarding_funnel(self) -> OnboardingFunnelStats:
        """Count registered users, users with BYOK LLM configured, and Google Health links."""
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM users) AS registered_users,
                    (SELECT COUNT(*) FROM user_llm_config) AS llm_configured_users,
                    (SELECT COUNT(*) FROM oauth_tokens) AS google_health_connected_users
                """
            )
            row = await cur.fetchone()
        if row is None:
            return OnboardingFunnelStats(0, 0, 0)
        return OnboardingFunnelStats(
            registered_users=int(row["registered_users"]),
            llm_configured_users=int(row["llm_configured_users"]),
            google_health_connected_users=int(row["google_health_connected_users"]),
        )

    async def get_active_user_counts(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> ActiveUsersStats:
        """Count distinct non-null active users over 24h, 7d, and 30d windows."""
        now = now_utc or utc_now()
        c_24h = iso(now - timedelta(hours=24))
        c_7d = iso(now - timedelta(days=7))
        c_30d = iso(now - timedelta(days=30))
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COUNT(DISTINCT CASE WHEN created_at >= ? THEN telegram_user_id END) AS a24,
                    COUNT(DISTINCT CASE WHEN created_at >= ? THEN telegram_user_id END) AS a7,
                    COUNT(DISTINCT CASE WHEN created_at >= ? THEN telegram_user_id END) AS a30
                FROM telemetry_events
                WHERE telegram_user_id IS NOT NULL
                  AND created_at >= ?
                """,
                (c_24h, c_7d, c_30d, c_30d),
            )
            row = await cur.fetchone()
        if row is None:
            return ActiveUsersStats(0, 0, 0)
        return ActiveUsersStats(
            active_24h=int(row["a24"] or 0),
            active_7d=int(row["a7"] or 0),
            active_30d=int(row["a30"] or 0),
        )

    async def get_telemetry_window_stats(
        self,
        days: int,
        *,
        now_utc: datetime | None = None,
    ) -> TelemetryWindowStats:
        """Aggregate feature usage, p50/p95 latency, errors, retries, and token averages."""
        if days < 1:
            raise ValueError("days must be a positive integer.")
        cutoff = iso((now_utc or utc_now()) - timedelta(days=days))
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT event_type, status, latency_ms, input_tokens, output_tokens, error_kind
                FROM telemetry_events
                WHERE created_at >= ?
                """,
                (cutoff,),
            )
            rows = await cur.fetchall()

        feature_counts: dict[str, int] = defaultdict(int)
        grouped_status: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        grouped_latencies: dict[str, list[int]] = defaultdict(list)
        grouped_in_tokens: dict[str, list[int]] = defaultdict(list)
        grouped_out_tokens: dict[str, list[int]] = defaultdict(list)
        grouped_timeouts: dict[str, int] = defaultdict(int)

        retry_queued = 0
        retry_recovered = 0
        retry_failed = 0
        fallback_triggers = 0

        for row in rows:
            event_type = str(row["event_type"])
            status = str(row["status"])
            if event_type == "retry_queued":
                retry_queued += 1
            elif event_type == "retry_recovered":
                retry_recovered += 1
            elif event_type == "retry_failed":
                retry_failed += 1

            if status == "fallback":
                fallback_triggers += 1

            if event_type in _LIFECYCLE_EVENTS:
                continue

            feature_counts[event_type] += 1
            grouped_status[event_type][status] += 1

            lat = row["latency_ms"]
            if lat is not None:
                grouped_latencies[event_type].append(int(lat))
            in_tok = row["input_tokens"]
            if in_tok is not None:
                grouped_in_tokens[event_type].append(int(in_tok))
            out_tok = row["output_tokens"]
            if out_tok is not None:
                grouped_out_tokens[event_type].append(int(out_tok))
            err_kind = row["error_kind"]
            if err_kind == "timeout" or (
                status == "retry_queued"
                and err_kind == "connection"
                and lat is not None
                and int(lat) >= _LEGACY_TIMEOUT_LATENCY_MS
            ):
                grouped_timeouts[event_type] += 1

        flows: list[FlowTelemetryStats] = []
        for event_type in sorted(grouped_status):
            counts = grouped_status[event_type]
            lats = sorted(grouped_latencies[event_type])
            in_vals = grouped_in_tokens[event_type]
            out_vals = grouped_out_tokens[event_type]
            flows.append(
                FlowTelemetryStats(
                    event_type=event_type,
                    total_count=feature_counts[event_type],
                    ok_count=counts.get("ok", 0),
                    error_count=counts.get("error", 0),
                    retry_queued_count=counts.get("retry_queued", 0),
                    fallback_count=counts.get("fallback", 0),
                    p50_latency_ms=_percentile(lats, 50.0),
                    p95_latency_ms=_percentile(lats, 95.0),
                    avg_input_tokens=(sum(in_vals) / len(in_vals)) if in_vals else None,
                    avg_output_tokens=(sum(out_vals) / len(out_vals)) if out_vals else None,
                    timeout_count=grouped_timeouts[event_type],
                )
            )

        return TelemetryWindowStats(
            days=days,
            feature_counts=dict(sorted(feature_counts.items())),
            flows=tuple(flows),
            retry_queued=retry_queued,
            retry_recovered=retry_recovered,
            retry_failed=retry_failed,
            fallback_triggers=fallback_triggers,
        )

    async def _purge_telemetry_events_in_conn(
        self,
        conn: aiosqlite.Connection,
        *,
        now_dt: datetime,
        retention_days: int,
    ) -> int:
        cutoff = iso(now_dt - timedelta(days=max(retention_days, 1)))
        cur = await conn.execute(
            "DELETE FROM telemetry_events WHERE created_at <= ?",
            (cutoff,),
        )
        return cur.rowcount
