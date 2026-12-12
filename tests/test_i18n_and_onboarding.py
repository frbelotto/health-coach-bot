from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx2
import pytest
from telegram.ext import ApplicationHandlerStop

import app.i18n.translator as translator_module
from app.ai.factory import ModelRole
from app.ai.models import MealAnalysisResult, MealItem
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
from app.google_health.models import (
    DailyHealthSummary,
    ExerciseSummary,
    MealType,
    WeeklyHealthSummary,
)
from app.i18n.service import COMMAND_ORDER, I18nService
from app.i18n.translator import (
    OnboardingParseResult,
    TranslatedCatalogs,
    TranslationEntry,
    translate_all_catalogs,
)
from app.oauth_server import create_oauth_app
from app.telegram.callbacks import build_draft_keyboard, build_undo_keyboard, handle_callback_query
from app.telegram.formatters import format_daily_summary, format_meal_preview
from app.telegram.handlers import (
    cmd_auth,
    cmd_authcode,
    cmd_profile,
    cmd_start,
    cmd_summary,
    cmd_today,
)
from app.telegram.jobs import (
    check_oauth_expiry_job,
    schedule_weekly_summary_job,
    weekly_summary_job,
)
from app.telegram.onboarding import (
    handle_onboarding_callback,
    handle_onboarding_message,
    run_startup_locale_regeneration,
)
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "telegram_bot_token": "123456:fake-token",
        "admin_telegram_user_id": 555,
        "token_encryption_key": TEST_FERNET_KEY,
        "gemini_api_key": "test-key",
        "database_path": tmp_path / "health_coach.db",
        "media_cache_dir": tmp_path / "media_cache",
        "i18n_config_dir": tmp_path / "i18n",
        "i18n_locales_dir": tmp_path / "locales",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def _make_pt_br_catalogs(
    i18n: I18nService,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    buttons = {k: f"[pt-BR] {v}" for k, v in i18n._base_buttons.items()}  # noqa: SLF001
    commands = {k: f"[pt-BR] {v}" for k, v in i18n._base_commands.items()}  # noqa: SLF001
    messages = {k: f"[pt-BR] {v}" for k, v in i18n._base_messages.items()}  # noqa: SLF001
    return buttons, commands, messages


@pytest.mark.asyncio
async def test_onboarding_first_message_zero_llm_and_blocks_unauthorized(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """First interaction shows English onboarding with 0 LLM calls; unauthorized users are stopped."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()

    parse_mock = AsyncMock()
    monkeypatch.setattr("app.telegram.onboarding.parse_onboarding_input", parse_mock)

    # Unauthorized user
    unauth_reply = AsyncMock()
    unauth_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=999),
        message=SimpleNamespace(text="/start", reply_html=unauth_reply),
    )
    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(unauth_update, ctx)
    unauth_reply.assert_not_awaited()

    # Authorized user's very first message (/today) -> English instructions, 0 LLM calls
    reply_html = AsyncMock()
    first_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(text="/today", reply_html=reply_html),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(first_update, ctx)
    assert i18n.onboarding_state.stage == "awaiting_input"
    reply_html.assert_awaited_once()
    assert "Welcome to Mini Health Coach" in reply_html.await_args.args[0]
    parse_mock.assert_not_awaited()

    # Non-text/command in awaiting_input -> reminder, still 0 LLM calls
    reply_html.reset_mock()
    cmd_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(text="/start", reply_html=reply_html),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(cmd_update, ctx)
    assert "Setup is not complete yet" in reply_html.await_args.args[0]
    parse_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_onboarding_partial_merge_confirmation_text_edit_and_confirm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test partial input, invalid tz, confirmation text correction, retry, and confirm flow."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()
    i18n.onboarding_state.stage = "awaiting_input"

    bot_mock = SimpleNamespace(set_my_commands=AsyncMock())
    job_queue_mock = SimpleNamespace(
        get_jobs_by_name=lambda _name: [],
        run_daily=lambda *args, **kwargs: None,
    )
    app_mock = SimpleNamespace(bot=bot_mock, job_queue=job_queue_mock)
    ctx = SimpleNamespace(
        bot=bot_mock,
        application=app_mock,
        bot_data={"settings": settings, "db": db, "i18n": i18n},
    )

    # 1. Partial input: language only, invalid timezone
    monkeypatch.setattr(
        "app.telegram.onboarding.parse_onboarding_input",
        AsyncMock(
            return_value=OnboardingParseResult(
                language_code="pt-BR",
                language_name="Português (Brasil)",
                iana_timezone="Invalid/City",
                missing_timezone=False,
            )
        ),
    )
    msg1_reply = AsyncMock()
    u1 = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(
            text="Português, Atlantis",
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_html=msg1_reply,
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(u1, ctx)
    assert i18n.onboarding_state.stage == "awaiting_input"
    assert i18n.onboarding_state.language_code == "pt-BR"
    assert i18n.onboarding_state.iana_timezone is None
    assert "valid timezone" in msg1_reply.await_args.args[0]

    # 2. Provide city -> reaches awaiting_confirmation
    monkeypatch.setattr(
        "app.telegram.onboarding.parse_onboarding_input",
        AsyncMock(
            return_value=OnboardingParseResult(
                language_code="pt-BR",
                language_name="Português (Brasil)",
                iana_timezone="America/Sao_Paulo",
            )
        ),
    )
    msg2_reply = AsyncMock()
    u2 = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(
            text="São Paulo",
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_html=msg2_reply,
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(u2, ctx)
    assert i18n.onboarding_state.stage == "awaiting_confirmation"
    assert "America/Sao_Paulo" in msg2_reply.await_args.args[0]

    # 3. Free-form text while in awaiting_confirmation merges and updates confirmation card
    parse_merge_mock = AsyncMock(
        return_value=OnboardingParseResult(
            language_code="pt-BR",
            language_name="Português (Brasil)",
            iana_timezone="Europe/Lisbon",
        )
    )
    monkeypatch.setattr("app.telegram.onboarding.parse_onboarding_input", parse_merge_mock)
    msg3_reply = AsyncMock()
    u3 = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(
            text="Actually Lisbon",
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_html=msg3_reply,
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(u3, ctx)
    assert parse_merge_mock.await_args.kwargs["existing_language_code"] == "pt-BR"
    assert i18n.onboarding_state.iana_timezone == "Europe/Lisbon"
    assert "Europe/Lisbon" in msg3_reply.await_args.args[0]

    # 4. LLM translation failure during confirm leaves config.json unwritten & preserves state
    monkeypatch.setattr(
        "app.i18n.service.translate_all_catalogs",
        AsyncMock(side_effect=RuntimeError("429 quota")),
    )
    cb_edit = AsyncMock()
    cb_reply_html = AsyncMock()
    confirm_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        callback_query=SimpleNamespace(
            data="onb:confirm",
            answer=AsyncMock(),
            edit_message_text=cb_edit,
            message=SimpleNamespace(reply_html=cb_reply_html),
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(confirm_update, ctx)
    assert not i18n.config_path.exists()
    assert i18n.onboarding_state.stage == "awaiting_confirmation"
    assert "preserved" in cb_edit.await_args.args[0]

    # 5. Retry confirm with working translator -> writes 3 JSONs + config.json, registers commands
    pt_catalogs = _make_pt_br_catalogs(i18n)
    monkeypatch.setattr(
        "app.i18n.service.translate_all_catalogs",
        AsyncMock(return_value=pt_catalogs),
    )
    cb_edit.reset_mock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(confirm_update, ctx)

    assert i18n.is_ready
    assert i18n.config_path.is_file()
    locale_dir = i18n.locale_dir_for("pt-BR")
    assert (locale_dir / "buttons.json").is_file()
    assert (locale_dir / "commands.json").is_file()
    assert (locale_dir / "messages.json").is_file()
    # Ensure clean key -> text JSON with no _meta
    saved_buttons = json.loads((locale_dir / "buttons.json").read_text(encoding="utf-8"))
    assert "_meta" not in saved_buttons
    bot_mock.set_my_commands.assert_awaited_once()
    cb_reply_html.assert_awaited_once()
    assert "[pt-BR]" in cb_reply_html.await_args.args[0]


@pytest.mark.asyncio
async def test_english_shortcut_skips_llm_and_validator_falls_back_per_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """English selection skips LLM; invalid placeholders fall back per key to English."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()

    llm_mock = AsyncMock()
    monkeypatch.setattr("app.i18n.service.translate_all_catalogs", llm_mock)
    await i18n.complete_onboarding(
        settings,
        language_code="en-US",
        language_name="English (US)",
        iana_timezone="America/New_York",
    )
    llm_mock.assert_not_awaited()
    assert i18n.is_ready

    # Test validator per-key fallback on broken placeholder and empty string
    i18n_pt = I18nService(tmp_path / "i18n2", tmp_path / "locales2")
    bad_buttons = dict(i18n_pt._base_buttons)  # noqa: SLF001
    bad_buttons["save"] = ""  # invalid empty string
    bad_commands = dict(i18n_pt._base_commands)  # noqa: SLF001
    bad_messages = dict(i18n_pt._base_messages)  # noqa: SLF001
    bad_messages["meal.saved_header"] = "Salvo: {wrong_placeholder}"  # invalid placeholder
    bad_messages["today.error"] = "Erro ao buscar dados de hoje."

    await i18n_pt.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=(bad_buttons, bad_commands, bad_messages)),
    )
    assert i18n_pt.button("save") == i18n_pt._base_buttons["save"]  # noqa: SLF001
    assert (
        i18n_pt.msg("meal.saved_header", title="Almoço")
        == "✅ <b>Saved to Google Health!</b>\n🍽️ Almoço"
    )
    assert i18n_pt.msg("today.error") == "Erro ao buscar dados de hoje."


