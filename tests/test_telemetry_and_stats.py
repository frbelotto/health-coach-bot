"""Tests for SQLite telemetry, AI runner instrumentation, /stats, alerts, and Logfire."""

import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelUnavailableError
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from telegram.error import NetworkError, TimedOut

import app.logfire_setup as logfire_setup
from app.ai.analyzer import analyze_new_meal
from app.ai.errors import AIErrorKind, classify_ai_error
from app.ai.models import IntentRoute, MealAnalysisResult
from app.ai.router import classify_intent
from app.ai.runner import _extract_token_counts, run_agent_with_timeout
from app.db import Database
from app.db.migrations import GooglePresetMigrationResult
from app.i18n.service import I18nService
from app.observability import (
    REDACTED,
    DiagnosticsService,
    ObservabilityHub,
    TelemetryEventType,
    TelemetryStatus,
    bind_user_context,
)
from app.telegram.alerts import AdminAlertService
from app.telegram.auth import sync_user_commands
from app.telegram.features.admin_stats import (
    build_stats_html_and_keyboard,
    cmd_stats,
    handle_stats_callback,
)
from app.telegram.retry import RetryQueueService
from tests.conftest import (
    TEST_LLM_CONFIG,
    RecordingBot,
    make_callback_update,
    make_context,
    make_db,
    make_test_settings,
    make_update,
)


@pytest.mark.asyncio
async def test_telemetry_events_aggregations_cascade_reset_and_retention(
    db: Database,
) -> None:
    """telemetry_events computes funnel, DAU/WAU/MAU, p50/p95, tokens, and purges cleanly."""
    invite, _ = await db.create_invite_token(created_by=100, label="m")
    status, _ = await db.redeem_invite_token(invite, telegram_user_id=200, max_users=10)
    assert status == "ok"
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.save_oauth_tokens(
        100,
        access_token="acc",
        refresh_token="ref",
        expires_in_seconds=3600,
        scope="s",
    )

    now = datetime.now(UTC)
    for lat in (100, 200, 300, 400, 1000):
        await db.record_telemetry_event(
            telegram_user_id=100,
            event_type=TelemetryEventType.MEAL_PHOTO,
            status=TelemetryStatus.OK,
            latency_ms=lat,
            provider="google",
            model_name="gemini-2.5-flash",
            input_tokens=500,
            output_tokens=150,
            created_at=now - timedelta(hours=2),
        )
    await db.record_telemetry_event(
        telegram_user_id=200,
        event_type=TelemetryEventType.MEAL_PHOTO,
        status=TelemetryStatus.ERROR,
        latency_ms=250,
        error_kind="permanent",
        created_at=now - timedelta(days=3),
    )
    await db.record_telemetry_event(
        telegram_user_id=200,
        event_type=TelemetryEventType.RETRY_QUEUED,
        status=TelemetryStatus.RETRY_QUEUED,
        created_at=now - timedelta(days=2),
    )
    await db.record_telemetry_event(
        telegram_user_id=200,
        event_type=TelemetryEventType.RETRY_RECOVERED,
        status=TelemetryStatus.OK,
        created_at=now - timedelta(days=2),
    )
    await db.record_telemetry_event(
        telegram_user_id=100,
        event_type=TelemetryEventType.CMD_TODAY,
        status=TelemetryStatus.OK,
        latency_ms=50,
        created_at=now - timedelta(days=120),
    )

    funnel = await db.get_onboarding_funnel()
    assert funnel.registered_users == 2
    assert funnel.llm_configured_users == 1
    assert funnel.google_health_connected_users == 1

    active = await db.get_active_user_counts(now_utc=now)
    assert active.active_24h == 1
    assert active.active_7d == 2
    assert active.active_30d == 2

    window_7d = await db.get_telemetry_window_stats(7, now_utc=now)
    assert window_7d.feature_counts == {"meal_photo": 6}
    assert window_7d.retry_queued == 1
    assert window_7d.retry_recovered == 1
    assert window_7d.retry_failed == 0
    meal_flow = window_7d.flows[0]
    assert meal_flow.total_count == 6
    assert meal_flow.error_count == 1
    assert meal_flow.p50_latency_ms == 250
    assert meal_flow.p95_latency_ms == 1000
    assert meal_flow.avg_input_tokens == 500.0
    assert meal_flow.avg_output_tokens == 150.0

    # Retention purge removes only the 120-day-old row.
    cleanup = await db.run_periodic_cleanup(telemetry_retention_days=90)
    assert cleanup.deleted_telemetry_events == 1

    # Cascade delete removes member telemetry.
    assert await db.delete_user_completely(200) is True
    after_revoke = await db.get_telemetry_window_stats(7, now_utc=now)
    assert after_revoke.feature_counts == {"meal_photo": 5}

    # Admin reset preserves role while wiping telemetry.
    await db.reset_user_personal_data(100)
    after_reset = await db.get_telemetry_window_stats(30, now_utc=now)
    assert after_reset.feature_counts == {}


