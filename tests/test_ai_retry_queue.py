from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import (
    FallbackExceptionGroup,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelHTTPError,
    ModelNotFoundError,
    ModelOverloadedError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
    UserError,
)
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel

from app.ai.errors import AIErrorAction, AIErrorKind, classify_ai_error, format_delay_label
from app.ai.factory import _should_fallback_on_exception
from app.ai.models import IntentKind, IntentRoute, MealAnalysisResult
from app.barcode import BarcodeLookupResult, BarcodeLookupStatus, BarcodeProduct
from app.db import Database
from app.google_health.models import WeeklyHealthSummary
from app.i18n._common import (
    contains_telegram_html as _contains_telegram_html,
)
from app.i18n._common import (
    is_valid_telegram_html as _is_valid_telegram_html,
)
from app.i18n.service import TEMPLATES_DIR, I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.coach import cmd_summary
from app.telegram.features.meals import handle_photo
from app.telegram.handlers import handle_text
from app.telegram.jobs import periodic_cleanup_job, weekly_summary_dispatcher_job
from app.telegram.retry import RetryQueueService, RetryTaskStatus
from tests.conftest import (
    TEST_FERNET_KEY,
    TEST_LLM_CONFIG,
    make_test_settings,
)
from tests.conftest import make_sample_meal as _sample_meal
from tests.conftest import make_test_jpeg_bytes as _make_jpeg_bytes


class FakeJob:
    def __init__(self, callback: Any, when: float, name: str) -> None:
        self.callback = callback
        self.when = when
        self.name = name
        self.removed = False

    def schedule_removal(self) -> None:
        self.removed = True


class FakeJobQueue:
    def __init__(self) -> None:
        self.jobs: list[FakeJob] = []

    def run_once(self, callback: Any, *, when: float, name: str) -> FakeJob:
        job = FakeJob(callback=callback, when=when, name=name)
        self.jobs.append(job)
        return job


class FakeBot:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[dict[str, Any]] = []
        self.chat_actions: list[dict[str, Any]] = []
        self._next_id = 1000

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


@pytest.fixture
async def env_bundle(tmp_path: Path):
    settings = make_test_settings(
        tmp_path,
        telegram_bot_token="123:test",
        admin_telegram_user_id=555,
        database_path=tmp_path / "test.db",
        i18n_locales_dir=tmp_path / "i18n" / "locales",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(555)
    await db.save_user_llm_config(555, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)
    bot, job_queue, gh_client = FakeBot(), FakeJobQueue(), SimpleNamespace()
    retry_queue = RetryQueueService(rng=random.Random(42))
    bot_data = {
        "settings": settings,
        "db": db,
        "i18n": i18n,
        "gh_client": gh_client,
        "retry_queue": retry_queue,
    }
    ctx = SimpleNamespace(bot_data=bot_data, bot=bot, job_queue=job_queue, args=[])
    return SimpleNamespace(
        settings=settings,
        db=db,
        i18n=i18n,
        bot=bot,
        job_queue=job_queue,
        gh_client=gh_client,
        retry_queue=retry_queue,
        ctx=ctx,
    )


def _text_update(text: str, user_id: int = 555, message_id: int = 10) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id),
        message=SimpleNamespace(
            text=text,
            message_id=message_id,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(),
        ),
    )


