from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from pydantic_ai import BinaryContent
from pydantic_ai.messages import ModelRequest, UserPromptPart

from app.ai.history import (
    HEALTH_SNAPSHOT_PREFIX,
    OMITTED_MEDIA_PLACEHOLDER,
    OMITTED_SNAPSHOT_PLACEHOLDER,
    PROFILE_CONTEXT_PREFIX,
    sanitize_history_for_storage,
)
from app.ai.models import HydrationItem, MealAnalysisResult, MealItem
from app.ai.prompts import (
    ANALYZER_SYSTEM_PROMPT,
    COACH_SYSTEM_PROMPT,
    build_analyzer_system_prompt,
    build_coach_system_prompt,
)
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError
from app.google_health.models import (
    BodyMetricsSnapshot,
    DailyHealthSummary,
    ExerciseSummary,
    MealType,
    SleepSummary,
)
from app.i18n.service import I18nService
from app.oauth_server import create_oauth_app
from app.telegram.callbacks import handle_callback_query
from app.telegram.formatters import format_daily_summary
from app.telegram.media import cleanup_media_files as _cleanup_media_files
from tests.conftest import TEST_FERNET_KEY, make_test_settings


@pytest.mark.asyncio
async def test_oauth_callback_escapes_xss_and_sets_security_headers(tmp_path: Path) -> None:
    """Verify /oauth/callback escapes error query params and sets strict security headers."""
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    app = create_oauth_app(settings, db)

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/oauth/callback", params={"error": "<script>alert(1)</script>"})

    assert resp.status_code == 400
    assert "<script>" not in resp.text
    assert "alert(1)" not in resp.text
    assert "<code>authorization_denied</code>" in resp.text
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert "frame-ancestors 'none'" in resp.headers.get("content-security-policy", "")


@pytest.mark.asyncio
async def test_expire_clears_message_history_and_cleanup_enforces_cache_boundary(
    tmp_path: Path,
) -> None:
    """Verify expired drafts wipe message_history_json and cleanup refuses paths outside cache."""
    cache_dir = tmp_path / "media_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    inside_file = cache_dir / "meal_inside.jpg"
    inside_file.write_bytes(b"inside")
    outside_file = tmp_path / "secret_outside.txt"
    outside_file.write_bytes(b"outside")

    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(123)
    draft = await db.create_meal_draft(
        telegram_user_id=123,
        chat_id=123,
        granularity_mode="grouped",
        draft_json='{"summary_title": "Lunch"}',
        message_history_json='[{"role": "user", "base64": "AAAA"}]',
        media_paths=[str(inside_file)],
        ttl_minutes=30,
    )

    async with db._connect() as conn:  # noqa: SLF001
        past = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
        await conn.execute("UPDATE meal_drafts SET expires_at = ? WHERE id = ?", (past, draft.id))
        await conn.commit()

    stats = await db.run_periodic_cleanup()
    assert stats.stale_media_paths == [str(inside_file)]
    assert await db.get_meal_draft(draft.id) is None

    _cleanup_media_files([str(inside_file), str(outside_file)], cache_dir)
    assert not inside_file.exists()
    assert outside_file.exists()


def test_sanitize_history_for_storage_strips_binary_content() -> None:
    """Verify audio BinaryContent and injected health/profile snapshots are stripped before persistence."""
    audio_part = BinaryContent(data=b"raw-ogg-bytes", media_type="audio/ogg")
    req = ModelRequest(
        parts=[
            UserPromptPart(
                content=[
                    f"{PROFILE_CONTEXT_PREFIX} Goal: Lose fat]",
                    f"{HEALTH_SNAPSHOT_PREFIX} (2026-12-07)]: {{}}",
                    "Voice question",
                    audio_part,
                ]
            )
        ]
    )

    sanitized = sanitize_history_for_storage([req])
    assert len(sanitized) == 1
    sanitized_req = sanitized[0]
    assert isinstance(sanitized_req, ModelRequest)
    part = sanitized_req.parts[0]
    assert isinstance(part, UserPromptPart)
    assert part.content == [
        OMITTED_SNAPSHOT_PLACEHOLDER,
        OMITTED_SNAPSHOT_PLACEHOLDER,
        "Voice question",
        OMITTED_MEDIA_PLACEHOLDER,
    ]


