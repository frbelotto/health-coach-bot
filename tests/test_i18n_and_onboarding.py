from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx2
import pytest
from telegram.ext import ApplicationHandlerStop

from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.google_health.models import DailyHealthSummary
from app.i18n._common import (
    is_valid_telegram_html as _is_valid_telegram_html,
)
from app.i18n._common import (
    normalize_translation as _normalize_translation,
)
from app.i18n.service import (
    I18nService,
    normalize_language_code,
)
from app.i18n.translator import (
    OnboardingParseResult,
)
from app.i18n.validation import (
    collect_repair_entries,
    validate_catalog,
)
from app.oauth_server import create_oauth_app
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.coach import cmd_today
from app.telegram.features.onboarding import handle_onboarding_callback
from app.telegram.features.onboarding_gate import handle_onboarding_message
from app.telegram.features.profile import cmd_profile
from app.telegram.handlers import handle_text
from app.telegram.state import get_or_create_onboarding_state as get_user_onboarding_state
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG, make_test_settings


def _make_catalogs(
    i18n: I18nService,
    prefix: str = "[pt-BR]",
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    buttons = {k: f"{prefix} {v}" for k, v in i18n._base_buttons.items()}  # noqa: SLF001
    commands = {k: f"{prefix} {v}" for k, v in i18n._base_commands.items()}  # noqa: SLF001
    messages = {k: f"{prefix} {v}" for k, v in i18n._base_messages.items()}  # noqa: SLF001
    return buttons, commands, messages


@pytest.mark.asyncio
async def test_3_step_onboarding_flow_and_unauthorized_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify unknown rejection, Step 1 (/llm 0-LLM), Step 2 (locale/tz), and Step 3 (/auth prompt)."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    i18n = I18nService(settings.i18n_locales_dir)

    parse_mock = AsyncMock()
    monkeypatch.setattr("app.telegram.features.onboarding_gate.parse_onboarding_input", parse_mock)

    # 1. Stranger is silently stopped
    unauth_reply = AsyncMock()
    ctx = SimpleNamespace(
        bot=SimpleNamespace(set_my_commands=AsyncMock()),
        bot_data={"settings": settings, "db": db, "i18n": i18n},
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=999),
                message=SimpleNamespace(text="/start", reply_html=unauth_reply),
            ),
            ctx,
        )
    unauth_reply.assert_not_awaited()

    # 2. Authorized user without LLM key gets Step 1 (/llm provider picker) with 0 LLM calls
    step1_reply = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                message=SimpleNamespace(text="/start", reply_html=step1_reply),
            ),
            ctx,
        )
    step1_reply.assert_awaited_once()
    assert "Step 1 of 3" in step1_reply.await_args.args[0]
    parse_mock.assert_not_awaited()

    # 3. After user saves BYOK key, Step 2 parses language & timezone and confirms
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    parse_mock.return_value = OnboardingParseResult(
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        missing_language=False,
        missing_timezone=False,
    )
    state = get_user_onboarding_state(ctx.bot_data, 555)
    state.stage = "awaiting_input"
    confirm_reply = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                message=SimpleNamespace(
                    text="Português do Brasil, São Paulo",
                    chat=SimpleNamespace(send_action=AsyncMock()),
                    reply_html=confirm_reply,
                    reply_text=AsyncMock(),
                ),
            ),
            ctx,
        )
    assert state.stage == "awaiting_confirmation"
    assert "America/Sao_Paulo" in confirm_reply.await_args.args[0]

    # 4. Confirming translates catalogs once, saves to users, syncs commands, and shows Step 3 Coach Style
    pt_catalogs = _make_catalogs(i18n, "[pt-BR]")
    monkeypatch.setattr(
        "app.i18n.service.translate_all_catalogs", AsyncMock(return_value=pt_catalogs)
    )
    edit_mock = AsyncMock()
    step3_reply = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                callback_query=SimpleNamespace(
                    data="onb:confirm",
                    answer=AsyncMock(),
                    edit_message_text=edit_mock,
                    message=SimpleNamespace(reply_html=step3_reply),
                ),
            ),
            ctx,
        )

    user = await db.get_user(555)
    assert user is not None
    assert user.language_code == "pt-BR"
    assert user.iana_timezone == "America/Sao_Paulo"
    assert i18n.has_cached_locale("pt-BR")
    assert "[pt-BR]" in step3_reply.await_args.args[0]

    # 5. Keeping default Coach Style shows the localized /start welcome message
    welcome_edit = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                callback_query=SimpleNamespace(
                    data="onb:keep_default",
                    answer=AsyncMock(),
                    edit_message_text=welcome_edit,
                ),
            ),
            ctx,
        )
    assert "[pt-BR]" in welcome_edit.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_shared_cache_avoids_duplicate_translations_and_supports_multi_lang(
    tmp_path: Path,
) -> None:
    """Concurrent/sequential users in same language share cache (1 LLM call); distinct languages coexist."""
    i18n = I18nService(tmp_path / "locales")
    calls: list[str] = []

    async def fake_translator(_cfg, *, language_code: str, **_kwargs):
        calls.append(language_code)
        await asyncio.sleep(0.02)
        return _make_catalogs(i18n, f"[{language_code}]")

    # Concurrent calls for pt-BR must result in strictly ONE translation call
    v1, v2 = await asyncio.gather(
        i18n.ensure_locale(
            "pt_br",
            language_name="Português (Brasil)",
            iana_timezone="America/Sao_Paulo",
            llm_config=TEST_LLM_CONFIG,
            translator=fake_translator,
        ),
        i18n.ensure_locale(
            "pt-BR",
            language_name="Português (Brasil)",
            iana_timezone="Europe/Lisbon",
            llm_config=TEST_LLM_CONFIG,
            translator=fake_translator,
        ),
    )
    assert calls == ["pt-BR"]
    assert v1.language_code == "pt-BR"
    assert v2.language_code == "pt-BR"
    assert v1.tz == ZoneInfo("America/Sao_Paulo")
    assert v2.tz == ZoneInfo("Europe/Lisbon")

    # Second language (es-ES) translates once and coexists independently
    v_es = await i18n.ensure_locale(
        "es-ES",
        language_name="Español",
        iana_timezone="Europe/Madrid",
        llm_config=TEST_LLM_CONFIG,
        translator=fake_translator,
    )
    assert calls == ["pt-BR", "es-ES"]
    assert "[pt-BR]" in v1.msg("today.header", date="2026-12-07")
    assert "[es-ES]" in v_es.msg("today.header", date="2026-12-07")


