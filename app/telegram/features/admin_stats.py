"""Admin-only ``/stats`` telemetry dashboard command and inline window toggles."""

import html
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, FlowTelemetryStats, UserRecord
from app.i18n.service import I18nLike
from app.telegram.auth import is_admin, require_admin_message
from app.telegram.deps import user_observability_context
from app.telegram.messaging import edit_query_message_safe, reply_html_safe
from app.telegram.retry import RetryQueueService


def _format_bytes(num_bytes: int) -> str:
    """Format a byte count into a compact human-readable size string."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _format_uptime(started_at: datetime | None, *, now_utc: datetime | None = None) -> str:
    """Format process uptime from ``started_at`` into a compact duration label."""
    if started_at is None:
        return "n/a"
    elapsed = max(int(((now_utc or datetime.now(UTC)) - started_at).total_seconds()), 0)
    days, rem = divmod(elapsed, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _compute_sqlite_disk_bytes(db_path: Path) -> int:
    """Sum disk bytes occupied by the SQLite database file and WAL/SHM sidecars."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_file():
            total += candidate.stat().st_size
    return total


def _compute_dir_disk_bytes(directory: Path) -> int:
    """Sum disk bytes across all regular files inside ``directory``."""
    if not directory.is_dir():
        return 0
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


def _parse_stats_days(args: list[str] | None) -> int:
    """Parse ``/stats [7d|30d]`` arguments, defaulting cleanly to 7 days."""
    if not args:
        return 7
    token = args[0].strip().lower()
    if token in ("30", "30d"):
        return 30
    return 7


def _build_stats_keyboard(active_days: int) -> InlineKeyboardMarkup:
    """Build the inline window toggle and refresh keyboard for ``/stats``."""
    label_7 = "• 7d" if active_days == 7 else "7d"
    label_30 = "• 30d" if active_days == 30 else "30d"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(label_7, callback_data="stats:7d"),
                InlineKeyboardButton(label_30, callback_data="stats:30d"),
                InlineKeyboardButton("🔄 Refresh", callback_data=f"stats:refresh:{active_days}"),
            ]
        ]
    )


def _format_latency_ms(latency_ms: int | None) -> str:
    """Format a millisecond latency value into a compact table cell."""
    if latency_ms is None:
        return "—"
    if latency_ms < 1000:
        return f"{latency_ms}ms"
    seconds = latency_ms / 1000.0
    if seconds < 9.95:
        return f"{seconds:.1f}s"
    return f"{round(seconds)}s"


def _format_tokens(avg_tokens: float | None) -> str:
    """Format an average token count into a compact table cell."""
    if avg_tokens is None:
        return "—"
    if round(avg_tokens) < 1000:
        return str(round(avg_tokens))
    if avg_tokens < 9950:
        return f"{avg_tokens / 1000:.1f}k"
    return f"{round(avg_tokens / 1000)}k"


def _format_pct(part: int, total: int) -> str:
    """Format a ratio as a rounded integer percentage without dividing by zero."""
    if total <= 0:
        return "0%"
    return f"{round(part / total * 100)}%"


def _pluralize(count: int, singular: str, plural: str | None = None) -> str:
    """Format a count with its singular or plural label."""
    label = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {label}"


def _format_aligned_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    """Render a Telegram ``<pre>`` table with left-aligned first column and right-aligned numbers."""
    widths = [
        max(len(headers[idx]), *(len(row[idx]) for row in rows)) for idx in range(len(headers))
    ]

    def _fmt_row(values: tuple[str, ...]) -> str:
        cells = [
            values[0].ljust(widths[0]),
            *(values[idx].rjust(widths[idx]) for idx in range(1, len(values))),
        ]
        return "  ".join(cells)

    formatted = "\n".join([_fmt_row(headers), *(_fmt_row(row) for row in rows)])
    return f"<pre>{html.escape(formatted)}</pre>"


def _build_attention_lines(flows: tuple[FlowTelemetryStats, ...]) -> list[str]:
    """Build prioritized alert lines for timeouts, errors, retries, and fallbacks."""
    entries: list[tuple[int, int, str, list[str]]] = []
    for flow in flows:
        timeouts = flow.timeout_count
        non_timeout_retries = max(flow.retry_queued_count - timeouts, 0)
        overflow_timeouts = max(timeouts - flow.retry_queued_count, 0)
        non_timeout_errors = max(flow.error_count - overflow_timeouts, 0)
        fallbacks = flow.fallback_count

        parts: list[str] = []
        if timeouts:
            parts.append(_pluralize(timeouts, "timeout"))
        if non_timeout_errors:
            parts.append(_pluralize(non_timeout_errors, "error"))
        if non_timeout_retries:
            parts.append(_pluralize(non_timeout_retries, "retry", "retries"))
        if fallbacks:
            parts.append(_pluralize(fallbacks, "fallback"))
        if parts:
            severity = timeouts + non_timeout_errors + non_timeout_retries
            entries.append((-severity, -fallbacks, flow.event_type, parts))

    entries.sort()
    return [
        f"• {html.escape(event_type)}: {' · '.join(parts)}" for _, _, event_type, parts in entries
    ]


