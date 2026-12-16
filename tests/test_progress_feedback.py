from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import ModelAuthenticationError, ModelUnavailableError
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, RetryAfter

from app.barcode import BarcodeLookupResult, BarcodeLookupStatus, BarcodeProduct
from app.config import Settings
from app.db import Database
from app.google_health.models import DailyHealthSummary, WeeklyHealthSummary
from app.i18n.service import I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.handlers import _process_barcode_photo, cmd_today
from app.telegram.onboarding import resolve_user_i18n
from app.telegram.progress import ProgressTracker, delete_message_safe, keep_typing
from app.telegram.retry_queue import RetryQueueService
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG


class RecordingBot:
    """In-memory Telegram bot stub recording messages, edits, deletions, and chat actions."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[dict[str, Any]] = []
        self.chat_actions: list[dict[str, Any]] = []
        self._next_id = 500

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self._next_id += 1
        rec = {"message_id": self._next_id, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.edited_messages.append(kwargs)

    async def delete_message(self, **kwargs: Any) -> None:
        self.deleted_messages.append(kwargs)

    async def send_chat_action(self, **kwargs: Any) -> None:
        self.chat_actions.append(kwargs)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_bot_token="123:test",
        admin_telegram_user_id=555,
        token_encryption_key=TEST_FERNET_KEY,
        database_path=tmp_path / "test.db",
        media_cache_dir=tmp_path / "media_cache",
        i18n_locales_dir=tmp_path / "i18n" / "locales",
    )


@pytest.mark.asyncio
async def test_keep_typing_fires_immediately_repeats_and_stops_cleanly() -> None:
    """keep_typing must fire immediately, repeat periodically, and cancel cleanly on exit."""
    bot = RecordingBot()
    async with keep_typing(bot, 123, interval_seconds=0.01):
        await asyncio.sleep(0.035)
    count_at_exit = len(bot.chat_actions)
    assert count_at_exit >= 2
    assert all(a == {"chat_id": 123, "action": ChatAction.TYPING} for a in bot.chat_actions)
    await asyncio.sleep(0.025)
    assert len(bot.chat_actions) == count_at_exit


@pytest.mark.asyncio
async def test_keep_typing_stops_on_exception_and_handles_retry_after_and_errors() -> None:
    """keep_typing must tolerate RetryAfter (numeric/timedelta) and TelegramError and stop on error."""
    calls = 0

    async def flaky_chat_action(**_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RetryAfter(timedelta(seconds=0.01))
        raise NetworkError("transient")

    bot = SimpleNamespace(send_chat_action=flaky_chat_action)
    with pytest.raises(RuntimeError, match="boom"):
        async with keep_typing(bot, 123, interval_seconds=0.005):
            await asyncio.sleep(0.035)
            raise RuntimeError("boom")

    calls_at_exit = calls
    assert calls_at_exit >= 2
    await asyncio.sleep(0.02)
    assert calls == calls_at_exit


@pytest.mark.asyncio
async def test_keep_typing_falls_back_to_chat_send_action() -> None:
    """keep_typing must fall back to chat.send_action when bot lacks send_chat_action."""
    chat = SimpleNamespace(send_action=AsyncMock())
    async with keep_typing(SimpleNamespace(), 123, chat=chat, interval_seconds=0.01):
        await asyncio.sleep(0.025)
    assert chat.send_action.await_count >= 2


@pytest.mark.asyncio
async def test_delete_message_safe_handles_success_and_errors() -> None:
    """delete_message_safe must swallow BadRequest/TelegramError and handle missing methods."""
    ok_bot = RecordingBot()
    assert await delete_message_safe(ok_bot, chat_id=1, message_id=2) is True
    assert ok_bot.deleted_messages == [{"chat_id": 1, "message_id": 2}]

    bad_req_bot = SimpleNamespace(delete_message=AsyncMock(side_effect=BadRequest("not found")))
    assert await delete_message_safe(bad_req_bot, chat_id=1, message_id=2) is False

    net_err_bot = SimpleNamespace(delete_message=AsyncMock(side_effect=NetworkError("offline")))
    assert await delete_message_safe(net_err_bot, chat_id=1, message_id=2) is False

    assert await delete_message_safe(SimpleNamespace(), chat_id=1, message_id=2) is False


@pytest.mark.asyncio
async def test_progress_tracker_silent_send_slow_notice_delete_and_handoff() -> None:
    """ProgressTracker must send silently, escalate once on slow calls, delete on exit, or hand off."""
    bot = RecordingBot()
    async with ProgressTracker(
        bot,
        555,
        initial_text="Processing...",
        slow_text="Still working...",
        reply_to_message_id=10,
        typing_interval=0.01,
        slow_delay=0.02,
    ):
        assert len(bot.sent_messages) == 1
        assert bot.sent_messages[0]["disable_notification"] is True
        assert bot.sent_messages[0]["reply_to_message_id"] == 10
        await asyncio.sleep(0.035)
        assert len(bot.edited_messages) == 1
        assert bot.edited_messages[0]["text"] == "Still working..."

    assert bot.deleted_messages == [{"chat_id": 555, "message_id": 501}]

    # Handoff prevents slow timer and __aexit__ deletion
    bot2 = RecordingBot()
    async with ProgressTracker(
        bot2,
        555,
        initial_text="Processing...",
        slow_text="Still working...",
        typing_interval=0.01,
        slow_delay=0.02,
    ) as tracker:
        handed_id = await tracker.handoff()
        assert handed_id == 501
    await asyncio.sleep(0.03)
    assert bot2.edited_messages == []
    assert bot2.deleted_messages == []


@pytest.mark.asyncio
async def test_progress_tracker_deletes_on_permanent_error_and_tolerates_send_failure() -> None:
    """ProgressTracker must delete bubble on permanent exceptions and never fail if send_message errors."""
    bot = RecordingBot()
    with pytest.raises(ModelAuthenticationError):
        async with ProgressTracker(
            bot,
            555,
            initial_text="Processing...",
            slow_text="Still working...",
            typing_interval=0.01,
            slow_delay=0.5,
        ):
            raise ModelAuthenticationError("m", "401")
    assert bot.deleted_messages == [{"chat_id": 555, "message_id": 501}]

    broken_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=NetworkError("send failed")),
        send_chat_action=AsyncMock(),
    )
    async with ProgressTracker(
        broken_bot,
        555,
        initial_text="Processing...",
        slow_text="Still working...",
        typing_interval=0.01,
        slow_delay=0.02,
    ) as tracker:
        assert await tracker.handoff() is None


@pytest.mark.asyncio
async def test_today_and_pure_barcode_use_typing_without_progress_bubble(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic /today and pure /barcode must keep typing active without sending progress bubbles."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    user = await db.ensure_admin_user(555)
    i18n = I18nService(settings.i18n_locales_dir)
    bot = RecordingBot()

    async def slow_summary(*_args: Any, **_kwargs: Any) -> DailyHealthSummary:
        await asyncio.sleep(0.01)
        return DailyHealthSummary(day=date(2026, 12, 15))

    monkeypatch.setattr("app.telegram.handlers.get_daily_summary", slow_summary)
    today_msg = SimpleNamespace(
        chat=SimpleNamespace(send_action=AsyncMock()),
        reply_html=AsyncMock(),
        reply_text=AsyncMock(),
    )
    await cmd_today(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            effective_chat=SimpleNamespace(id=555),
            message=today_msg,
        ),
        SimpleNamespace(
            bot=bot,
            bot_data={"db": db, "i18n": i18n, "gh_client": SimpleNamespace()},
        ),
    )
    assert len(bot.chat_actions) >= 1
    assert bot.sent_messages == []
    today_msg.reply_html.assert_awaited_once()

    bot.chat_actions.clear()
    monkeypatch.setattr(
        "app.telegram.handlers.decode_barcode_async", AsyncMock(return_value="7891000100103")
    )
    monkeypatch.setattr(
        "app.telegram.handlers.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=BarcodeLookupStatus.FOUND,
                barcode="7891000100103",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
                product=BarcodeProduct(
                    barcode="7891000100103",
                    product_name="Milk",
                    kcal_100=50.0,
                    protein_100=3.0,
                    carbs_100=5.0,
                    fat_100=2.0,
                    source_url="https://world.openfoodfacts.org/product/7891000100103",
                ),
            )
        ),
    )
    barcode_msg = SimpleNamespace(
        message_id=22,
        chat=SimpleNamespace(send_action=AsyncMock()),
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=333)),
        reply_text=AsyncMock(),
    )
    await _process_barcode_photo(
        update=SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            effective_chat=SimpleNamespace(id=555),
            message=barcode_msg,
        ),
        context=SimpleNamespace(bot=bot, bot_data={"settings": settings, "db": db, "i18n": i18n}),
        settings=settings,
        db=db,
        user=user,
        i18n=i18n,
        raw_bytes=b"img",
        consumption_text="",
    )
    assert len(bot.chat_actions) >= 1
    assert bot.sent_messages == []
    barcode_msg.reply_html.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_user_i18n_shows_and_deletes_bubble_only_on_cache_miss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_user_i18n must show/delete a silent bubble on cold locale regeneration and skip on cache hit."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    user = await db.update_user_locale(
        555, language_code="pt-BR", language_name="Portuguese (Brazil)", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)
    bot = RecordingBot()
    ctx = SimpleNamespace(
        bot=bot,
        bot_data={"settings": settings, "db": db, "i18n": i18n},
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=555),
        message=SimpleNamespace(message_id=99, chat=SimpleNamespace(send_action=AsyncMock())),
    )

    monkeypatch.setattr(i18n, "has_cached_locale", lambda _code: False)
    ensure_spy = AsyncMock(return_value=i18n.for_user("en-US"))
    monkeypatch.setattr(i18n, "ensure_locale", ensure_spy)

    await resolve_user_i18n(ctx, user, update=update)
    assert len(bot.sent_messages) == 1
    assert bot.sent_messages[0]["disable_notification"] is True
    assert bot.deleted_messages == [{"chat_id": 555, "message_id": 501}]

    bot.sent_messages.clear()
    bot.deleted_messages.clear()
    monkeypatch.setattr(i18n, "has_cached_locale", lambda _code: True)
    await resolve_user_i18n(ctx, user, update=update)
    assert bot.sent_messages == []
    assert bot.deleted_messages == []


@pytest.mark.asyncio
async def test_prof_strategy_uses_progress_bubble_and_hands_off_on_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prof:strategy must use strategy.running in ProgressTracker and hand it off on 503."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    bot = RecordingBot()
    retry_queue = RetryQueueService()

    monkeypatch.setattr(
        "app.ai.coach.get_health_range_summary",
        AsyncMock(
            return_value=WeeklyHealthSummary(
                start_date=date(2026, 11, 15), end_date=date(2026, 12, 15)
            )
        ),
    )
    monkeypatch.setattr(
        "app.ai.coach.run_strategy_reality_check",
        AsyncMock(side_effect=ModelUnavailableError("m", "503")),
    )

    cb_ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": SimpleNamespace(),
            "i18n": i18n,
            "retry_queue": retry_queue,
        },
    )
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=555),
            effective_chat=SimpleNamespace(id=555),
            message=None,
            callback_query=SimpleNamespace(
                data="prof:strategy",
                answer=AsyncMock(),
                message=SimpleNamespace(
                    chat=SimpleNamespace(send_action=AsyncMock()),
                    reply_text=AsyncMock(),
                ),
            ),
        ),
        cb_ctx,
    )
    # Only 1 message sent (silent strategy.running bubble), then edited into retry card
    assert len(bot.sent_messages) == 1
    assert bot.sent_messages[0]["text"] == i18n.msg("strategy.running")
    assert bot.sent_messages[0]["disable_notification"] is True
    assert len(bot.edited_messages) == 1
    assert bot.edited_messages[0]["message_id"] == 501
    assert bot.deleted_messages == []
