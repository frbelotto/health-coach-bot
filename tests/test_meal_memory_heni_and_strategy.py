"""Tests for #30 Phases 2 & 3: 7-day meal/tip memory, HENI life-impact, and Strategy & Reality Check."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic_ai.models.test import TestModel

from app.ai.coach import (
    CoachDeps,
    create_coach_agent,
    run_coach_chat,
    run_strategy_reality_check,
)
from app.ai.context import compact_7d_nutrition_history, format_meal_coach_context
from app.ai.history import (
    RECENT_TIPS_PREFIX,
    STRATEGY_CONTEXT_PREFIX,
)
from app.ai.models import HydrationItem, MealAnalysisResult, MealItem
from app.ai.personas import CoachBehaviorConfig
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.google_health.models import (
    BodyMetricsSnapshot,
    MealLogSummary,
    MealType,
    WeeklyHealthSummary,
)
from app.google_health.queries import get_meal_context_bundle
from app.google_health.scoped import GoogleHealthAuthError
from app.i18n.service import I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.formatters import format_meal_preview, format_profile
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG, make_test_settings


def test_compact_7d_nutrition_history_formats_older_and_recent_days() -> None:
    """Compact -6..-2 into 1 line/day and Yesterday/Today grouped by meal bucket."""
    today = date(2026, 12, 14)
    parsed_meals = [
        (
            date(2026, 12, 10),
            MealLogSummary(
                time_label="12:00",
                meal_type="LUNCH",
                food_name="Chicken Rice",
                calories_kcal=620,
                carbs_grams=60,
                fat_grams=15,
                protein_grams=45,
            ),
        ),
        (
            date(2026, 12, 13),
            MealLogSummary(
                time_label="09:00",
                meal_type="BREAKFAST",
                food_name="Oats & Whey",
                calories_kcal=380,
                carbs_grams=40,
                fat_grams=8,
                protein_grams=32,
            ),
        ),
        (
            date(2026, 12, 14),
            MealLogSummary(
                time_label="12:30",
                meal_type="LUNCH",
                food_name="Salmon Salad",
                calories_kcal=510,
                carbs_grams=20,
                fat_grams=24,
                protein_grams=42,
            ),
        ),
    ]

    compacted = compact_7d_nutrition_history(parsed_meals, target_date=today)
    assert "2026-12-10: 620 kcal" in compacted
    assert "Yesterday (2026-12-13):" in compacted
    assert "Oats & Whey" in compacted
    assert "Today (2026-12-14):" in compacted
    assert "Salmon Salad" in compacted


@pytest.mark.asyncio
async def test_meal_context_bundle_returns_uncompacted_parsed_meals() -> None:
    """get_meal_context_bundle(..., include_7d_history=True) returns uncompacted parsed meals."""
    tz = ZoneInfo("America/Sao_Paulo")
    today = date(2026, 12, 14)

    async def fake_rollup(data_type: str, **_kwargs: Any) -> list[dict[str, Any]]:
        if data_type == "nutrition-log":
            return [
                {
                    "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 14}},
                    "nutritionLog": {"energy": {"kcalSum": 510}},
                }
            ]
        return []

    async def fake_reconcile(data_type: str, **_kwargs: Any) -> list[dict[str, Any]]:
        if data_type == "nutrition-log":
            return [
                {
                    "nutritionLog": {
                        "interval": {"startTime": "2026-12-10T15:00:00Z"},
                        "mealType": "LUNCH",
                        "foodDisplayName": "Chicken Rice",
                        "energy": {"kcal": 620},
                        "totalCarbohydrate": {"grams": 60},
                        "totalFat": {"grams": 15},
                        "nutrients": [{"nutrient": "PROTEIN", "quantity": {"grams": 45}}],
                    }
                },
                {
                    "nutritionLog": {
                        "interval": {"startTime": "2026-12-13T12:00:00Z"},
                        "mealType": "BREAKFAST",
                        "foodDisplayName": "Oats & Whey",
                        "energy": {"kcal": 380},
                        "totalCarbohydrate": {"grams": 40},
                        "totalFat": {"grams": 8},
                        "nutrients": [{"nutrient": "PROTEIN", "quantity": {"grams": 32}}],
                    }
                },
                {
                    "nutritionLog": {
                        "interval": {"startTime": "2026-12-14T15:30:00Z"},
                        "mealType": "LUNCH",
                        "foodDisplayName": "Salmon Salad",
                        "energy": {"kcal": 510},
                        "totalCarbohydrate": {"grams": 20},
                        "totalFat": {"grams": 24},
                        "nutrients": [{"nutrient": "PROTEIN", "quantity": {"grams": 42}}],
                    }
                },
            ]
        return []

    fake_client = SimpleNamespace(
        daily_rollup=AsyncMock(side_effect=fake_rollup),
        reconcile=AsyncMock(side_effect=fake_reconcile),
    )
    summary, recent_7d_meals = await get_meal_context_bundle(
        fake_client,  # type: ignore[arg-type]
        target_date=today,
        tz=tz,
        include_7d_history=True,
    )
    assert summary is not None
    assert summary.calories_consumed_kcal == 510.0
    assert isinstance(recent_7d_meals, list)
    assert len(recent_7d_meals) == 3
    assert all(
        isinstance(day_d, date) and isinstance(meal, MealLogSummary)
        for day_d, meal in recent_7d_meals
    )
    compacted = compact_7d_nutrition_history(recent_7d_meals, target_date=today)
    assert "2026-12-10: 620 kcal" in compacted
    assert "Yesterday (2026-12-13):" in compacted
    assert "Oats & Whey" in compacted
    assert "Today (2026-12-14):" in compacted
    assert "Salmon Salad" in compacted


@pytest.mark.asyncio
async def test_meal_context_bundle_graceful_oauth_fallback() -> None:
    """get_meal_context_bundle degrades cleanly to (None, None) when Google Health raises auth error."""
    fake_client = SimpleNamespace(
        daily_rollup=AsyncMock(
            side_effect=GoogleHealthAuthError("expired", error_key="not_connected")
        ),
        reconcile=AsyncMock(
            side_effect=GoogleHealthAuthError("expired", error_key="not_connected")
        ),
    )
    summary, history_7d = await get_meal_context_bundle(
        fake_client,  # type: ignore[arg-type]
        target_date=date(2026, 12, 14),
        tz=ZoneInfo("UTC"),
        include_7d_history=True,
    )
    assert summary is None
    assert history_7d is None


@pytest.mark.asyncio
async def test_conditional_coach_tip_persistence_undo_and_chat_injection(tmp_path: Path) -> None:
    """Save coach_tip ONLY when 7d memory is ON; purge on Undo; inject & sanitize in chat."""
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)

    gh_client = SimpleNamespace(
        for_user=lambda *_a: gh_client,
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/1"
        ),
        batch_delete=AsyncMock(),
        daily_rollup=AsyncMock(return_value=[]),
        reconcile=AsyncMock(return_value=[]),
    )
    ctx = SimpleNamespace(
        bot=SimpleNamespace(),
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
    )

    meal = MealAnalysisResult(
        summary_title="Burger & Fries",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-14T12:00:00+00:00",
        items=[
            MealItem(
                name="Burger",
                portion_description="1 unit",
                calories_kcal=750,
                protein_grams=30,
                carbs_grams=60,
                fat_grams=40,
            )
        ],
        coach_tip="Add a side salad and extra protein at dinner.",
    )

    # 1. With history OFF -> coach_tip is NOT stored in logged_entries
    d1 = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=meal.model_dump_json(),
        message_history_json=None,
    )
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=f"save:{d1.id}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert await db.get_recent_coach_tips(100) == []

    # 2. With history ON -> coach_tip IS stored, injected in chat, and sanitized from coach_messages
    await db.update_user_coach_settings(100, history_feedback_enabled=True)
    d2 = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=meal.model_dump_json(),
        message_history_json=None,
    )
    save_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=f"save:{d2.id}",
                answer=AsyncMock(),
                edit_message_text=save_edit,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    tips = await db.get_recent_coach_tips(100)
    assert len(tips) == 1
    assert "side salad" in tips[0].coach_tip

    # Verify context formatting includes recent tips
    formatted_ctx = format_meal_coach_context(None, None, recent_tips=tips)
    assert "side salad" in formatted_ctx

    # Verify chat injects RECENT_TIPS_PREFIX and sanitizes it out of stored coach_messages
    user = await db.get_user(100)
    assert user is not None
    deps = CoachDeps(
        settings=settings,
        llm_config=TEST_LLM_CONFIG,
        db=db,
        gh_client=gh_client,  # type: ignore[arg-type]
        telegram_user_id=100,
        language="en-US",
        tz=ZoneInfo("UTC"),
        coach_config=CoachBehaviorConfig.from_user(user),
    )
    agent = create_coach_agent(TEST_LLM_CONFIG, language="en-US", coach_config=deps.coach_config)
    with agent.override(model=TestModel(call_tools=[])):
        await run_coach_chat(deps, text="How am I doing?", agent=agent)
    stored_raw = await db.get_coach_messages_json(100)
    assert stored_raw is not None
    assert RECENT_TIPS_PREFIX not in stored_raw

    # 3. Undo removes the logged_entry and its coach_tip
    undo_cb = save_edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=undo_cb,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert await db.get_recent_coach_tips(100) == []


def test_heni_preview_rendering_gains_losses_zero_and_hydration_omission(tmp_path: Path) -> None:
    """HENI renders +min, -min, 0 min in preview when enabled, and omits for pure hydration or disabled."""
    i18n = I18nService(tmp_path / "locales")
    tz = ZoneInfo("UTC")

    for minutes, expected in ((14, "+14 min"), (-24, "-24 min"), (0, "0 min")):
        meal = MealAnalysisResult(
            summary_title="Test Meal",
            meal_type=MealType.LUNCH,
            consumed_at_iso="2026-12-14T12:00:00+00:00",
            items=[MealItem(name="Food", portion_description="100g", calories_kcal=200)],
            life_impact_minutes=minutes,
        )
        preview_on = format_meal_preview(
            meal, granularity_mode="grouped", tz=tz, i18n=i18n, show_life_impact=True
        )
        assert expected in preview_on
        preview_off = format_meal_preview(
            meal, granularity_mode="grouped", tz=tz, i18n=i18n, show_life_impact=False
        )
        assert "HENI" not in preview_off

    water_only = MealAnalysisResult(
        summary_title="Water 500 ml",
        meal_type=MealType.SNACK,
        consumed_at_iso="2026-12-14T12:00:00+00:00",
        items=[],
        hydration=[HydrationItem(beverage_name="Water", milliliters=500)],
        life_impact_minutes=5,
    )
    water_preview = format_meal_preview(
        water_only, granularity_mode="grouped", tz=tz, i18n=i18n, show_life_impact=True
    )
    assert "HENI" not in water_preview


@pytest.mark.asyncio
async def test_enriched_profile_and_strategy_reality_check_with_and_without_oauth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify routine_and_training + active_plan in /profile and Strategy 30d + disconnected fallback."""
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    await db.upsert_user_profile(
        100,
        goal="Reach 18% body fat at 80 kg in 6 months",
        routine_and_training="3x/week, max 30 min/session",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    profile = await db.get_user_profile(100)
    user = await db.get_user(100)
    prof_html = format_profile(
        profile,
        i18n=i18n.for_user("en-US", language_name="English", iana_timezone="UTC"),
        user=user,
    )
    assert "3x/week, max 30 min/session" in prof_html
    assert "Active Plan" in prof_html
    assert "not set" in prof_html

    # Strategy with 30-day Google Health data
    summary_30d = WeeklyHealthSummary(
        start_date=date(2026, 11, 15),
        end_date=date(2026, 12, 14),
        avg_calories_kcal=2100.0,
        avg_protein_grams=125.0,
        total_exercises=12,
        total_exercise_minutes=360,
        body_snapshot=BodyMetricsSnapshot(
            latest_weight_kg=84.2,
            weight_30d_delta_kg=-0.8,
            latest_body_fat_pct=22.4,
        ),
    )
    monkeypatch.setattr(
        "app.ai.coach.get_health_range_summary", AsyncMock(return_value=summary_30d)
    )
    gh_client = GoogleHealthClient(settings, db)
    try:
        deps = CoachDeps(
            settings=settings,
            llm_config=TEST_LLM_CONFIG,
            db=db,
            gh_client=gh_client,
            telegram_user_id=100,
            language="en-US",
            tz=ZoneInfo("UTC"),
            coach_config=CoachBehaviorConfig.from_user(user),
        )
        agent = create_coach_agent(
            TEST_LLM_CONFIG, language="en-US", coach_config=deps.coach_config
        )
        with agent.override(model=TestModel(call_tools=[])):
            reply = await run_strategy_reality_check(deps, agent=agent)
            assert isinstance(reply, str) and reply
            stored = await db.get_coach_messages_json(100)
            assert stored is not None
            assert STRATEGY_CONTEXT_PREFIX not in stored

        # Disconnected Google Health fallback still succeeds gracefully
        monkeypatch.setattr(
            "app.ai.coach.get_health_range_summary",
            AsyncMock(
                side_effect=GoogleHealthAuthError("not connected", error_key="not_connected")
            ),
        )
        with agent.override(model=TestModel(call_tools=[])):
            reply_no_gh = await run_strategy_reality_check(deps, agent=agent)
            assert isinstance(reply_no_gh, str) and reply_no_gh

        # CallbackQuery prof:strategy with update.message=None routes cleanly via _execute_ai_flow
        monkeypatch.setattr(
            "app.telegram.features.coach.run_strategy_reality_check",
            AsyncMock(return_value="Strategy check complete!"),
        )
        cb_reply = AsyncMock()
        sent_bubbles: list[dict[str, Any]] = []
        deleted_bubbles: list[dict[str, Any]] = []

        async def fake_send_message(**kwargs: Any) -> SimpleNamespace:
            sent_bubbles.append(kwargs)
            return SimpleNamespace(message_id=701)

        async def fake_delete_message(**kwargs: Any) -> None:
            deleted_bubbles.append(kwargs)

        cb_ctx = SimpleNamespace(
            bot=SimpleNamespace(
                send_message=fake_send_message,
                delete_message=fake_delete_message,
                send_chat_action=AsyncMock(),
            ),
            bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n},
        )
        await handle_callback_query(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=100),
                effective_chat=SimpleNamespace(id=100),
                message=None,
                callback_query=SimpleNamespace(
                    data="prof:strategy",
                    answer=AsyncMock(),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(send_action=AsyncMock()),
                        reply_text=cb_reply,
                    ),
                ),
            ),
            cb_ctx,
        )
        assert len(sent_bubbles) == 1
        assert sent_bubbles[0]["text"] == i18n.msg("strategy.running")
        assert sent_bubbles[0]["disable_notification"] is True
        assert deleted_bubbles == [{"chat_id": 100, "message_id": 701}]
        cb_reply.assert_awaited_once_with("Strategy check complete!")
    finally:
        await gh_client.close()