def test_translated_catalogs_schema_conversion() -> None:
    """Verify TranslatedCatalogs converts entry lists into clean dicts."""
    catalogs = TranslatedCatalogs(
        buttons=[TranslationEntry(key="save", text="Salvar")],
        commands=[TranslationEntry(key="today", text="Resumo de hoje")],
        messages=[TranslationEntry(key="today.error", text="Erro")],
    )
    b, c, m = catalogs.to_dicts()
    assert b == {"save": "Salvar"}
    assert c == {"today": "Resumo de hoje"}
    assert m == {"today.error": "Erro"}


@pytest.mark.asyncio
async def test_startup_regeneration_retries_gate_and_manual_recovery(
    tmp_path: Path,
) -> None:
    """Verify post-rebuild regeneration blocks normal messages, retries 3x, pauses, and recovers."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    pt_catalogs = _make_pt_br_catalogs(i18n)

    # Complete onboarding, then simulate container rebuild by deleting locales dir
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=pt_catalogs),
    )
    for f in i18n.locale_dir_for("pt-BR").glob("*.json"):
        f.unlink()

    i18n_rebuilt = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n_rebuilt.load()
    assert i18n_rebuilt.is_configured
    assert not i18n_rebuilt.is_ready

    bot_mock = SimpleNamespace(
        send_message=AsyncMock(),
        set_my_commands=AsyncMock(),
    )
    app_mock = SimpleNamespace(bot=bot_mock)

    # All 4 attempts fail -> 3 retry notifications + 1 final paused notification
    failing_translator = AsyncMock(side_effect=RuntimeError("API down"))
    await run_startup_locale_regeneration(
        app_mock,
        settings,
        i18n_rebuilt,
        retry_delays=(0.001, 0.001, 0.001),
        translator=failing_translator,
    )
    assert failing_translator.await_count == 4
    assert i18n_rebuilt.regen_state.status == "failed"
    assert bot_mock.send_message.await_count == 4

    # Normal message is blocked by group -1 gate while failed
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    ctx = SimpleNamespace(
        bot=bot_mock,
        bot_data={"settings": settings, "db": db, "i18n": i18n_rebuilt},
    )
    blocked_reply = AsyncMock()
    blocked_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(text="hello", reply_text=blocked_reply),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(blocked_update, ctx)
    assert "Retry now" in blocked_reply.await_args.args[0]

    # Manual retry callback recovers and unlocks gate
    import app.i18n.service as service_mod

    orig_translate = service_mod.translate_all_catalogs
    service_mod.translate_all_catalogs = AsyncMock(return_value=pt_catalogs)  # type: ignore[assignment]
    try:
        cb_edit = AsyncMock()
        retry_cb = SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data="regen:retry",
                answer=AsyncMock(),
                edit_message_text=cb_edit,
            ),
        )
        with pytest.raises(ApplicationHandlerStop):
            await handle_onboarding_callback(retry_cb, ctx)
    finally:
        service_mod.translate_all_catalogs = orig_translate  # type: ignore[assignment]

    assert i18n_rebuilt.is_ready
    assert "[pt-BR]" in cb_edit.await_args.args[0]
    bot_mock.set_my_commands.assert_awaited_once()
    # Now normal messages pass through group -1 without ApplicationHandlerStop
    await handle_onboarding_message(blocked_update, ctx)


@pytest.mark.asyncio
async def test_today_ai_formatter_and_profile_deterministic(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify /today uses Gemini plain text (and localized error), and /profile is zero-AI."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )

    # /profile (empty and populated) -> 0 AI calls, shows read-only Language & Timezone
    reply_html = AsyncMock()
    profile_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(reply_html=reply_html, reply_text=AsyncMock()),
    )
    ctx_profile = SimpleNamespace(args=[], bot_data={"settings": settings, "db": db, "i18n": i18n})
    await cmd_profile(profile_update, ctx_profile)
    empty_html = reply_html.await_args.args[0]
    assert "Português (Brasil) (pt-BR)" in empty_html
    assert "America/Sao_Paulo" in empty_html

    await db.upsert_user_profile(555, goal="Run 10k", restrictions="None")
    reply_html.reset_mock()
    await cmd_profile(profile_update, ctx_profile)
    filled_html = reply_html.await_args.args[0]
    assert "Run 10k" in filled_html
    assert "America/Sao_Paulo" in filled_html

    # /today -> deterministic Telegram HTML via reply_html (0 AI calls)
    sample_summary = DailyHealthSummary(
        day=date(2026, 12, 6),
        calories_consumed_kcal=1800,
        exercises=[
            ExerciseSummary(
                date_label="2026-12-06",
                exercise_type="Other",
                display_name="Padel",
                duration_minutes=60,
            )
        ],
    )
    monkeypatch.setattr(
        "app.telegram.handlers.get_daily_summary", AsyncMock(return_value=sample_summary)
    )

    reply_html_today = AsyncMock()
    reply_text = AsyncMock()
    today_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_html=reply_html_today,
            reply_text=reply_text,
        ),
    )
    gh_client = GoogleHealthClient(settings, db, i18n=i18n)
    ctx_today = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n}
    )
    await cmd_today(today_update, ctx_today)
    rendered_today = reply_html_today.await_args.args[0]
    assert "[pt-BR]" in rendered_today
    assert "2026-12-06" in rendered_today
    assert "1800" in rendered_today
    assert "Padel" in rendered_today
    assert "60" in rendered_today

    # /today Auth error -> localized auth_errors.not_connected
    monkeypatch.setattr(
        "app.telegram.handlers.get_daily_summary",
        AsyncMock(side_effect=GoogleHealthAuthError("not connected", error_key="not_connected")),
    )
    reply_text.reset_mock()
    await cmd_today(today_update, ctx_today)
    assert "[pt-BR]" in reply_text.await_args.args[0]

    # /today API error -> localized today.error
    monkeypatch.setattr(
        "app.telegram.handlers.get_daily_summary",
        AsyncMock(side_effect=GoogleHealthAPIError(500, "boom")),
    )
    reply_text.reset_mock()
    await cmd_today(today_update, ctx_today)
    assert "[pt-BR]" in reply_text.await_args.args[0]
    await gh_client.close()

    # format_daily_summary produces valid localized HTML deterministically
    direct_out = format_daily_summary(sample_summary, i18n=i18n)
    assert "[pt-BR]" in direct_out
    assert "Padel" in direct_out


@pytest.mark.asyncio
async def test_oauth_callback_localized_html_for_all_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify /oauth/callback renders localized HTML + security headers for success and all 4 errors."""
    settings = _make_settings(tmp_path, google_client_id="cid", google_client_secret="csec")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )
    app = create_oauth_app(settings, db, i18n=i18n)
    transport = httpx2.ASGITransport(app=app)

    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. ?error=...
        r1 = await client.get("/oauth/callback", params={"error": "<b>access_denied</b>"})
        assert r1.status_code == 400
        assert "[pt-BR]" in r1.text
        assert "&lt;b&gt;access_denied&lt;/b&gt;" in r1.text
        assert r1.headers.get("cache-control") == "no-store"

        # 2. Missing code/state
        r2 = await client.get("/oauth/callback")
        assert r2.status_code == 400
        assert "[pt-BR]" in r2.text

        # 3. Invalid/expired state
        r3 = await client.get("/oauth/callback", params={"code": "abc", "state": "bad-state"})
        assert r3.status_code == 400
        assert "[pt-BR]" in r3.text

        # 4. Token exchange failure
        await db.save_oauth_state("good-state-1")
        monkeypatch.setattr(
            "app.oauth_server.exchange_code_for_tokens",
            AsyncMock(side_effect=RuntimeError("exchange failed")),
        )
        r4 = await client.get("/oauth/callback", params={"code": "abc", "state": "good-state-1"})
        assert r4.status_code == 400
        assert "[pt-BR]" in r4.text

        # 5. Success
        await db.save_oauth_state("good-state-2")
        monkeypatch.setattr(
            "app.oauth_server.exchange_code_for_tokens", AsyncMock(return_value=None)
        )
        r5 = await client.get("/oauth/callback", params={"code": "abc", "state": "good-state-2"})
        assert r5.status_code == 200
        assert "[pt-BR]" in r5.text
        assert r5.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.asyncio
