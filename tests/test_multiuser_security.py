from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from telegram.ext import ApplicationHandlerStop

import app.main as main_module
from app.ai.factory import build_model
from app.ai.providers import AllowedProvider, KeyValidationStatus, UserLLMConfig
from app.config import Settings
from app.db import Database, hash_invite_token
from app.i18n.service import I18nService, normalize_language_code
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.account import cmd_start
from app.telegram.features.admin import cmd_invite, cmd_revoke, cmd_users
from app.telegram.features.coach import cmd_today
from app.telegram.features.llm_setup import handle_llm_callback, handle_llm_text_input
from app.telegram.features.onboarding import handle_onboarding_message
from app.telegram.features.profile import cmd_profile
from app.telegram.formatters import format_profile
from app.telegram.handlers import handle_text
from app.telegram.state import get_or_create_onboarding_state as get_user_onboarding_state
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG, make_test_settings


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    return make_test_settings(tmp_path, **overrides)


def _make_bot_mock() -> SimpleNamespace:
    return SimpleNamespace(
        username="health_coach_sec_bot",
        send_message=AsyncMock(),
        set_my_commands=AsyncMock(),
        delete_my_commands=AsyncMock(),
        get_me=AsyncMock(return_value=SimpleNamespace(username="health_coach_sec_bot")),
    )


# ------------------------------------------------------------------
# 1. Mandatory Encryption & Credential At-Rest Hygiene
# ------------------------------------------------------------------


def test_database_rejects_missing_or_invalid_encryption_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY is required"):
        Database(tmp_path / "test.db", "")

    with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY is invalid"):
        Database(tmp_path / "test.db", "not-a-valid-fernet-key")


@pytest.mark.asyncio
async def test_startup_fails_fast_without_encryption_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: make_test_settings(tmp_path, token_encryption_key=""),
    )

    with pytest.raises(ValidationError, match="TOKEN_ENCRYPTION_KEY is required"):
        await main_module.run()


@pytest.mark.asyncio
async def test_oauth_tokens_never_stored_in_plaintext(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)

    secret_acc = "ya29.super-secret-access-token"
    secret_ref = "1//0g-super-secret-refresh-token"
    await db.save_oauth_tokens(
        777,
        access_token=secret_acc,
        refresh_token=secret_ref,
        expires_in_seconds=3600,
        scope="scope1",
    )

    async with db._connect() as conn:  # noqa: SLF001
        cur = await conn.execute(
            "SELECT access_token, refresh_token FROM oauth_tokens WHERE telegram_user_id = 777"
        )
        row = await cur.fetchone()
        assert row is not None
        raw_acc = str(row["access_token"])
        raw_ref = str(row["refresh_token"])

    assert raw_acc.startswith("fernet:")
    assert raw_ref.startswith("fernet:")
    assert secret_acc not in raw_acc
    assert secret_ref not in raw_ref


