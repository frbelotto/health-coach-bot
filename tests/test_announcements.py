"""Tests for the manual /announce broadcast system: business-hours queueing and anti-spam."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, NetworkError, RetryAfter

from app.db import Database
from app.i18n.service import I18nService
from app.telegram.announcement_schedule import (
    get_announce_queue_status,
    is_within_business_hours,
    next_business_window_utc,
)
from app.telegram.announcements import (
    broadcast_admin_announcement,
    dispatch_due_pending_announcements,
)
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.admin_announce import build_announce_preview_and_keyboard, cmd_announce
from app.telegram.handlers import handle_text
from app.telegram.jobs import pending_announcement_dispatcher_job
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG, make_test_settings


def test_business_hours_and_next_window_calculation() -> None:
    """Verify 09:00-18:00 local business hours and next 09:00 UTC scheduling."""
    # 13:00 UTC -> 10:00 America/Sao_Paulo (inside 09:00-18:00)
    assert is_within_business_hours(
        "America/Sao_Paulo", now_utc=datetime(2026, 12, 14, 13, 0, tzinfo=UTC)
    )
    # 21:00 UTC -> 18:00 America/Sao_Paulo (outside)
    assert not is_within_business_hours(
        "America/Sao_Paulo", now_utc=datetime(2026, 12, 14, 21, 0, tzinfo=UTC)
    )
    # 03:00 UTC -> 00:00 America/Sao_Paulo -> next window is same day 09:00 BRT = 12:00 UTC
    assert next_business_window_utc(
        "America/Sao_Paulo", now_utc=datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
    ) == datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    # 22:00 UTC -> 19:00 BRT -> next window is next day 09:00 BRT = 12:00 UTC
    assert next_business_window_utc(
        "America/Sao_Paulo", now_utc=datetime(2026, 12, 14, 22, 0, tzinfo=UTC)
    ) == datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert not is_within_business_hours("Invalid/Timezone")


@pytest.mark.asyncio
async def test_manual_announce_business_hours_queue_cooldown_and_per_locale_translation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify immediate send in 09:00-18:00, queueing off-hours, 1x translation, and 24h anti-spam."""
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.update_user_locale(
        100, language_code="pt-BR", language_name="Português (Brasil)", iana_timezone="UTC"
    )

    # 201: UTC (14:00 at ref_utc -> business hours!)
    # 202: America/Los_Angeles (06:00 at ref_utc -> off-hours, queued for 09:00 PST = 17:00 UTC)
    # 203: UTC, already announced 2 hours ago -> skipped by 24h anti-spam cooldown
    for uid, loc, name, tz_name in (
        (201, "pt-BR", "Português (Brasil)", "UTC"),
        (202, "es-ES", "Español", "America/Los_Angeles"),
        (203, "en-US", "English", "UTC"),
    ):
        tok, _ = await db.create_invite_token(created_by=100, label=str(uid))
        await db.redeem_invite_token(tok, telegram_user_id=uid)
        await db.update_user_locale(
            uid, language_code=loc, language_name=name, iana_timezone=tz_name
        )

    ref_utc = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
    await db.mark_user_announced(203, announced_at=ref_utc - timedelta(hours=2))

    translated_calls: list[str] = []

    async def fake_translate(_cfg, *, text: str, language_code: str, **_kwargs) -> str:
        translated_calls.append(language_code)
        if language_code == "es-ES":
            raise RuntimeError("transient error")
        return f"[{language_code}] {text}"

    sent_payloads: list[tuple[int, str]] = []

    async def fake_send(_bot, *, chat_id: int, text: str, **_kwargs) -> None:
        sent_payloads.append((chat_id, text))

    monkeypatch.setattr("app.telegram.messaging.send_message_safe", fake_send)
    monkeypatch.setattr("app.telegram.announcements.asyncio.sleep", AsyncMock())

    bot = SimpleNamespace(send_message=AsyncMock())
    stats = await broadcast_admin_announcement(
        bot,
        db,
        admin_user_id=100,
        raw_text="New Coach styles are available!",
        bot_data={},
        now_utc=ref_utc,
        translator=fake_translate,
    )

    assert sorted(translated_calls) == ["es-ES", "pt-BR"]
    assert stats.sent == 1
    assert stats.queued == 1
    assert stats.skipped_cooldown == 1
    assert stats.translated_locales == ["pt-BR"]
    assert stats.fallback_locales == ["es-ES"]
    assert sent_payloads == [(201, "[pt-BR] New Coach styles are available!")]

    # Re-running immediately must skip ALL 3 users (201 & 203 cooldown, 202 already queued)
    stats_repeat = await broadcast_admin_announcement(
        bot,
        db,
        admin_user_id=100,
        raw_text="Duplicate blast",
        bot_data={},
        now_utc=ref_utc + timedelta(minutes=5),
        translator=fake_translate,
    )
    assert stats_repeat.total_eligible == 0
    assert stats_repeat.skipped_cooldown == 3

    # Preview also blocks sending when all recipients are in 24h cooldown
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot=bot, bot_data={"settings": settings, "db": db, "i18n": i18n})
    preview_html, preview_kb = await build_announce_preview_and_keyboard(
        context=ctx,
        db=db,
        admin_user_id=100,
        raw_text="Another test",
        now_utc=ref_utc + timedelta(minutes=10),
    )
    assert "Anti-spam cooldown active" in preview_html
    assert preview_kb is None

    # Before 09:00 PST (16:00 UTC = 08:00 PST), queued row for 202 is NOT sent yet
    sent_payloads.clear()
    await pending_announcement_dispatcher_job(
        ctx, now_utc=datetime(2026, 12, 14, 16, 0, tzinfo=UTC)
    )
    assert sent_payloads == []
    assert await db.count_pending_announcements() == 1

    # At 09:00 PST (17:00 UTC), queued row for 202 IS delivered and deleted from SQLite
    await pending_announcement_dispatcher_job(
        ctx, now_utc=datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
    )
    assert sent_payloads == [(202, "New Coach styles are available!")]
    assert await db.count_pending_announcements() == 0
    u202 = await db.get_user(202)
    assert u202 is not None and u202.last_announced_at == datetime(2026, 12, 14, 17, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_pending_queue_resilience_forbidden_retryafter_network_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Queued dispatcher deletes row on Forbidden, retries RetryAfter, and retains row on NetworkError."""
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    tok, _ = await db.create_invite_token(created_by=100, label="m1")
    await db.redeem_invite_token(tok, telegram_user_id=200)
    await db.update_user_locale(
        200, language_code="en-US", language_name="English", iana_timezone="UTC"
    )

    due_at = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    await db.enqueue_pending_announcement(
        telegram_user_id=200,
        message_text="Hello!",
        deliver_after=due_at,
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    monkeypatch.setattr("app.telegram.announcements.asyncio.sleep", AsyncMock())

    # 1. NetworkError -> retains row for next cycle
    monkeypatch.setattr(
        "app.telegram.messaging.send_message_safe",
        AsyncMock(side_effect=NetworkError("timeout")),
    )
    sent, blocked, failed = await dispatch_due_pending_announcements(
        bot, db, now_utc=datetime(2026, 12, 14, 11, 0, tzinfo=UTC)
    )
    assert (sent, blocked, failed) == (0, 0, 1)
    assert await db.count_pending_announcements() == 1

    # 2. RetryAfter -> sleeps & succeeds, deleting row
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    monkeypatch.setattr(
        "app.telegram.messaging.send_message_safe",
        AsyncMock(side_effect=[RetryAfter(timedelta(seconds=0.1)), SimpleNamespace(message_id=1)]),
    )
    sent, blocked, failed = await dispatch_due_pending_announcements(
        bot, db, now_utc=datetime(2026, 12, 14, 11, 5, tzinfo=UTC)
    )
    assert (sent, blocked, failed) == (1, 0, 0)
    assert await db.count_pending_announcements() == 0

    # 3. Forbidden -> deletes row so it stops retrying
    await db.enqueue_pending_announcement(
        telegram_user_id=200,
        message_text="Second notice",
        deliver_after=due_at,
    )
    monkeypatch.setattr(
        "app.telegram.messaging.send_message_safe",
        AsyncMock(side_effect=Forbidden("blocked")),
    )
    sent, blocked, failed = await dispatch_due_pending_announcements(
        bot, db, now_utc=datetime(2026, 12, 14, 11, 10, tzinfo=UTC)
    )
    assert (sent, blocked, failed) == (0, 1, 0)
    assert await db.count_pending_announcements() == 0


@pytest.mark.asyncio
async def test_admin_announce_commands_callbacks_and_non_admin_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify /announce interactive preview, confirm callback, /announce status, and non-admin guard."""
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    tok, _ = await db.create_invite_token(created_by=100, label="m1")
    await db.redeem_invite_token(tok, telegram_user_id=201)
    await db.update_user_locale(
        201, language_code="pt-BR", language_name="Português (Brasil)", iana_timezone="UTC"
    )

    i18n = I18nService(settings.i18n_locales_dir)
    bot = SimpleNamespace(send_message=AsyncMock())
    ctx = SimpleNamespace(bot=bot, bot_data={"settings": settings, "db": db, "i18n": i18n})

    # Non-admin rejected
    non_admin_reply = AsyncMock()
    await cmd_announce(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=201),
            message=SimpleNamespace(text="/announce hi", reply_html=non_admin_reply),
        ),
        ctx,
    )
    non_admin_reply.assert_not_awaited()

    non_admin_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=201),
            callback_query=SimpleNamespace(
                data="ann:confirm:fake",
                answer=AsyncMock(),
                edit_message_text=non_admin_edit,
            ),
        ),
        ctx,
    )
    assert "Unauthorized" in non_admin_edit.await_args.kwargs["text"]

    # Admin interactive /announce -> text -> preview -> confirm
    await cmd_announce(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(text="/announce", reply_html=AsyncMock()),
        ),
        ctx,
    )
    preview_reply = AsyncMock()
    await handle_text(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text="Bot update completed.",
                reply_html=preview_reply,
                reply_text=AsyncMock(),
                chat=SimpleNamespace(send_action=AsyncMock()),
            ),
        ),
        ctx,
    )
    markup = preview_reply.await_args.kwargs["reply_markup"]
    confirm_cb = markup.inline_keyboard[0][0].callback_data

    monkeypatch.setattr(
        "app.telegram.announcements.translate_announcement_text",
        AsyncMock(return_value="Atualização concluída."),
    )
    monkeypatch.setattr("app.telegram.messaging.send_message_safe", AsyncMock())
    monkeypatch.setattr("app.telegram.announcements.asyncio.sleep", AsyncMock())

    confirm_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=confirm_cb,
                answer=AsyncMock(),
                edit_message_text=confirm_edit,
            ),
        ),
        ctx,
    )
    assert "Admin Broadcast Processed" in confirm_edit.await_args.kwargs["text"]

    # Re-clicking expired/single-use draft fails safely
    reuse_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=confirm_cb,
                answer=AsyncMock(),
                edit_message_text=reuse_edit,
            ),
        ),
        ctx,
    )
    assert "expired" in reuse_edit.await_args.kwargs["text"].lower()

    status_reply = AsyncMock()
    await cmd_announce(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(text="/announce status", reply_html=status_reply),
        ),
        ctx,
    )
    assert "Admin /announce Status" in status_reply.await_args.args[0]
    q_status = await get_announce_queue_status(db, admin_user_id=100)
    assert q_status.total_other_onboarded == 1