async def test_accept_language_header_weekly_job_tz_and_sqlite_upgrade(tmp_path: Path) -> None:
    """Verify Accept-Language header, dynamic weekly job timezone, and SQLite upgrade preservation."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)

    # Pre-existing data in SQLite before onboarding
    await db.save_oauth_tokens(
        access_token="acc",
        refresh_token="ref",
        expires_in_seconds=3600,
        scope="scope1",
    )
    await db.upsert_user_profile(555, goal="Keep fit")

    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()
    assert not i18n.is_configured

    # Pre-onboarding OAuth expiry job still works in English fallback
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute(
            "UPDATE oauth_tokens SET refresh_issued_at = ?",
            (datetime(2020, 1, 1, tzinfo=UTC).isoformat(),),
        )
        await conn.commit()
    bot_mock = SimpleNamespace(send_message=AsyncMock())
    await check_oauth_expiry_job(
        SimpleNamespace(bot=bot_mock, bot_data={"settings": settings, "db": db, "i18n": i18n})
    )
    assert bot_mock.send_message.await_count == 1

    # Complete onboarding -> existing SQLite rows preserved, Accept-Language sent, weekly job scheduled
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )
    assert (await db.get_oauth_tokens()) is not None
    assert (await db.get_user_profile(555)).goal == "Keep fit"  # type: ignore[union-attr]

    scheduled_times: list[object] = []
    fake_app = SimpleNamespace(
        job_queue=SimpleNamespace(
            get_jobs_by_name=lambda _n: [],
            run_daily=lambda _fn, *, time, days, name: scheduled_times.append(time),
        )
    )
    schedule_weekly_summary_job(fake_app, settings, i18n)
    assert len(scheduled_times) == 1
    assert scheduled_times[0].tzinfo == ZoneInfo("America/Sao_Paulo")  # type: ignore[attr-defined]

    seen_headers: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(request.headers.get("accept-language"))
        return httpx2.Response(200, json={"rollupDataPoints": []})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        gh = GoogleHealthClient(settings, db, http_client=http_client, i18n=i18n)
        await gh.daily_rollup(
            "steps", start_local=datetime.now(i18n.tz), end_local=datetime.now(i18n.tz)
        )
    assert seen_headers == ["pt-BR"]


def test_template_integrity_and_valid_format_strings(tmp_path: Path) -> None:
    """Verify all 4 base JSON templates contain non-empty strings with valid .format() syntax."""
    i18n = I18nService(tmp_path / "i18n", tmp_path / "locales")
    for name, catalog in (
        ("onboarding", i18n._onboarding_templates),  # noqa: SLF001
        ("buttons", i18n._base_buttons),  # noqa: SLF001
        ("commands", i18n._base_commands),  # noqa: SLF001
        ("messages", i18n._base_messages),  # noqa: SLF001
    ):
        assert catalog, f"Template {name} should not be empty"
        for key, value in catalog.items():
            assert isinstance(value, str) and value.strip(), f"{name}.{key} must be non-empty"
            list(Formatter().parse(value))

    assert set(COMMAND_ORDER) == set(i18n._base_commands.keys())  # noqa: SLF001


@pytest.mark.asyncio
async def test_i18n_load_handles_key_mismatch_corrupt_config_normal_restart_and_english_rebuild(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify key-set mismatch, corrupt config fallback, normal restart, EN rebuild, and malformed braces."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    pt_catalogs = _make_pt_br_catalogs(i18n)

    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=pt_catalogs),
    )

    # Normal restart: 0 LLM calls, ready immediately
    restarted = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    restarted.load()
    assert restarted.is_configured and restarted.is_ready
    bot_mock = SimpleNamespace(set_my_commands=AsyncMock(), send_message=AsyncMock())
    translator_spy = AsyncMock()
    await run_startup_locale_regeneration(
        SimpleNamespace(bot=bot_mock),
        settings,
        restarted,
        translator=translator_spy,
    )
    translator_spy.assert_not_awaited()
    bot_mock.set_my_commands.assert_awaited_once()

    # Key-set mismatch in messages.json -> triggers regeneration
    msg_path = restarted.locale_dir_for("pt-BR") / "messages.json"
    saved_msgs = json.loads(msg_path.read_text(encoding="utf-8"))
    saved_msgs.pop("today.error")
    msg_path.write_text(json.dumps(saved_msgs), encoding="utf-8")

    mismatched = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    mismatched.load()
    assert mismatched.is_configured
    assert not mismatched.is_ready
    assert mismatched.regen_state.status == "regenerating"

    # Malformed braces in translation -> per-key English fallback without ValueError
    broken_msgs = dict(i18n._base_messages)  # noqa: SLF001
    broken_msgs["meal.saved_header"] = "Salvo {unclosed"
    await mismatched.generate_and_persist_locales(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        translator=AsyncMock(return_value=(pt_catalogs[0], pt_catalogs[1], broken_msgs)),
    )
    assert (
        mismatched.msg("meal.saved_header", title="Lunch")
        == "✅ <b>Saved to Google Health!</b>\n🍽️ Lunch"
    )

    # Corrupt config.json and invalid timezone -> safe unconfigured fallback
    i18n.config_path.write_text("{not valid json", encoding="utf-8")
    corrupt = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    corrupt.load()
    assert not corrupt.is_configured and not corrupt.is_ready

    i18n.config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "language_code": "pt-BR",
                "language_name": "Português",
                "iana_timezone": "Mars/Olympus",
                "onboarding_completed_at": "2026-12-06T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    bad_tz = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    bad_tz.load()
    assert not bad_tz.is_configured

    # English rebuild with empty locales/ -> 0 LLM calls, recreates 3 JSONs
    en_settings = _make_settings(tmp_path / "en_case")
    en_i18n = I18nService(en_settings.i18n_config_dir, en_settings.i18n_locales_dir)
    await en_i18n.complete_onboarding(
        en_settings,
        language_code="en-US",
        language_name="English (US)",
        iana_timezone="UTC",
    )
    for f in en_i18n.locale_dir_for("en-US").glob("*.json"):
        f.unlink()
    llm_spy = AsyncMock()
    monkeypatch.setattr("app.i18n.service.translate_all_catalogs", llm_spy)
    en_rebuilt = I18nService(en_settings.i18n_config_dir, en_settings.i18n_locales_dir)
    en_rebuilt.load()
    llm_spy.assert_not_awaited()
    assert en_rebuilt.is_ready
    assert (en_rebuilt.locale_dir_for("en-US") / "messages.json").is_file()


@pytest.mark.asyncio
async def test_onboarding_try_again_stale_callback_and_concurrent_confirm_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify idle stale callback, onb:retry state reset, and concurrent onb:confirm lock."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()

    bot_mock = SimpleNamespace(set_my_commands=AsyncMock())
    app_mock = SimpleNamespace(
        bot=bot_mock,
        job_queue=SimpleNamespace(get_jobs_by_name=lambda _n: [], run_daily=lambda *a, **kw: None),
    )
    ctx = SimpleNamespace(
        bot=bot_mock,
        application=app_mock,
        bot_data={"settings": settings, "db": db, "i18n": i18n},
    )

    # Stale callback while idle -> transitions to awaiting_input with 0 LLM calls
    stale_reply = AsyncMock()
    stale_cb = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        callback_query=SimpleNamespace(
            data="save:99",
            answer=AsyncMock(),
            message=SimpleNamespace(reply_html=stale_reply),
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(stale_cb, ctx)
    assert i18n.onboarding_state.stage == "awaiting_input"
    assert "Welcome to Mini Health Coach" in stale_reply.await_args.args[0]

    # Set awaiting_confirmation then tap onb:retry
    i18n.onboarding_state.stage = "awaiting_confirmation"
    i18n.onboarding_state.language_code = "pt-BR"
    i18n.onboarding_state.language_name = "Português (Brasil)"
    i18n.onboarding_state.iana_timezone = "America/Sao_Paulo"

    retry_edit = AsyncMock()
    retry_cb = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        callback_query=SimpleNamespace(
            data="onb:retry",
            answer=AsyncMock(),
            edit_message_text=retry_edit,
            message=SimpleNamespace(reply_html=AsyncMock()),
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(retry_cb, ctx)
    assert i18n.onboarding_state.stage == "awaiting_input"
    assert i18n.onboarding_state.language_code is None
    assert i18n.onboarding_state.iana_timezone is None
    assert retry_edit.await_args.kwargs["reply_markup"] is None

    # Concurrent double-click of onb:confirm -> translates only once under asyncio.Lock
    i18n.onboarding_state.stage = "awaiting_confirmation"
    i18n.onboarding_state.language_code = "pt-BR"
    i18n.onboarding_state.language_name = "Português (Brasil)"
    i18n.onboarding_state.iana_timezone = "America/Sao_Paulo"

    pt_catalogs = _make_pt_br_catalogs(i18n)
    call_count = 0

    async def slow_translator(*args: object, **kwargs: object):
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.02)
        return pt_catalogs

    monkeypatch.setattr("app.i18n.service.translate_all_catalogs", slow_translator)

    async def fire_confirm() -> None:
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data="onb:confirm",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_html=AsyncMock()),
            ),
        )
        try:
            await handle_onboarding_callback(upd, ctx)
        except ApplicationHandlerStop:
            pass

    await asyncio.gather(fire_confirm(), fire_confirm())
    assert call_count == 1
    assert i18n.is_ready


@pytest.mark.asyncio
async def test_startup_regeneration_auto_recovers_on_second_attempt(tmp_path: Path) -> None:
    """Verify boot regeneration recovers automatically on retry and sends localized notice."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    pt_catalogs = _make_pt_br_catalogs(i18n)

    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=pt_catalogs),
    )
    for f in i18n.locale_dir_for("pt-BR").glob("*.json"):
        f.unlink()

    rebuilt = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    rebuilt.load()
    bot_mock = SimpleNamespace(send_message=AsyncMock(), set_my_commands=AsyncMock())
    flaky_translator = AsyncMock(side_effect=[RuntimeError("temporary 429"), pt_catalogs])

    await run_startup_locale_regeneration(
        SimpleNamespace(bot=bot_mock),
        settings,
        rebuilt,
        retry_delays=(0.001, 0.001, 0.001),
        translator=flaky_translator,
    )
    assert flaky_translator.await_count == 2
    assert rebuilt.is_ready
    bot_mock.set_my_commands.assert_awaited_once()
    assert bot_mock.send_message.await_count == 2
    assert "[pt-BR]" in bot_mock.send_message.await_args_list[-1].kwargs["text"]