# ------------------------------------------------------------------
# 2. Unauthorized Access Denial & Privilege Escalation Prevention
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stranger_is_silently_rejected_across_all_surfaces(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    i18n = I18nService(settings.i18n_locales_dir)
    bot = _make_bot_mock()
    bot_data = {"settings": settings, "db": db, "i18n": i18n, "gh_client": SimpleNamespace()}

    stranger = SimpleNamespace(id=999999, username="attacker", first_name="Evil", last_name=None)
    reply_text = AsyncMock()
    reply_html = AsyncMock()
    msg = SimpleNamespace(
        text="hello",
        reply_text=reply_text,
        reply_html=reply_html,
        chat=SimpleNamespace(send_action=AsyncMock()),
    )
    stranger_update = SimpleNamespace(effective_user=stranger, message=msg)
    ctx = SimpleNamespace(bot=bot, bot_data=bot_data, args=[])

    await cmd_start(stranger_update, ctx)
    await cmd_today(stranger_update, ctx)
    await cmd_profile(stranger_update, ctx)
    await handle_text(stranger_update, ctx)
    await cmd_invite(stranger_update, ctx)
    await cmd_users(stranger_update, ctx)
    await cmd_revoke(stranger_update, SimpleNamespace(bot=bot, bot_data=bot_data, args=["100"]))

    reply_text.assert_not_awaited()
    reply_html.assert_not_awaited()
    assert await db.get_user(999999) is None

    # Callback query returns unauthorized alert and mutates nothing
    draft = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
    )
    cb_answer = AsyncMock()
    cb_edit = AsyncMock()
    cb_update = SimpleNamespace(
        effective_user=stranger,
        callback_query=SimpleNamespace(
            data=f"cancel:{draft.id}",
            answer=cb_answer,
            edit_message_text=cb_edit,
            message=SimpleNamespace(reply_text=AsyncMock()),
        ),
    )
    await handle_callback_query(cb_update, ctx)
    cb_answer.assert_awaited_once()
    assert cb_answer.await_args.kwargs.get("show_alert") is True
    cb_edit.assert_not_awaited()
    assert (await db.get_meal_draft(draft.id)).status == "active"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_member_cannot_escalate_to_admin_commands(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    raw_token, _ = await db.create_invite_token(created_by=100, ttl_days=7)
    await db.redeem_invite_token(raw_token, telegram_user_id=202, username="member")

    i18n = I18nService(settings.i18n_locales_dir)
    bot = _make_bot_mock()
    bot_data = {"settings": settings, "db": db, "i18n": i18n}

    member_reply_html = AsyncMock()
    member_reply_text = AsyncMock()
    member_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=202, username="member", first_name="M", last_name=None),
        message=SimpleNamespace(reply_html=member_reply_html, reply_text=member_reply_text),
    )

    await cmd_invite(member_update, SimpleNamespace(bot=bot, bot_data=bot_data, args=["hack"]))
    await cmd_users(member_update, SimpleNamespace(bot=bot, bot_data=bot_data, args=[]))
    await cmd_revoke(member_update, SimpleNamespace(bot=bot, bot_data=bot_data, args=["100"]))

    member_reply_html.assert_not_awaited()
    member_reply_text.assert_not_awaited()
    assert await db.count_pending_invites() == 0
    assert await db.get_user(100) is not None


@pytest.mark.asyncio
async def test_admin_cannot_self_revoke(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    i18n = I18nService(settings.i18n_locales_dir)
    reply_text = AsyncMock()
    admin_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        message=SimpleNamespace(reply_text=reply_text, reply_html=AsyncMock()),
    )
    await cmd_revoke(
        admin_update,
        SimpleNamespace(
            bot=_make_bot_mock(),
            bot_data={"settings": settings, "db": db, "i18n": i18n},
            args=["100"],
        ),
    )
    reply_text.assert_awaited_once()
    assert "cannot revoke the administrator" in reply_text.await_args.args[0].lower()
    assert await db.get_user(100) is not None


# ------------------------------------------------------------------
# 3. Invite Token Crypto Hygiene, Oracle Resistance & Concurrency Races
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invite_token_stores_only_sha256_hash_and_uniform_error_oracle(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    raw_token, inv = await db.create_invite_token(created_by=100, label="Friend", ttl_days=7)

    # Raw token must NEVER appear in SQLite
    async with db._connect() as conn:  # noqa: SLF001
        cur = await conn.execute("SELECT token_hash FROM invite_tokens")
        stored_hashes = [str(r["token_hash"]) for r in await cur.fetchall()]
    assert stored_hashes == [hash_invite_token(raw_token)]
    assert raw_token not in stored_hashes[0]
    assert len(stored_hashes[0]) == 64

    # Uniform error responses for forged, used, and expired tokens (anti-oracle)
    i18n = I18nService(settings.i18n_locales_dir)
    bot = _make_bot_mock()
    bot_data = {"settings": settings, "db": db, "i18n": i18n}

    async def _try_redeem(uid: int, tok: str) -> str:
        r_text = AsyncMock()
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(
                id=uid, username=f"u{uid}", first_name="U", last_name=None
            ),
            message=SimpleNamespace(
                text=f"/start inv_{tok}", reply_text=r_text, reply_html=AsyncMock()
            ),
        )
        await cmd_start(upd, SimpleNamespace(bot=bot, bot_data=bot_data, args=[f"inv_{tok}"]))
        return str(r_text.await_args.args[0])

    forged_msg = await _try_redeem(501, "forged-random-token")

    # Redeem valid token legitimately, then try reusing it
    await db.redeem_invite_token(raw_token, telegram_user_id=202)
    reused_msg = await _try_redeem(502, raw_token)

    # Create expired token and try redeeming it
    exp_raw, exp_inv = await db.create_invite_token(created_by=100, ttl_days=7)
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute(
            "UPDATE invite_tokens SET expires_at = ? WHERE token_hash = ?",
            (past, exp_inv.token_hash),
        )
        await conn.commit()
    expired_msg = await _try_redeem(503, exp_raw)

    assert forged_msg == reused_msg == expired_msg


