from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import ModelUnavailableError

from app.ai.models import IntentKind, IntentRoute
from app.db import SQLITE_BUSY_TIMEOUT_MS, Database
from app.google_health.client import GoogleHealthClient
from app.google_health.models import DailyHealthSummary
from app.i18n.service import I18nService
from app.main import build_telegram_application
from app.telegram.callbacks import handle_callback_query
from app.telegram.concurrency import TELEGRAM_CONCURRENT_UPDATES, USER_LOCKS_KEY, UserLockManager
from app.telegram.features.admin import cmd_revoke
from app.telegram.features.coach import cmd_today
from app.telegram.features.meals import handle_photo
from app.telegram.handlers import handle_text
from app.telegram.retry import RetryQueueService
from tests.conftest import (
    TEST_FERNET_KEY,
    TEST_LLM_CONFIG,
    make_test_settings,
)
from tests.conftest import make_sample_meal as _sample_meal
from tests.conftest import make_test_jpeg_bytes as _make_jpeg_bytes


class StubBot:
    """Minimal bot stub supporting progress, deletion, and typing actions."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self._next_id = 100

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self._next_id += 1
        self.sent.append({"message_id": self._next_id, **kwargs})
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.edited.append(kwargs)

    async def delete_message(self, **kwargs: Any) -> None:
        self.deleted.append(kwargs)

    async def send_chat_action(self, **_kwargs: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_application_enables_concurrent_updates_and_shares_user_locks(tmp_path: Path) -> None:
    """build_telegram_application must enable concurrent_updates=16 and share UserLockManager."""
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)
    try:
        app = build_telegram_application(settings, db, gh_client, i18n)
        assert app.concurrent_updates == TELEGRAM_CONCURRENT_UPDATES
        assert isinstance(app.bot_data[USER_LOCKS_KEY], UserLockManager)
        assert app.bot_data["retry_queue"].user_locks is app.bot_data[USER_LOCKS_KEY]
    finally:
        await gh_client.close()


async def _add_member(db: Database, user_id: int) -> None:
    raw_token, _ = await db.create_invite_token(
        created_by=100,
        label=f"user-{user_id}",
        ttl_days=7,
    )
    await db.redeem_invite_token(raw_token, telegram_user_id=user_id, max_users=100)


@pytest.mark.asyncio
async def test_cross_user_non_blocking_during_slow_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow LLM call for User A must not delay User B's /today, handle_text, or callbacks."""
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await _add_member(db, 200)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.save_user_llm_config(200, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    user_locks = UserLockManager()
    bot = StubBot()
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={
            "settings": settings,
            "db": db,
            "i18n": i18n,
            "gh_client": SimpleNamespace(),
            USER_LOCKS_KEY: user_locks,
            "retry_queue": RetryQueueService(user_locks=user_locks),
        },
    )

    user_a_started = asyncio.Event()
    release_user_a = asyncio.Event()

    async def fake_classify(_cfg: Any, *, text: str = "", **_kwargs: Any) -> IntentRoute:
        if "slow" in text:
            user_a_started.set()
            await release_user_a.wait()
        return IntentRoute(intent=IntentKind.COACH_CHAT)

    async def fake_coach(_deps: Any, *, text: str = "", **_kwargs: Any) -> str:
        return f"reply:{text}"

    monkeypatch.setattr("app.telegram.features.meals.classify_intent", fake_classify)
    monkeypatch.setattr("app.telegram.features.meals.run_coach_chat", fake_coach)
    monkeypatch.setattr(
        "app.telegram.features.coach.get_daily_summary",
        AsyncMock(return_value=DailyHealthSummary(day=date(2026, 12, 15))),
    )

    msg_a = SimpleNamespace(
        text="slow query",
        message_id=1,
        chat=SimpleNamespace(send_action=AsyncMock()),
        reply_text=AsyncMock(),
        reply_html=AsyncMock(),
    )
    task_a = asyncio.create_task(
        handle_text(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=100),
                effective_chat=SimpleNamespace(id=100),
                message=msg_a,
            ),
            ctx,
        )
    )
    await user_a_started.wait()

    # User B runs /today and handle_text while User A is blocked
    msg_b_today = SimpleNamespace(
        chat=SimpleNamespace(send_action=AsyncMock()),
        reply_text=AsyncMock(),
        reply_html=AsyncMock(),
    )
    await asyncio.wait_for(
        cmd_today(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=200),
                effective_chat=SimpleNamespace(id=200),
                message=msg_b_today,
            ),
            ctx,
        ),
        timeout=1.0,
    )
    msg_b_today.reply_html.assert_awaited_once()

    msg_b_text = SimpleNamespace(
        text="fast query",
        message_id=2,
        chat=SimpleNamespace(send_action=AsyncMock()),
        reply_text=AsyncMock(),
        reply_html=AsyncMock(),
    )
    await asyncio.wait_for(
        handle_text(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=200),
                effective_chat=SimpleNamespace(id=200),
                message=msg_b_text,
            ),
            ctx,
        ),
        timeout=1.0,
    )
    msg_b_text.reply_text.assert_awaited_once_with("reply:fast query")

    release_user_a.set()
    await task_a
    msg_a.reply_text.assert_awaited_once_with("reply:slow query")
    assert len(user_locks._locks) == 0