@pytest.mark.asyncio
async def test_localized_meal_preview_keyboards_and_callback_flows(tmp_path: Path) -> None:
    """Verify localized meal preview, inline keyboards, and toggle/cancel/save/undo callbacks."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )

    analysis = MealAnalysisResult(
        summary_title="Frango e Arroz",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-06T12:30:00-03:00",
        recommended_granularity="separated",
        items=[
            MealItem(
                name="Frango", portion_description="150g", calories_kcal=250.0, protein_grams=40.0
            ),
            MealItem(
                name="Arroz", portion_description="100g", calories_kcal=130.0, carbs_grams=28.0
            ),
        ],
    )
    preview = format_meal_preview(analysis, granularity_mode="separated", tz=i18n.tz, i18n=i18n)
    assert "[pt-BR] Lunch" in preview
    assert "[pt-BR] Separated items" in preview

    draft_kb = build_draft_keyboard(1, "separated", True, i18n)
    btn_texts = [btn.text for row in draft_kb.inline_keyboard for btn in row]
    assert all(t.startswith("[pt-BR]") for t in btn_texts)
    undo_kb = build_undo_keyboard([1], i18n)
    assert undo_kb.inline_keyboard[0][0].text.startswith("[pt-BR]")

    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            side_effect=[
                "users/me/dataTypes/nutrition-log/dataPoints/dp-1",
                "users/me/dataTypes/nutrition-log/dataPoints/dp-2",
            ]
        ),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    ctx = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n}
    )

    # Unauthorized callback
    unauth_answer = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=999),
            callback_query=SimpleNamespace(data="save:1", answer=unauth_answer),
        ),
        ctx,
    )
    unauth_answer.assert_awaited_once_with("[pt-BR] Unauthorized access.", show_alert=True)

    # Toggle and cancel
    d1 = await db.create_meal_draft(
        telegram_user_id=555,
        chat_id=555,
        granularity_mode="separated",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
    )
    edit_mock = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data=f"toggle:{d1.id}", answer=AsyncMock(), edit_message_text=edit_mock
            ),
        ),
        ctx,
    )
    assert "[pt-BR] Single entry (grouped)" in edit_mock.await_args.kwargs["text"]

    edit_mock.reset_mock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data=f"cancel:{d1.id}", answer=AsyncMock(), edit_message_text=edit_mock
            ),
        ),
        ctx,
    )
    assert "[pt-BR] ❌ Entry cancelled" in edit_mock.await_args.args[0]

    # Save (2 items -> plural saved_nutrition_many) then Undo (success + auth error)
    d2 = await db.create_meal_draft(
        telegram_user_id=555,
        chat_id=555,
        granularity_mode="separated",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
    )
    save_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data=f"save:{d2.id}",
                answer=AsyncMock(),
                edit_message_text=save_edit,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert "(2 entries)" in save_edit.await_args.kwargs["text"]
    undo_cb_data = save_edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    undo_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data=undo_cb_data,
                answer=AsyncMock(),
                edit_message_text=undo_edit,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert "[pt-BR] ↩️ Entry successfully removed" in undo_edit.await_args.args[0]

    # Undo auth error
    d3 = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=555,
        data_type="nutrition-log",
        resource_names=["dp-3"],
        summary_text="Snack",
    )
    gh_client.batch_delete = AsyncMock(
        side_effect=GoogleHealthAuthError("expired", error_key="session_expired")
    )
    undo_reply = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data=f"undo:{d3.id}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_text=undo_reply),
            ),
        ),
        ctx,
    )
    assert "[pt-BR] OAuth session expired" in undo_reply.await_args.args[0]


@pytest.mark.asyncio
async def test_localized_handlers_and_weekly_summary_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify localized /start, /auth, /authcode, /profile clear, /summary error, and weekly job."""
    settings = _make_settings(tmp_path, public_base_url="https://bot.tail.ts.net")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )
    gh_client = GoogleHealthClient(settings, db, i18n=i18n)
    ctx = SimpleNamespace(
        args=[],
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    # /start disconnected vs connected
    reply_html = AsyncMock()
    reply_text = AsyncMock()
    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(
            reply_html=reply_html,
            reply_text=reply_text,
            chat=SimpleNamespace(send_action=AsyncMock()),
        ),
    )
    await cmd_start(upd, ctx)
    assert "[pt-BR] ⚠️ Not connected yet" in reply_html.await_args.args[0]

    await db.save_oauth_tokens(
        access_token="a",
        refresh_token="r",
        expires_in_seconds=3600,
        scope="s",
    )
    reply_html.reset_mock()
    await cmd_start(upd, ctx)
    assert "[pt-BR] ✅ Connected to Google Health" in reply_html.await_args.args[0]

    # /auth
    reply_html.reset_mock()
    await cmd_auth(upd, ctx)
    assert "https://bot.tail.ts.net/oauth/start" in reply_html.await_args.args[0]

    # /authcode (usage, failure, success)
    await cmd_authcode(upd, ctx)
    assert "[pt-BR] Usage:" in reply_text.await_args.args[0]

    monkeypatch.setattr(
        "app.telegram.handlers.exchange_code_for_tokens", AsyncMock(side_effect=RuntimeError("bad"))
    )
    ctx.args = ["bad-code"]
    await cmd_authcode(upd, ctx)
    assert "[pt-BR] ❌ Failed" in reply_text.await_args.args[0]

    monkeypatch.setattr(
        "app.telegram.handlers.exchange_code_for_tokens", AsyncMock(return_value=None)
    )
    ctx.args = ["good-code"]
    await cmd_authcode(upd, ctx)
    assert "[pt-BR] ✅ Google Health connected" in reply_text.await_args.args[0]

    # /profile clear
    await db.upsert_user_profile(555, goal="Lose fat")
    ctx.args = ["clear"]
    await cmd_profile(upd, ctx)
    assert "[pt-BR] 🧹 Profile cleared." == reply_text.await_args.args[0]
    assert (await db.get_user_profile(555)).goal == ""  # type: ignore[union-attr]

    # /summary error
    sample_weekly = WeeklyHealthSummary(start_date=date(2026, 12, 1), end_date=date(2026, 12, 7))
    monkeypatch.setattr(
        "app.telegram.handlers.get_health_range_summary", AsyncMock(return_value=sample_weekly)
    )
    monkeypatch.setattr(
        "app.telegram.handlers.generate_weekly_summary_text",
        AsyncMock(side_effect=RuntimeError("429")),
    )
    await cmd_summary(upd, ctx)
    assert "[pt-BR] ⚠️ Could not generate the weekly summary" in reply_text.await_args.args[0]

    # weekly_summary_job success & error
    bot_mock = SimpleNamespace(send_message=AsyncMock())
    job_ctx = SimpleNamespace(bot=bot_mock, bot_data=ctx.bot_data)
    monkeypatch.setattr(
        "app.telegram.jobs.get_health_range_summary", AsyncMock(return_value=sample_weekly)
    )
    monkeypatch.setattr(
        "app.telegram.jobs.generate_weekly_summary_text", AsyncMock(return_value="Ótima semana!")
    )
    await weekly_summary_job(job_ctx)
    assert "Ótima semana!" in bot_mock.send_message.await_args.kwargs["text"]

    monkeypatch.setattr(
        "app.telegram.jobs.generate_weekly_summary_text", AsyncMock(side_effect=RuntimeError("err"))
    )
    await weekly_summary_job(job_ctx)
    assert (
        "[pt-BR] ⚠️ Could not generate the automatic weekly summary"
        in bot_mock.send_message.await_args.kwargs["text"]
    )
    await gh_client.close()


