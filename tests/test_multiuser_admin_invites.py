from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import FallbackExceptionGroup, ModelHTTPError
from telegram import BotCommandScopeChat
from telegram.error import TelegramError

from app.config import Settings
from app.db import Database
from app.i18n.invite_guide import InviteGuideService
from app.i18n.service import I18nService
from app.telegram.auth import extract_invite_token, sync_user_commands
from app.telegram.features.account import cmd_start
from app.telegram.features.admin_users import (
    cmd_invite,
    cmd_revoke,
    cmd_users,
)
from app.telegram.features.onboarding_gate import handle_onboarding_message
from app.telegram.retry import RetryQueueService
from tests.conftest import (
    RecordingBot,
    make_context,
    make_db,
    make_update,
)


@pytest.mark.asyncio
async def test_admin_bootstrap_is_idempotent_and_preserves_role(tmp_path: Path) -> None:
    db = await make_db(tmp_path, admin_id=None)

    admin1 = await db.ensure_admin_user(100, username="boss", display_name="Boss")
    assert admin1.role == "admin"
    assert admin1.telegram_user_id == 100

    admin2 = await db.ensure_admin_user(100, username="boss_new")
    assert admin2.role == "admin"
    assert admin2.username == "boss_new"
    assert admin2.display_name == "Boss"
    assert await db.count_users() == 1


