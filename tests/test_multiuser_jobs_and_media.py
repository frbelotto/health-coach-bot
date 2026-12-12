from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from app.ai.errors import ModelUnavailableError
from app.ai.providers import AllowedProvider, UserLLMConfig
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService
from app.telegram.jobs import check_oauth_expiry_job, register_jobs, weekly_summary_dispatcher_job
from app.telegram.media import cleanup_user_media_dir, user_media_dir
from app.telegram.retry_queue import RetryQueueService
from tests.conftest import TEST_FERNET_KEY


def _make_settings(tmp_path: Path, *, expiry_alert: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token="123456:test",
        admin_telegram_user_id=100,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=expiry_alert,
        token_encryption_key=TEST_FERNET_KEY,
        database_path=tmp_path / "test.db",
        media_cache_dir=tmp_path / "media_cache",
        i18n_locales_dir=tmp_path / "locales",
    )


def _llm_cfg() -> UserLLMConfig:
    return UserLLMConfig(
        provider=AllowedProvider.GOOGLE,
        api_key="AIzaSyTestKey12345",
        default_model="google:gemini-2.5-flash",
        fast_model="google:gemini-2.5-flash",
        coach_model="google:gemini-2.5-flash",
    )


@pytest.mark.asyncio
async def test_multiuser_weekly_dispatcher_schedules_isolation_and_idempotency(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify per-user timezones, custom schedules, disabled toggle, error isolation, and PR #16."""
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()

    # User 100 (Admin): America/Sao_Paulo (UTC-3), custom Monday 09:00
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="America/Sao_Paulo"
    )
    await db.update_user_weekly_summary(100, enabled=True, day_of_week=0, hour=9, minute=0)
    await db.save_user_llm_config(100, _llm_cfg())
    await db.save_oauth_tokens(
        100, access_token="a100", refresh_token="r100", expires_in_seconds=3600, scope="s"
    )

    # User 202 (Member): Asia/Tokyo (UTC+9), custom Monday 21:00 -> same UTC moment (12:00 UTC)!
    raw_tok, _ = await db.create_invite_token(created_by=100, label="u202")
    await db.redeem_invite_token(raw_tok, telegram_user_id=202, username="u202")
    await db.update_user_locale(
        202, language_code="en-US", language_name="English", iana_timezone="Asia/Tokyo"
    )
    await db.update_user_weekly_summary(202, enabled=True, day_of_week=0, hour=21, minute=0)
    await db.save_user_llm_config(202, _llm_cfg())
    await db.save_oauth_tokens(
        202, access_token="a202", refresh_token="r202", expires_in_seconds=3600, scope="s"
    )

    # User 303 (Disabled): same schedule but weekly_summary_enabled=False
    raw_tok3, _ = await db.create_invite_token(created_by=100, label="u303")
    await db.redeem_invite_token(raw_tok3, telegram_user_id=303, username="u303")
    await db.update_user_locale(
        303, language_code="en-US", language_name="English", iana_timezone="America/Sao_Paulo"
    )
    await db.update_user_weekly_summary(303, enabled=False, day_of_week=0, hour=9, minute=0)
    await db.save_user_llm_config(303, _llm_cfg())
    await db.save_oauth_tokens(
        303, access_token="a303", refresh_token="r303", expires_in_seconds=3600, scope="s"
    )

    # User 404 (Missing OAuth): should be silently skipped
    raw_tok4, _ = await db.create_invite_token(created_by=100, label="u404")
    await db.redeem_invite_token(raw_tok4, telegram_user_id=404, username="u404")
    await db.update_user_locale(
        404, language_code="en-US", language_name="English", iana_timezone="America/Sao_Paulo"
    )
    await db.update_user_weekly_summary(404, enabled=True, day_of_week=0, hour=9, minute=0)
    await db.save_user_llm_config(404, _llm_cfg())

    # User 505 (Enabled=True but no day/hour/minute configured): must be skipped
    raw_tok5, _ = await db.create_invite_token(created_by=100, label="u505")
    await db.redeem_invite_token(raw_tok5, telegram_user_id=505, username="u505")
    await db.update_user_locale(
        505, language_code="en-US", language_name="English", iana_timezone="America/Sao_Paulo"
    )
    await db.update_user_weekly_summary(505, enabled=True)
    await db.save_user_llm_config(505, _llm_cfg())
    await db.save_oauth_tokens(
        505, access_token="a505", refresh_token="r505", expires_in_seconds=3600, scope="s"
    )

    monkeypatch.setattr(
        "app.telegram.jobs.get_health_range_summary",
        AsyncMock(return_value=SimpleNamespace()),
    )

    async def fake_generate(deps, **_kwargs) -> str:
        if deps.telegram_user_id == 100:
            raise RuntimeError("transient coach failure for 100")
        return f"Summary for {deps.telegram_user_id}"

    monkeypatch.setattr("app.telegram.jobs.generate_weekly_summary_text", fake_generate)

    sent_messages: list[tuple[int, str]] = []

    async def fake_send_message(**kwargs):
        sent_messages.append((kwargs["chat_id"], kwargs["text"]))
        return SimpleNamespace(message_id=1)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send_message))
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db, i18n=i18n)
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    # Monday 2026-12-07 12:05 UTC = 09:05 Sao_Paulo = 21:05 Tokyo
    due_utc = datetime(2026, 12, 7, 12, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)

    # User 100 failed -> gets error message, last_weekly_summary_key NOT marked (PR #16)
    # User 202 succeeded -> gets summary, last_weekly_summary_key marked 2026-W50
    # Users 303 & 404 skipped
    assert (202, "📊 Weekly Coach Summary\n\nSummary for 202") in sent_messages
    assert any(cid == 100 and "Could not generate" in txt for cid, txt in sent_messages)
    assert all(cid not in (303, 404, 505) for cid, _ in sent_messages)

    u100 = await db.get_user(100)
    u202 = await db.get_user(202)
    assert u100 is not None and u100.last_weekly_summary_key is None
    assert u202 is not None and u202.last_weekly_summary_key == "2026-W50"

    # Second run in the same week does NOT resend to 202
    sent_messages.clear()
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc + timedelta(minutes=1))
    assert all(cid != 202 for cid, _ in sent_messages)