@pytest.mark.asyncio
async def test_oauth_start_500_redirect_and_healthz_during_regen(tmp_path: Path) -> None:
    """Verify /oauth/start 500 & 302, plus /healthz ok pre-onboarding and during regen."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()
    app = create_oauth_app(settings, db, i18n=i18n)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        r_health = await client.get("/healthz")
        assert r_health.status_code == 200
        assert r_health.json() == {"status": "ok"}

        r_500 = await client.get("/oauth/start")
        assert r_500.status_code == 500
        assert "GOOGLE_CLIENT_ID" in r_500.json()["detail"]

    configured_settings = _make_settings(
        tmp_path, google_client_id="cid", google_client_secret="sec"
    )
    await i18n.complete_onboarding(
        configured_settings,
        language_code="pt-BR",
        language_name="Português",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )
    i18n._locales_ready = False  # noqa: SLF001
    app2 = create_oauth_app(configured_settings, db, i18n=i18n)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app2),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        assert (await client.get("/healthz")).status_code == 200
        r_302 = await client.get("/oauth/start")
        assert r_302.status_code == 307
        assert "accounts.google.com" in r_302.headers["location"]


@pytest.mark.asyncio
async def test_google_health_auth_error_keys(tmp_path: Path) -> None:
    """Verify GoogleHealthClient attaches structured error_key values to GoogleHealthAuthError."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)

    # 1. No tokens -> not_connected
    gh1 = GoogleHealthClient(settings, db)
    with pytest.raises(GoogleHealthAuthError) as exc1:
        await gh1._get_valid_access_token()  # noqa: SLF001
    assert exc1.value.error_key == "not_connected"
    await gh1.close()

    # Expired token setup
    await db.save_oauth_tokens(
        access_token="old",
        refresh_token="ref",
        expires_in_seconds=10,
        scope="s",
    )

    # 2. Refresh HTTP 400 -> session_expired
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda _r: httpx2.Response(400, json={"error": "invalid_grant"})
        )
    ) as http_400:
        gh2 = GoogleHealthClient(settings, db, http_client=http_400)
        with pytest.raises(GoogleHealthAuthError) as exc2:
            await gh2._get_valid_access_token(force_refresh=True)  # noqa: SLF001
        assert exc2.value.error_key == "session_expired"

    # 3. Refresh HTTP 200 without access_token -> missing_access_token
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={"expires_in": 3600}))
    ) as http_missing:
        gh3 = GoogleHealthClient(settings, db, http_client=http_missing)
        with pytest.raises(GoogleHealthAuthError) as exc3:
            await gh3._get_valid_access_token(force_refresh=True)  # noqa: SLF001
        assert exc3.value.error_key == "missing_access_token"


