from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from telegram.error import Forbidden, RetryAfter

from app.ai.errors import ModelUnavailableError
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService
from app.llm_types import AllowedProvider, UserLLMConfig
from app.telegram.jobs import check_oauth_expiry_job, register_jobs, weekly_summary_dispatcher_job
from app.telegram.retry import RetryQueueService
from tests.conftest import (
    RecordingBot,
    make_context,
    make_db,
    make_test_settings,
)


def _llm_cfg() -> UserLLMConfig:
    return UserLLMConfig(
        provider=AllowedProvider.GOOGLE,
        api_key="AIzaSyTestKey12345",
        default_model="google:gemini-2.5-flash",
        fast_model="google:gemini-2.5-flash",
        coach_model="google:gemini-2.5-flash",
    )


async def _seed_weekly_user(
    db: Database,
    uid: int,
    *,
    is_admin: bool = False,
    tz: str = "UTC",
    enabled: bool = True,
    day_of_week: int | None = 0,
    hour: int | None = 9,
    minute: int | None = 0,
    with_oauth: bool = True,
) -> None:
    if is_admin:
        await db.ensure_admin_user(uid)
    else:
        tok, _ = await db.create_invite_token(created_by=100, label=f"u{uid}")
        await db.redeem_invite_token(tok, telegram_user_id=uid, username=f"u{uid}")
    await db.update_user_locale(
        uid, language_code="en-US", language_name="English", iana_timezone=tz
    )
    await db.update_user_weekly_summary(
        uid, enabled=enabled, day_of_week=day_of_week, hour=hour, minute=minute
    )
    await db.save_user_llm_config(uid, _llm_cfg())
    if with_oauth:
        await db.save_oauth_tokens(
            uid,
            access_token=f"a{uid}",
            refresh_token=f"r{uid}",
            expires_in_seconds=3600,
            scope="s",
        )


def _weekly_settings(tmp_path: Path) -> Settings:
    return make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
    )


async def _seed_multiuser_weekly_env(
    tmp_path: Path, i18n: I18nService
) -> tuple[Settings, Database, RecordingBot, SimpleNamespace]:
    settings = _weekly_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None)
    await _seed_weekly_user(db, 100, is_admin=True, tz="America/Sao_Paulo")
    await _seed_weekly_user(db, 202, tz="Asia/Tokyo", hour=21)
    await _seed_weekly_user(db, 303, tz="America/Sao_Paulo", enabled=False)
    await _seed_weekly_user(db, 404, tz="America/Sao_Paulo", with_oauth=False)
    await _seed_weekly_user(
        db, 505, tz="America/Sao_Paulo", day_of_week=None, hour=None, minute=None
    )
    bot = RecordingBot()
    ctx = make_context(
        bot=bot, settings=settings, db=db, gh_client=GoogleHealthClient(settings, db), i18n=i18n
    )
    return settings, db, bot, ctx