@pytest.mark.asyncio
async def test_announce_status_off_hours_count_and_shared_broadcast_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify off_hours_eligible in /announce status and shared lock reuse in queued dispatcher."""
    from app.telegram.announcements import _BROADCAST_LOCK_KEY

    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    tok, _ = await db.create_invite_token(created_by=100, label="offhours")
    await db.redeem_invite_token(tok, telegram_user_id=202)
    await db.update_user_locale(
        202, language_code="en-US", language_name="English", iana_timezone="America/Los_Angeles"
    )

    ref_utc = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)  # 06:00 PST (off-hours)
    q_status = await get_announce_queue_status(db, admin_user_id=100, now_utc=ref_utc)
    assert q_status.in_business_hours_now == 0
    assert q_status.off_hours_eligible == 1

    i18n = I18nService(settings.i18n_locales_dir)
    bot = SimpleNamespace(send_message=AsyncMock())
    ctx = SimpleNamespace(bot=bot, bot_data={"settings": settings, "db": db, "i18n": i18n})
    status_reply = AsyncMock()
    await cmd_announce(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(text="/announce status", reply_html=status_reply),
        ),
        ctx,
    )
    assert "Eligible off-hours" in status_reply.await_args.args[0]

    monkeypatch.setattr("app.telegram.messaging.send_message_safe", AsyncMock())
    monkeypatch.setattr("app.telegram.announcements.asyncio.sleep", AsyncMock())
    await dispatch_due_pending_announcements(bot, db, bot_data=ctx.bot_data, now_utc=ref_utc)
    assert _BROADCAST_LOCK_KEY in ctx.bot_data


@pytest.mark.asyncio
async def test_announce_length_cap_bad_request_invalid_tz_and_extended_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Enforce <=3500 cap, delete BadRequest/invalid-tz rows, and keep extended RetryAfter rows."""
    from telegram.error import BadRequest, RetryAfter

    from app.telegram.announcements import ADMIN_ANNOUNCE_MAX_LENGTH
    from app.telegram.features.admin_announce import build_announce_preview_and_keyboard

    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(bot=None, bot_data={"settings": settings, "db": db, "i18n": i18n})

    too_long = "A" * (ADMIN_ANNOUNCE_MAX_LENGTH + 1)
    preview, kb = await build_announce_preview_and_keyboard(
        context=ctx, db=db, admin_user_id=100, raw_text=too_long
    )
    assert kb is None
    assert str(ADMIN_ANNOUNCE_MAX_LENGTH) in preview

    # Seed three queued rows: BadRequest, invalid ZoneInfo (corrupted row), and extended RetryAfter (>30s)
    for uid in (301, 302, 303):
        tok, _ = await db.create_invite_token(created_by=100, label=f"u{uid}")
        await db.redeem_invite_token(tok, telegram_user_id=uid)
        await db.update_user_locale(
            uid, language_code="en-US", language_name="English", iana_timezone="UTC"
        )
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute(
            "UPDATE users SET iana_timezone = ? WHERE telegram_user_id = ?",
            ("Mars/Phobos", 302),
        )
        await conn.commit()
    ref_utc = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    for uid in (301, 302, 303):
        await db.enqueue_pending_announcement(
            telegram_user_id=uid,
            message_text="hi",
            deliver_after=ref_utc - timedelta(minutes=1),
        )

    async def fake_send_safe(_bot, *, chat_id: int, text: str):
        if chat_id == 301:
            raise BadRequest("chat not found")
        if chat_id == 303:
            raise RetryAfter(120)
        return SimpleNamespace(message_id=1)

    monkeypatch.setattr("app.telegram.messaging.send_message_safe", fake_send_safe)
    monkeypatch.setattr("app.telegram.announcements.asyncio.sleep", AsyncMock())
    bot = SimpleNamespace(send_message=AsyncMock())

    sent, blocked, failed = await dispatch_due_pending_announcements(
        bot, db, bot_data=ctx.bot_data, now_utc=ref_utc
    )
    assert (sent, blocked, failed) == (0, 0, 2)
    remaining_uids = await db.list_pending_announcement_user_ids()
    assert remaining_uids == {303}


def test_announcements_handle_value_error_from_invalid_zoneinfo() -> None:
    """Timezones triggering ValueError in ZoneInfo return safe defaults instead of raising."""
    from app.telegram.announcement_schedule import has_valid_timezone

    ref_utc = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
    for bad_tz in ("../UTC", "America/../New_York", "/UTC"):
        assert is_within_business_hours(bad_tz, now_utc=ref_utc) is False
        assert next_business_window_utc(bad_tz, now_utc=ref_utc) == ref_utc
        assert has_valid_timezone(bad_tz) is False