@pytest.mark.asyncio
async def test_oauth_expiry_alert_flag_controls_registration_and_execution(tmp_path: Path) -> None:
    """Verify oauth_testing_expiry_alert=False skips job and registration."""
    settings_off = _make_settings(tmp_path, expiry_alert=False)
    db = Database(settings_off.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_oauth_tokens(
        100, access_token="a", refresh_token="r", expires_in_seconds=3600, scope="s"
    )
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    bot = SimpleNamespace(send_message=AsyncMock())
    i18n = I18nService(settings_off.i18n_locales_dir)
    await check_oauth_expiry_job(
        SimpleNamespace(
            bot=bot,
            bot_data={"settings": settings_off, "db": db, "i18n": i18n},
        )
    )
    bot.send_message.assert_not_awaited()

    job_queue_off = SimpleNamespace(run_repeating=lambda *a, **kw: None)
    calls_off: list[str] = []
    job_queue_off.run_repeating = lambda fn, **_kw: calls_off.append(fn.__name__)
    register_jobs(SimpleNamespace(job_queue=job_queue_off), settings_off, i18n)
    assert "check_oauth_expiry_job" not in calls_off
    assert "weekly_summary_dispatcher_job" in calls_off

    settings_on = _make_settings(tmp_path, expiry_alert=True)
    calls_on: list[str] = []
    job_queue_on = SimpleNamespace(run_repeating=lambda fn, **_kw: calls_on.append(fn.__name__))
    register_jobs(SimpleNamespace(job_queue=job_queue_on), settings_on, i18n)
    assert "check_oauth_expiry_job" in calls_on


@pytest.mark.asyncio
async def test_user_media_dir_and_retry_invalid_key_message(tmp_path: Path) -> None:
    """Verify per-user media directory creation/cleanup and RetryQueue INVALID_API_KEY message."""
    cache_root = tmp_path / "media_cache"
    u1_dir = user_media_dir(cache_root, 100)
    u2_dir = user_media_dir(cache_root, 202)
    (u1_dir / "meal1.jpg").write_bytes(b"1")
    (u2_dir / "meal2.jpg").write_bytes(b"2")

    cleanup_user_media_dir(cache_root, 100)
    assert not u1_dir.exists()
    assert (u2_dir / "meal2.jpg").exists()

    rq = RetryQueueService(retry_delays=(10,))
    bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    i18n = I18nService(tmp_path / "locales")
    op = AsyncMock(
        side_effect=[
            ModelUnavailableError("m", "503"),
            ModelHTTPError(401, "google:gemini-2.5-flash", body="API_KEY_INVALID"),
        ]
    )
    # First attempt fails transiently (503) -> queued
    await rq.run_with_retry(
        operation=op,
        bot=bot,
        job_queue=job_queue,
        i18n=i18n,
        telegram_user_id=202,
        chat_id=202,
        task_label="meal_text",
    )
    task_id = next(iter(rq._tasks))  # noqa: SLF001
    # Queued retry hits 401 INVALID_API_KEY -> notifies with llm.invalid_key_runtime
    await rq.execute_task(task_id, bot=bot, job_queue=job_queue, i18n=i18n)
    assert "rejected by the provider" in bot.edit_message_text.await_args.kwargs["text"]