def test_classify_ai_error_and_delay_labels() -> None:
    """Verify transient, manual-quota, permanent, and mixed FallbackExceptionGroup classification."""
    assert (
        classify_ai_error(ModelUnavailableError("gemini-3.8-flash", "503")).kind
        == AIErrorKind.HIGH_DEMAND
    )
    assert classify_ai_error(ModelOverloadedError("m", "503")).kind == AIErrorKind.HIGH_DEMAND
    assert classify_ai_error(ModelRateLimitError("m", "429")).kind == AIErrorKind.RATE_LIMIT
    assert classify_ai_error(ModelServerError("m", "500")).kind == AIErrorKind.SERVER_ERROR
    assert classify_ai_error(ModelConnectionError("m", "conn")).kind == AIErrorKind.CONNECTION
    assert classify_ai_error(ModelTimeoutError("m", "timeout")).kind == AIErrorKind.CONNECTION
    assert (
        classify_ai_error(ModelQuotaExceededError("m", "quota")).action
        == AIErrorAction.MANUAL_RETRY
    )

    assert classify_ai_error(ModelHTTPError(503, "m")).action == AIErrorAction.AUTO_RETRY
    assert classify_ai_error(ModelHTTPError(429, "m")).kind == AIErrorKind.RATE_LIMIT
    assert classify_ai_error(ModelHTTPError(502, "m")).kind == AIErrorKind.SERVER_ERROR
    assert classify_ai_error(ModelHTTPError(408, "m")).kind == AIErrorKind.CONNECTION
    assert classify_ai_error(ModelHTTPError(401, "m")).action == AIErrorAction.NONE
    assert classify_ai_error(ModelAuthenticationError("m", "401")).action == AIErrorAction.NONE
    assert classify_ai_error(ModelNotFoundError("m", "404")).action == AIErrorAction.NONE

    mixed_auto = FallbackExceptionGroup(
        "x", [ModelQuotaExceededError("m1", "q"), ModelUnavailableError("m2", "503")]
    )
    assert classify_ai_error(mixed_auto).action == AIErrorAction.AUTO_RETRY
    assert (
        "m1=" in classify_ai_error(mixed_auto).log_summary
        and "m2=" in classify_ai_error(mixed_auto).log_summary
    )

    mixed_manual = FallbackExceptionGroup(
        "x", [ModelQuotaExceededError("m1", "q"), ModelNotFoundError("m2", "404")]
    )
    assert classify_ai_error(mixed_manual).action == AIErrorAction.MANUAL_RETRY

    mixed_perm = FallbackExceptionGroup(
        "x", [ModelAuthenticationError("m1", "401"), ModelNotFoundError("m2", "404")]
    )
    assert classify_ai_error(mixed_perm).action == AIErrorAction.NONE

    assert (format_delay_label(45), format_delay_label(120), format_delay_label(3600)) == (
        "45s",
        "2 min",
        "1h",
    )


@pytest.mark.asyncio
async def test_text_auto_retry_backoff_no_spam_and_resolved_reply(
    monkeypatch: pytest.MonkeyPatch,
    env_bundle: SimpleNamespace,
) -> None:
    """503 schedules progressive backoff without intermediate spam and replies to original message on recovery."""
    monkeypatch.setattr(
        "app.telegram.features.meals.classify_intent",
        AsyncMock(
            side_effect=[
                ModelUnavailableError("gemini-3.5-flash-lite", "503"),
                ModelUnavailableError("gemini-3.5-flash-lite", "503"),
                IntentRoute(intent=IntentKind.COACH_CHAT),
            ]
        ),
    )
    monkeypatch.setattr(
        "app.telegram.features.meals.run_coach_chat", AsyncMock(return_value="Drink more water!")
    )

    await handle_text(_text_update("How much water?", message_id=77), env_bundle.ctx)
    assert len(env_bundle.bot.sent_messages) == 1
    bubble = env_bundle.bot.sent_messages[0]
    assert bubble["reply_to_message_id"] == 77
    assert bubble["disable_notification"] is True
    assert len(env_bundle.bot.edited_messages) == 1
    assert env_bundle.bot.edited_messages[0]["message_id"] == bubble["message_id"]
    assert env_bundle.bot.edited_messages[0]["reply_markup"] is not None
    assert 108.0 <= env_bundle.job_queue.jobs[0].when <= 132.0

    # Attempt 1 fails with 503 -> live retrying_attempt + rescheduled card (~300s +/- 10%), ZERO extra messages
    await env_bundle.job_queue.jobs[0].callback(env_bundle.ctx)
    assert len(env_bundle.bot.sent_messages) == 1
    assert len(env_bundle.bot.chat_actions) >= 1
    assert env_bundle.bot.edited_messages[1]["text"] == env_bundle.i18n.msg(
        "ai_retry.retrying_attempt", attempt=1, max_attempts=5
    )
    assert env_bundle.bot.edited_messages[1]["reply_markup"] is None
    assert "5 min" in env_bundle.bot.edited_messages[2]["text"]
    assert env_bundle.bot.edited_messages[2]["reply_markup"] is not None
    assert 270.0 <= env_bundle.job_queue.jobs[1].when <= 330.0

    # Attempt 2 succeeds -> replies to original_message_id=77 and edits alert to resolved
    await env_bundle.job_queue.jobs[1].callback(env_bundle.ctx)
    assert env_bundle.bot.sent_messages[1]["text"] == "Drink more water!"
    assert env_bundle.bot.sent_messages[1]["reply_to_message_id"] == 77
    assert env_bundle.bot.edited_messages[-1]["text"] == env_bundle.i18n.msg("ai_retry.resolved")
    assert env_bundle.bot.edited_messages[-1]["reply_markup"] is None
    assert env_bundle.retry_queue.active_count_global() == 0


