from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, NetworkError
from telegram.ext import ApplicationHandlerStop

import app.main as main_module
from app.ai.models import IntentKind, IntentRoute
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService
from app.main import _handle_telegram_error, build_telegram_application
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.onboarding import handle_onboarding_callback
from app.telegram.handlers import handle_text
from app.telegram.retry_queue import RetryQueueService
from app.telegram.state import get_or_create_onboarding_state as get_user_onboarding_state
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG, make_test_settings


@pytest.mark.asyncio
async def test_handle_callback_query_continues_when_query_answer_expired(tmp_path: Path) -> None:
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=555,
        database_path=tmp_path / "test.db",
        i18n_locales_dir=tmp_path / "i18n" / "locales",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)

    draft = await db.create_meal_draft(
        telegram_user_id=555,
        chat_id=555,
        granularity_mode="separated",
        draft_json='{"summary_title": "Lunch"}',
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )

    query = SimpleNamespace(
        data=f"cancel:{draft.id}",
        answer=AsyncMock(
            side_effect=BadRequest(
                "Query is too old and response timeout expired or query id is invalid"
            )
        ),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(effective_user=SimpleNamespace(id=555), callback_query=query)
    context = SimpleNamespace(
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": SimpleNamespace(),
            "i18n": i18n,
        }
    )

    await handle_callback_query(update, context)

    assert await db.get_meal_draft(draft.id) is None
    query.edit_message_text.assert_awaited_once_with(text=i18n.msg("callbacks.cancelled"))


@pytest.mark.asyncio
async def test_handle_text_continues_when_typing_action_raises_network_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=555,
        database_path=tmp_path / "test.db",
        i18n_locales_dir=tmp_path / "i18n" / "locales",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)

    monkeypatch.setattr(
        "app.telegram.features.meals.classify_intent",
        AsyncMock(return_value=IntentRoute(intent=IntentKind.COACH_CHAT)),
    )
    monkeypatch.setattr(
        "app.telegram.features.meals.run_coach_chat",
        AsyncMock(return_value="ok"),
    )

    message = SimpleNamespace(
        text="How did I do today?",
        message_id=42,
        chat=SimpleNamespace(
            send_action=AsyncMock(side_effect=NetworkError("httpx.ConnectError:"))
        ),
        reply_text=AsyncMock(),
        reply_html=AsyncMock(),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        effective_chat=SimpleNamespace(id=555),
        message=message,
    )
    context = SimpleNamespace(
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": SimpleNamespace(),
            "i18n": i18n,
            "retry_queue": RetryQueueService(),
        },
        bot=SimpleNamespace(),
        job_queue=None,
    )

    await handle_text(update, context)

    message.reply_text.assert_awaited_once_with("ok")


@pytest.mark.asyncio
async def test_build_telegram_application_registers_error_handler_and_logs_cleanly(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=555,
        database_path=tmp_path / "test.db",
        i18n_locales_dir=tmp_path / "i18n" / "locales",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)

    try:
        app = build_telegram_application(settings, db, gh_client, i18n)
        assert len(app.error_handlers) == 1
        assert _handle_telegram_error in app.error_handlers
    finally:
        await gh_client.close()

    with caplog.at_level(logging.WARNING, logger="app.main"):
        await _handle_telegram_error(
            object(),
            SimpleNamespace(error=NetworkError("httpx.ConnectError:")),
        )
    assert any(
        r.levelno == logging.WARNING
        and "Transient Telegram network error" in r.message
        and r.exc_info is None
        for r in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="app.main"):
        await _handle_telegram_error(
            object(),
            SimpleNamespace(error=RuntimeError("boom")),
        )
    assert any(
        r.levelno == logging.ERROR
        and "Unhandled exception while processing Telegram update" in r.message
        and r.exc_info is not None
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_onboarding_callback_continues_when_query_answer_expired(tmp_path: Path) -> None:
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=555,
        database_path=tmp_path / "test.db",
        i18n_locales_dir=tmp_path / "i18n" / "locales",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)

    query = SimpleNamespace(
        data="onb:retry",
        answer=AsyncMock(side_effect=BadRequest("Query is too old")),
        edit_message_text=AsyncMock(),
        message=None,
    )
    update = SimpleNamespace(effective_user=SimpleNamespace(id=555), callback_query=query)
    context = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})
    state = get_user_onboarding_state(context.bot_data, 555)
    state.stage = "awaiting_confirmation"
    state.language_code = "pt-BR"
    state.language_name = "Portuguese (Brazil)"
    state.iana_timezone = "America/Sao_Paulo"

    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(update, context)

    assert state.stage == "awaiting_input"
    assert state.language_code is None
    query.edit_message_text.assert_awaited_once_with(text=i18n.onboarding("try_again_prompt"))


@pytest.mark.asyncio
async def test_run_raises_runtime_error_when_updater_is_none(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = make_test_settings(
        tmp_path,
        telegram_bot_token="123:token",
        admin_telegram_user_id=777,
        database_path=tmp_path / "test.db",
        media_cache_dir=tmp_path / "media",
    )
    fake_app = SimpleNamespace(
        updater=None,
        start=AsyncMock(),
        stop=AsyncMock(),
        __aenter__=AsyncMock(),
        __aexit__=AsyncMock(),
    )

    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        main_module,
        "I18nService",
        lambda *_args, **_kwargs: SimpleNamespace(load=lambda: None),
    )
    monkeypatch.setattr(
        main_module,
        "Database",
        lambda *_args, **_kwargs: SimpleNamespace(
            init=AsyncMock(),
            ensure_admin_user=AsyncMock(),
        ),
    )
    monkeypatch.setattr(
        main_module,
        "GoogleHealthClient",
        lambda *_args, **_kwargs: SimpleNamespace(close=AsyncMock()),
    )
    monkeypatch.setattr(main_module, "create_oauth_app", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        main_module, "build_telegram_application", lambda *_args, **_kwargs: fake_app
    )

    with pytest.raises(RuntimeError, match="Telegram updater is not initialized."):
        await main_module.run()

    fake_app.__aenter__.assert_not_called()
    fake_app.start.assert_not_called()


@pytest.mark.asyncio
async def test_reply_html_safe_propagates_disable_preview_to_all_chunks() -> None:
    """Oversized reply_html_safe propagates disable_web_page_preview while keeping markup final-only."""
    from app.telegram.messaging import reply_html_safe

    markup = object()
    message = SimpleNamespace(reply_text=AsyncMock(), reply_html=AsyncMock())
    long_html = "<b>Paragraph</b> https://example.com\n\n" * 200

    await reply_html_safe(
        message,
        long_html,
        disable_web_page_preview=True,
        reply_markup=markup,
    )

    assert message.reply_text.await_count >= 2
    calls = message.reply_text.await_args_list
    for call in calls[:-1]:
        assert call.kwargs.get("disable_web_page_preview") is True
        assert "reply_markup" not in call.kwargs
    assert calls[-1].kwargs.get("disable_web_page_preview") is True
    assert calls[-1].kwargs.get("reply_markup") is markup


@pytest.mark.asyncio
async def test_reply_html_safe_reraises_non_html_bad_request() -> None:
    """Non-HTML BadRequest errors must propagate instead of retrying as plain text."""
    from app.telegram.messaging import reply_html_safe

    message = SimpleNamespace(
        reply_html=AsyncMock(side_effect=BadRequest("Not enough rights to send text messages")),
        reply_text=AsyncMock(),
    )

    with pytest.raises(BadRequest, match="Not enough rights to send text messages"):
        await reply_html_safe(message, "<b>Hello</b>")

    message.reply_text.assert_not_awaited()