@pytest.mark.asyncio
async def test_ai_runner_emits_single_telemetry_event_and_trace() -> None:
    """router and analyze_new_meal each emit exactly one telemetry event and trace."""
    events: list[dict[str, object]] = []
    diagnostics = DiagnosticsService()

    async def _recorder(**kwargs: object) -> None:
        events.append(kwargs)

    hub = ObservabilityHub(diagnostics=diagnostics, telemetry_recorder=_recorder)
    router_agent: Agent[None, IntentRoute] = Agent(model=TestModel(), output_type=IntentRoute)
    meal_agent: Agent[None, MealAnalysisResult] = Agent(
        model=TestModel(), output_type=MealAnalysisResult
    )

    with bind_user_context(100, hub=hub):
        await classify_intent(TEST_LLM_CONFIG, text="I ate an apple", agent=router_agent)
        await analyze_new_meal(
            TEST_LLM_CONFIG,
            now_local=datetime.now(UTC),
            caption_or_text="Apple",
            image_bytes=b"\xff\xd8fake",
            agent=meal_agent,
        )

    assert [e["event_type"] for e in events] == ["router", "meal_photo"]
    # Pydantic AI V2 ``RunUsage`` is callable (V1 shim), so token extraction must
    # not discard it: every successful run records real input/output counts.
    for event in events:
        assert isinstance(event["input_tokens"], int) and event["input_tokens"] > 0
        assert isinstance(event["output_tokens"], int) and event["output_tokens"] > 0
    _, traces = diagnostics.get_user_snapshot(100)
    assert [t.flow for t in traces] == ["router", "meal_photo"]
    assert traces[1].user_input_excerpt is not None
    assert "[photo]" in traces[1].user_input_excerpt