@pytest.mark.asyncio
async def test_two_step_resolved_intent_and_original_timestamp_preserved(
    monkeypatch: pytest.MonkeyPatch,
    env_bundle: SimpleNamespace,
) -> None:
    """Step-1 classify_intent is skipped on retry and original now_local timestamp is preserved."""
    router_spy = AsyncMock(return_value=IntentRoute(intent=IntentKind.LOG_ENTRY))
    captured_times: list[datetime] = []

    async def fake_analyze(*args: Any, **kwargs: Any) -> tuple[MealAnalysisResult, str]:
        captured_times.append(kwargs["now_local"])
        if len(captured_times) == 1:
            raise ModelUnavailableError("m", "503")
        return _sample_meal("Oatmeal"), "[]"

    monkeypatch.setattr("app.telegram.features.meals.classify_intent", router_spy)
    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", fake_analyze)

    await handle_text(_text_update("I ate oatmeal", message_id=88), env_bundle.ctx)
    await env_bundle.job_queue.jobs[0].callback(env_bundle.ctx)

    router_spy.assert_awaited_once()
    assert len(captured_times) == 2
    assert captured_times[0] == captured_times[1]
    assert await env_bundle.db.get_active_meal_draft(555) is not None


@pytest.mark.asyncio
async def test_photo_expire_previous_false_and_barcode_scaling_retry(
    monkeypatch: pytest.MonkeyPatch,
    env_bundle: SimpleNamespace,
) -> None:
    """Photo retry avoids disk leaks on 503, keeps newer drafts active, and /barcode retries scaling directly."""
    jpeg_bytes = _make_jpeg_bytes()
    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(jpeg_bytes)))
    analyze_mock = AsyncMock(
        side_effect=[
            ModelUnavailableError("m", "503"),
            (_sample_meal("Recovered Lunch"), "[]"),
            ModelUnavailableError("m", "503"),
            (_sample_meal("Scaled Yogurt"), "[]"),
        ]
    )
    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", analyze_mock)

    photo_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        effective_chat=SimpleNamespace(id=555),
        message=SimpleNamespace(
            photo=[SimpleNamespace(get_file=AsyncMock(return_value=tg_file))],
            caption="Lunch plate",
            message_id=91,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(),
        ),
    )
    await handle_photo(photo_update, env_bundle.ctx)

    newer_draft = await env_bundle.db.create_meal_draft(
        telegram_user_id=555,
        chat_id=555,
        granularity_mode="separated",
        draft_json=_sample_meal("Snack").model_dump_json(),
        message_history_json="[]",
    )
    await env_bundle.job_queue.jobs[0].callback(env_bundle.ctx)
    refreshed = await env_bundle.db.get_meal_draft(newer_draft.id)
    assert refreshed is not None and refreshed.status == "active"
    recovered_draft = await env_bundle.db.get_active_meal_draft(555)
    assert recovered_draft is not None

    off_spy = AsyncMock(
        return_value=BarcodeLookupResult(
            status=BarcodeLookupStatus.FOUND,
            barcode="7891000100103",
            product_url="https://world.openfoodfacts.org/product/7891000100103",
            product=BarcodeProduct(
                barcode="7891000100103",
                product_name="Yogurt",
                kcal_100=60.0,
                protein_100=4.0,
                carbs_100=5.0,
                fat_100=2.5,
                source_url="https://world.openfoodfacts.org/product/7891000100103",
            ),
        )
    )
    monkeypatch.setattr(
        "app.telegram.features.meals.decode_barcode_async", AsyncMock(return_value="7891000100103")
    )
    monkeypatch.setattr("app.telegram.features.meals.fetch_openfoodfacts_product", off_spy)

    barcode_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        effective_chat=SimpleNamespace(id=555),
        message=SimpleNamespace(
            photo=[SimpleNamespace(get_file=AsyncMock(return_value=tg_file))],
            caption="/barcode half pot",
            message_id=95,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(),
        ),
    )
    await handle_photo(barcode_update, env_bundle.ctx)
    await env_bundle.job_queue.jobs[1].callback(env_bundle.ctx)
    assert off_spy.await_count == 1


