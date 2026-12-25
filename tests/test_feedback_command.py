"""Tests for /feedback command, confirmation flow, onboarding bypass, and offboarding purge."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

from app.db import Database
from app.i18n.service import I18nService
from app.observability import DiagnosticsService, ObservabilityHub, bind_user_context
from app.telegram.auth import sync_user_commands
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.account import offboard_user
from app.telegram.features.feedback import MAX_FEEDBACK_LENGTH, cmd_feedback
from app.telegram.features.onboarding import handle_onboarding_callback
from app.telegram.features.onboarding_gate import handle_onboarding_message
from app.telegram.handlers import cmd_cancel, handle_text
from app.telegram.state import (
    FEEDBACK_COOLDOWN_KEY,
    FEEDBACK_DRAFTS_KEY,
    FEEDBACK_STATES_KEY,
    LlmSetupState,
    set_llm_setup_state,
)
from tests.conftest import (
    TEST_LLM_CONFIG,
    RecordingBot,
    make_callback_update,
    make_context,
    make_test_settings,
    make_update,
)


def _setup_member_ctx(
    tmp_path: Path,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
    **overrides: object,
):
    cfg_kwargs: dict[str, object] = {
        "admin_telegram_user_id": 100,
        "feedback_cooldown_seconds": 300,
        **overrides,
    }
    settings = make_test_settings(tmp_path, **cfg_kwargs)
    diagnostics = DiagnosticsService()
    hub = ObservabilityHub(
        diagnostics=diagnostics,
        telemetry_recorder=db.record_telemetry_event,
    )
    ctx = make_context(
        bot=bot,
        settings=settings,
        db=db,
        i18n=i18n,
        diagnostics=diagnostics,
        observability=hub,
    )
    return settings, diagnostics, hub, ctx


@pytest.mark.asyncio
async def test_feedback_inline_confirm_delivers_summary_and_in_memory_json(
    tmp_path: Path,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Inline /feedback requires confirmation, then delivers HTML summary + JSON attachment."""
    invite, _ = await db.create_invite_token(created_by=100, label="m")
    await db.redeem_invite_token(
        invite, telegram_user_id=200, username="alice", display_name="Alice", max_users=10
    )
    await db.save_user_llm_config(200, TEST_LLM_CONFIG)
    await db.update_user_locale(
        200,
        language_code="en-US",
        language_name="English",
        iana_timezone="UTC",
    )
    _settings, diagnostics, hub, ctx = _setup_member_ctx(tmp_path, db, i18n, bot)

    # Seed user-scoped diagnostic buffers plus a decoy for another user.
    diagnostics.record_log(200, level="INFO", logger_name="app.meals", message="parsed lunch")
    diagnostics.record_log(300, level="INFO", logger_name="app.meals", message="OTHER_USER_SECRET")
    with bind_user_context(200, hub=hub):
        hub.record_interaction(
            user_id=200,
            flow="meal_photo",
            provider="google",
            model="gemini-2.5-flash",
            status="ok",
            user_input_excerpt="[photo] pasta",
            bot_output_excerpt="title=Pasta | kcal=520",
        )

    await sync_user_commands(bot, 200, is_admin_user=False, i18n=i18n)
    member_cmds = [c.command for c in bot.set_my_commands.call_args_list[-1].args[0]]
    assert "feedback" in member_cmds

    update = make_update("/feedback Calories look off for pasta", user_id=200)
    await cmd_feedback(update, ctx)
    update.message.reply_html.assert_awaited_once()
    card_markup = update.message.reply_html.call_args.kwargs["reply_markup"]
    buttons = [btn.callback_data for row in card_markup.inline_keyboard for btn in row]
    assert len(buttons) == 2
    confirm_cb, cancel_cb = buttons
    assert confirm_cb.startswith("fb:confirm:")
    assert cancel_cb.startswith("fb:cancel:")

    # Another user cannot confirm someone else's draft.
    attacker_cb = make_callback_update(confirm_cb, user_id=100)
    await handle_callback_query(attacker_cb, ctx)
    assert len(bot.sent_messages) == 0
    assert len(bot.sent_documents) == 0

    # Owner confirms -> admin receives HTML summary + in-memory JSON attachment.
    owner_cb = make_callback_update(confirm_cb, user_id=200)
    await handle_callback_query(owner_cb, ctx)
    assert len(bot.sent_messages) == 1
    assert bot.sent_messages[0]["chat_id"] == 100
    assert "Calories look off for pasta" in str(bot.sent_messages[0]["text"])
    assert len(bot.sent_documents) == 1
    assert bot.sent_documents[0]["chat_id"] == 100

    doc = bot.sent_documents[0]["document"]
    payload = json.loads(bytes(doc.input_file_content).decode("utf-8"))
    assert payload["buffers_empty"] is False
    assert payload["byok_provider"] == "google"
    assert payload["recent_logs"][0]["message"] == "parsed lunch"
    assert "OTHER_USER_SECRET" not in json.dumps(payload)
    assert TEST_LLM_CONFIG.api_key.get_secret_value() not in json.dumps(payload)

    # Telemetry records feedback_sent event without content.
    window = await db.get_telemetry_window_stats(7)
    assert window.feature_counts.get("feedback_sent") == 1

    # Single-use: replaying confirm fails cleanly.
    replay_cb = make_callback_update(confirm_cb, user_id=200)
    await handle_callback_query(replay_cb, ctx)
    assert len(bot.sent_messages) == 1

    # Cooldown blocks immediate second submission.
    second = make_update("/feedback another message", user_id=200)
    await cmd_feedback(second, ctx)
    assert "wait" in second.message.reply_html.call_args.args[0].lower()