@pytest.mark.asyncio
async def test_multiuser_weekly_dispatcher_isolates_failures_and_skips_ineligible(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify per-user timezones, disabled/missing-OAuth/incomplete skips, and error isolation."""
    _settings, db, bot, ctx = await _seed_multiuser_weekly_env(tmp_path, i18n)
    monkeypatch.setattr(
        "app.telegram.features.coach.get_health_range_summary",
        AsyncMock(return_value=SimpleNamespace()),
    )

    async def fake_generate(deps, **_kwargs) -> str:
        if deps.telegram_user_id == 100:
            raise RuntimeError("transient coach failure for 100")
        return f"Summary for {deps.telegram_user_id}"

    monkeypatch.setattr("app.telegram.features.coach.generate_weekly_summary_text", fake_generate)

    due_utc = datetime(2026, 12, 7, 12, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)
    sent_messages = [(m["chat_id"], m["text"]) for m in bot.sent_messages]

    assert (202, "📊 Weekly Coach Summary\n\nSummary for 202") in sent_messages
    assert any(cid == 100 and "Could not generate" in txt for cid, txt in sent_messages)
    assert all(cid not in (303, 404, 505) for cid, _ in sent_messages)
    assert (await db.get_user(100)).last_weekly_summary_key == "2026-W50"
    assert (await db.get_user(202)).last_weekly_summary_key == "2026-W50"


@pytest.mark.asyncio
async def test_multiuser_weekly_dispatcher_is_idempotent_within_same_week(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """A second weekly dispatcher tick in the same week does not resend to completed users."""
    _settings, _db, bot, ctx = await _seed_multiuser_weekly_env(tmp_path, i18n)
    monkeypatch.setattr(
        "app.telegram.features.coach.get_health_range_summary",
        AsyncMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setattr(
        "app.telegram.features.coach.generate_weekly_summary_text",
        AsyncMock(return_value="Summary"),
    )

    due_utc = datetime(2026, 12, 7, 12, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)
    bot.sent_messages.clear()
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc + timedelta(minutes=1))
    assert all(m["chat_id"] not in (100, 202) for m in bot.sent_messages)


@pytest.mark.asyncio
async def test_oauth_expiry_alert_flag_controls_registration_and_execution(
    tmp_path: Path,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Verify oauth_testing_expiry_alert=False skips job and registration."""
    settings_off = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
    )
    db = await make_db(tmp_path, admin_id=100, with_oauth=True)
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    async with db._connect() as conn:
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    await check_oauth_expiry_job(make_context(bot=bot, settings=settings_off, db=db, i18n=i18n))
    assert bot.sent_messages == []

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
async def test_retry_invalid_key_message(i18n: I18nService, bot: RecordingBot) -> None:
    """Verify RetryQueue notifies users with INVALID_API_KEY message."""
    rq = RetryQueueService(retry_delays=(10,))
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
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
    task_id = next(iter(rq._tasks))
    # Queued retry hits 401 INVALID_API_KEY -> notifies with llm.invalid_key_runtime
    await rq.execute_task(task_id, bot=bot, job_queue=job_queue, i18n=i18n)
    assert "rejected by the provider" in bot.edited_messages[-1]["text"]


@pytest.mark.asyncio
async def test_weekly_summary_marks_auth_and_forbidden_errors_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """GoogleHealthAuthError and Forbidden mark the weekly summary key complete immediately."""
    from app.google_health.scoped import GoogleHealthAuthError

    settings = _weekly_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None)
    await _seed_weekly_user(db, 100, is_admin=True)
    await _seed_weekly_user(db, 201)

    async def fake_range(scoped_gh, **_kw):
        if scoped_gh.telegram_user_id == 100:
            raise GoogleHealthAuthError("session_expired")
        return SimpleNamespace()

    async def fake_send(**kwargs):
        if kwargs["chat_id"] == 201:
            raise Forbidden("bot was blocked by the user")
        return SimpleNamespace(message_id=10)

    monkeypatch.setattr("app.telegram.features.coach.get_health_range_summary", fake_range)
    monkeypatch.setattr(
        "app.telegram.features.coach.generate_weekly_summary_text",
        AsyncMock(return_value="Summary 201"),
    )
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=fake_send), edit_message_text=AsyncMock()
    )
    ctx = make_context(
        bot=bot,
        job_queue=SimpleNamespace(
            run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
        ),
        settings=settings,
        db=db,
        gh_client=GoogleHealthClient(settings, db),
        i18n=i18n,
        retry_queue=RetryQueueService(retry_delays=(60,)),
    )
    await weekly_summary_dispatcher_job(ctx, now_utc=datetime(2026, 12, 7, 9, 5, tzinfo=UTC))
    assert (await db.get_user(100)).last_weekly_summary_key == "2026-W50"
    assert (await db.get_user(201)).last_weekly_summary_key == "2026-W50"