@pytest.mark.asyncio
async def test_catalog_targeted_repair_retry_fixes_missing_invalid_and_untranslated_keys(
    tmp_path: Path,
) -> None:
    """Repair retry sends only missing, invalid, or untranslated keys and persists clean JSON."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    pt_buttons, pt_commands, pt_messages = _make_pt_br_catalogs(i18n)

    # Corrupt pass-1 messages: omit barcode.not_found, break HTML in auth.instructions, leave incomplete_nutrition in EN
    pass1_messages = dict(pt_messages)
    pass1_messages.pop("barcode.not_found")
    pass1_messages["auth.instructions"] = (
        '🔐 <b>Conectar\n<a href="{tailscale_url}">Tailscale</a> <a href="{google_url}">Google</a>'
    )
    pass1_messages["barcode.incomplete_nutrition"] = i18n._base_messages[
        "barcode.incomplete_nutrition"
    ]  # noqa: SLF001

    recorded_calls: list[tuple[dict[str, str], dict[str, str], dict[str, str]]] = []

    async def fake_translator(
        _settings: Settings,
        *,
        language_code: str,
        language_name: str,
        buttons: dict[str, str],
        commands: dict[str, str],
        messages: dict[str, str],
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        assert language_code == "pt-BR"
        assert language_name == "Português (Brasil)"
        recorded_calls.append((dict(buttons), dict(commands), dict(messages)))
        if len(recorded_calls) == 1:
            return pt_buttons, pt_commands, pass1_messages
        return (
            {},
            {},
            {
                "barcode.not_found": pt_messages["barcode.not_found"],
                "auth.instructions": pt_messages["auth.instructions"],
                "barcode.incomplete_nutrition": pt_messages["barcode.incomplete_nutrition"],
            },
        )

    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=fake_translator,
    )

    assert len(recorded_calls) == 2
    retry_buttons, retry_commands, retry_messages = recorded_calls[1]
    assert retry_buttons == {}
    assert retry_commands == {}
    assert set(retry_messages.keys()) == {
        "barcode.not_found",
        "auth.instructions",
        "barcode.incomplete_nutrition",
    }

    assert i18n.msg(
        "barcode.not_found",
        barcode="123",
        product_link="P",
        contribute_link="C",
    ).startswith("[pt-BR]")
    assert i18n.msg(
        "barcode.incomplete_nutrition",
        product_name="Iogurte",
        barcode="123",
        product_link="P",
        contribute_link="C",
    ).startswith("[pt-BR]")
    assert i18n.msg(
        "auth.instructions", tailscale_url="https://a", google_url="https://b"
    ).startswith("[pt-BR]")

    reloaded = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    reloaded.load()
    assert reloaded.is_ready


@pytest.mark.asyncio
async def test_persisted_invalid_non_english_locales_trigger_regeneration(tmp_path: Path) -> None:
    """Persisted non-English catalogs with invalid HTML or placeholders force regeneration on load."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=AsyncMock(return_value=_make_pt_br_catalogs(i18n)),
    )

    msg_path = i18n.locale_dir_for("pt-BR") / "messages.json"
    bad_msgs = json.loads(msg_path.read_text(encoding="utf-8"))
    bad_msgs["barcode.not_found"] = "<i>quebrado {barcode} {product_link} {contribute_link}"
    msg_path.write_text(json.dumps(bad_msgs, ensure_ascii=False), encoding="utf-8")

    reloaded = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    reloaded.load()
    assert reloaded.is_configured
    assert not reloaded.is_ready
    assert reloaded.regen_state.status == "regenerating"

    # Also check placeholder mismatch triggers regeneration
    bad_msgs["barcode.not_found"] = "Código {errado}"
    msg_path.write_text(json.dumps(bad_msgs, ensure_ascii=False), encoding="utf-8")
    reloaded_ph = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    reloaded_ph.load()
    assert reloaded_ph.is_configured
    assert not reloaded_ph.is_ready
    assert reloaded_ph.regen_state.status == "regenerating"