@pytest.mark.asyncio
async def test_refine_draft_protection_and_inactive_draft_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    env_bundle: SimpleNamespace,
) -> None:
    """Active drafts with queued refinements resist TTL expiration; cancelled drafts close cleanly."""
    draft = await env_bundle.db.create_meal_draft(
        telegram_user_id=555,
        chat_id=555,
        granularity_mode="separated",
        draft_json=_sample_meal("Initial").model_dump_json(),
        message_history_json="[]",
        ttl_minutes=30,
    )
    monkeypatch.setattr(
        "app.telegram.features.meals.refine_meal",
        AsyncMock(side_effect=ModelUnavailableError("m", "503")),
    )
    await handle_text(_text_update("only ate half", message_id=101), env_bundle.ctx)

    await env_bundle.db.update_meal_draft(draft.id, ttl_minutes=-1)
    await periodic_cleanup_job(env_bundle.ctx)
    still_active = await env_bundle.db.get_meal_draft(draft.id)
    assert still_active is not None and still_active.status == "active"

    await env_bundle.db.delete_meal_draft(draft.id)
    await env_bundle.job_queue.jobs[0].callback(env_bundle.ctx)
    assert env_bundle.bot.edited_messages[-1]["text"] == env_bundle.i18n.msg(
        "ai_retry.draft_no_longer_active"
    )


@pytest.mark.asyncio
async def test_quota_manual_retry_callback_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
    env_bundle: SimpleNamespace,
) -> None:
    """Quota error enters awaiting_manual; retry_now re-enters auto-retry on 503; exhaustion pauses to manual."""
    classify_mock = AsyncMock(
        side_effect=[
            ModelQuotaExceededError("m", "quota"),
            *[ModelUnavailableError("m", "503")] * 6,
        ]
    )
    monkeypatch.setattr("app.telegram.features.meals.classify_intent", classify_mock)

    await handle_text(_text_update("Analyze my sleep", message_id=201), env_bundle.ctx)
    assert len(env_bundle.job_queue.jobs) == 0
    retry_cb = env_bundle.bot.edited_messages[0]["reply_markup"].inline_keyboard[0][0].callback_data
    task_id = retry_cb.split(":", 1)[1]
    task = env_bundle.retry_queue.get_task(task_id)
    assert task is not None and task.status == RetryTaskStatus.AWAITING_MANUAL

    cb_query = SimpleNamespace(
        data=retry_cb,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(callback_query=cb_query, effective_user=SimpleNamespace(id=555)),
        env_bundle.ctx,
    )
    assert task.status == RetryTaskStatus.PENDING

    for _ in range(5):
        if task.status != RetryTaskStatus.PENDING:
            break
        await env_bundle.job_queue.jobs[-1].callback(env_bundle.ctx)
    assert task.status == RetryTaskStatus.AWAITING_MANUAL

    cancel_q = SimpleNamespace(
        data=f"cancel_retry:{task_id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(callback_query=cancel_q, effective_user=SimpleNamespace(id=555)),
        env_bundle.ctx,
    )
    cancel_q.edit_message_text.assert_awaited_once_with(
        text=env_bundle.i18n.msg("ai_retry.cancelled")
    )
    assert env_bundle.retry_queue.get_task(task_id) is None