@pytest.mark.asyncio
async def test_concurrent_invite_redemption_race_and_capacity_cap(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, max_users=3)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)  # user 1 of 3

    # Race 1: Two users attempt to redeem the SAME single-use token concurrently
    same_raw, _ = await db.create_invite_token(created_by=100, ttl_days=7)
    res_a, res_b = await asyncio.gather(
        db.redeem_invite_token(same_raw, telegram_user_id=201, max_users=3),
        db.redeem_invite_token(same_raw, telegram_user_id=202, max_users=3),
    )
    statuses = sorted([res_a[0], res_b[0]])
    assert statuses == ["ok", "used"]
    assert await db.count_users() == 2  # user 2 of 3

    # Race 2: At capacity - 1 (2/3), two users concurrently redeem TWO different valid tokens
    tok1, _ = await db.create_invite_token(created_by=100, ttl_days=7)
    tok2, _ = await db.create_invite_token(created_by=100, ttl_days=7)
    cap_a, cap_b = await asyncio.gather(
        db.redeem_invite_token(tok1, telegram_user_id=301, max_users=3),
        db.redeem_invite_token(tok2, telegram_user_id=302, max_users=3),
    )
    cap_statuses = sorted([cap_a[0], cap_b[0]])
    assert cap_statuses == ["limit_reached", "ok"]
    assert await db.count_users() == 3

    # /invite refuses generation when capacity is full
    i18n = I18nService(settings.i18n_locales_dir)
    reply_html = AsyncMock()
    admin_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        message=SimpleNamespace(reply_html=reply_html, reply_text=AsyncMock()),
    )
    await cmd_invite(
        admin_update,
        SimpleNamespace(
            bot=_make_bot_mock(), bot_data={"settings": settings, "db": db, "i18n": i18n}, args=[]
        ),
    )
    assert "limit reached (3/3)" in reply_html.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_existing_member_does_not_burn_unused_invite(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    raw_token, _ = await db.create_invite_token(created_by=100, ttl_days=7)

    status, _ = await db.redeem_invite_token(raw_token, telegram_user_id=100)
    assert status == "already_member"
    assert await db.count_pending_invites() == 1


# ------------------------------------------------------------------
# 4. Tenant Isolation, Cascade Purge, IDOR & XSS Escaping
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cascade_purge_and_cross_tenant_idor_protection(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    t_a, _ = await db.create_invite_token(created_by=100)
    t_b, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(t_a, telegram_user_id=201)
    await db.redeem_invite_token(t_b, telegram_user_id=202)

    # Populate data for both User A (201) and User B (202)
    draft_a = await db.create_meal_draft(
        telegram_user_id=201,
        chat_id=201,
        granularity_mode="separated",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
    )
    draft_b = await db.create_meal_draft(
        telegram_user_id=202,
        chat_id=202,
        granularity_mode="separated",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
    )
    entry_a = await db.create_logged_entry(
        draft_id=draft_a.id,
        telegram_user_id=201,
        data_type="nutrition-log",
        resource_names=["res-a"],
        summary_text="A",
    )
    await db.create_logged_entry(
        draft_id=draft_b.id,
        telegram_user_id=202,
        data_type="nutrition-log",
        resource_names=["res-b"],
        summary_text="B",
    )
    await db.upsert_user_profile(201, goal="Goal A")
    await db.upsert_user_profile(202, goal="Goal B")
    await db.save_coach_messages_json(201, '[{"msg": "A"}]')
    await db.save_coach_messages_json(202, '[{"msg": "B"}]')

    # Cross-user callback IDOR: User B tries toggle/save/cancel/undo against User A's resources
    i18n = I18nService(settings.i18n_locales_dir)
    gh_mock = SimpleNamespace(
        create_nutrition_log=AsyncMock(),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    idor_ctx = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_mock, "i18n": i18n}
    )
    for cb_data in (
        f"toggle:{draft_a.id}",
        f"save:{draft_a.id}",
        f"cancel:{draft_a.id}",
        f"undo:{entry_a.id}",
    ):
        idor_update = SimpleNamespace(
            effective_user=SimpleNamespace(id=202),
            callback_query=SimpleNamespace(
                data=cb_data,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        )
        await handle_callback_query(idor_update, idor_ctx)

    gh_mock.create_nutrition_log.assert_not_awaited()
    gh_mock.create_hydration_log.assert_not_awaited()
    gh_mock.batch_delete.assert_not_awaited()
    draft_a_after = await db.get_meal_draft(draft_a.id)
    assert draft_a_after is not None
    assert draft_a_after.status == "active"
    assert draft_a_after.granularity_mode == "separated"
    entry_a_after = await db.get_logged_entry(entry_a.id)
    assert entry_a_after is not None

    # Purge User A and verify User B's rows remain completely intact
    deleted, _ = await db.delete_user_completely(201)
    assert deleted is True
    assert await db.get_user(201) is None
    assert await db.get_meal_draft(draft_a.id) is None
    assert await db.get_user_profile(201) is None
    assert await db.get_coach_messages_json(201) is None

    assert await db.get_user(202) is not None
    assert await db.get_meal_draft(draft_b.id) is not None
    assert (await db.get_user_profile(202)).goal == "Goal B"  # type: ignore[union-attr]
    assert await db.get_coach_messages_json(202) == '[{"msg": "B"}]'

    # Revoked User A is rejected even at group -1 gate
    blocked_reply = AsyncMock()
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=201),
                message=SimpleNamespace(
                    text="hi", reply_html=blocked_reply, reply_text=blocked_reply
                ),
            ),
            SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n}),
        )
    blocked_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_html_xss_escaping_in_invite_users_and_admin_notifications(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100, username="admin", display_name="Admin")

    i18n = I18nService(settings.i18n_locales_dir)
    bot = _make_bot_mock()
    bot_data = {"settings": settings, "db": db, "i18n": i18n}

    # Malicious invite label
    inv_reply = AsyncMock()
    await cmd_invite(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=inv_reply, reply_text=AsyncMock()),
        ),
        SimpleNamespace(bot=bot, bot_data=bot_data, args=["<script>alert(1)</script>"]),
    )
    inv_html = inv_reply.await_args_list[0].args[0]
    assert "<script>" not in inv_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in inv_html
    guide_html = inv_reply.await_args_list[1].args[0]
    assert "<script>" not in guide_html
    assert "&lt;script&gt;" not in guide_html

    raw_token = inv_html.split("start=inv_")[1].split("</code>")[0]

    # Malicious Telegram display_name & username
    await cmd_start(
        SimpleNamespace(
            effective_user=SimpleNamespace(
                id=404,
                username='evil"><img src=x>',
                first_name="<script>xss</script>",
                last_name=None,
            ),
            message=SimpleNamespace(
                text=f"/start inv_{raw_token}", reply_html=AsyncMock(), reply_text=AsyncMock()
            ),
        ),
        SimpleNamespace(bot=bot, bot_data=bot_data, args=[f"inv_{raw_token}"]),
    )
    notif_text = bot.send_message.await_args.kwargs["text"]
    assert "<script>" not in notif_text
    assert "<img" not in notif_text
    assert "&lt;script&gt;" in notif_text

    users_reply = AsyncMock()
    await cmd_users(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=users_reply),
        ),
        SimpleNamespace(bot=bot, bot_data=bot_data, args=[]),
    )
    users_html = users_reply.await_args.args[0]
    assert "<script>" not in users_html
    assert "<img" not in users_html