@pytest.mark.asyncio
async def test_translate_all_catalogs_forwards_repair_hints_and_default_role(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """translate_all_catalogs passes requested role and embeds repair_hints into the prompt."""
    settings = _make_settings(tmp_path)
    recorded_roles: list[ModelRole] = []
    recorded_prompts: list[str] = []

    class FakeAgent:
        async def run(self, prompt: str) -> SimpleNamespace:
            recorded_prompts.append(prompt)
            return SimpleNamespace(
                output=TranslatedCatalogs(
                    buttons=[],
                    commands=[],
                    messages=[
                        TranslationEntry(key="barcode.not_found", text="Corrigido {barcode}"),
                    ],
                )
            )

    def fake_create_agent(_settings: Settings, *, role: ModelRole = ModelRole.FAST) -> FakeAgent:
        recorded_roles.append(role)
        return FakeAgent()

    monkeypatch.setattr(translator_module, "create_catalog_translator_agent", fake_create_agent)

    _b, _c, msgs = await translate_all_catalogs(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        buttons={},
        commands={},
        messages={"barcode.not_found": "Barcode {barcode}"},
        repair_hints={"messages.barcode.not_found": "missing or empty"},
        role=ModelRole.DEFAULT,
    )

    assert recorded_roles == [ModelRole.DEFAULT]
    assert len(recorded_prompts) == 1
    assert "messages.barcode.not_found: missing or empty" in recorded_prompts[0]
    assert msgs == {"barcode.not_found": "Corrigido {barcode}"}


@pytest.mark.asyncio
async def test_catalog_normalizes_double_escaped_newlines_and_quotes(tmp_path: Path) -> None:
    """Double-escaped \\n and \\" from LLMs are normalized deterministically without extra calls."""
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    pt_buttons, pt_commands, pt_messages = _make_pt_br_catalogs(i18n)

    escaped_messages = dict(pt_messages)
    escaped_messages["barcode.not_found"] = (
        "🔎 O código de barras <code>{barcode}</code> não foi encontrado no Open Food Facts.\\n\\n"
        "Você pode adicioná-lo aqui:\\n• {product_link}\\n• {contribute_link}\\n\\n"
        "💡 <i>Enquanto isso, envie a tabela nutricional.</i>"
    )
    escaped_messages["auth.instructions"] = (
        "🔐 <b>Conectar Google Health</b>\\n\\n"
        '1️⃣ <a href=\\"{tailscale_url}\\">Via Tailscale</a>\\n'
        '2️⃣ <a href=\\"{google_url}\\">Via Google</a>\\n'
        "<i>Use</i> <code>/authcode CODIGO</code>"
    )

    translator_mock = AsyncMock(return_value=(pt_buttons, pt_commands, escaped_messages))
    await i18n.complete_onboarding(
        settings,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        translator=translator_mock,
    )

    # Normalized deterministically in 1 call without triggering a repair call
    assert translator_mock.await_count == 1
    rendered_nf = i18n.msg(
        "barcode.not_found",
        barcode="7897660301218",
        product_link='<a href="https://p">Abrir</a>',
        contribute_link='<a href="https://c">Contribuir</a>',
    )
    assert "\\n" not in rendered_nf
    assert "\n\nVocê pode adicioná-lo aqui:\n• " in rendered_nf

    rendered_auth = i18n.msg(
        "auth.instructions",
        tailscale_url="https://ts.net",
        google_url="https://accounts.google.com",
    )
    assert '\\"' not in rendered_auth
    assert '<a href="https://ts.net">Via Tailscale</a>' in rendered_auth

    msg_path = i18n.locale_dir_for("pt-BR") / "messages.json"
    persisted = json.loads(msg_path.read_text(encoding="utf-8"))
    assert "\\n" not in persisted["barcode.not_found"]
    assert '\\"' not in persisted["auth.instructions"]

    # Pre-existing persisted JSON on disk containing literal \\n is also normalized on load()
    persisted["barcode.not_found"] = (
        "🔎 Código <code>{barcode}</code> não encontrado.\\n• {product_link}\\n• {contribute_link}"
    )
    msg_path.write_text(json.dumps(persisted, ensure_ascii=False, indent=2), encoding="utf-8")

    reloaded = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    reloaded.load()
    assert reloaded.is_ready
    reloaded_nf = reloaded.msg(
        "barcode.not_found",
        barcode="7897660301218",
        product_link="P",
        contribute_link="C",
    )
    assert "\\n" not in reloaded_nf
    assert "\n• P\n• C" in reloaded_nf