@pytest.mark.asyncio
async def test_partial_save_failure_rolls_back_created_entries_and_sanitizes_reply(
    tmp_path: Path,
) -> None:
    """Verify partial save failure triggers batch_delete rollback and hides raw API error details."""
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)

    analysis = MealAnalysisResult(
        summary_title="Chicken & Water",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-03T12:30:00-03:00",
        recommended_granularity="grouped",
        items=[
            MealItem(
                name="Grilled Chicken",
                portion_description="150g",
                calories_kcal=250.0,
                carbs_grams=0.0,
                fat_grams=5.0,
                protein_grams=45.0,
            )
        ],
        hydration=[HydrationItem(beverage_name="Water", milliliters=300.0)],
    )

    draft = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )

    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"
        ),
        create_hydration_log=AsyncMock(
            side_effect=GoogleHealthAPIError(500, "sensitive-upstream-token-leak")
        ),
        batch_delete=AsyncMock(),
    )

    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=777,
        database_path=tmp_path / "test.db",
        media_cache_dir=tmp_path / "cache",
    )
    i18n = I18nService(settings.i18n_locales_dir)

    reply_mock = AsyncMock()
    query_mock = SimpleNamespace(
        data=f"save:{draft.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=reply_mock),
    )
    update = SimpleNamespace(
        callback_query=query_mock,
        effective_user=SimpleNamespace(id=777),
    )
    context = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    await handle_callback_query(update, context)

    gh_client.batch_delete.assert_awaited_once_with(
        "nutrition-log",
        ["users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"],
    )
    reply_mock.assert_awaited_once()
    sent_text = reply_mock.await_args.args[0]
    assert "sensitive-upstream-token-leak" not in sent_text
    assert "rolled back" in sent_text.lower()


def test_prompt_language_injection() -> None:
    """Verify explicit language injection and coaching boundaries in system prompts."""
    analyzer_prompt = build_analyzer_system_prompt("pt-BR")
    coach_prompt = build_coach_system_prompt("es-ES")
    assert "pt-BR" in analyzer_prompt
    assert "coach_tip" in ANALYZER_SYSTEM_PROMPT
    assert "es-ES" in coach_prompt
    assert "update_user_profile_context" in coach_prompt
    assert "CANNOT modify native goals" in COACH_SYSTEM_PROMPT
    assert "NO HTML tags" in coach_prompt