@pytest.mark.asyncio
async def test_multi_user_limits_deduplication_ttl_and_cancel_all(
    monkeypatch: pytest.MonkeyPatch,
    env_bundle: SimpleNamespace,
) -> None:
    """Verify per-user command deduplication, cap eviction, 24h TTL purge, and cancel_all_for_user."""
    sample_weekly = WeeklyHealthSummary(start_date=date(2026, 12, 1), end_date=date(2026, 12, 7))
    monkeypatch.setattr(
        "app.telegram.features.coach.get_health_range_summary",
        AsyncMock(return_value=sample_weekly),
    )
    monkeypatch.setattr(
        "app.telegram.features.coach.get_health_range_summary",
        AsyncMock(return_value=sample_weekly),
    )
    monkeypatch.setattr(
        "app.telegram.features.coach.generate_weekly_summary_text",
        AsyncMock(side_effect=ModelUnavailableError("m", "503")),
    )
    monkeypatch.setattr(
        "app.telegram.features.coach.generate_weekly_summary_text",
        AsyncMock(side_effect=ModelUnavailableError("m", "503")),
    )

    await cmd_summary(_text_update("/summary", message_id=1), env_bundle.ctx)
    await cmd_summary(_text_update("/summary", message_id=2), env_bundle.ctx)
    assert env_bundle.retry_queue.active_count_for_user(555) == 1
    assert env_bundle.bot.edited_messages[-1]["text"] == env_bundle.i18n.msg(
        "ai_retry.already_queued"
    )

    await env_bundle.db.update_user_locale(
        555, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    await env_bundle.db.save_oauth_tokens(
        555,
        access_token="acc-555",
        refresh_token="ref-555",
        expires_in_seconds=3600,
        scope="scope1",
    )
    await env_bundle.db.update_user_weekly_summary(
        555, enabled=True, day_of_week=6, hour=20, minute=0
    )
    await weekly_summary_dispatcher_job(
        env_bundle.ctx,
        now_utc=datetime(2026, 12, 6, 20, 5, tzinfo=UTC),
    )
    await env_bundle.retry_queue.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="extra_auto",
    )

    for idx in range(2):
        await env_bundle.retry_queue.run_with_retry(
            operation=AsyncMock(side_effect=ModelQuotaExceededError("m", "quota")),
            bot=env_bundle.bot,
            job_queue=env_bundle.job_queue,
            i18n=env_bundle.i18n,
            telegram_user_id=555,
            chat_id=555,
            task_label=f"manual_{idx}",
        )
    assert env_bundle.retry_queue.active_count_for_user(555) == 5

    # 6th task evicts oldest AWAITING_MANUAL rather than rejecting
    await env_bundle.retry_queue.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="text_6",
    )
    assert env_bundle.retry_queue.active_count_for_user(555) == 5

    manual_tasks = [
        t
        for t in env_bundle.retry_queue._tasks.values()
        if t.status == RetryTaskStatus.AWAITING_MANUAL
    ]
    assert len(manual_tasks) == 1
    manual_tasks[0].updated_at = datetime.now(UTC) - timedelta(hours=25)
    assert len(env_bundle.retry_queue.purge_expired_manual_tasks()) == 1

    await env_bundle.retry_queue.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=777,
        chat_id=777,
        task_label="other_user",
    )
    assert env_bundle.retry_queue.cancel_all_for_user(555) == 4
    assert env_bundle.retry_queue.active_count_for_user(555) == 0
    assert env_bundle.retry_queue.active_count_for_user(777) == 1


def test_i18n_ai_retry_templates_valid_html() -> None:
    """All new ai_retry.* and progress.* templates must pass Telegram HTML validation."""
    messages = json.loads((TEMPLATES_DIR / "messages.json").read_text(encoding="utf-8"))
    buttons = json.loads((TEMPLATES_DIR / "buttons.json").read_text(encoding="utf-8"))
    assert "retry_now" in buttons and "cancel_retry" in buttons

    retry_keys = [k for k in messages if k.startswith(("ai_retry.", "progress."))]
    assert len(retry_keys) >= 16
    for key in retry_keys:
        val = messages[key]
        assert isinstance(val, str) and val.strip()
        if _contains_telegram_html(val):
            assert _is_valid_telegram_html(val), f"Invalid Telegram HTML in {key}"


@pytest.mark.asyncio
async def test_queue_full_replaces_progress_bubble_and_cancel_in_flight_does_not_reschedule(
    env_bundle: SimpleNamespace,
) -> None:
    """queue_full must edit the handed-off progress bubble without leaving orphans, and in-flight cancel must not reschedule."""
    from app.telegram.progress import ProgressTracker

    for idx in range(env_bundle.retry_queue.max_pending_per_user):
        await env_bundle.retry_queue.run_with_retry(
            operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
            bot=env_bundle.bot,
            job_queue=env_bundle.job_queue,
            i18n=env_bundle.i18n,
            telegram_user_id=555,
            chat_id=555,
            task_label=f"fill_{idx}",
        )

    sent_before = len(env_bundle.bot.sent_messages)
    async with ProgressTracker(
        env_bundle.bot,
        555,
        initial_text=env_bundle.i18n.msg("progress.processing"),
        slow_delay=0,
    ) as progress:
        await env_bundle.retry_queue.run_with_retry(
            operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
            bot=env_bundle.bot,
            job_queue=env_bundle.job_queue,
            i18n=env_bundle.i18n,
            telegram_user_id=555,
            chat_id=555,
            task_label="overflow",
            progress=progress,
        )
    # 1 progress bubble sent, then edited in-place to queue_full (never deleted as orphan)
    assert len(env_bundle.bot.sent_messages) == sent_before + 1
    assert env_bundle.bot.edited_messages[-1]["text"] == env_bundle.i18n.msg("ai_retry.queue_full")
    assert env_bundle.bot.deleted_messages == []

    # Cancel in-flight task during execution must not overwrite ai_retry.cancelled
    first_task = next(iter(env_bundle.retry_queue._tasks.values()))
    task_id = first_task.task_id

    async def cancel_mid_flight(_is_retry: bool) -> None:
        await env_bundle.retry_queue.cancel_task(task_id, 555)
        raise ModelUnavailableError("m", "503")

    first_task.operation = cancel_mid_flight
    edits_before = len(env_bundle.bot.edited_messages)
    await env_bundle.retry_queue.execute_task(
        task_id,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        manual_trigger=False,
    )
    # Only the initial retrying_attempt edit occurred; _handle_retry_exception was skipped
    assert len(env_bundle.bot.edited_messages) == edits_before + 1
    assert env_bundle.retry_queue.get_task(task_id) is None