def _build_features_table(flows: tuple[FlowTelemetryStats, ...]) -> str:
    """Build a unified per-feature usage, latency, and failure-rate table."""
    ordered = sorted(flows, key=lambda flow: (-flow.total_count, flow.event_type))
    rows = [
        (
            flow.event_type,
            str(flow.total_count),
            _format_latency_ms(flow.p50_latency_ms),
            _format_latency_ms(flow.p95_latency_ms),
            _format_pct(flow.error_count + flow.retry_queued_count, flow.total_count),
        )
        for flow in ordered
    ]
    return _format_aligned_table(("Feature", "N", "p50", "p95", "Fail"), rows)


def _build_tokens_table(flows: tuple[FlowTelemetryStats, ...]) -> str | None:
    """Build an average input/output token usage table when any flow has token metrics."""
    token_flows = [
        flow
        for flow in flows
        if flow.avg_input_tokens is not None or flow.avg_output_tokens is not None
    ]
    if not token_flows:
        return None
    token_flows.sort(
        key=lambda flow: (
            -((flow.avg_input_tokens or 0.0) + (flow.avg_output_tokens or 0.0)),
            flow.event_type,
        )
    )
    rows = [
        (
            flow.event_type,
            _format_tokens(flow.avg_input_tokens),
            _format_tokens(flow.avg_output_tokens),
        )
        for flow in token_flows
    ]
    return _format_aligned_table(("Feature", "In", "Out"), rows)


async def build_stats_html_and_keyboard(
    *,
    db: Database,
    settings: Settings,
    bot_data: dict[str, Any],
    days: int = 7,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the HTML telemetry dashboard and inline controls for ``days``."""
    window_days = 30 if days == 30 else 7
    funnel = await db.get_onboarding_funnel()
    active = await db.get_active_user_counts()
    stats = await db.get_telemetry_window_stats(window_days)

    retry_queue: RetryQueueService | None = bot_data.get("retry_queue")
    retry_depth = retry_queue.active_count_global() if retry_queue is not None else 0
    started_at: datetime | None = bot_data.get("started_at")
    logfire_enabled = bool(bot_data.get("logfire_enabled", False))

    db_size = _format_bytes(_compute_sqlite_disk_bytes(settings.database_path))
    locales_size = _format_bytes(_compute_dir_disk_bytes(settings.i18n_locales_dir))

    lines = [f"📊 <b>Admin Telemetry — Last {window_days}d</b>"]

    attention_lines = _build_attention_lines(stats.flows)
    if attention_lines:
        lines.extend(["", "<b>⚠️ Attention</b>", *attention_lines])

    llm_pct = _format_pct(funnel.llm_configured_users, funnel.registered_users)
    health_pct = _format_pct(funnel.google_health_connected_users, funnel.registered_users)
    lines.extend(
        [
            "",
            "<b>👥 Users</b>",
            (
                f"• Funnel: <code>{funnel.registered_users}/{settings.max_users}</code> registered → "
                f"<code>{funnel.llm_configured_users}</code> /llm ({llm_pct}) → "
                f"<code>{funnel.google_health_connected_users}</code> Health ({health_pct})"
            ),
            (
                f"• Active: 24h <code>{active.active_24h}</code> · "
                f"7d <code>{active.active_7d}</code> · "
                f"30d <code>{active.active_30d}</code>"
            ),
            "",
            "<b>⚙️ Features</b>",
            _build_features_table(stats.flows) if stats.flows else "• No events recorded yet.",
            (
                f"🔁 Retries: queued <code>{stats.retry_queued}</code> · "
                f"recovered <code>{stats.retry_recovered}</code> · "
                f"failed <code>{stats.retry_failed}</code> · "
                f"in queue <code>{retry_depth}</code>"
            ),
            "",
            "<b>🤖 AI Tokens (avg)</b>",
            _build_tokens_table(stats.flows) or "• No token usage recorded yet.",
            "",
            "<b>🖥 Runtime</b>",
            (
                f"• Uptime <code>{_format_uptime(started_at)}</code> · "
                f"Logfire <code>{'ON' if logfire_enabled else 'OFF'}</code>"
            ),
            f"• Storage: SQLite <code>{db_size}</code> · Locales <code>{locales_size}</code>",
        ]
    )
    return "\n".join(lines), _build_stats_keyboard(window_days)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: display consolidated metadata telemetry and runtime health."""
    auth = await require_admin_message(update, context)
    if auth is None or not update.message:
        return
    user, settings, db = auth
    days = _parse_stats_days(getattr(context, "args", None))
    async with user_observability_context(user.telegram_user_id, context):
        text, keyboard = await build_stats_html_and_keyboard(
            db=db,
            settings=settings,
            bot_data=context.bot_data,
            days=days,
        )
        await reply_html_safe(update.message, text, reply_markup=keyboard)


async def handle_stats_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``stats:7d``, ``stats:30d``, and ``stats:refresh:<days>`` callbacks."""
    if not is_admin(active_user, settings):
        await edit_query_message_safe(query, text=i18n.msg("callbacks.unauthorized"))
        return
    days = 30 if target in ("30d", "refresh:30") else 7
    text, keyboard = await build_stats_html_and_keyboard(
        db=db,
        settings=settings,
        bot_data=context.bot_data,
        days=days,
    )
    await edit_query_message_safe(
        query,
        text=text,
        parse_mode="HTML",
        reply_markup=keyboard,
    )