@pytest.mark.asyncio
async def test_invite_redemption_notifies_admin_and_lists_in_users(
    tmp_path: Path,
    settings: Settings,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    db = await make_db(tmp_path, admin_id=None)
    await db.ensure_admin_user(100, username="admin_user", display_name="Admin")

    bot_data = {"settings": settings, "db": db, "i18n": i18n}

    # Admin generates invite with optional label
    admin_update = make_update(user_id=100, username="admin_user", first_name="Admin")
    invite_reply = admin_update.message.reply_html
    await cmd_invite(admin_update, make_context(bot=bot, bot_data=bot_data, args=["Maria"]))

    assert invite_reply.await_count == 2
    invite_html = invite_reply.await_args_list[0].args[0]
    assert "Maria" in invite_html
    assert "7 days" in invite_html
    assert "1/100" in invite_html
    assert "https://t.me/health_coach_test_bot?start=inv_" in invite_html

    # Extract raw token from generated URL
    start_idx = invite_html.index("inv_") + len("inv_")
    end_idx = invite_html.index("</code>", start_idx)
    raw_token = invite_html[start_idx:end_idx]
    invite_url = f"https://t.me/health_coach_test_bot?start=inv_{raw_token}"
    assert extract_invite_token(f"/start inv_{raw_token}") == raw_token
    assert extract_invite_token([f"inv_{raw_token}"]) == raw_token

    # Message 2: ready-to-forward HTML onboarding guide (no label or X/100)
    guide_html = invite_reply.await_args_list[1].args[0]
    assert invite_url in guide_html
    assert "7 days" in guide_html
    assert "/llm" in guide_html
    assert "/auth" in guide_html
    assert "Maria" not in guide_html
    assert "1/100" not in guide_html
    assert "100" not in guide_html

    # Invited member redeems via /start inv_<token>
    member_update = make_update(
        f"/start inv_{raw_token}",
        user_id=202,
        username="maria_fit",
        first_name="Maria",
        last_name="Silva",
    )
    member_reply_html = member_update.message.reply_html
    await cmd_start(
        member_update,
        make_context(bot=bot, bot_data=bot_data, args=[f"inv_{raw_token}"]),
    )

    member_reply_html.assert_awaited_once()
    assert "Invite accepted!" in member_reply_html.await_args.args[0]

    created_member = await db.get_user(202)
    assert created_member is not None
    assert created_member.role == "member"
    assert created_member.username == "maria_fit"

    # Admin received notification
    assert len(bot.sent_messages) == 1
    notif_kwargs = bot.sent_messages[0]
    assert notif_kwargs["chat_id"] == 100
    assert "Maria Silva" in notif_kwargs["text"]
    assert "@maria_fit" in notif_kwargs["text"]
    assert "Maria" in notif_kwargs["text"]
    assert "2/100" in notif_kwargs["text"]

    # /users shows both Admin and Member
    users_update = make_update(user_id=100, username="admin_user", first_name="Admin")
    users_reply = users_update.message.reply_html
    await cmd_users(users_update, make_context(bot=bot, bot_data=bot_data))
    users_html = users_reply.await_args.args[0]
    assert "Authorized Users (2/100)" in users_html
    assert "Admin" in users_html
    assert "Maria Silva" in users_html


@pytest.mark.asyncio
async def test_invite_redemption_works_during_group_minus_one_gate(
    settings: Settings,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """When i18n is not yet ready, group -1 onboarding gate must still redeem valid invites."""
    raw_token, _ = await db.create_invite_token(created_by=100, label="GateTest", ttl_days=7)

    update = make_update(
        f"/start inv_{raw_token}",
        user_id=303,
        username="newbie",
        first_name="New",
    )
    reply_html = update.message.reply_html
    ctx = make_context(bot=bot, settings=settings, db=db, i18n=i18n)

    from telegram.ext import ApplicationHandlerStop

    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(update, ctx)

    assert await db.get_user(303) is not None
    reply_html.assert_awaited_once()
    assert "Invite accepted!" in reply_html.await_args.args[0]


@pytest.mark.asyncio
async def test_bot_command_scope_chat_isolates_admin_commands(
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    await sync_user_commands(bot, 100, is_admin_user=True, i18n=i18n)
    admin_call = bot.set_my_commands.await_args_list[0]
    admin_cmds = {c.command for c in admin_call.args[0]}
    assert {"invite", "users", "revoke"}.issubset(admin_cmds)
    assert admin_call.kwargs["scope"] == BotCommandScopeChat(chat_id=100)

    await sync_user_commands(bot, 202, is_admin_user=False, i18n=i18n)
    member_call = bot.set_my_commands.await_args_list[1]
    member_cmds = {c.command for c in member_call.args[0]}
    assert {"invite", "users", "revoke"}.isdisjoint(member_cmds)
    assert member_call.kwargs["scope"] == BotCommandScopeChat(chat_id=202)


@pytest.mark.asyncio
async def test_revoke_purges_user_retries_and_clears_commands(
    settings: Settings,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    raw_token, _ = await db.create_invite_token(created_by=100, ttl_days=7)
    await db.redeem_invite_token(raw_token, telegram_user_id=202, username="victim", max_users=100)

    await db.create_meal_draft(
        telegram_user_id=202,
        chat_id=202,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
    )

    retry_queue = RetryQueueService()

    # Queue a retry task for user 202
    from pydantic_ai.exceptions import ModelHTTPError

    await retry_queue.run_with_retry(
        operation=AsyncMock(side_effect=ModelHTTPError(503, "m", "busy")),
        bot=bot,
        job_queue=None,
        i18n=i18n,
        telegram_user_id=202,
        chat_id=202,
        task_label="photo_meal",
    )
    assert retry_queue.active_count_for_user(202) == 1

    revoke_update = make_update(user_id=100)
    reply_html = revoke_update.message.reply_html
    revoke_ctx = make_context(
        bot=bot,
        settings=settings,
        db=db,
        i18n=i18n,
        retry_queue=retry_queue,
        args=["202"],
    )
    await cmd_revoke(revoke_update, revoke_ctx)

    assert await db.get_user(202) is None
    assert retry_queue.active_count_for_user(202) == 0
    bot.delete_my_commands.assert_awaited_once_with(scope=BotCommandScopeChat(chat_id=202))
    reply_html.assert_awaited_once()
    assert "202" in reply_html.await_args.args[0]


@pytest.mark.asyncio
async def test_expired_invite_cannot_be_redeemed(db: Database) -> None:
    raw_token, inv = await db.create_invite_token(created_by=100, ttl_days=7)

    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE invite_tokens SET expires_at = ? WHERE token_hash = ?",
            (past, inv.token_hash),
        )
        await conn.commit()

    status, _ = await db.redeem_invite_token(raw_token, telegram_user_id=202)
    assert status == "expired"
    assert await db.get_user(202) is None


async def _setup_ptbr_invite_translation_env(
    tmp_path: Path,
    settings: Settings,
    i18n: I18nService,
    bot: RecordingBot,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Database, dict[str, object], InviteGuideService, AsyncMock]:
    db = await make_db(tmp_path, admin_id=None)
    await db.ensure_admin_user(100, username="admin_u", display_name="Admin")
    bot, bot_data, invite_guide = await _setup_ptbr_admin_from(
        settings, db, i18n, bot, with_llm=True
    )

    async def _fake_translate(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
    ) -> str:
        return template.replace(
            "You're invited to Mini Health Coach!",
            f"[{language_code}] Você foi convidado para o Mini Health Coach!",
        )

    translate_mock = AsyncMock(side_effect=_fake_translate)
    monkeypatch.setattr("app.i18n.invite_guide.translate_invite_guide", translate_mock)
    return db, bot_data, invite_guide, translate_mock


@pytest.mark.asyncio
async def test_invite_translates_once_caches_and_supports_lang_override(
    tmp_path: Path,
    settings: Settings,
    i18n: I18nService,
    bot: RecordingBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pt-BR invites translate once, reuse cached HTML on subsequent invites, and honor --lang."""
    _db, bot_data, _invite_guide, translate_mock = await _setup_ptbr_invite_translation_env(
        tmp_path, settings, i18n, bot, monkeypatch
    )

    upd_pt1 = _make_admin_invite_update()
    await cmd_invite(upd_pt1, make_context(bot=bot, bot_data=bot_data, args=["Maria"]))
    assert translate_mock.await_count == 1
    assert upd_pt1.message.reply_html.await_count == 2
    msg1_pt1 = upd_pt1.message.reply_html.await_args_list[0].args[0]
    msg2_pt1 = upd_pt1.message.reply_html.await_args_list[1].args[0]
    url_pt1 = msg1_pt1.split("<code>")[1].split("</code>")[0]
    assert "[pt-BR] Você foi convidado" in msg2_pt1
    assert url_pt1 in msg2_pt1 and "Maria" not in msg2_pt1 and "1/100" not in msg2_pt1

    upd_pt2 = _make_admin_invite_update()
    await cmd_invite(upd_pt2, make_context(bot=bot, bot_data=bot_data, args=["Bob"]))
    assert translate_mock.await_count == 1
    assert upd_pt2.message.reply_html.await_count == 2
    url_pt2 = (
        upd_pt2.message.reply_html.await_args_list[0].args[0].split("<code>")[1].split("</code>")[0]
    )
    msg2_pt2 = upd_pt2.message.reply_html.await_args_list[1].args[0]
    assert url_pt2 != url_pt1 and url_pt2 in msg2_pt2 and "[pt-BR] Você foi convidado" in msg2_pt2

    upd_en = _make_admin_invite_update()
    await cmd_invite(
        upd_en, make_context(bot=bot, bot_data=bot_data, args=["--lang", "en-US", "John"])
    )
    assert translate_mock.await_count == 1
    assert upd_en.message.reply_html.await_count == 2
    msg2_en = upd_en.message.reply_html.await_args_list[1].args[0]
    assert "You're invited to Mini Health Coach!" in msg2_en and "John" not in msg2_en


@pytest.mark.asyncio
async def test_invite_no_guide_unsafe_lang_and_unexpected_render_error(
    tmp_path: Path,
    settings: Settings,
    i18n: I18nService,
    bot: RecordingBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --no-guide, path-traversal --lang rejection, and non-fatal guide render errors."""
    db, bot_data, invite_guide, _translate_mock = await _setup_ptbr_invite_translation_env(
        tmp_path, settings, i18n, bot, monkeypatch
    )

    upd_skip = _make_admin_invite_update()
    await cmd_invite(
        upd_skip, make_context(bot=bot, bot_data=bot_data, args=["--no-guide", "Batch", "Invite"])
    )
    upd_skip.message.reply_html.assert_awaited_once()
    assert "Batch Invite" in upd_skip.message.reply_html.await_args.args[0]

    pending_before = await db.count_pending_invites()
    upd_bad = _make_admin_invite_update()
    await cmd_invite(
        upd_bad,
        make_context(bot=bot, bot_data=bot_data, args=["--lang", "../../etc/passwd", "Evil"]),
    )
    assert await db.count_pending_invites() == pending_before
    upd_bad.message.reply_html.assert_awaited_once()
    assert "Usage:" in upd_bad.message.reply_html.await_args.args[0]

    monkeypatch.setattr(
        invite_guide,
        "render_invite_guide",
        AsyncMock(side_effect=RuntimeError("secret-internal-detail")),
    )
    upd_err = _make_admin_invite_update()
    await cmd_invite(upd_err, make_context(bot=bot, bot_data=bot_data, args=["Resilient"]))
    assert upd_err.message.reply_html.await_count == 2
    assert "Resilient" in upd_err.message.reply_html.await_args_list[0].args[0]
    err_notice = upd_err.message.reply_html.await_args_list[1].args[0]
    assert "Admin notice (do not forward)" in err_notice
    assert "RuntimeError" in err_notice and "secret-internal-detail" not in err_notice


def _make_admin_invite_update(*, reply_html: AsyncMock | None = None) -> SimpleNamespace:
    return make_update(
        user_id=100,
        username="admin_u",
        first_name="Admin",
        reply_html=reply_html,
    )


async def _setup_ptbr_admin_from(
    settings: Settings,
    db: Database,
    i18n: I18nService,
    bot: RecordingBot,
    *,
    with_llm: bool = True,
) -> tuple[RecordingBot, dict[str, object], InviteGuideService]:
    await db.update_user_locale(
        100,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
    )
    if with_llm:
        from tests.conftest import TEST_LLM_CONFIG

        await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    invite_guide = InviteGuideService(settings.i18n_locales_dir)
    bot_data: dict[str, object] = {
        "settings": settings,
        "db": db,
        "i18n": i18n,
        "invite_guide": invite_guide,
    }
    return bot, bot_data, invite_guide


async def _setup_ptbr_admin(
    tmp_path: Path,
    *,
    with_llm: bool = True,
) -> tuple[RecordingBot, dict[str, object], InviteGuideService]:
    from tests.conftest import make_i18n, make_test_settings

    settings = make_test_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None)
    await db.ensure_admin_user(100, username="admin_u", display_name="Admin")
    return await _setup_ptbr_admin_from(
        settings, db, make_i18n(tmp_path), RecordingBot(), with_llm=with_llm
    )


@pytest.mark.asyncio
async def test_invite_sends_admin_fallback_notice_when_missing_llm_config(tmp_path: Path) -> None:
    bot, bot_data, _ = await _setup_ptbr_admin(tmp_path, with_llm=False)
    upd = _make_admin_invite_update()
    await cmd_invite(upd, make_context(bot=bot, bot_data=bot_data, args=["Maria"]))

    assert upd.message.reply_html.await_count == 3
    msg2 = upd.message.reply_html.await_args_list[1].args[0]
    msg3 = upd.message.reply_html.await_args_list[2].args[0]
    assert "You're invited to Mini Health Coach!" in msg2
    assert "Admin notice" not in msg2 and "Maria" not in msg2 and "1/100" not in msg2
    assert all(
        tok in msg3 for tok in ("Admin notice (do not forward)", "pt-BR", "/llm", "not cached")
    )


@pytest.mark.asyncio
async def test_invite_sends_admin_fallback_notice_on_503_and_retries_automatically_next_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, bot_data, invite_guide = await _setup_ptbr_admin(tmp_path, with_llm=True)
    group_503 = FallbackExceptionGroup(
        "all failed",
        [
            ModelHTTPError(503, "gemini-3.5-flash-lite", "overloaded"),
            ModelHTTPError(503, "gemini-3.8-flash", "overloaded"),
            ModelHTTPError(503, "gemini-4-hydrogen", "overloaded"),
        ],
    )
    monkeypatch.setattr(
        "app.i18n.invite_guide.translate_invite_guide",
        AsyncMock(side_effect=group_503),
    )

    upd_fail = _make_admin_invite_update()
    await cmd_invite(upd_fail, make_context(bot=bot, bot_data=bot_data, args=["Maria"]))

    assert upd_fail.message.reply_html.await_count == 3
    msg2_fail = upd_fail.message.reply_html.await_args_list[1].args[0]
    msg3_fail = upd_fail.message.reply_html.await_args_list[2].args[0]
    assert "You're invited to Mini Health Coach!" in msg2_fail
    assert "Admin notice" not in msg2_fail
    assert all(
        tok in msg3_fail for tok in ("Admin notice (do not forward)", "pt-BR", "503", "not cached")
    )
    assert not invite_guide.has_cached_guide("pt-BR")

    # Provider recovers: next /invite automatically translates and sends only 2 messages
    async def _recovered_translate(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
        repair_hint: str | None = None,
        role=None,
    ) -> str:
        return template.replace(
            "You're invited to Mini Health Coach!",
            f"[{language_code}] Você foi convidado!",
        )

    monkeypatch.setattr(
        "app.i18n.invite_guide.translate_invite_guide",
        AsyncMock(side_effect=_recovered_translate),
    )

    upd_ok = _make_admin_invite_update()
    await cmd_invite(upd_ok, make_context(bot=bot, bot_data=bot_data, args=["Bob"]))
    assert upd_ok.message.reply_html.await_count == 2
    assert "[pt-BR] Você foi convidado!" in upd_ok.message.reply_html.await_args_list[1].args[0]
    assert invite_guide.has_cached_guide("pt-BR")


@pytest.mark.asyncio
async def test_invite_sends_admin_fallback_notice_on_validation_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, bot_data, _ = await _setup_ptbr_admin(tmp_path, with_llm=True)
    monkeypatch.setattr(
        "app.i18n.invite_guide.translate_invite_guide",
        AsyncMock(return_value="<b>broken {invite_url} {invite_ttl_days} {undo_retention_days}"),
    )

    upd = _make_admin_invite_update()
    await cmd_invite(upd, make_context(bot=bot, bot_data=bot_data, args=["Ana"]))

    assert upd.message.reply_html.await_count == 3
    assert (
        "You're invited to Mini Health Coach!" in upd.message.reply_html.await_args_list[1].args[0]
    )
    msg3 = upd.message.reply_html.await_args_list[2].args[0]
    assert "Admin notice (do not forward)" in msg3 and "validation" in msg3


@pytest.mark.asyncio
async def test_invite_sends_admin_error_notice_when_guide_send_fails_with_telegram_error(
    tmp_path: Path,
) -> None:
    bot, bot_data, _ = await _setup_ptbr_admin(tmp_path, with_llm=False)
    reply_html = AsyncMock(
        side_effect=[None, TelegramError("Bad Request: can't parse entities"), None]
    )
    upd = _make_admin_invite_update(reply_html=reply_html)
    await cmd_invite(upd, make_context(bot=bot, bot_data=bot_data, args=["Carlos"]))

    assert reply_html.await_count == 3
    assert "Carlos" in reply_html.await_args_list[0].args[0]
    err_notice = reply_html.await_args_list[2].args[0]
    assert "Admin notice (do not forward)" in err_notice
    assert "TelegramError" in err_notice
    assert "can't parse entities" not in err_notice


@pytest.mark.asyncio
async def test_cmd_users_chunks_long_output_and_revoke_clears_synced_hashes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: Settings,
) -> None:
    """cmd_users splits output exceeding 4096 chars; cmd_revoke drops synced_command_hashes."""
    from app.telegram.features.admin_users import cmd_revoke, cmd_users

    db = await make_db(tmp_path, admin_id=None)
    await db.ensure_admin_user(100, username="admin_u", display_name="Admin")
    for idx in range(60):
        uid = 5000 + idx
        tok, _ = await db.create_invite_token(created_by=100, label=f"u{idx}")
        await db.redeem_invite_token(tok, telegram_user_id=uid, display_name="X" * 70)

    users_upd = make_update(user_id=100)
    reply_html = users_upd.message.reply_html
    bot_data = {
        "settings": settings,
        "db": db,
        "synced_command_hashes": {5000: "hash-a", 100: "hash-admin"},
    }
    await cmd_users(users_upd, make_context(bot_data=bot_data))
    assert reply_html.await_count >= 2
    assert all(len(call.args[0]) <= 4096 for call in reply_html.await_args_list)

    monkeypatch.setattr(
        "app.telegram.features.account.revoke_google_token", AsyncMock(return_value=True)
    )
    await cmd_revoke(make_update(user_id=100), make_context(args=["5000"], bot_data=bot_data))
    assert 5000 not in bot_data["synced_command_hashes"]
    assert 100 in bot_data["synced_command_hashes"]