@pytest.mark.asyncio
async def test_same_user_serialization_and_photo_lock_before_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-user updates must execute strictly sequentially, acquiring the lock before photo download."""
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    user_locks = UserLockManager()
    ctx = SimpleNamespace(
        bot=StubBot(),
        job_queue=None,
        bot_data={
            "settings": settings,
            "db": db,
            "i18n": i18n,
            "gh_client": SimpleNamespace(),
            USER_LOCKS_KEY: user_locks,
            "retry_queue": RetryQueueService(user_locks=user_locks),
        },
    )

    events: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    jpeg = _make_jpeg_bytes()

    async def fake_analyze(*_args: Any, caption_or_text: str | None = None, **_kwargs: Any) -> Any:
        events.append(f"analyze_start:{caption_or_text}")
        if caption_or_text == "p1":
            first_entered.set()
            await release_first.wait()
            raise RuntimeError("boom")
        events.append(f"analyze_end:{caption_or_text}")
        return _sample_meal(caption_or_text or "meal"), "[]"

    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", fake_analyze)

    async def get_file_1() -> SimpleNamespace:
        events.append("download_1")
        return SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(jpeg)))

    async def get_file_2() -> SimpleNamespace:
        events.append("download_2")
        return SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(jpeg)))

    upd_1 = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=SimpleNamespace(
            photo=[SimpleNamespace(get_file=get_file_1)],
            caption="p1",
            message_id=10,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(return_value=SimpleNamespace(message_id=201)),
        ),
    )
    upd_2 = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=SimpleNamespace(
            photo=[SimpleNamespace(get_file=get_file_2)],
            caption="p2",
            message_id=11,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(return_value=SimpleNamespace(message_id=202)),
        ),
    )

    t1 = asyncio.create_task(handle_photo(upd_1, ctx))
    await first_entered.wait()
    t2 = asyncio.create_task(handle_photo(upd_2, ctx))
    await asyncio.sleep(0.02)

    # Photo 2 must NOT download while Photo 1 holds the per-user lock
    assert "download_2" not in events

    release_first.set()
    await asyncio.gather(t1, t2)

    assert events == [
        "download_1",
        "analyze_start:p1",
        "download_2",
        "analyze_start:p2",
        "analyze_end:p2",
    ]
    assert len(user_locks._locks) == 0


@pytest.mark.asyncio
async def test_retry_and_callback_deadlock_safety_and_double_tap_consistency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cancel_retry/answer_callback never block; retry_now never self-deadlocks; double-tap refreshes user."""
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    user_locks = UserLockManager()
    retry_queue = RetryQueueService(user_locks=user_locks)
    bot = StubBot()
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={
            "settings": settings,
            "db": db,
            "i18n": i18n,
            "gh_client": SimpleNamespace(),
            USER_LOCKS_KEY: user_locks,
            "retry_queue": retry_queue,
        },
    )

    # Enqueue a manual/auto retry task for user 100
    attempt = 0

    async def op(_is_retry: bool) -> None:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise ModelUnavailableError("m", "503")

    await retry_queue.run_with_retry(
        operation=op,
        bot=bot,
        job_queue=None,
        i18n=i18n,
        telegram_user_id=100,
        chat_id=100,
        task_label="test_op",
    )
    task_id = next(iter(retry_queue._tasks))

    # While user lock is held, cancel_retry must still succeed without deadlocking
    async with user_locks.acquire(100):
        cancel_q = SimpleNamespace(
            data=f"cancel_retry:{task_id}",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        await asyncio.wait_for(
            handle_callback_query(
                SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=cancel_q),
                ctx,
            ),
            timeout=1.0,
        )
        cancel_q.answer.assert_awaited_once()
        cancel_q.edit_message_text.assert_awaited_once_with(text=i18n.msg("ai_retry.cancelled"))

    # retry_now must not self-deadlock when invoking execute_task
    attempt = 0
    await retry_queue.run_with_retry(
        operation=op,
        bot=bot,
        job_queue=None,
        i18n=i18n,
        telegram_user_id=100,
        chat_id=100,
        task_label="test_op_2",
    )
    task_id_2 = next(iter(retry_queue._tasks))
    retry_q = SimpleNamespace(
        data=f"retry_now:{task_id_2}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await asyncio.wait_for(
        handle_callback_query(
            SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=retry_q),
            ctx,
        ),
        timeout=1.0,
    )
    assert attempt == 2
    assert retry_queue.get_task(task_id_2) is None

    # Double-tapping prof:toggle_history concurrently refreshes UserRecord inside the lock
    cb1 = SimpleNamespace(
        data="prof:toggle_history", answer=AsyncMock(), edit_message_text=AsyncMock()
    )
    cb2 = SimpleNamespace(
        data="prof:toggle_history", answer=AsyncMock(), edit_message_text=AsyncMock()
    )
    await asyncio.gather(
        handle_callback_query(
            SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=cb1), ctx
        ),
        handle_callback_query(
            SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=cb2), ctx
        ),
    )
    final_user = await db.get_user(100)
    assert final_user is not None
    assert final_user.coach_history_feedback_enabled is False
    assert len(user_locks._locks) == 0
    monkeypatch.undo()