@pytest.mark.asyncio
async def test_stats_command_rbac_menu_and_callbacks(
    tmp_path: Path,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """/stats is admin-only, absent from member command menus, and supports 7d/30d callbacks."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=100)
    invite, _ = await db.create_invite_token(created_by=100, label="member")
    await db.redeem_invite_token(invite, telegram_user_id=200, max_users=10)
    await db.record_telemetry_event(
        telegram_user_id=100,
        event_type=TelemetryEventType.FEEDBACK_SENT,
        status=TelemetryStatus.OK,
    )

    # Member menu excludes /stats; admin menu includes it.
    await sync_user_commands(bot, 200, is_admin_user=False, i18n=i18n)
    member_cmds = [c.command for c in bot.set_my_commands.call_args_list[-1].args[0]]
    assert "stats" not in member_cmds

    await sync_user_commands(bot, 100, is_admin_user=True, i18n=i18n)
    admin_cmds = [c.command for c in bot.set_my_commands.call_args_list[-1].args[0]]
    assert "stats" in admin_cmds

    retry_queue = RetryQueueService()
    ctx = make_context(
        bot=bot,
        settings=settings,
        db=db,
        i18n=i18n,
        retry_queue=retry_queue,
        started_at=datetime.now(UTC) - timedelta(minutes=15),
        logfire_enabled=False,
    )

    # Non-admin rejected silently.
    member_update = make_update("/stats", user_id=200)
    await cmd_stats(member_update, ctx)
    member_update.message.reply_html.assert_not_awaited()

    # Admin receives 7d report with inline buttons and runtime health.
    admin_update = make_update("/stats", user_id=100)
    await cmd_stats(admin_update, ctx)
    admin_update.message.reply_html.assert_awaited_once()
    rendered = admin_update.message.reply_html.call_args.args[0]
    assert "Last 7d" in rendered
    assert "feedback_sent" in rendered
    assert "SQLite" in rendered
    assert "Locales" in rendered
    assert "Logfire <code>OFF</code>" in rendered

    # Switching to 30d edits the message.
    cb_update = make_callback_update("stats:30d", user_id=100)
    admin_user = await db.get_user(100)
    assert admin_user is not None
    await handle_stats_callback(
        context=ctx,
        query=cb_update.callback_query,
        target="30d",
        active_user=admin_user,
        settings=settings,
        db=db,
        i18n=i18n,
    )
    cb_update.callback_query.edit_message_text.assert_awaited_once()
    assert "Last 30d" in cb_update.callback_query.edit_message_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_stats_dashboard_merges_features_and_surfaces_timeouts(
    tmp_path: Path,
    db: Database,
) -> None:
    """/stats renders one row per feature, flags timeouts/fallbacks, and shows token averages."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)

    async def _event(event_type: str, status: str, **kwargs: object) -> None:
        await db.record_telemetry_event(
            telegram_user_id=100,
            event_type=event_type,
            status=status,
            **kwargs,  # type: ignore[arg-type]
        )

    await _event("cmd_today", "ok", latency_ms=2057)
    await _event("cmd_today", "ok", latency_ms=2287)
    await _event("feedback_sent", "ok")
    await _event("meal_photo", "fallback", latency_ms=6580, input_tokens=1200, output_tokens=350)
    await _event("meal_photo", "retry_queued", latency_ms=90004, error_kind="timeout")
    await _event("weekly_summary", "retry_queued", latency_ms=90004, error_kind="timeout")
    await _event("weekly_summary", "retry_queued", latency_ms=90004, error_kind="timeout")
    await _event("retry_queued", "retry_queued", error_kind="connection")
    await _event("retry_recovered", "ok", latency_ms=12000)

    text, _ = await build_stats_html_and_keyboard(
        db=db,
        settings=settings,
        bot_data={"retry_queue": RetryQueueService(), "logfire_enabled": True},
        days=7,
    )
    lines = text.splitlines()

    def _row(name: str) -> str:
        return next(line for line in lines if line.startswith(name))

    assert "<pre>" in text
    # Usage and latency merged: each feature appears exactly once.
    assert text.count("cmd_today") == 1
    assert "2.1s" in _row("cmd_today") and "2.3s" in _row("cmd_today")
    assert "0%" in _row("cmd_today")
    assert "—" in _row("feedback_sent")
    meal_row = _row("meal_photo")
    assert "6.6s" in meal_row and "90s" in meal_row and "50%" in meal_row
    # Timeouts queued for retry count as failures instead of showing 0%.
    assert "100%" in _row("weekly_summary")

    assert "weekly_summary: 2 timeouts" in text
    assert "meal_photo: 1 timeout · 1 fallback" in text
    assert "1.2k" in text and "350" in text
    assert "No token usage" not in text
    assert "queued <code>1</code>" in text and "recovered <code>1</code>" in text
    assert "registered → <code>1</code> /llm (100%)" in text
    assert "Logfire <code>ON</code>" in text


@pytest.mark.asyncio
async def test_extract_token_counts_and_timeout_tagging() -> None:
    """Token extraction handles V2 RunUsage without warnings; timeouts emit error_kind='timeout'."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        v2_result = SimpleNamespace(usage=RunUsage(input_tokens=120, output_tokens=30, requests=1))
        assert _extract_token_counts(v2_result) == (120, 30)
        assert _extract_token_counts(SimpleNamespace(usage=RunUsage())) == (None, None)
    assert not caught

    v1_callable = SimpleNamespace(usage=lambda: SimpleNamespace(input_tokens=10, output_tokens=5))
    assert _extract_token_counts(v1_callable) == (10, 5)
    legacy_fields = SimpleNamespace(usage=SimpleNamespace(request_tokens=12, response_tokens=7))
    assert _extract_token_counts(legacy_fields) == (12, 7)
    assert _extract_token_counts(SimpleNamespace(usage=None)) == (None, None)
    assert _extract_token_counts(SimpleNamespace(usage=MagicMock())) == (None, None)

    assert classify_ai_error(TimeoutError("boom")).kind == AIErrorKind.CONNECTION

    events: list[dict[str, object]] = []

    async def _recorder(**kwargs: object) -> None:
        events.append(kwargs)

    class _SlowAgent:
        async def run(self, prompt: object, **kwargs: object) -> object:
            raise TimeoutError("timed out")

    hub = ObservabilityHub(diagnostics=DiagnosticsService(), telemetry_recorder=_recorder)
    with bind_user_context(100, hub=hub), pytest.raises(TimeoutError):
        await run_agent_with_timeout(
            _SlowAgent(),  # type: ignore[arg-type]
            "hi",
            timeout=1.0,
            owns_agent=False,
            flow_name=TelemetryEventType.WEEKLY_SUMMARY,
        )
    assert len(events) == 1
    assert events[0]["status"] == "retry_queued"
    assert events[0]["error_kind"] == "timeout"


@pytest.mark.asyncio
async def test_telemetry_timeout_count_explicit_and_legacy(db: Database) -> None:
    """get_telemetry_window_stats counts explicit timeouts and legacy >=30s connection timeouts."""
    now = datetime.now(UTC)
    await db.record_telemetry_event(
        telegram_user_id=100,
        event_type=TelemetryEventType.MEAL_PHOTO,
        status=TelemetryStatus.RETRY_QUEUED,
        latency_ms=90004,
        error_kind="timeout",
        created_at=now - timedelta(minutes=5),
    )
    await db.record_telemetry_event(
        telegram_user_id=100,
        event_type=TelemetryEventType.WEEKLY_SUMMARY,
        status=TelemetryStatus.RETRY_QUEUED,
        latency_ms=90004,
        error_kind="connection",
        created_at=now - timedelta(minutes=4),
    )
    await db.record_telemetry_event(
        telegram_user_id=100,
        event_type=TelemetryEventType.COACH_CHAT,
        status=TelemetryStatus.RETRY_QUEUED,
        latency_ms=1500,
        error_kind="connection",
        created_at=now - timedelta(minutes=3),
    )

    stats = await db.get_telemetry_window_stats(7, now_utc=now)
    by_flow = {flow.event_type: flow for flow in stats.flows}
    assert by_flow["meal_photo"].timeout_count == 1
    assert by_flow["weekly_summary"].timeout_count == 1
    assert by_flow["coach_chat"].timeout_count == 0


@pytest.mark.asyncio
async def test_stats_dashboard_empty_window_and_zero_users(tmp_path: Path) -> None:
    """/stats handles zero users and empty telemetry without Attention or division-by-zero."""
    empty_db = await make_db(tmp_path, admin_id=None)
    settings = make_test_settings(tmp_path, admin_telegram_user_id=100, max_users=5)
    text, _ = await build_stats_html_and_keyboard(
        db=empty_db,
        settings=settings,
        bot_data={},
        days=7,
    )
    assert "Attention" not in text
    assert "0/5</code> registered" in text
    assert "(0%)" in text
    assert "No events recorded yet." in text
    assert "No token usage recorded yet." in text


@pytest.mark.asyncio
async def test_admin_alert_service_filters_transient_errors_and_enforces_cooldown(
    tmp_path: Path,
    bot: RecordingBot,
) -> None:
    """AdminAlertService sends startup/critical alerts, suppresses transient errors, and redacts."""
    now = [1000.0]
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=100,
        admin_alerts_enabled=True,
        admin_alert_cooldown_seconds=300,
    )
    service = AdminAlertService(settings, bot, clock=lambda: now[0])

    assert await service.send_startup_alert(db_ok=True, logfire_enabled=False) is True
    assert "started" in str(bot.sent_messages[-1]["text"])

    # Transient Telegram and AI errors are ignored.
    assert await service.send_critical_error_alert(source="tg", exc=NetworkError("drop")) is False
    assert await service.send_critical_error_alert(source="tg", exc=TimedOut("slow")) is False
    assert (
        await service.send_critical_error_alert(
            source="ai", exc=ModelUnavailableError("gemini-2.5-flash", "503")
        )
        is False
    )

    # First critical error sent with redaction; duplicate within cooldown suppressed.
    err = RuntimeError("boom AIzaSySecretKey1234567890abcdef")
    assert await service.send_critical_error_alert(source="job", exc=err, update_id=9) is True
    alert_text = str(bot.sent_messages[-1]["text"])
    assert "AIzaSySecretKey1234567890abcdef" not in alert_text
    assert REDACTED in alert_text
    assert await service.send_critical_error_alert(source="job", exc=err) is False

    # After cooldown expires, alert sends again with suppressed count.
    now[0] += 301.0
    assert await service.send_critical_error_alert(source="job", exc=err) is True
    assert "1 similar/burst alert(s) suppressed" in str(bot.sent_messages[-1]["text"])


@pytest.mark.asyncio
async def test_admin_startup_alert_includes_google_preset_migration_only_when_impacted(
    tmp_path: Path,
    bot: RecordingBot,
) -> None:
    """Startup alert appends aggregate Google preset migration counts only when migrated > 0."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=100,
        admin_alerts_enabled=True,
    )
    service = AdminAlertService(settings, bot)

    assert (
        await service.send_startup_alert(
            db_ok=True,
            logfire_enabled=False,
            google_preset_migration=GooglePresetMigrationResult(
                executed=True,
                migrated=3,
                custom_kept=1,
            ),
        )
        is True
    )
    impacted_text = str(bot.sent_messages[-1]["text"])
    assert "gemini-helium" in impacted_text
    assert "3 migrated" in impacted_text
    assert "1 custom kept" in impacted_text

    for migration in (
        GooglePresetMigrationResult(executed=True, migrated=0, custom_kept=2),
        GooglePresetMigrationResult(executed=False, migrated=0, custom_kept=0),
        None,
    ):
        assert (
            await service.send_startup_alert(
                db_ok=True,
                logfire_enabled=False,
                google_preset_migration=migration,
            )
            is True
        )
        text = str(bot.sent_messages[-1]["text"])
        assert "gemini-helium" not in text
        assert "migrated" not in text

    disabled_settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=100,
        admin_alerts_enabled=False,
    )
    disabled_service = AdminAlertService(disabled_settings, bot)
    sent_before = len(bot.sent_messages)
    assert (
        await disabled_service.send_startup_alert(
            db_ok=True,
            logfire_enabled=False,
            google_preset_migration=GooglePresetMigrationResult(
                executed=True,
                migrated=3,
                custom_kept=0,
            ),
        )
        is False
    )
    assert len(bot.sent_messages) == sent_before


