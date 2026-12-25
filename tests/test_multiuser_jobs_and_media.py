from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from app.ai.errors import ModelUnavailableError
from app.ai.providers import AllowedProvider, UserLLMConfig
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService
from app.telegram.jobs import check_oauth_expiry_job, register_jobs, weekly_summary_dispatcher_job
from app.telegram.media import cleanup_user_media_dir
from app.telegram.retry_queue import RetryQueueService
from tests.conftest import TEST_FERNET_KEY, make_test_settings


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
    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
        database_path=tmp_path / "test.db",
    )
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
        "app.telegram.features.coach.get_health_range_summary",
        AsyncMock(return_value=SimpleNamespace()),
    )

    async def fake_generate(deps, **_kwargs) -> str:
        if deps.telegram_user_id == 100:
            raise RuntimeError("transient coach failure for 100")
        return f"Summary for {deps.telegram_user_id}"

    monkeypatch.setattr("app.telegram.features.coach.generate_weekly_summary_text", fake_generate)

    sent_messages: list[tuple[int, str]] = []

    async def fake_send_message(**kwargs):
        sent_messages.append((kwargs["chat_id"], kwargs["text"]))
        return SimpleNamespace(message_id=1)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send_message))
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    # Monday 2026-12-07 12:05 UTC = 09:05 Sao_Paulo = 21:05 Tokyo
    due_utc = datetime(2026, 12, 7, 12, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)

    # User 100 failed terminally -> gets 1 error notice AND last_weekly_summary_key marked (no 1-min spam loop)
    # User 202 succeeded -> gets summary, last_weekly_summary_key marked 2026-W50
    # Users 303 & 404 skipped
    assert (202, "📊 Weekly Coach Summary\n\nSummary for 202") in sent_messages
    assert any(cid == 100 and "Could not generate" in txt for cid, txt in sent_messages)
    assert all(cid not in (303, 404, 505) for cid, _ in sent_messages)

    u100 = await db.get_user(100)
    u202 = await db.get_user(202)
    assert u100 is not None and u100.last_weekly_summary_key == "2026-W50"
    assert u202 is not None and u202.last_weekly_summary_key == "2026-W50"

    # Second run in the same week does NOT resend to 100 or 202
    sent_messages.clear()
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc + timedelta(minutes=1))
    assert all(cid not in (100, 202) for cid, _ in sent_messages)


@pytest.mark.asyncio
async def test_oauth_expiry_alert_flag_controls_registration_and_execution(tmp_path: Path) -> None:
    """Verify oauth_testing_expiry_alert=False skips job and registration."""
    settings_off = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
        database_path=tmp_path / "test.db",
    )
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
    register_jobs(SimpleNamespace(job_queue=job_queue_off), settings_off)
    assert "check_oauth_expiry_job" not in calls_off
    assert "weekly_summary_dispatcher_job" in calls_off

    settings_on = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=True,
        database_path=tmp_path / "test.db",
    )
    calls_on: list[str] = []
    job_queue_on = SimpleNamespace(run_repeating=lambda fn, **_kw: calls_on.append(fn.__name__))
    register_jobs(SimpleNamespace(job_queue=job_queue_on), settings_on)
    assert "check_oauth_expiry_job" in calls_on


@pytest.mark.asyncio
async def test_user_media_dir_and_retry_invalid_key_message(tmp_path: Path) -> None:
    """Verify per-user media directory creation/cleanup and RetryQueue INVALID_API_KEY message."""
    cache_root = tmp_path / "media_cache"
    u1_dir = cache_root / "100"
    u2_dir = cache_root / "202"
    u1_dir.mkdir(parents=True, exist_ok=True)
    u2_dir.mkdir(parents=True, exist_ok=True)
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