@pytest.mark.asyncio
async def test_weekly_summary_waits_for_active_retry_and_marks_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Transient 503 leaves week unmarked while retry is active; cancel fires on_terminal."""
    settings = _weekly_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None)
    await _seed_weekly_user(db, 100, is_admin=True, enabled=False)
    await _seed_weekly_user(db, 202)
    monkeypatch.setattr(
        "app.telegram.features.coach.get_health_range_summary",
        AsyncMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setattr(
        "app.telegram.features.coach.generate_weekly_summary_text",
        AsyncMock(side_effect=ModelUnavailableError("m", "503")),
    )
    rq = RetryQueueService(retry_delays=(60,))
    ctx = make_context(
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            edit_message_text=AsyncMock(),
        ),
        job_queue=SimpleNamespace(
            run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
        ),
        settings=settings,
        db=db,
        gh_client=GoogleHealthClient(settings, db),
        i18n=i18n,
        retry_queue=rq,
    )
    await weekly_summary_dispatcher_job(ctx, now_utc=datetime(2026, 12, 7, 9, 5, tzinfo=UTC))
    assert (await db.get_user(202)).last_weekly_summary_key is None
    assert rq.active_count_for_user(202) == 1

    task_id = next(iter(rq._tasks))
    assert await rq.cancel_task(task_id, 202)
    assert (await db.get_user(202)).last_weekly_summary_key == "2026-W50"


@pytest.mark.asyncio
async def test_periodic_cleanup_job_protects_inflight_and_isolates_errors(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """periodic_cleanup_job protects in-flight drafts, isolates errors, and purges TTL state."""
    from app.telegram.jobs import periodic_cleanup_job
    from app.telegram.retry import RetryTask, RetryTaskStatus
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
    )
    db = await make_db(tmp_path, admin_id=100)
    draft = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        draft_json="{}",
        granularity_mode="separated",
        message_history_json=None,
        ttl_minutes=-1,
    )

    rq = RetryQueueService(retry_delays=(10,), manual_ttl_hours=1)
    on_terminal = AsyncMock()
    old_time = datetime.now(UTC) - timedelta(hours=2)
    rq._tasks["t-exp"] = RetryTask(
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
    bot_data = {
        "settings": settings,
        "db": db,
        "i18n": i18n,
        "retry_queue": rq,
        IN_FLIGHT_DRAFT_IDS_KEY: {draft.id},
        WEEKLY_TIME_STATES_KEY: {100: (datetime.now(UTC) - timedelta(minutes=15), 2)},
    }
    await periodic_cleanup_job(make_context(bot=bot, bot_data=bot_data))

    on_terminal.assert_awaited_once_with("expired")
    assert await db.get_meal_draft(draft.id) is not None
    assert 100 not in bot_data[WEEKLY_TIME_STATES_KEY]


@pytest.mark.asyncio
async def test_weekly_summary_queue_full_marks_week_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """When retry_queue rejects a weekly summary as queue_full, the week is marked complete."""
    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
    )
    db = await make_db(tmp_path, admin_id=100, with_oauth=True)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    await db.update_user_weekly_summary(100, enabled=True, day_of_week=0, hour=9, minute=0)
    await db.save_user_llm_config(100, _llm_cfg())

    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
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

    ctx = make_context(
        bot=bot,
        job_queue=job_queue,
        settings=settings,
        db=db,
        gh_client=gh_client,
        i18n=i18n,
        retry_queue=rq,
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
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Weekly summary retry re-checks DB state and skips LLM if disabled or LLM config deleted."""
    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
        oauth_testing_expiry_alert=False,
    )
    db = await make_db(tmp_path, admin_id=None)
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

    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    gh_client = GoogleHealthClient(settings, db)
    rq = RetryQueueService(retry_delays=(60,))
    ctx = make_context(
        bot=bot,
        job_queue=job_queue,
        settings=settings,
        db=db,
        gh_client=gh_client,
        i18n=i18n,
        retry_queue=rq,
    )

    due_utc = datetime(2026, 12, 7, 9, 5, tzinfo=UTC)
    await weekly_summary_dispatcher_job(ctx, now_utc=due_utc)
    assert rq.active_count_for_user(100) == 1
    assert rq.active_count_for_user(202) == 1

    # Disable weekly summary for user 100 and delete /llm config for user 202
    await db.update_user_weekly_summary(100, enabled=False)
    await db.delete_user_llm_config(202)
    fetch_spy.reset_mock()

    task_100 = next(t.task_id for t in rq._tasks.values() if t.telegram_user_id == 100)
    task_202 = next(t.task_id for t in rq._tasks.values() if t.telegram_user_id == 202)
    await rq.execute_task(task_100, bot=bot, job_queue=job_queue, i18n=i18n)
    await rq.execute_task(task_202, bot=bot, job_queue=job_queue, i18n=i18n)

    fetch_spy.assert_not_awaited()
    assert (await db.get_user(100)).last_weekly_summary_key == "2026-W50"
    assert (await db.get_user(202)).last_weekly_summary_key == "2026-W50"