@pytest.mark.asyncio
async def test_sqlite_posix_permissions_enforced(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX permissions test")
    db_dir = tmp_path / "secure_db"
    db_path = db_dir / "health_coach.db"
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()

    assert (db_dir.stat().st_mode & 0o777) == 0o700
    assert (db_path.stat().st_mode & 0o777) == 0o600


# ------------------------------------------------------------------
# 5. Slice 2 — SSRF Prevention, BYOK Key Isolation & Secret Hygiene
# ------------------------------------------------------------------


def test_ssrf_and_arbitrary_endpoint_inputs_are_rejected() -> None:
    # extra="forbid" blocks custom base_url / ollama_base_url / openai_base_url
    with pytest.raises(ValidationError):
        UserLLMConfig(
            provider=AllowedProvider.OPENAI,
            api_key="sk-test-12345678",
            default_model="gpt-4o",
            fast_model="gpt-4o-mini",
            coach_model="gpt-4o",
            base_url="http://169.254.169.254/latest/meta-data/",  # type: ignore[call-arg]
        )

    for bad_provider in ("ollama", "deepseek", "http://127.0.0.1:11434"):
        with pytest.raises(ValueError):
            AllowedProvider(bad_provider)

    for bad_model in (
        "http://127.0.0.1:8080/v1",
        "https://evil.example/model",
        "file:///etc/passwd",
        "ollama:qwen2.5:14b",
        "openai:gpt-4o",  # mismatched prefix for google
        "../secret",
        "gpt-4o@127.0.0.1",
    ):
        with pytest.raises(ValidationError):
            UserLLMConfig(
                provider=AllowedProvider.GOOGLE,
                api_key="AIzaTestKey1234567890",
                default_model=bad_model,
                fast_model="gemini-3.5-flash-lite",
                coach_model="gemini-4-hydrogen",
            )


@pytest.mark.asyncio
async def test_concurrent_multi_user_byok_isolation_and_zero_env_mutation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for env_var in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)

    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    t_b, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(t_b, telegram_user_id=202)

    cfg_a = UserLLMConfig.from_preset(AllowedProvider.GOOGLE, "AIzaUserAKey11111111")
    cfg_b = UserLLMConfig.from_preset(AllowedProvider.OPENAI, "sk-userB-22222222222")
    await db.save_user_llm_config(100, cfg_a)
    await db.save_user_llm_config(202, cfg_b)

    loaded_a, loaded_b = await asyncio.gather(
        db.get_user_llm_config(100),
        db.get_user_llm_config(202),
    )
    assert loaded_a is not None and loaded_b is not None
    model_a = build_model(loaded_a)
    model_b = build_model(loaded_b)

    prov_a = model_a.models[0]._provider  # type: ignore[attr-defined]
    prov_b = model_b.models[0]._provider  # type: ignore[attr-defined]
    assert prov_a._api_key == "AIzaUserAKey11111111"  # noqa: SLF001
    assert prov_b.client.api_key == "sk-userB-22222222222"
    assert "GEMINI_API_KEY" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ


@pytest.mark.asyncio
async def test_byok_key_encrypted_at_rest_deleted_from_chat_and_never_logged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})

    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="llm:pick:google",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )

    # Rejected invalid key must STILL delete chat message and never leak key to logs or DB
    bad_key = "AIzaInvalidSecretKey9999"
    bad_del = AsyncMock()
    monkeypatch.setattr(
        "app.telegram.features.llm_setup.validate_provider_api_key",
        AsyncMock(
            return_value=SimpleNamespace(status=KeyValidationStatus.INVALID_KEY, detail="401")
        ),
    )
    await handle_llm_text_input(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text=bad_key,
                delete=bad_del,
                reply_text=AsyncMock(),
                reply_html=AsyncMock(),
            ),
        ),
        ctx,
    )
    bad_del.assert_awaited_once()
    assert await db.get_user_llm_config(100) is None
    assert bad_key not in caplog.text

    # Valid key: deleted from chat, encrypted with fernet: in SQLite, absent from logs/repr
    good_key = "AIzaValidSecretKey888877"
    good_del = AsyncMock()
    monkeypatch.setattr(
        "app.telegram.features.llm_setup.validate_provider_api_key",
        AsyncMock(return_value=SimpleNamespace(status=KeyValidationStatus.VALID, detail="")),
    )
    await handle_llm_text_input(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text=good_key,
                delete=good_del,
                reply_text=AsyncMock(),
                reply_html=AsyncMock(),
            ),
        ),
        ctx,
    )
    good_del.assert_awaited_once()
    assert good_key not in caplog.text

    async with db._connect() as conn:  # noqa: SLF001
        cur = await conn.execute(
            "SELECT api_key_encrypted FROM user_llm_config WHERE telegram_user_id = 100"
        )
        row = await cur.fetchone()
        assert row is not None
        raw_enc = str(row["api_key_encrypted"])
    assert raw_enc.startswith("fernet:")
    assert good_key not in raw_enc

    loaded = await db.get_user_llm_config(100)
    assert loaded is not None
    assert good_key not in repr(loaded)