@pytest.mark.asyncio
async def test_lock_cleanup_and_offboarding_hygiene(tmp_path: Path) -> None:
    """Locks must clean up after cancellation, protect active locks on discard(), and purge on /revoke."""
    locks = UserLockManager()

    # Waiter cancelled while awaiting lock still cleans up
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        async with locks.acquire(1):
            holder_entered.set()
            await release_holder.wait()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    async def waiter() -> None:
        async with locks.acquire(1):
            pass

    t_waiter = asyncio.create_task(waiter())
    await asyncio.sleep(0.01)
    locks.discard(1)
    assert len(locks._locks) == 1

    t_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_waiter

    release_holder.set()
    await t_holder
    assert len(locks._locks) == 0

    # /revoke clears barcode_pending and discards idle lock
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await _add_member(db, 300)
    retry_queue = RetryQueueService(user_locks=locks)
    bot_data = {
        "settings": settings,
        "db": db,
        USER_LOCKS_KEY: locks,
        "retry_queue": retry_queue,
        "barcode_pending": {300: ("2026-12-15T12:00:00Z", "half")},
    }
    revoke_msg = SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock())
    await cmd_revoke(
        SimpleNamespace(effective_user=SimpleNamespace(id=100), message=revoke_msg),
        SimpleNamespace(args=["300"], bot=StubBot(), bot_data=bot_data),
    )
    assert 300 not in bot_data["barcode_pending"]
    assert len(locks._locks) == 0


@pytest.mark.asyncio
async def test_sqlite_busy_timeout_and_concurrent_multiuser_writes(tmp_path: Path) -> None:
    """Database._connect must enforce PRAGMA busy_timeout=5000 and handle concurrent multi-user writes."""
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()

    async with db._connect() as conn:
        cur = await conn.execute("PRAGMA busy_timeout;")
        row = await cur.fetchone()
        assert row is not None and int(row[0]) == SQLITE_BUSY_TIMEOUT_MS

    user_ids = list(range(1001, 1011))
    await db.ensure_admin_user(100)
    for uid in user_ids:
        await _add_member(db, uid)

    async def write_user_data(uid: int) -> None:
        await db.upsert_user_profile(uid, goal=f"goal-{uid}")
        await db.create_meal_draft(
            telegram_user_id=uid,
            chat_id=uid,
            granularity_mode="separated",
            draft_json=_sample_meal(f"meal-{uid}").model_dump_json(),
            message_history_json="[]",
        )
        profile = await db.get_user_profile(uid)
        assert profile is not None and profile.goal == f"goal-{uid}"

    await asyncio.gather(*(write_user_data(uid) for uid in user_ids))