@pytest.mark.asyncio
async def test_fallback_model_continues_on_unsupported_media_and_preserves_503() -> None:
    """FallbackModel must continue past NotImplementedError/UserError audio rejections and preserve 503."""
    assert _should_fallback_on_exception(ModelUnavailableError("m", "503")) is True
    assert _should_fallback_on_exception(NotImplementedError("Only images are supported")) is True
    assert _should_fallback_on_exception(UserError("Unsupported audio format: audio/ogg")) is True
    assert (
        _should_fallback_on_exception(RuntimeError("Unsupported binary content media type")) is True
    )
    assert _should_fallback_on_exception(RuntimeError("database locked")) is False
    assert _should_fallback_on_exception(ValueError("bad value")) is False

    def fail_503(_messages: Any, _info: Any) -> Any:
        raise ModelUnavailableError("google:gemini-3.8-flash", "503 unavailable")

    def fail_audio(_messages: Any, _info: Any) -> Any:
        raise NotImplementedError(
            "Only images are supported for BinaryContent in Groq user prompts"
        )

    fb = FallbackModel(
        FunctionModel(fail_503),
        FunctionModel(fail_audio),
        fallback_on=_should_fallback_on_exception,
    )
    from pydantic_ai import Agent

    agent = Agent(model=fb)
    with pytest.raises(FallbackExceptionGroup) as exc_info:
        await agent.run("audio test")

    classification = classify_ai_error(exc_info.value)
    assert classification.action == AIErrorAction.AUTO_RETRY
    assert classification.kind == AIErrorKind.HIGH_DEMAND


@pytest.mark.asyncio
async def test_retry_now_blocks_idor_and_ignores_in_progress_double_tap(
    env_bundle: Any,
) -> None:
    """retry_now must block cross-user execution (IDOR) and not clobber an active PROCESSING card."""
    raw_token, _ = await env_bundle.db.create_invite_token(created_by=555, label="Other")
    await env_bundle.db.redeem_invite_token(
        raw_token,
        telegram_user_id=999,
        username="other",
        display_name="Other",
        max_users=10,
    )
    user_i18n = env_bundle.i18n.for_user("en-US", iana_timezone="UTC")

    async def fail_quota(_is_retry: bool) -> str:
        raise ModelQuotaExceededError("m", "quota exhausted")

    succeeded = await env_bundle.retry_queue.run_with_retry(
        operation=fail_quota,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=user_i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="meal_text",
    )
    assert succeeded is False
    task_id = next(iter(env_bundle.retry_queue._tasks))
    ctx = env_bundle.ctx

    # 1. IDOR: user 999 cannot trigger user 555's task
    attacker_edit = AsyncMock()
    attacker_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=999),
        callback_query=SimpleNamespace(
            data=f"retry_now:{task_id}",
            answer=AsyncMock(),
            edit_message_text=attacker_edit,
        ),
    )
    await handle_callback_query(attacker_update, ctx)
    attacker_edit.assert_not_awaited()
    assert env_bundle.retry_queue.get_task(task_id).status == RetryTaskStatus.AWAITING_MANUAL

    # 2. Double-tap while PROCESSING does not overwrite active status card
    task = env_bundle.retry_queue.get_task(task_id)
    task.status = RetryTaskStatus.PROCESSING
    owner_edit = AsyncMock()
    owner_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        callback_query=SimpleNamespace(
            data=f"retry_now:{task_id}",
            answer=AsyncMock(),
            edit_message_text=owner_edit,
        ),
    )
    await handle_callback_query(owner_update, ctx)
    owner_edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_full_invokes_on_terminal(env_bundle: SimpleNamespace) -> None:
    """Rejecting a retry task due to user or global queue capacity invokes on_terminal('queue_full')."""
    rq_user = RetryQueueService(max_pending_per_user=1, retry_delays=(60,))
    await rq_user.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="fill_user",
    )
    user_on_terminal = AsyncMock()
    accepted = await rq_user.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="overflow_user",
        on_terminal=user_on_terminal,
    )
    assert accepted is False
    user_on_terminal.assert_awaited_once_with("queue_full")

    rq_global = RetryQueueService(
        max_pending_per_user=5,
        max_global_pending=1,
        retry_delays=(60,),
    )
    await rq_global.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="fill_global",
    )
    global_on_terminal = AsyncMock()
    accepted_global = await rq_global.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=777,
        chat_id=777,
        task_label="overflow_global",
        on_terminal=global_on_terminal,
    )
    assert accepted_global is False
    global_on_terminal.assert_awaited_once_with("queue_full")