@pytest.mark.asyncio
async def test_cross_user_llm_callback_cannot_modify_other_user_config(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    t_b, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(t_b, telegram_user_id=202)

    cfg_a = UserLLMConfig.from_preset(AllowedProvider.GOOGLE, "AIzaUserAKey11111111")
    await db.save_user_llm_config(100, cfg_a)
    ctx = SimpleNamespace(bot_data={"db": db})

    # User 202 triggers delete_confirm -> affects only 202 (no-op), User 100 remains untouched
    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=202),
            callback_query=SimpleNamespace(
                data="llm:delete_confirm",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    still_a = await db.get_user_llm_config(100)
    assert still_a is not None
    assert still_a.api_key.get_secret_value() == "AIzaUserAKey11111111"


# ------------------------------------------------------------------
# 6. Slice 3 — Locale Path Traversal, Cross-User Profile/Onboarding & XSS
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_language_code_path_traversal_is_blocked(tmp_path: Path) -> None:
    locales_dir = tmp_path / "locales"
    i18n = I18nService(locales_dir)

    for bad_lang in (
        "../../etc/passwd",
        "../data",
        "pt-BR/../../x",
        "pt BR",
        "pt\x00BR",
        ".hidden",
        "",
    ):
        with pytest.raises(ValueError):
            normalize_language_code(bad_lang)
        with pytest.raises(ValueError):
            i18n.locale_dir_for(bad_lang)
        with pytest.raises(ValueError):
            await i18n.ensure_locale(
                bad_lang,
                language_name="Evil",
                iana_timezone="UTC",
                llm_config=TEST_LLM_CONFIG,
                translator=AsyncMock(),
            )
        # for_user defensively falls back to en-US without reading outside locales_dir
        view = i18n.for_user(bad_lang)
        assert view.language_code == "en-US"


@pytest.mark.asyncio
async def test_cross_user_profile_and_onboarding_callbacks_are_isolated(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100,
        language_code="en-US",
        language_name="English",
        iana_timezone="America/Sao_Paulo",
    )

    t_b, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(t_b, telegram_user_id=202)
    await db.update_user_locale(
        202,
        language_code="en-US",
        language_name="English",
        iana_timezone="Europe/London",
    )

    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})

    # User 202 changes their own schedule; User 100 must remain untouched
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=202),
            callback_query=SimpleNamespace(
                data="prof:whour:3:11",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    user_100 = await db.get_user(100)
    user_202 = await db.get_user(202)
    assert user_100 is not None and user_202 is not None
    assert user_100.weekly_summary_day_of_week is None
    assert user_202.weekly_summary_day_of_week == 3
    assert user_202.weekly_summary_hour == 11

    # User 202's onboarding state is isolated from User 100
    state_100 = get_user_onboarding_state(ctx.bot_data, 100)
    state_202 = get_user_onboarding_state(ctx.bot_data, 202)
    state_100.stage = "awaiting_confirmation"
    state_100.language_code = "pt-BR"
    assert state_202.stage == "idle"
    assert state_202.language_code is None


@pytest.mark.asyncio
async def test_profile_rendering_escapes_malicious_html(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    user = await db.ensure_admin_user(100)
    profile = await db.upsert_user_profile(
        100,
        goal="<script>alert(1)</script>",
        dietary_preferences='<img src=x onerror="alert(2)">',
        restrictions="<b>peanuts</b>",
        notes="test & <tag>",
    )
    i18n = I18nService(tmp_path / "locales").for_user("en-US")
    rendered = format_profile(profile, i18n=i18n, user=user)
    assert "<script>" not in rendered
    assert "<img" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=&quot;alert(2)&quot;&gt;" in rendered


# ---------------------------------------------------------------------------
# Slice 4 Security Tests: OAuth CSRF/Hijack, XSS redirect_uri, Revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_state_cross_user_hijack_and_revoked_user_rejected(tmp_path: Path) -> None:
    """Verify OAuth state cannot be replayed or completed for a revoked/deleted user."""
    from fastapi.testclient import TestClient

    from app.oauth_server import create_oauth_app

    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        database_path=tmp_path / "test.db",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    raw_tok, _ = await db.create_invite_token(created_by=100, label="member")
    await db.redeem_invite_token(
        raw_tok, telegram_user_id=202, username="member", display_name="Member"
    )
    await db.save_oauth_state("state-202", 202, ttl_minutes=15)

    # Revoke member 202 before callback arrives
    await db.delete_user_completely(202)

    app = create_oauth_app(settings, db, i18n=I18nService(settings.i18n_locales_dir))
    with TestClient(app) as client:
        resp = client.get("/oauth/callback", params={"code": "code-202", "state": "state-202"})
        assert resp.status_code == 400
        # Replay attempt also fails
        replay = client.get("/oauth/callback", params={"code": "code-202", "state": "state-202"})
        assert replay.status_code == 400

    assert await db.get_oauth_tokens(100) is None
    assert await db.get_oauth_tokens(202) is None


@pytest.mark.asyncio
async def test_account_not_linked_unsafe_redirect_uri_xss_blocked(tmp_path: Path) -> None:
    """Verify non-https redirect_uri values from Google error payloads are never rendered as href."""
    import httpx2

    from app.google_health.client import GoogleHealthAccountNotLinkedError, GoogleHealthClient

    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            400,
            json={
                "error": {
                    "code": 400,
                    "details": [
                        {
                            "reason": "ACCOUNT_NOT_LINKED",
                            "metadata": {"redirect_uri": "javascript:alert(1)"},
                        }
                    ],
                }
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        gh = GoogleHealthClient(settings, db, http_client=http_client)
        with pytest.raises(GoogleHealthAccountNotLinkedError) as exc_info:
            await gh.verify_account_linked("acc-tok")

    assert exc_info.value.redirect_uri is None


@pytest.mark.asyncio
async def test_revoke_triggers_google_token_revocation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify admin /revoke revokes the target member's Google OAuth token before DB purge."""
    from app.telegram.features.admin import cmd_revoke

    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    raw_tok, _ = await db.create_invite_token(created_by=100, label="member")
    await db.redeem_invite_token(
        raw_tok, telegram_user_id=202, username="member", display_name="Member"
    )
    await db.save_oauth_tokens(
        202,
        access_token="acc-202",
        refresh_token="ref-202",
        expires_in_seconds=3600,
        scope="scope1",
    )

    revoke_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("app.telegram.features.account.revoke_google_token", revoke_mock)

    reply_html = AsyncMock()
    ctx = SimpleNamespace(
        args=["202"],
        bot=SimpleNamespace(delete_my_commands=AsyncMock()),
        bot_data={"settings": settings, "db": db},
    )
    await cmd_revoke(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=reply_html, reply_text=AsyncMock()),
        ),
        ctx,
    )
    revoke_mock.assert_awaited_once_with("ref-202")
    assert await db.get_user(202) is None
    assert await db.get_oauth_tokens(202) is None


# ---------------------------------------------------------------------------
# Slice 5 Security Tests: Media Path Traversal & Cross-User Retry Cancellation
# ---------------------------------------------------------------------------


def test_cleanup_user_media_dir_rejects_invalid_ids_and_preserves_siblings(tmp_path: Path) -> None:
    """Verify cleanup_user_media_dir ignores invalid IDs and never touches siblings."""
    from app.telegram.media import cleanup_user_media_dir

    cache_root = tmp_path / "media_cache"
    u100 = cache_root / "100"
    u202 = cache_root / "202"
    u100.mkdir(parents=True, exist_ok=True)
    u202.mkdir(parents=True, exist_ok=True)
    (u100 / "secret.jpg").write_bytes(b"u100")
    (u202 / "secret.jpg").write_bytes(b"u202")

    for bad_id in (0, -1, -999, True, "../etc"):
        cleanup_user_media_dir(cache_root, bad_id)  # type: ignore[arg-type]

    assert (u100 / "secret.jpg").exists()
    assert (u202 / "secret.jpg").exists()

    cleanup_user_media_dir(cache_root, 202)
    assert (u100 / "secret.jpg").exists()
    assert not u202.exists()


@pytest.mark.asyncio
async def test_revoke_and_delete_data_cancel_only_target_user_retries_and_media(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify /revoke cancels target's retries and wipes their media dir without touching admin."""
    from app.ai.errors import ModelUnavailableError
    from app.telegram.features.admin import cmd_revoke
    from app.telegram.retry_queue import RetryQueueService

    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    raw_tok, _ = await db.create_invite_token(created_by=100, label="member")
    await db.redeem_invite_token(raw_tok, telegram_user_id=202, username="member")

    u100_dir = settings.media_cache_dir / "100"
    u202_dir = settings.media_cache_dir / "202"
    u100_dir.mkdir(parents=True, exist_ok=True)
    u202_dir.mkdir(parents=True, exist_ok=True)
    (u100_dir / "keep.jpg").write_bytes(b"keep")
    (u202_dir / "wipe.jpg").write_bytes(b"wipe")

    rq = RetryQueueService(retry_delays=(60,))
    i18n = I18nService(settings.i18n_locales_dir)
    bot = SimpleNamespace(send_message=AsyncMock(), delete_my_commands=AsyncMock())
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    for uid in (100, 202):
        await rq.run_with_retry(
            operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
            bot=bot,
            job_queue=job_queue,
            i18n=i18n,
            telegram_user_id=uid,
            chat_id=uid,
            task_label="chat",
        )

    assert rq.active_count_for_user(100) == 1
    assert rq.active_count_for_user(202) == 1

    monkeypatch.setattr(
        "app.telegram.features.account.revoke_google_token", AsyncMock(return_value=True)
    )
    await cmd_revoke(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
        ),
        SimpleNamespace(
            args=["202"],
            bot=bot,
            bot_data={"settings": settings, "db": db, "retry_queue": rq},
        ),
    )

    assert rq.active_count_for_user(202) == 0
    assert rq.active_count_for_user(100) == 1
    assert not u202_dir.exists()
    assert (u100_dir / "keep.jpg").exists()


@pytest.mark.asyncio
async def test_llm_setup_rejects_slash_commands_and_warns_on_delete_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Slash commands are rejected without deleting/probing; failed secret delete warns user."""
    from telegram.error import TelegramError

    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})

    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="llm:pick:openai",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )

    probe_mock = AsyncMock(
        return_value=SimpleNamespace(status=KeyValidationStatus.INVALID_KEY, detail="401")
    )
    monkeypatch.setattr("app.telegram.features.llm_setup.validate_provider_api_key", probe_mock)

    slash_del = AsyncMock()
    slash_reply = AsyncMock()
    await handle_llm_text_input(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text="/today",
                delete=slash_del,
                reply_text=slash_reply,
                reply_html=AsyncMock(),
            ),
        ),
        ctx,
    )
    slash_del.assert_not_awaited()
    probe_mock.assert_not_awaited()
    assert "/cancel" in slash_reply.await_args.args[0]

    fail_del = AsyncMock(side_effect=TelegramError("Message can't be deleted"))
    warn_reply = AsyncMock()
    await handle_llm_text_input(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text="sk-secret-key-1234567890",
                delete=fail_del,
                reply_text=AsyncMock(),
                reply_html=warn_reply,
            ),
        ),
        ctx,
    )
    fail_del.assert_awaited_once()
    assert "delete it manually" in warn_reply.await_args.args[0].lower()