@pytest.mark.asyncio
async def test_lazy_regeneration_after_ephemeral_locales_wiped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Deleting /app/locales/pt-BR simulates rebuild; next user message regenerates lazily."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    await db.update_user_locale(
        555,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
    )

    i18n = I18nService(settings.i18n_locales_dir)
    assert not i18n.has_cached_locale("pt-BR")

    pt_catalogs = _make_catalogs(i18n, "[pt-BR]")
    translator_mock = AsyncMock(return_value=pt_catalogs)
    monkeypatch.setattr("app.i18n.service.translate_all_catalogs", translator_mock)

    bot = SimpleNamespace(set_my_commands=AsyncMock())
    ctx = SimpleNamespace(bot=bot, bot_data={"settings": settings, "db": db, "i18n": i18n})

    # Message passes through group -1 gate and triggers lazy regeneration
    await handle_onboarding_message(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            message=SimpleNamespace(text="/today"),
        ),
        ctx,
    )
    translator_mock.assert_awaited_once()
    assert i18n.has_cached_locale("pt-BR")
    bot.set_my_commands.assert_awaited_once()


@pytest.mark.asyncio
async def test_profile_inline_settings_and_custom_weekly_schedule(tmp_path: Path) -> None:
    """Verify /profile inline toggle, custom weekday, preset hour, HH:MM text, and reset."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    await db.update_user_locale(
        555,
        language_code="en-US",
        language_name="English",
        iana_timezone="America/Sao_Paulo",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})

    # 1. /profile displays account summary and keyboard
    reply_html = AsyncMock()
    await cmd_profile(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            message=SimpleNamespace(reply_html=reply_html, reply_text=AsyncMock()),
        ),
        SimpleNamespace(bot_data=ctx.bot_data, args=[]),
    )
    prof_text = reply_html.await_args.args[0]
    assert "Account Settings" in prof_text
    assert "OFF (not configured)" in prof_text
    assert (await db.get_user(555)).weekly_summary_enabled is False  # type: ignore[union-attr]

    # 2. Tapping toggle_weekly without a schedule redirects to day picker
    edit_mock = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data="prof:toggle_weekly",
                answer=AsyncMock(),
                edit_message_text=edit_mock,
            ),
        ),
        ctx,
    )
    assert "Select the day of the week" in edit_mock.await_args.kwargs["text"]
    assert (await db.get_user(555)).weekly_summary_enabled is False  # type: ignore[union-attr]

    # 3. Pick Wednesday (day=2), then send custom time 07:45 via text -> auto-enables!
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data="prof:wday:2",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    time_reply_html = AsyncMock()
    await handle_text(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            message=SimpleNamespace(
                text="07:45",
                reply_html=time_reply_html,
                reply_text=AsyncMock(),
                chat=SimpleNamespace(send_action=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert "ON (Wed at 07:45)" in time_reply_html.await_args.args[0]
    u = await db.get_user(555)
    assert u is not None
    assert u.weekly_summary_enabled is True
    assert (u.weekly_summary_day_of_week, u.weekly_summary_hour, u.weekly_summary_minute) == (
        2,
        7,
        45,
    )

    # 4. Toggle weekly summary OFF preserves chosen day/time
    toggle_off_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data="prof:toggle_weekly",
                answer=AsyncMock(),
                edit_message_text=toggle_off_edit,
            ),
        ),
        ctx,
    )
    assert "OFF (Wed at 07:45)" in toggle_off_edit.await_args.kwargs["text"]
    u_off = await db.get_user(555)
    assert u_off is not None and u_off.weekly_summary_enabled is False
    assert (
        u_off.weekly_summary_day_of_week,
        u_off.weekly_summary_hour,
        u_off.weekly_summary_minute,
    ) == (
        2,
        7,
        45,
    )

    # 5. Preset hour selection (prof:whour:0:9) also auto-enables
    preset_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            callback_query=SimpleNamespace(
                data="prof:whour:0:9",
                answer=AsyncMock(),
                edit_message_text=preset_edit,
            ),
        ),
        ctx,
    )
    assert "ON (Mon at 09:00)" in preset_edit.await_args.kwargs["text"]
    assert (await db.get_user(555)).weekly_summary_enabled is True  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_english_shortcut_skips_llm_and_validator_falls_back_per_key(tmp_path: Path) -> None:
    """English skips LLM calls; validate_catalog falls back per key on bad HTML/placeholders."""
    i18n = I18nService(tmp_path / "locales")
    translator_spy = AsyncMock()
    view = await i18n.ensure_locale(
        "en-GB",
        language_name="English (UK)",
        iana_timezone="Europe/London",
        llm_config=None,
        translator=translator_spy,
    )
    translator_spy.assert_not_awaited()
    assert view.language_code == "en-GB"

    template = {
        "ok": "Hello <b>{name}</b>",
        "bad_html": 'Tap <a href="https://example.com">here</a>',
        "bad_fmt": "Total: {kcal}",
    }
    validated = validate_catalog(
        {
            "ok": "Olá <b>{name}</b>",
            "bad_html": "Toque [aqui](https://example.com)",
            "bad_fmt": "Total: {calories}",
        },
        template,
        "messages",
    )
    assert validated["ok"] == "Olá <b>{name}</b>"
    assert validated["bad_html"] == template["bad_html"]
    assert validated["bad_fmt"] == template["bad_fmt"]
    assert _is_valid_telegram_html("<b>OK</b> <code>123</code>") is True
    assert _is_valid_telegram_html("<b>Unclosed") is False


@pytest.mark.asyncio
async def test_two_pass_targeted_repair_and_unescaping(tmp_path: Path) -> None:
    """Preserve PR #20 2-pass repair (FAST -> DEFAULT) and double-escape normalization."""
    i18n = I18nService(tmp_path / "locales")
    pass1 = _make_catalogs(i18n, "[pt-BR]")
    # Corrupt one message key in pass 1
    pass1[2]["today.header"] = "📅 <b>Daily Summary ({date})</b>"  # untranslated
    pass1[2]["meal.coach_tip"] = "🧠 <b>Dica:</b>\\n{tip}"

    subset, hints = collect_repair_entries(pass1[2], i18n._base_messages, "messages")  # noqa: SLF001
    assert "today.header" in subset
    assert "messages.today.header" in hints
    assert _normalize_translation("Linha 1\\nLinha 2", "Line 1\nLine 2") == "Linha 1\nLinha 2"

    calls_count = 0

    async def fake_translate(llm_config, *, messages, **_kwargs):
        nonlocal calls_count
        calls_count += 1
        if calls_count == 2:
            assert "today.header" in messages
            return (
                {},
                {},
                {"today.header": "📅 <b>Resumo Diário ({date})</b>"},
            )
        return pass1

    view = await i18n.ensure_locale(
        "pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        llm_config=TEST_LLM_CONFIG,
        translator=fake_translate,
    )
    assert calls_count == 2
    assert "Resumo Diário" in view.msg("today.header", date="2026-12-07")
    assert normalize_language_code("pt_br") == "pt-BR"