@pytest.mark.asyncio
async def test_refresh_for_retry_refetches_and_handles_removed_key_or_user(
    tmp_path: Path,
) -> None:
    """refresh_for_retry re-fetches user/i18n/llm and returns None (sending llm.not_configured) when key removed."""
    from app.llm_types import AllowedProvider, UserLLMConfig
    from app.telegram.deps import refresh_for_retry

    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    user = await db.get_user(100)
    assert user is not None
    bot = StubBot()
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={"settings": settings, "db": db, "i18n": i18n},
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=SimpleNamespace(message_id=42, reply_text=AsyncMock()),
    )

    # is_retry=False passes through original references untouched
    passthrough = await refresh_for_retry(
        update,
        ctx,
        user=user,
        i18n=i18n,
        llm_config=TEST_LLM_CONFIG,
        is_retry=False,
    )
    assert passthrough == (user, i18n, TEST_LLM_CONFIG)

    # Update user timezone and LLM config; is_retry=True must return fresh records
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="America/New_York"
    )
    updated_llm = UserLLMConfig.from_preset(
        AllowedProvider.GOOGLE,
        "AIzaSyUpdatedKeyForTesting1234567890",
    )
    await db.save_user_llm_config(100, updated_llm)
    refreshed = await refresh_for_retry(
        update,
        ctx,
        user=user,
        i18n=i18n,
        llm_config=TEST_LLM_CONFIG,
        is_retry=True,
    )
    assert refreshed is not None
    active_user, active_i18n, active_llm = refreshed
    assert active_user.iana_timezone == "America/New_York"
    assert active_i18n.iana_timezone == "America/New_York"
    assert active_llm.api_key == updated_llm.api_key
    assert bot.sent == []

    # Removing the user's BYOK key returns None and notifies llm.not_configured
    await db.delete_user_llm_config(100)
    missing_key = await refresh_for_retry(
        update,
        ctx,
        user=user,
        i18n=i18n,
        llm_config=TEST_LLM_CONFIG,
        is_retry=True,
    )
    assert missing_key is None
    assert len(bot.sent) == 1
    assert bot.sent[0]["chat_id"] == 100
    assert bot.sent[0]["text"] == active_i18n.msg("llm.not_configured")

    # Deleting the user returns None without sending a message
    await db.delete_user_completely(100)
    missing_user = await refresh_for_retry(
        update,
        ctx,
        user=user,
        i18n=i18n,
        llm_config=TEST_LLM_CONFIG,
        is_retry=True,
    )
    assert missing_user is None
    assert len(bot.sent) == 1


@pytest.mark.asyncio
async def test_authorized_user_context_locks_and_rechecks_existence(
    tmp_path: Path,
) -> None:
    """authorized_user_context acquires per-user lock and re-checks user existence inside lock."""
    from app.telegram.deps import authorized_user_context

    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", i18n_locales_dir=tmp_path / "i18n" / "locales"
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await _add_member(db, 200)
    i18n = I18nService(settings.i18n_locales_dir)
    user_locks = UserLockManager()
    ctx = SimpleNamespace(
        bot=StubBot(),
        job_queue=None,
        bot_data={"settings": settings, "db": db, "i18n": i18n, USER_LOCKS_KEY: user_locks},
    )

    # Unauthorized user yields None without allocating a lock
    unauth_update = SimpleNamespace(effective_user=SimpleNamespace(id=999))
    async with authorized_user_context(unauth_update, ctx) as auth:
        assert auth is None
        assert 999 not in user_locks._locks

    # Authorized user holds lock and sees fresh DB state updated while waiting
    auth_update = SimpleNamespace(effective_user=SimpleNamespace(id=200))
    entered = asyncio.Event()

    async def enter_context() -> str | None:
        async with authorized_user_context(auth_update, ctx) as auth:
            entered.set()
            assert auth is not None
            assert 200 in user_locks._locks
            user, user_i18n = auth
            assert user.iana_timezone == user_i18n.iana_timezone
            return user.iana_timezone

    async with user_locks.acquire(200):
        task = asyncio.create_task(enter_context())
        await asyncio.sleep(0.02)
        assert not entered.is_set()
        await db.update_user_locale(
            200, language_code="en-US", language_name="English", iana_timezone="Europe/London"
        )
    assert await task == "Europe/London"
    assert len(user_locks._locks) == 0

    # User deleted while waiting for lock yields None
    entered_deleted = asyncio.Event()

    async def enter_after_delete() -> tuple[Any, Any] | None:
        async with authorized_user_context(auth_update, ctx) as auth:
            entered_deleted.set()
            return auth

    async with user_locks.acquire(200):
        task_del = asyncio.create_task(enter_after_delete())
        await asyncio.sleep(0.02)
        assert not entered_deleted.is_set()
        await db.delete_user_completely(200)
    assert await task_del is None
    assert len(user_locks._locks) == 0