@pytest.mark.asyncio
async def test_weekly_summary_terminal_outcomes_and_active_retry_dedup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """GoogleHealthAuthError, Forbidden, and retry on_terminal mark the week; active retry waits."""
    from telegram.error import Forbidden

    from app.google_health.client import GoogleHealthAuthError

    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
        database_path=tmp_path / "test.db",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    for uid, is_admin_u in ((100, True), (201, False), (202, False)):
        if is_admin_u:
            await db.ensure_admin_user(uid)
        else:
            tok, _ = await db.create_invite_token(created_by=100, label=f"u{uid}")
            await db.redeem_invite_token(tok, telegram_user_id=uid)
        await db.update_user_locale(
            uid, language_code="en-US", language_name="English", iana_timezone="UTC"
        )
        await db.update_user_weekly_summary(uid, enabled=True, day_of_week=0, hour=9, minute=0)
        await db.save_user_llm_config(uid, _llm_cfg())
        await db.save_oauth_tokens(
            uid, access_token=f"a{uid}", refresh_token=f"r{uid}", expires_in_seconds=3600, scope="s"
        )

    async def fake_range(scoped_gh, **_kw):
        if scoped_gh.telegram_user_id == 100:
            raise GoogleHealthAuthError("session_expired")
        return SimpleNamespace()

    async def fake_generate(deps, **_kw):
        if deps.telegram_user_id == 202:
            raise ModelUnavailableError("m", "503")
        return f"Summary {deps.telegram_user_id}"

    async def fake_send(**kwargs):
        if kwargs["chat_id"] == 201:
            raise Forbidden("bot was blocked by the user")
        return SimpleNamespace(message_id=10)

    monkeypatch.setattr("app.telegram.features.coach.get_health_range_summary", fake_range)
    monkeypatch.setattr("app.telegram.features.coach.generate_weekly_summary_text", fake_generate)

    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=fake_send),
        edit_message_text=AsyncMock(),
    )
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)
    rq = RetryQueueService(retry_delays=(60,))
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=job_queue,
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": gh_client,
            "i18n": i18n,
            "retry_queue": rq,
        },
    )

    due_utc = datetime(2026, 12, 7, 9, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)

    # 100 (auth error) and 201 (Forbidden) marked complete immediately
    assert (await db.get_user(100)).last_weekly_summary_key == "2026-W50"
    assert (await db.get_user(201)).last_weekly_summary_key == "2026-W50"
    # 202 (transient 503) stays unmarked while retry is active
    assert (await db.get_user(202)).last_weekly_summary_key is None
    assert rq.active_count_for_user(202) == 1

    # Cancelling the retry fires on_terminal -> marks week complete (no re-enqueue loop)
    task_id = next(iter(rq._tasks))  # noqa: SLF001
    assert await rq.cancel_task(task_id, 202)
    assert (await db.get_user(202)).last_weekly_summary_key == "2026-W50"


@pytest.mark.asyncio
async def test_cleanup_stale_media_job_protects_inflight_and_isolates_errors(
    tmp_path: Path,
) -> None:
    """cleanup_stale_media_job protects in-flight drafts, isolates errors, and purges TTL state."""
    from app.telegram.jobs import cleanup_stale_media_job
    from app.telegram.retry_queue import RetryTask, RetryTaskStatus
    from app.telegram.state import (
        IN_FLIGHT_DRAFT_IDS_KEY,
        WEEKLY_TIME_STATES_KEY,
    )

    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
        database_path=tmp_path / "test.db",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    draft = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        draft_json="{}",
        granularity_mode="separated",
        message_history_json=None,
        media_paths=[],
        ttl_minutes=-1,
    )

    rq = RetryQueueService(retry_delays=(10,), manual_ttl_hours=1)
    on_terminal = AsyncMock()
    old_time = datetime.now(UTC) - timedelta(hours=2)
    rq._tasks["t-exp"] = RetryTask(  # noqa: SLF001
        task_id="t-exp",
        telegram_user_id=100,
        chat_id=100,
        original_message_id=None,
        operation=None,
        task_label="weekly_summary",
        status=RetryTaskStatus.AWAITING_MANUAL,
        updated_at=old_time,
        status_message_id=99,
        on_terminal=on_terminal,
    )

    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=RuntimeError("boom")))
    i18n = I18nService(settings.i18n_locales_dir)
    bot_data = {
        "settings": settings,
        "db": db,
        "i18n": i18n,
        "retry_queue": rq,
        IN_FLIGHT_DRAFT_IDS_KEY: {draft.id},
        WEEKLY_TIME_STATES_KEY: {100: (datetime.now(UTC) - timedelta(minutes=15), 2)},
    }
    await cleanup_stale_media_job(SimpleNamespace(bot=bot, bot_data=bot_data))

    on_terminal.assert_awaited_once_with("expired")
    assert await db.get_meal_draft(draft.id) is not None
    assert 100 not in bot_data[WEEKLY_TIME_STATES_KEY]