@pytest.mark.asyncio
async def test_today_deterministic_and_oauth_callback_localized(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify /today uses user's localized view and /oauth/callback sets security headers."""
    settings = make_test_settings(
        tmp_path, admin_telegram_user_id=555, google_client_id="cid", google_client_secret="csec"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.update_user_locale(
        555,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    await i18n.ensure_locale(
        "pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        llm_config=TEST_LLM_CONFIG,
        translator=AsyncMock(return_value=_make_catalogs(i18n, "[pt-BR]")),
    )

    sample = DailyHealthSummary(day=date(2026, 12, 6), calories_consumed_kcal=1800)
    monkeypatch.setattr(
        "app.telegram.features.coach.get_daily_summary", AsyncMock(return_value=sample)
    )
    reply_html = AsyncMock()
    await cmd_today(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            message=SimpleNamespace(
                chat=SimpleNamespace(send_action=AsyncMock()),
                reply_html=reply_html,
                reply_text=AsyncMock(),
            ),
        ),
        SimpleNamespace(
            bot_data={
                "settings": settings,
                "db": db,
                "gh_client": GoogleHealthClient(settings, db),
                "i18n": i18n,
            }
        ),
    )
    assert "[pt-BR]" in reply_html.await_args.args[0]

    oauth_app = create_oauth_app(settings, db, i18n=i18n)
    transport = httpx2.ASGITransport(app=oauth_app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/oauth/callback", params={"error": "access_denied"})
    assert resp.status_code == 400
    assert resp.headers.get("cache-control") == "no-store"


@pytest.mark.asyncio
async def test_private_chat_gate_and_unonboarded_callback_block(tmp_path: Path) -> None:
    """Group messages/callbacks and un-onboarded non-onboarding callbacks are blocked."""
    from telegram.constants import ChatType

    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot=None, bot_data={"settings": settings, "db": db, "i18n": i18n})

    # Group slash command gets private-chat warning and stops propagation
    cmd_reply = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                effective_chat=SimpleNamespace(type=ChatType.GROUP, id=-10),
                message=SimpleNamespace(text="/start", reply_text=cmd_reply),
            ),
            ctx,
        )
    cmd_reply.assert_awaited_once()
    assert "private" in cmd_reply.await_args.args[0].lower()

    # Non-command group chatter is silently dropped
    chatter_reply = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                effective_chat=SimpleNamespace(type=ChatType.SUPERGROUP, id=-20),
                message=SimpleNamespace(text="hello everyone", reply_text=chatter_reply),
            ),
            ctx,
        )
    chatter_reply.assert_not_awaited()

    # Group callback answers with alert and stops propagation
    grp_answer = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                effective_chat=SimpleNamespace(type=ChatType.GROUP, id=-10),
                callback_query=SimpleNamespace(data="prof:coach", answer=grp_answer),
            ),
            ctx,
        )
    assert grp_answer.await_args.kwargs["show_alert"] is True

    # Un-onboarded user cannot bypass gate via prof:* callback
    bypass_answer = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                effective_chat=SimpleNamespace(type=ChatType.PRIVATE, id=555),
                callback_query=SimpleNamespace(data="prof:coach", answer=bypass_answer),
            ),
            ctx,
        )
    assert bypass_answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_i18n_script_normalization_html_security_and_degraded_guard(tmp_path: Path) -> None:
    """Validate 4-letter script casing, strict HTML/href/entity rules, and >10% manifest guard."""
    from app.i18n._common import diagnose_translation_issue as _diagnose_translation_issue
    from app.i18n.service import normalize_language_code

    assert normalize_language_code("zh-hans-cn") == "zh-Hans-CN"
    assert normalize_language_code("sr_latn_rs") == "sr-Latn-RS"

    assert _diagnose_translation_issue("Hello <b>bad</b>", "Hello world") is not None
    assert _diagnose_translation_issue('<a href="javascript:alert(1)">x</a>', '<a href="{u}">x</a>')
    assert _diagnose_translation_issue("<b>A & B</b>", "<b>A &amp; B</b>") is not None
    assert _diagnose_translation_issue("<b>A &amp; B</b>", "<b>A &amp; B</b>") is None

    i18n = I18nService(tmp_path / "locales")
    degraded_translator = AsyncMock(
        return_value=(
            dict(i18n._base_buttons),
            dict(i18n._base_commands),
            dict(i18n._base_messages),
        )  # noqa: SLF001
    )
    with pytest.raises(RuntimeError, match="quality too low"):
        await i18n.ensure_locale(
            "pt-BR",
            language_name="Português (Brasil)",
            iana_timezone="America/Sao_Paulo",
            llm_config=TEST_LLM_CONFIG,
            translator=degraded_translator,
            raise_on_error=True,
        )
    assert not (tmp_path / "locales" / "pt-BR" / "manifest.json").exists()
    assert not i18n.has_cached_locale("pt-BR")