def test_logfire_stays_inert_without_token_or_under_pytest(tmp_path: Path) -> None:
    """Logfire setup performs zero initialization when token is missing or inside pytest."""
    settings_no_token = make_test_settings(tmp_path, logfire_token=None)
    assert logfire_setup.configure_logfire(settings_no_token) is False
    assert logfire_setup.configure_logfire(settings_no_token, allow_in_pytest=True) is False

    settings_with_token = make_test_settings(tmp_path, logfire_token="lf_test_token_1234567890")
    assert logfire_setup.configure_logfire(settings_with_token, allow_in_pytest=False) is False


def test_logfire_enforces_no_content_and_scrubs_oauth_code_and_state(tmp_path: Path) -> None:
    """When enabled, Logfire disables content/binary export and scrubs OAuth code/state."""
    settings = make_test_settings(tmp_path, logfire_token="lf_test_token_1234567890")
    fake_logfire = MagicMock()
    with patch.dict("sys.modules", {"logfire": fake_logfire}):
        enabled = logfire_setup.configure_logfire(settings, allow_in_pytest=True)
        assert enabled is True
        fake_logfire.configure.assert_called_once()
        fake_logfire.instrument_pydantic_ai.assert_called_once()
        inst_kwargs = fake_logfire.instrument_pydantic_ai.call_args.kwargs
        assert inst_kwargs["include_content"] is False
        assert inst_kwargs["include_binary_content"] is False

        fake_app = object()
        logfire_setup.instrument_fastapi_app(fake_app, enabled=True)  # type: ignore[arg-type]
        fake_logfire.instrument_fastapi.assert_called_once_with(fake_app, excluded_urls="/healthz")

    # Verify explicit OAuth query parameter scrubbing via callback.
    url_match = SimpleNamespace(
        path=("http.url",),
        value="https://bot.ts.net/oauth/callback?code=4/0AeanSecret&state=csrf_secret_99&ok=1",
    )
    scrubbed_url = logfire_setup.scrub_logfire_match(url_match)
    assert scrubbed_url is not None
    assert "4/0AeanSecret" not in scrubbed_url
    assert "csrf_secret_99" not in scrubbed_url
    assert "ok=1" in scrubbed_url

    state_match = SimpleNamespace(path=("query", "state"), value="csrf_secret_99")
    assert logfire_setup.scrub_logfire_match(state_match) == REDACTED
    code_match = SimpleNamespace(path=("query", "code"), value="4/0AeanSecret")
    assert logfire_setup.scrub_logfire_match(code_match) == REDACTED