@pytest.mark.asyncio
async def test_weekly_summary_queue_full_marks_week_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When retry_queue rejects a weekly summary as queue_full, the week is marked complete."""
    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
        database_path=tmp_path / "test.db",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    await db.update_user_weekly_summary(100, enabled=True, day_of_week=0, hour=9, minute=0)
    await db.save_user_llm_config(100, _llm_cfg())
    await db.save_oauth_tokens(
        100, access_token="a100", refresh_token="r100", expires_in_seconds=3600, scope="s"
    )

    bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)
    rq = RetryQueueService(max_pending_per_user=1, retry_delays=(60,))
    await rq.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=bot,
        job_queue=job_queue,
        i18n=i18n,
        telegram_user_id=100,
        chat_id=100,
        task_label="filler",
    )

    fetch_spy = AsyncMock(side_effect=ModelUnavailableError("m", "503"))
    monkeypatch.setattr("app.telegram.jobs.fetch_and_generate_weekly_summary", fetch_spy)

    ctx = SimpleNamespace(
        bot=bot,
        job_queue=job_queue,
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": gh_client,
            "i18n": i18n,
            "retry_queue": rq,
        },
    )
    due_utc = datetime(2026, 12, 7, 9, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)
    assert (await db.get_user(100)).last_weekly_summary_key == "2026-W50"

    fetch_spy.reset_mock()
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc + timedelta(minutes=1))
    fetch_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_weekly_summary_retry_refreshes_state_and_aborts_if_disabled_or_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Weekly summary retry re-checks DB state and skips LLM if disabled or LLM config deleted."""
    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
        database_path=tmp_path / "test.db",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    for uid, is_admin_u in ((100, True), (202, False)):
        if is_admin_u:
            await db.ensure_admin_user(uid)
        else:
            tok, _ = await db.create_invite_token(created_by=100, label=f"u{uid}")
            await db.redeem_invite_token(tok, telegram_user_id=uid)
        await db.update_user_locale(
            uid, language_code="en-US", language_name="English", iana_timezone="UTC"
        )
        await db.update_user_weekly_summary(uid, enabled=True, day_of_week=0, hour=9, minute=0)
        await db.save_user_llm_config(uid, _llm_cfg())
        await db.save_oauth_tokens(
            uid, access_token=f"a{uid}", refresh_token=f"r{uid}", expires_in_seconds=3600, scope="s"
        )

    fetch_spy = AsyncMock(side_effect=ModelUnavailableError("m", "503"))
    monkeypatch.setattr("app.telegram.jobs.fetch_and_generate_weekly_summary", fetch_spy)

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
        edit_message_text=AsyncMock(),
    )
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)
    rq = RetryQueueService(retry_delays=(60,))
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=job_queue,
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": gh_client,
            "i18n": i18n,
            "retry_queue": rq,
        },
    )

    due_utc = datetime(2026, 12, 7, 9, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)
    assert rq.active_count_for_user(100) == 1
    assert rq.active_count_for_user(202) == 1

    # Disable weekly summary for user 100 and delete /llm config for user 202
    await db.update_user_weekly_summary(100, enabled=False)
    await db.delete_user_llm_config(202)
    fetch_spy.reset_mock()

    task_100 = next(t.task_id for t in rq._tasks.values() if t.telegram_user_id == 100)  # noqa: SLF001
    task_202 = next(t.task_id for t in rq._tasks.values() if t.telegram_user_id == 202)  # noqa: SLF001
    await rq.execute_task(task_100, bot=bot, job_queue=job_queue, i18n=i18n)
    await rq.execute_task(task_202, bot=bot, job_queue=job_queue, i18n=i18n)

    fetch_spy.assert_not_awaited()
    assert (await db.get_user(100)).last_weekly_summary_key == "2026-W50"
    assert (await db.get_user(202)).last_weekly_summary_key == "2026-W50"