@pytest.mark.asyncio
async def test_execute_task_acquires_user_lock_before_semaphore(
    env_bundle: SimpleNamespace,
) -> None:
    """User A waiting on its own lock must not exhaust global semaphore slots for User B."""
    import asyncio

    rq = RetryQueueService(max_concurrency=3, retry_delays=(60,))
    user_a_ids: list[str] = []
    for idx in range(3):
        await rq.run_with_retry(
            operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
            bot=env_bundle.bot,
            job_queue=env_bundle.job_queue,
            i18n=env_bundle.i18n,
            telegram_user_id=100,
            chat_id=100,
            task_label=f"user_a_{idx}",
        )
        user_a_ids = [t.task_id for t in rq._tasks.values() if t.telegram_user_id == 100]  # noqa: SLF001

    b_done = asyncio.Event()

    async def user_b_op(is_retry: bool) -> None:
        if not is_retry:
            raise ModelUnavailableError("m", "503")
        b_done.set()

    await rq.run_with_retry(
        operation=user_b_op,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=200,
        chat_id=200,
        task_label="user_b_task",
    )
    user_b_id = next(t.task_id for t in rq._tasks.values() if t.telegram_user_id == 200)  # noqa: SLF001

    async with rq.user_locks.acquire(100):
        a_runners = [
            asyncio.create_task(
                rq.execute_task(
                    tid,
                    bot=env_bundle.bot,
                    job_queue=env_bundle.job_queue,
                    i18n=env_bundle.i18n,
                )
            )
            for tid in user_a_ids
        ]
        while rq.user_locks._waiters.get(100, 0) < 4:  # noqa: SLF001
            await asyncio.sleep(0)

        result_b = await asyncio.wait_for(
            rq.execute_task(
                user_b_id,
                bot=env_bundle.bot,
                job_queue=env_bundle.job_queue,
                i18n=env_bundle.i18n,
            ),
            timeout=0.5,
        )
        assert result_b == "started"
        assert b_done.is_set()

    await asyncio.gather(*a_runners)


@pytest.mark.asyncio
async def test_shutdown_and_cancel_all_for_user_cancel_running_task(
    env_bundle: SimpleNamespace,
) -> None:
    """Both cancel_all_for_user() and shutdown() cancel slow in-flight running tasks."""
    import asyncio

    rq = RetryQueueService(retry_delays=(60,))
    cancel_all_started = asyncio.Event()
    cancel_all_gate = asyncio.Event()

    async def slow_op_1(is_retry: bool) -> None:
        if not is_retry:
            raise ModelUnavailableError("m", "503")
        cancel_all_started.set()
        await cancel_all_gate.wait()

    await rq.run_with_retry(
        operation=slow_op_1,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="slow_cancel_all",
    )
    tid1 = next(iter(rq._tasks))  # noqa: SLF001
    runner1 = asyncio.create_task(
        rq.execute_task(
            tid1,
            bot=env_bundle.bot,
            job_queue=env_bundle.job_queue,
            i18n=env_bundle.i18n,
        )
    )
    await asyncio.wait_for(cancel_all_started.wait(), timeout=1.0)
    assert rq.cancel_all_for_user(555) == 1
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner1, timeout=0.5)

    shutdown_started = asyncio.Event()
    shutdown_gate = asyncio.Event()

    async def slow_op_2(is_retry: bool) -> None:
        if not is_retry:
            raise ModelUnavailableError("m", "503")
        shutdown_started.set()
        await shutdown_gate.wait()

    await rq.run_with_retry(
        operation=slow_op_2,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=777,
        chat_id=777,
        task_label="slow_shutdown",
    )
    tid2 = next(iter(rq._tasks))  # noqa: SLF001
    runner2 = asyncio.create_task(
        rq.execute_task(
            tid2,
            bot=env_bundle.bot,
            job_queue=env_bundle.job_queue,
            i18n=env_bundle.i18n,
        )
    )
    await asyncio.wait_for(shutdown_started.wait(), timeout=1.0)
    await rq.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner2, timeout=0.5)