def test_telegram_app_registers_expected_commands_and_onboarding_gate(tmp_path: Path) -> None:
    """Verify core commands and the group -1 onboarding gate are registered."""
    from telegram.ext import CommandHandler

    from app.google_health.client import GoogleHealthClient
    from app.main import build_telegram_application

    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    settings = make_test_settings(
        tmp_path,
        telegram_bot_token="123456:fake-token-for-test",
        admin_telegram_user_id=555,
        database_path=tmp_path / "test.db",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    gh_client = GoogleHealthClient(settings, db)
    app = build_telegram_application(settings, db, gh_client, i18n)

    registered_commands = {
        cmd
        for handler in app.handlers[0]
        if isinstance(handler, CommandHandler)
        for cmd in handler.commands
    }
    assert {
        "start",
        "barcode",
        "auth",
        "disconnect",
        "delete_data",
        "today",
        "summary",
        "profile",
        "cancel",
        "llm",
        "invite",
        "users",
        "revoke",
        "announce",
    } == registered_commands
    assert -1 in app.handlers
    assert len(app.handlers[-1]) == 2


def _load_en_i18n(tmp_path: Path) -> tuple[Settings, I18nService]:
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=777,
        database_path=tmp_path / "test.db",
        media_cache_dir=tmp_path / "cache",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    return settings, i18n


def test_format_daily_summary_adaptive_body_and_html_escaping(tmp_path: Path) -> None:
    """Verify format_daily_summary omits empty Body & Recovery and escapes dynamic text."""
    _, i18n = _load_en_i18n(tmp_path)

    minimal_out = format_daily_summary(
        DailyHealthSummary(day=date(2026, 12, 7), calories_consumed_kcal=1500.0), i18n=i18n
    )
    assert "Body and Recovery" not in minimal_out and "1500 kcal" in minimal_out

    full = DailyHealthSummary(
        day=date(2026, 12, 7),
        calories_consumed_kcal=2000.0,
        protein_grams=145.0,
        carbs_grams=180.0,
        fat_grams=65.0,
        fiber_grams=30.0,
        sugar_grams=25.0,
        saturated_fat_grams=8.0,
        sodium_mg=1400.0,
        hydration_ml=2500.0,
        steps=9500,
        total_calories_kcal=2400.0,
        active_calories_kcal=500.0,
        calorie_balance_kcal=-400.0,
        active_zone_minutes=38,
        sedentary_minutes=300,
        sleep_sessions=[
            SleepSummary(
                date_label="2026-12-07",
                total_minutes_asleep=420,
                minutes_in_bed=480,
                deep_minutes=80,
                rem_minutes=90,
                bedtime_local="23:00",
                wake_time_local="07:00",
                efficiency_pct=88,
            )
        ],
        exercises=[
            ExerciseSummary(
                date_label="2026-12-07",
                exercise_type="Run",
                display_name="<script>Run</script>",
                duration_minutes=45,
                calories_kcal=450.0,
                avg_heart_rate_bpm=155,
                distance_km=7.2,
            )
        ],
        resting_heart_rate_bpm=56,
        hrv_ms=48.2,
        body_snapshot=BodyMetricsSnapshot(
            latest_weight_kg=79.5,
            weight_7d_avg_kg=79.8,
            weight_30d_delta_kg=-1.5,
            latest_body_fat_pct=18.2,
            bmi=24.5,
            latest_vo2_max=45.0,
            latest_cardio_fitness_level="Good",
        ),
    )
    full_out = format_daily_summary(full, i18n=i18n)
    assert "<script>" not in full_out
    for expected in (
        "Body and Recovery",
        "&lt;script&gt;Run&lt;/script&gt;",
        "2400 kcal",
        "-400 kcal",
        "56 bpm",
        "48.2 ms",
        "79.5 kg",
        "24.5",
        "45.0 (Good)",
    ):
        assert expected in full_out


@pytest.mark.asyncio
async def test_save_callback_appends_post_save_daily_totals_and_ignores_fetch_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify save callback appends deterministic today totals (0 LLM) and skips cleanly on error."""
    settings, i18n = _load_en_i18n(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    analysis = MealAnalysisResult(
        summary_title="Chicken Bowl",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-07T12:30:00Z",
        recommended_granularity="grouped",
        items=[
            MealItem(
                name="Chicken Bowl",
                portion_description="1 bowl",
                calories_kcal=550.0,
                carbs_grams=50.0,
                fat_grams=15.0,
                protein_grams=48.0,
            )
        ],
    )
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"
        ),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    context = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n}
    )

    d1 = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )
    monkeypatch.setattr(
        "app.telegram.features.meals.get_today_meal_context",
        AsyncMock(
            return_value=DailyHealthSummary(
                day=date(2026, 12, 7),
                calories_consumed_kcal=1650.0,
                protein_grams=120.0,
                carbs_grams=140.0,
                fat_grams=50.0,
                hydration_ml=2000.0,
                total_calories_kcal=2350.0,
            )
        ),
    )
    edit1 = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            callback_query=SimpleNamespace(
                data=f"save:{d1.id}",
                answer=AsyncMock(),
                edit_message_text=edit1,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
            effective_user=SimpleNamespace(id=777),
        ),
        context,
    )
    saved_msg = edit1.await_args.kwargs["text"]
    assert all(
        tok in saved_msg for tok in ("Today so far:", "1650 kcal", "2000 ml", "Burned: 2350 kcal")
    )

    d2 = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )
    monkeypatch.setattr(
        "app.telegram.features.meals.get_today_meal_context",
        AsyncMock(side_effect=RuntimeError("transient failure")),
    )
    edit2 = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            callback_query=SimpleNamespace(
                data=f"save:{d2.id}",
                answer=AsyncMock(),
                edit_message_text=edit2,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
            effective_user=SimpleNamespace(id=777),
        ),
        context,
    )
    saved_msg2 = edit2.await_args.kwargs["text"]
    assert "Saved to Google Health!" in saved_msg2 and "Today so far:" not in saved_msg2


@pytest.mark.asyncio
async def test_empty_meal_draft_parses_but_save_is_rejected(tmp_path: Path) -> None:
    """Empty meal draft parses cleanly with is_empty=True, while save rejects without GH calls."""
    analysis = MealAnalysisResult(
        summary_title="Empty",
        consumed_at_iso="2026-12-25T12:00:00Z",
        items=[],
        hydration=[],
    )
    assert analysis.is_empty is True

    settings, i18n = _load_en_i18n(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    draft = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    edit_mock = AsyncMock()
    query_mock = SimpleNamespace(
        data=f"save:{draft.id}",
        answer=AsyncMock(),
        edit_message_text=edit_mock,
        message=SimpleNamespace(message_id=10, reply_text=AsyncMock()),
    )
    context = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    await handle_callback_query(
        SimpleNamespace(callback_query=query_mock, effective_user=SimpleNamespace(id=777)),
        context,
    )

    gh_client.create_nutrition_log.assert_not_awaited()
    gh_client.create_hydration_log.assert_not_awaited()
    gh_client.batch_delete.assert_not_awaited()
    assert await db.get_meal_draft(draft.id) is not None
    assert edit_mock.await_args.kwargs["text"] == i18n.msg("callbacks.empty_draft")


@pytest.mark.asyncio
async def test_partial_save_403_includes_rollback_note(tmp_path: Path) -> None:
    """Partial save failing on hydration with 403 preserves rollback note in missing-scope reply."""
    settings, i18n = _load_en_i18n(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)

    analysis = MealAnalysisResult(
        summary_title="Chicken & Water",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-25T12:30:00Z",
        recommended_granularity="grouped",
        items=[
            MealItem(
                name="Grilled Chicken",
                portion_description="150g",
                calories_kcal=250.0,
                carbs_grams=0.0,
                fat_grams=5.0,
                protein_grams=45.0,
            )
        ],
        hydration=[HydrationItem(beverage_name="Water", milliliters=300.0)],
    )
    draft = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-403"
        ),
        create_hydration_log=AsyncMock(side_effect=GoogleHealthAPIError(403, "forbidden")),
        batch_delete=AsyncMock(),
    )
    reply_mock = AsyncMock()
    query_mock = SimpleNamespace(
        data=f"save:{draft.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=reply_mock),
    )
    context = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    await handle_callback_query(
        SimpleNamespace(callback_query=query_mock, effective_user=SimpleNamespace(id=777)),
        context,
    )

    gh_client.batch_delete.assert_awaited_once_with(
        "nutrition-log",
        ["users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-403"],
    )
    reply_mock.assert_awaited_once()
    sent_text = reply_mock.await_args.args[0]
    assert i18n.msg("callbacks.rollback_success") in sent_text
    assert "Missing Google Health write permission" in sent_text