@pytest.mark.asyncio
async def test_unauthorized_callback_in_group_minus_one_answers_query(tmp_path: Path) -> None:
    """Unauthorized callback query in group -1 must be acknowledged before stopping."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    i18n = I18nService(settings.i18n_locales_dir)
    query = SimpleNamespace(
        data="prof:coach",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})

    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=999),
                effective_chat=SimpleNamespace(id=999, type="private"),
                callback_query=query,
            ),
            ctx,
        )

    query.answer.assert_awaited_once()
    query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_onb_persona_custom_clears_conflicting_states(tmp_path: Path) -> None:
    """Selecting onb:persona_custom clears conflicting llm_setup and admin_announce states."""
    from app.llm_types import AllowedProvider
    from app.telegram.state import (
        ADMIN_ANNOUNCE_STATES_KEY,
        CUSTOM_PERSONA_STATES_KEY,
        LLM_SETUP_STATES_KEY,
        LlmSetupState,
        set_ephemeral_state,
        set_llm_setup_state,
    )

    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.update_user_locale(
        555, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)
    bot_data: dict[str, object] = {"settings": settings, "db": db, "i18n": i18n}
    set_llm_setup_state(
        bot_data,
        555,
        LlmSetupState(stage="awaiting_key", provider=AllowedProvider.GOOGLE),
    )
    set_ephemeral_state(bot_data.setdefault(ADMIN_ANNOUNCE_STATES_KEY, {}), 555, True)  # type: ignore[arg-type]

    ctx = SimpleNamespace(bot=SimpleNamespace(), bot_data=bot_data)
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=555),
                effective_chat=SimpleNamespace(id=555, type="private"),
                callback_query=SimpleNamespace(
                    data="onb:persona_custom",
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                ),
            ),
            ctx,
        )

    assert 555 not in bot_data.get(LLM_SETUP_STATES_KEY, {})  # type: ignore[operator]
    assert 555 not in bot_data.get(ADMIN_ANNOUNCE_STATES_KEY, {})  # type: ignore[operator]
    assert 555 in bot_data.get(CUSTOM_PERSONA_STATES_KEY, {})  # type: ignore[operator]


@pytest.mark.asyncio
async def test_i18n_for_user_preserves_locale_fields_and_defaults_none(tmp_path: Path) -> None:
    """i18n_for_user preserves language_name and iana_timezone and defaults None to en-US/UTC."""
    from app.i18n.service import I18nLike, i18n_for_user

    i18n = I18nService(tmp_path / "locales")
    await i18n.ensure_locale(
        "pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        llm_config=TEST_LLM_CONFIG,
        translator=AsyncMock(return_value=_make_catalogs(i18n, "[pt-BR]")),
    )

    user = SimpleNamespace(
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
    )
    view: I18nLike = i18n_for_user(i18n, user)
    assert view.language_code == "pt-BR"
    assert view.language_name == "Português (Brasil)"
    assert view.iana_timezone == "America/Sao_Paulo"
    assert "[pt-BR]" in view.msg("today.header", date="2026-12-07")

    default_view = i18n_for_user(i18n, None)
    assert default_view.language_code == "en-US"
    assert default_view.language_name == "English"
    assert default_view.iana_timezone == "UTC"