@pytest.mark.asyncio
async def test_oauth_expiry_alert_fires_on_day_6_once(tmp_path: Path, i18n: I18nService) -> None:
    db = await make_db(tmp_path, admin_id=777)
    await db.save_oauth_tokens(
        777,
        access_token="acc",
        refresh_token="ref",
        expires_in_seconds=3600,
        scope="scope1",
    )

    # Backdate refresh_issued_at to 6 days ago
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    async with db._connect() as conn:
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=777,
        google_client_id="client-id",
        oauth_testing_expiry_alert=True,
    )
    bot_mock = SimpleNamespace(send_message=AsyncMock())
    ctx = make_context(bot=bot_mock, settings=settings, db=db, i18n=i18n)

    await check_oauth_expiry_job(ctx)
    assert bot_mock.send_message.await_count == 1

    # Second run must not resend the same alert in the same cycle
    await check_oauth_expiry_job(ctx)
    assert bot_mock.send_message.await_count == 1


@pytest.mark.asyncio
async def test_oauth_expiry_alert_24h_ttl_forbidden_and_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """check_oauth_expiry_job uses 24h TTL, marks Forbidden sent, and continues after RetryAfter."""
    db = await make_db(tmp_path, admin_id=777)
    t1, _ = await db.create_invite_token(created_by=777, label="u2")
    await db.redeem_invite_token(t1, telegram_user_id=778)
    t2, _ = await db.create_invite_token(created_by=777, label="u3")
    await db.redeem_invite_token(t2, telegram_user_id=779)
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    for uid in (777, 778, 779):
        await db.save_oauth_tokens(
            uid,
            access_token=f"a{uid}",
            refresh_token=f"r{uid}",
            expires_in_seconds=3600,
            scope="scope1",
        )
    async with db._connect() as conn:
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    observed_ttls: list[int] = []
    orig_save_state = db.save_oauth_state

    async def spy_save_state(state: str, uid: int, ttl_minutes: int = 15) -> None:
        observed_ttls.append(ttl_minutes)
        await orig_save_state(state, uid, ttl_minutes=ttl_minutes)

    monkeypatch.setattr(db, "save_oauth_state", spy_save_state)
    monkeypatch.setattr("app.telegram.jobs.asyncio.sleep", AsyncMock())

    async def fake_send(**kwargs):
        cid = kwargs["chat_id"]
        if cid == 777:
            raise Forbidden("blocked")
        if cid == 778:
            raise RetryAfter(1)
        return SimpleNamespace(message_id=1)

    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=777,
        google_client_id="client-id",
        oauth_testing_expiry_alert=True,
    )
    bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send))
    ctx = make_context(bot=bot_mock, settings=settings, db=db, i18n=i18n)

    await check_oauth_expiry_job(ctx)

    assert observed_ttls == [24 * 60, 24 * 60, 24 * 60]
    assert (await db.get_oauth_tokens(777)).expiry_alert_sent is True
    assert (await db.get_oauth_tokens(778)).expiry_alert_sent is False
    assert (await db.get_oauth_tokens(779)).expiry_alert_sent is True