@pytest.mark.asyncio
async def test_job_queue_none_sends_manual_notice_not_scheduled(
    env_bundle: SimpleNamespace,
) -> None:
    """When job_queue is None during AUTO_RETRY handling, task stays manual with exhausted_manual text."""
    rq = RetryQueueService(retry_delays=(120, 300))
    expected_manual = env_bundle.i18n.msg("ai_retry.exhausted_manual", max_attempts=2)

    await rq.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="auto_no_jq",
    )
    task_id = next(iter(rq._tasks))  # noqa: SLF001
    task = rq.get_task(task_id)
    assert task is not None

    await rq.execute_task(
        task_id,
        bot=env_bundle.bot,
        job_queue=None,
        i18n=env_bundle.i18n,
        manual_trigger=False,
    )
    assert task.status == RetryTaskStatus.AWAITING_MANUAL
    assert env_bundle.bot.edited_messages[-1]["text"] == expected_manual

    await rq.execute_task(
        task_id,
        bot=env_bundle.bot,
        job_queue=None,
        i18n=env_bundle.i18n,
        manual_trigger=True,
    )
    assert task.status == RetryTaskStatus.AWAITING_MANUAL
    assert env_bundle.bot.edited_messages[-1]["text"] == expected_manual


@pytest.mark.asyncio
async def test_handle_retry_exception_scheduler_error_falls_back_to_manual(
    env_bundle: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scheduler RuntimeError inside _handle_retry_exception falls back cleanly to AWAITING_MANUAL."""
    rq = RetryQueueService(retry_delays=(120, 300))
    expected_manual = env_bundle.i18n.msg("ai_retry.exhausted_manual", max_attempts=2)

    await rq.run_with_retry(
        operation=AsyncMock(side_effect=ModelUnavailableError("m", "503")),
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="sched_fail",
    )
    task_id = next(iter(rq._tasks))  # noqa: SLF001
    task = rq.get_task(task_id)
    assert task is not None

    class BrokenJobQueue:
        def run_once(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("scheduler down")

    with caplog.at_level("WARNING", logger="app.telegram.retry.execution"):
        await rq.execute_task(
            task_id,
            bot=env_bundle.bot,
            job_queue=BrokenJobQueue(),
            i18n=env_bundle.i18n,
            manual_trigger=False,
        )
    assert task.status == RetryTaskStatus.AWAITING_MANUAL
    assert env_bundle.bot.edited_messages[-1]["text"] == expected_manual
    assert not any("Next in " in rec.message for rec in caplog.records)

    caplog.clear()
    with caplog.at_level("WARNING", logger="app.telegram.retry.execution"):
        await rq.execute_task(
            task_id,
            bot=env_bundle.bot,
            job_queue=BrokenJobQueue(),
            i18n=env_bundle.i18n,
            manual_trigger=True,
        )
    assert task.status == RetryTaskStatus.AWAITING_MANUAL
    assert env_bundle.bot.edited_messages[-1]["text"] == expected_manual
    assert not any("re-entered auto-retry" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_weekly_aborted_outcome_does_not_show_resolved_message(
    env_bundle: SimpleNamespace,
) -> None:
    """When a retried weekly summary returns 'weekly_aborted', show already_finished instead of resolved."""
    rq = RetryQueueService(retry_delays=(120,))
    calls = 0

    async def op(is_retry: bool) -> str | None:
        nonlocal calls
        calls += 1
        if not is_retry:
            raise ModelUnavailableError("m", "503")
        return "weekly_aborted"

    await rq.run_with_retry(
        operation=op,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        telegram_user_id=555,
        chat_id=555,
        task_label="weekly_summary",
    )
    task_id = next(iter(rq._tasks))  # noqa: SLF001
    await rq.execute_task(
        task_id,
        bot=env_bundle.bot,
        job_queue=env_bundle.job_queue,
        i18n=env_bundle.i18n,
        manual_trigger=True,
    )
    assert calls == 2
    assert rq.get_task(task_id) is None
    assert env_bundle.bot.edited_messages[-1]["text"] == env_bundle.i18n.msg(
        "ai_retry.already_finished"
    )
