"""Tests for L0 observability primitives: redaction, ContextVars, and RAM ring buffers."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from app.observability import (
    REDACTED,
    DiagnosticsService,
    ObservabilityHub,
    TelemetryEventType,
    TelemetryStatus,
    UserLogBufferHandler,
    bind_user_context,
    build_feedback_bundle,
    clear_runtime_secrets,
    mark_ai_fallback_triggered,
    redact_excerpt,
    redact_secrets,
    register_runtime_secrets,
    suppress_diagnostics,
    track_ai_fallback,
)


def test_redact_secrets_scrubs_known_patterns_and_runtime_secrets() -> None:
    """Redaction strips tokens, API keys, Fernet values, query params, and runtime secrets."""
    clear_runtime_secrets()
    runtime_secret = "my-custom-runtime-secret-value-999"
    register_runtime_secrets([runtime_secret, "short"])
    try:
        sample = (
            "tg=123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123 "
            "gemini=AIzaSyDummyKey1234567890abcdef "
            "openai=sk-proj-1234567890abcdef123456 "
            "anthropic=sk-ant-api03-1234567890abcdef "
            "openrouter=sk-or-v1-1234567890abcdef "
            "groq=gsk_1234567890abcdefghij "
            "auth=Bearer super.secret.jwt.token "
            "fernet=fernet:gAAAAABk1234567890123456789012345678901234567890== "
            "url=/oauth/callback?code=4/0AeanS999&state=csrf_state_123&ok=1 "
            f"custom={runtime_secret} keep=short"
        )
        scrubbed = redact_secrets(sample)
        for leak in (
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123",
            "AIzaSyDummyKey1234567890abcdef",
            "sk-proj-1234567890abcdef123456",
            "sk-ant-api03-1234567890abcdef",
            "sk-or-v1-1234567890abcdef",
            "gsk_1234567890abcdefghij",
            "super.secret.jwt.token",
            "gAAAAABk1234567890123456789012345678901234567890==",
            "4/0AeanS999",
            "csrf_state_123",
            runtime_secret,
        ):
            assert leak not in scrubbed
        assert "ok=1" in scrubbed
        assert "keep=short" in scrubbed
        assert REDACTED in scrubbed
    finally:
        clear_runtime_secrets()


def test_redact_excerpt_truncates_and_validates_max_chars() -> None:
    """redact_excerpt strips NUL bytes, redacts before clipping, and validates bounds."""
    assert redact_excerpt(None) is None
    assert redact_excerpt("   \x00  ") is None
    clipped = redact_excerpt("hello world " * 20, max_chars=20)
    assert clipped is not None
    assert len(clipped) == 20
    assert clipped.endswith("…")
    with pytest.raises(ValueError, match="positive integer"):
        redact_excerpt("abc", max_chars=0)


@pytest.mark.asyncio
async def test_concurrent_user_context_isolates_logs_and_interactions() -> None:
    """Concurrent tasks for User A and User B never cross-contaminate RAM buffers."""
    diagnostics = DiagnosticsService()
    hub = ObservabilityHub(diagnostics=diagnostics)
    handler = UserLogBufferHandler(diagnostics)
    app_logger = logging.getLogger("app.test_isolation")
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    try:

        async def _worker(uid: int, label: str) -> None:
            with bind_user_context(uid, hub=hub):
                app_logger.info("start %s", label)
                await asyncio.sleep(0.01)
                hub.record_interaction(
                    user_id=uid,
                    flow="coach_chat",
                    provider="google",
                    model="gemini-test",
                    status="ok",
                    user_input_excerpt=f"msg from {label}",
                    bot_output_excerpt=f"reply to {label}",
                )
                app_logger.info("done %s", label)

        await asyncio.gather(_worker(101, "alpha"), _worker(202, "beta"))
    finally:
        app_logger.removeHandler(handler)

    logs_a, traces_a = diagnostics.get_user_snapshot(101)
    logs_b, traces_b = diagnostics.get_user_snapshot(202)
    assert [e.message for e in logs_a] == ["start alpha", "done alpha"]
    assert [e.message for e in logs_b] == ["start beta", "done beta"]
    assert len(traces_a) == 1 and traces_a[0].user_input_excerpt == "msg from alpha"
    assert len(traces_b) == 1 and traces_b[0].user_input_excerpt == "msg from beta"


def test_log_buffer_drops_unattributed_suppressed_and_noisy_external_logs() -> None:
    """Unattributed, suppressed, and external INFO logs never enter a user buffer."""
    diagnostics = DiagnosticsService()
    handler = UserLogBufferHandler(diagnostics)
    app_logger = logging.getLogger("app.test_filter")
    ext_logger = logging.getLogger("external.noisy")
    for lg in (app_logger, ext_logger):
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
    try:
        # Unattributed log must be dropped.
        app_logger.info("global startup line")
        with bind_user_context(42):
            app_logger.info("app info kept")
            ext_logger.info("external info dropped")
            ext_logger.warning("external warning kept")
            with suppress_diagnostics():
                app_logger.error("suppressed secret line")
    finally:
        for lg in (app_logger, ext_logger):
            lg.removeHandler(handler)

    logs, _ = diagnostics.get_user_snapshot(42)
    assert [entry.message for entry in logs] == ["app info kept", "external warning kept"]


def test_ring_buffer_bounds_ttl_eviction_and_clear_user() -> None:
    """Ring buffers enforce maxlen, TTL pruning, empty-bucket removal, and clear_user."""
    diagnostics = DiagnosticsService(
        max_logs_per_user=3,
        max_interactions_per_user=2,
        ttl_minutes=60,
    )
    now = datetime.now(UTC)
    old = now - timedelta(minutes=90)
    diagnostics.record_log(1, level="INFO", logger_name="app.a", message="stale", timestamp_utc=old)
    for i in range(4):
        diagnostics.record_log(
            1, level="INFO", logger_name="app.a", message=f"m{i}", timestamp_utc=now
        )
    logs, _ = diagnostics.get_user_snapshot(1, now_utc=now)
    assert [e.message for e in logs] == ["m1", "m2", "m3"]

    removed = diagnostics.prune_expired(now_utc=now + timedelta(minutes=61))
    assert removed == 3
    assert diagnostics.get_user_snapshot(1, now_utc=now + timedelta(minutes=61)) == ([], [])

    diagnostics.record_interaction(2, flow="router", status="ok", timestamp_utc=now)
    diagnostics.clear_user(2)
    assert diagnostics.get_user_snapshot(2, now_utc=now) == ([], [])


def test_feedback_bundle_flags_empty_and_redacts_json() -> None:
    """build_feedback_bundle sets buffers_empty and redacts secrets across serialized JSON."""
    bundle_bytes, buffers_empty = build_feedback_bundle(
        feedback_text="Token leaked: AIzaSyTestKey1234567890abcdef",
        logs=[],
        interactions=[],
        app_version="0.5.0",
        user_locale="pt-BR",
        user_timezone="America/Sao_Paulo",
        byok_provider="google",
        byok_models={"default": "gemini-2.5-flash"},
        coach_persona="gentle_nutritionist",
        coach_history_feedback_enabled=True,
        coach_life_impact_enabled=False,
        has_custom_prompt=True,
        google_health_connected=True,
        active_retry_tasks=1,
    )
    assert buffers_empty is True
    raw = bundle_bytes.decode("utf-8")
    assert "AIzaSyTestKey1234567890abcdef" not in raw
    parsed = json.loads(raw)
    assert parsed["buffers_empty"] is True
    assert parsed["has_custom_prompt"] is True
    assert parsed["app_version"] == "0.5.0"
    assert parsed["active_retry_tasks"] == 1


@pytest.mark.asyncio
async def test_observability_hub_fallback_flag_and_telemetry_dispatch() -> None:
    """track_ai_fallback and ObservabilityHub dispatch cleanly to the configured recorder."""
    recorded: list[dict[str, object]] = []

    async def _recorder(**kwargs: object) -> None:
        recorded.append(kwargs)

    hub = ObservabilityHub(telemetry_recorder=_recorder)
    with track_ai_fallback() as flag:
        assert flag == [False]
        mark_ai_fallback_triggered()
        assert flag == [True]

    await hub.emit_telemetry(
        telegram_user_id=7,
        event_type=TelemetryEventType.ROUTER,
        status=TelemetryStatus.OK,
        latency_ms=123,
    )
    assert len(recorded) == 1
    assert recorded[0]["event_type"] == "router"
    assert recorded[0]["status"] == "ok"