@pytest.mark.asyncio
async def test_weekly_summary_retry_auth_and_forbidden_show_aborted_notice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Retried weekly summaries aborting on auth error or Forbidden show already_finished."""
    from app.google_health.scoped import GoogleHealthAuthError

    settings = _weekly_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None)
    await _seed_weekly_user(db, 100, is_admin=True)
    await _seed_weekly_user(db, 202)

    attempts: dict[int, int] = {100: 0, 202: 0}

    async def fake_fetch(*, user, **_kw):
        attempts[user.telegram_user_id] += 1
        if attempts[user.telegram_user_id] == 1:
            raise ModelUnavailableError("m", "503")
        if user.telegram_user_id == 100:
            return None, GoogleHealthAuthError("session_expired")
        return "Summary 202", None

    edits_by_chat: dict[int, list[str]] = {100: [], 202: []}
    msg_seq = 0

    async def fake_send(**kwargs):
        nonlocal msg_seq
        if kwargs["chat_id"] == 202 and "Summary 202" in kwargs["text"]:
            raise Forbidden("bot was blocked by the user")
        msg_seq += 1
        return SimpleNamespace(message_id=msg_seq)

    async def fake_edit(**kwargs):
        edits_by_chat.setdefault(kwargs["chat_id"], []).append(kwargs["text"])

    monkeypatch.setattr("app.telegram.jobs.fetch_and_generate_weekly_summary", fake_fetch)
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    bot_mock = SimpleNamespace(
        send_message=AsyncMock(side_effect=fake_send),
        edit_message_text=AsyncMock(side_effect=fake_edit),
    )
    rq = RetryQueueService(retry_delays=(60,))
    ctx = make_context(
        bot=bot_mock,
        job_queue=job_queue,
        settings=settings,
        db=db,
        gh_client=GoogleHealthClient(settings, db),
        i18n=i18n,
        retry_queue=rq,
    )
    await weekly_summary_dispatcher_job(ctx, now_utc=datetime(2026, 12, 7, 9, 5, tzinfo=UTC))
    for uid in (100, 202):
        task_id = next(t.task_id for t in rq._tasks.values() if t.telegram_user_id == uid)
        await rq.execute_task(task_id, bot=bot_mock, job_queue=job_queue, i18n=i18n)
        assert (await db.get_user(uid)).last_weekly_summary_key == "2026-W50"
        assert edits_by_chat[uid][-1] == i18n.msg("ai_retry.already_finished")


@pytest.mark.asyncio
async def test_cmd_summary_retry_auth_error_shows_aborted_notice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Retried /summary returning GoogleHealthAuthError shows already_finished instead of resolved."""
    from app.google_health.scoped import GoogleHealthAuthError
    from app.telegram.features.coach import cmd_summary
    from tests.conftest import make_update

    settings = _weekly_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None)
    await _seed_weekly_user(db, 100, is_admin=True)
    calls = 0

    async def fake_fetch(**_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ModelUnavailableError("m", "503")
        return None, GoogleHealthAuthError("session_expired")

    monkeypatch.setattr("app.telegram.features.coach.fetch_and_generate_weekly_summary", fake_fetch)
    job_queue = SimpleNamespace(
        run_once=lambda *a, **kw: SimpleNamespace(schedule_removal=lambda: None)
    )
    rq = RetryQueueService(retry_delays=(60,))
    ctx = make_context(
        bot=bot,
        job_queue=job_queue,
        settings=settings,
        db=db,
        gh_client=GoogleHealthClient(settings, db),
        i18n=i18n,
        retry_queue=rq,
    )
    await cmd_summary(make_update(user_id=100), ctx)
    task_id = next(iter(rq._tasks))
    await rq.execute_task(task_id, bot=bot, job_queue=job_queue, i18n=i18n)
    assert any(i18n.msg("auth_errors.session_expired") in str(m["text"]) for m in bot.sent_messages)
    assert bot.edited_messages[-1]["text"] == i18n.msg("ai_retry.already_finished")