@pytest.mark.asyncio
async def test_feedback_interactive_validation_cancel_and_expiry(
    tmp_path: Path,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Interactive /feedback handles prompt, /cancel, too-long rejection, and expired drafts."""
    invite, _ = await db.create_invite_token(created_by=100, label="m")
    await db.redeem_invite_token(invite, telegram_user_id=200, max_users=10)
    await db.update_user_locale(
        200, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    _settings, _diagnostics, _hub, ctx = _setup_member_ctx(
        tmp_path, db, i18n, bot, feedback_cooldown_seconds=0
    )

    # Interactive prompt -> /cancel clears state.
    start_upd = make_update("/feedback", user_id=200)
    await cmd_feedback(start_upd, ctx)
    assert 200 in ctx.bot_data[FEEDBACK_STATES_KEY]
    cancel_upd = make_update("/cancel", user_id=200)
    await cmd_cancel(cancel_upd, ctx)
    assert 200 not in ctx.bot_data[FEEDBACK_STATES_KEY]

    # Too-long message rejected cleanly.
    long_upd = make_update(f"/feedback {'x' * (MAX_FEEDBACK_LENGTH + 5)}", user_id=200)
    await cmd_feedback(long_upd, ctx)
    assert "too long" in long_upd.message.reply_html.call_args.args[0].lower()

    # Interactive text capture -> expired draft rejected cleanly.
    await cmd_feedback(make_update("/feedback", user_id=200), ctx)
    await handle_text(make_update("Voice note failed", user_id=200), ctx)
    draft_id = next(iter(ctx.bot_data[FEEDBACK_DRAFTS_KEY]))
    ctx.bot_data[FEEDBACK_DRAFTS_KEY][draft_id].expires_at = datetime.now(UTC) - timedelta(
        minutes=1
    )
    cb = make_callback_update(f"fb:confirm:{draft_id}", user_id=200)
    await handle_callback_query(cb, ctx)
    assert len(bot.sent_messages) == 0
    assert draft_id not in ctx.bot_data[FEEDBACK_DRAFTS_KEY]


@pytest.mark.asyncio
async def test_feedback_works_during_onboarding_without_touching_llm_setup(
    tmp_path: Path,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Users still in onboarding can run /feedback (English, 0 LLM calls) and tap fb: buttons."""
    invite, _ = await db.create_invite_token(created_by=100, label="new")
    await db.redeem_invite_token(invite, telegram_user_id=201, max_users=10)
    _settings, _diagnostics, _hub, ctx = _setup_member_ctx(
        tmp_path, db, i18n, bot, feedback_cooldown_seconds=0
    )

    # /feedback passes through onboarding gate.
    fb_cmd = make_update("/feedback stuck on setup", user_id=201)
    await handle_onboarding_message(fb_cmd, ctx)
    await cmd_feedback(fb_cmd, ctx)
    card_markup = fb_cmd.message.reply_html.call_args.kwargs["reply_markup"]
    confirm_cb = card_markup.inline_keyboard[0][0].callback_data

    # fb: callback passes through onboarding callback gate.
    cb_upd = make_callback_update(confirm_cb, user_id=201)
    await handle_onboarding_callback(cb_upd, ctx)
    await handle_callback_query(cb_upd, ctx)
    assert len(bot.sent_messages) == 1
    assert len(bot.sent_documents) == 1
    doc = bot.sent_documents[0]["document"]
    payload = json.loads(bytes(doc.input_file_content).decode("utf-8"))
    assert payload["buffers_empty"] is True

    # Active /llm setup captures API key under suppression (never captured by feedback).
    set_llm_setup_state(
        ctx.bot_data,
        201,
        LlmSetupState(stage="awaiting_key", provider=TEST_LLM_CONFIG.provider),
    )
    key_upd = make_update("AIzaSecretOnboardingKey1234567890", user_id=201)
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(key_upd, ctx)
    logs, traces = ctx.bot_data["diagnostics"].get_user_snapshot(201)
    assert logs == []
    assert traces == []


@pytest.mark.asyncio
async def test_feedback_delivery_error_and_offboarding_cleanup(
    tmp_path: Path,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """TelegramError notifies user without starting cooldown; offboarding purges RAM state."""
    invite, _ = await db.create_invite_token(created_by=100, label="m")
    await db.redeem_invite_token(invite, telegram_user_id=200, max_users=10)
    await db.update_user_locale(
        200, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    _settings, diagnostics, _hub, ctx = _setup_member_ctx(tmp_path, db, i18n, bot)
    diagnostics.record_log(200, level="INFO", logger_name="app.test", message="hello")

    upd = make_update("/feedback broken", user_id=200)
    await cmd_feedback(upd, ctx)
    confirm_cb = (
        upd.message.reply_html.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    )

    bot.send_document = AsyncMock(side_effect=TelegramError("network down"))  # type: ignore[method-assign]
    cb = make_callback_update(confirm_cb, user_id=200)
    await handle_callback_query(cb, ctx)
    assert 200 not in ctx.bot_data.get(FEEDBACK_COOLDOWN_KEY, {})

    # Seed state + draft + cooldown, then offboard and verify complete purge.
    await cmd_feedback(make_update("/feedback", user_id=200), ctx)
    await cmd_feedback(make_update("/feedback second", user_id=200), ctx)
    ctx.bot_data.setdefault(FEEDBACK_COOLDOWN_KEY, {})[200] = datetime.now(UTC)

    await offboard_user(
        user_id=200,
        context=ctx,
        db=db,
        preserve_admin_role=False,
        revoke_fn=AsyncMock(return_value=True),
    )
    assert 200 not in ctx.bot_data.get(FEEDBACK_STATES_KEY, {})
    assert 200 not in ctx.bot_data.get(FEEDBACK_COOLDOWN_KEY, {})
    assert ctx.bot_data.get(FEEDBACK_DRAFTS_KEY, {}) == {}
    assert diagnostics.get_user_snapshot(200) == ([], [])
