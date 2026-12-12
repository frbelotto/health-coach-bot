from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter, UserPromptPart
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.test import TestModel

import app.ai.coach as coach_module
from app.ai.analyzer import analyze_new_meal, format_meal_coach_context, refine_meal
from app.ai.coach import (
    OMITTED_SNAPSHOT_PLACEHOLDER,
    CoachDeps,
    create_coach_agent,
    generate_weekly_summary_text,
    run_coach_chat,
)
from app.ai.factory import build_model
from app.ai.models import IntentKind, MealAnalysisResult, MealItem
from app.ai.router import classify_intent, create_router_agent
from app.config import Settings
from app.db import Database, UserProfileRecord
from app.google_health.client import GoogleHealthClient
from app.google_health.models import (
    DailyHealthSummary,
    ExerciseSummary,
    MealType,
    WeeklyHealthSummary,
)
from app.i18n.service import I18nService
from app.telegram.formatters import format_meal_preview
from tests.conftest import TEST_FERNET_KEY


def test_build_model_uses_fallback_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_model="google:gemini-4-hydrogen",
        llm_fallback_models="google:gemini-3.8-flash,google:gemini-3.5-flash-lite",
    )
    model = build_model(settings)
    assert isinstance(model, FallbackModel)

    single_settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_model="google:gemini-4-hydrogen",
        llm_fallback_models="",
    )
    assert build_model(single_settings) == "google:gemini-4-hydrogen"


@pytest.mark.asyncio
async def test_router_agent_with_test_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    settings = Settings(_env_file=None, gemini_api_key="test-key", llm_fallback_models="")
    agent = create_router_agent(settings)

    with agent.override(model=TestModel()):
        route = await classify_intent(settings, text="comi 2 ovos", agent=agent)
        assert isinstance(route.intent, IntentKind)


@pytest.mark.asyncio
async def test_analyzer_and_refine_with_test_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_fallback_models="",
        database_path=tmp_path / "test.db",
    )
    from app.ai.analyzer import create_analyzer_agent

    agent = create_analyzer_agent(settings, language="pt-BR")
    tz = ZoneInfo("America/Sao_Paulo")
    now = datetime(2026, 12, 3, 12, 0, tzinfo=tz)

    with agent.override(model=TestModel()):
        result, history_json = await analyze_new_meal(
            settings,
            now_local=now,
            caption_or_text="Arroz, feijão e frango",
            language="pt-BR",
            iana_timezone="America/Sao_Paulo",
            agent=agent,
        )
        assert result.summary_title
        assert history_json

        refined, updated_history = await refine_meal(
            settings,
            now_local=now,
            previous_history_json=history_json,
            current_draft=result,
            refinement_text="comi só metade",
            language="pt-BR",
            iana_timezone="America/Sao_Paulo",
            agent=agent,
        )
        assert refined.summary_title
        assert len(updated_history) >= len(history_json)


@pytest.mark.asyncio
async def test_coach_agent_persists_short_memory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(12345)
    settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_fallback_models="",
        database_path=tmp_path / "test.db",
        coach_history_limit=6,
    )
    gh_client = GoogleHealthClient(settings, db)
    deps = CoachDeps(
        settings=settings,
        db=db,
        gh_client=gh_client,
        telegram_user_id=12345,
        language="pt-BR",
        tz=ZoneInfo("America/Sao_Paulo"),
    )
    agent = create_coach_agent(settings, language="pt-BR")

    try:
        with agent.override(model=TestModel(call_tools=[])):
            reply = await run_coach_chat(deps, text="Como está minha semana?", agent=agent)
            assert isinstance(reply, str)
            assert reply
            saved = await db.get_coach_messages_json(12345)
            assert saved is not None
    finally:
        await gh_client.close()


def _test_settings(tmp_path: Path, **extra: object) -> Settings:
    return Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_fallback_models="",
        database_path=tmp_path / "test.db",
        **extra,  # type: ignore[arg-type]
    )


def test_format_meal_coach_context_builds_profile_and_today_snapshot() -> None:
    """Verify format_meal_coach_context handles empty inputs and formats profile + today totals."""
    assert format_meal_coach_context(None, None) == ""
    ts = datetime(2026, 12, 7, 12, 0)
    empty = UserProfileRecord(
        telegram_user_id=1,
        goal="  ",
        dietary_preferences="",
        restrictions="",
        notes="",
        updated_at=ts,
    )
    assert format_meal_coach_context(empty, None) == ""

    profile = UserProfileRecord(
        telegram_user_id=1,
        goal="Lose 10kg in 12 months",
        dietary_preferences="High protein",
        restrictions="Lactose",
        notes="Soccer on Thursday",
        updated_at=ts,
    )
    today = DailyHealthSummary(
        day=date(2026, 12, 7),
        calories_consumed_kcal=1200.0,
        protein_grams=95.5,
        carbs_grams=110.0,
        fat_grams=35.0,
        fiber_grams=18.0,
        hydration_ml=1500.0,
        total_calories_kcal=2350.0,
        exercises=[
            ExerciseSummary(
                date_label="2026-12-07",
                exercise_type="Soccer",
                display_name="Futebol Quinta",
                duration_minutes=60,
            )
        ],
    )
    ctx_str = format_meal_coach_context(profile, today)
    for token in (
        "Lose 10kg in 12 months",
        "High protein",
        "Lactose",
        "Soccer on Thursday",
        "1200 kcal consumed",
        "P:95.5g",
        "1500 ml",
        "2350 kcal",
        "Futebol Quinta (60 min)",
    ):
        assert token in ctx_str


@pytest.mark.asyncio
async def test_analyzer_and_refine_with_user_profile_context_and_coach_tip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify user_profile_context is injected into analyze_new_meal and refine_meal with coach_tip in 1 call."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    from app.ai.analyzer import create_analyzer_agent

    settings = _test_settings(tmp_path)
    agent = create_analyzer_agent(settings, language="pt-BR")
    now = datetime(2026, 12, 7, 12, 30, tzinfo=ZoneInfo("America/Sao_Paulo"))
    meal_ctx = "User profile:\n- Goal: Body recomposition\nToday so far: 1100 kcal consumed"

    with agent.override(model=TestModel()):
        result, history_json = await analyze_new_meal(
            settings,
            now_local=now,
            caption_or_text="Arroz, feijão e frango",
            language="pt-BR",
            iana_timezone="America/Sao_Paulo",
            user_profile_context=meal_ctx,
            agent=agent,
        )
        assert isinstance(result.coach_tip, str) and "Body recomposition" in history_json
        refined, updated_history = await refine_meal(
            settings,
            now_local=now,
            previous_history_json=history_json,
            current_draft=result,
            refinement_text="adicionei 1 ovo",
            language="pt-BR",
            iana_timezone="America/Sao_Paulo",
            user_profile_context=meal_ctx,
            agent=agent,
        )
        assert (
            isinstance(refined.coach_tip, str) and updated_history.count("Body recomposition") >= 2
        )


def test_format_meal_preview_escapes_coach_tip_and_omits_when_empty(tmp_path: Path) -> None:
    """Verify format_meal_preview renders escaped coach_tip and omits empty/blank tips."""
    i18n = I18nService(tmp_path / "i18n", tmp_path / "locales")
    i18n.load()
    tz = ZoneInfo("America/Sao_Paulo")
    items = [
        MealItem(
            name="Chicken & Rice",
            portion_description="1 plate",
            calories_kcal=600.0,
            carbs_grams=65.0,
            fat_grams=15.0,
            protein_grams=45.0,
        )
    ]

    with_tip = MealAnalysisResult(
        summary_title="Lunch Plate",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-07T12:30:00-03:00",
        recommended_granularity="separated",
        items=items,
        coach_tip="Add fiber & greens <script>alert(1)</script>",
    )
    rendered = format_meal_preview(with_tip, granularity_mode="separated", tz=tz, i18n=i18n)
    assert (
        "Coach tip:" in rendered
        and "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
        and "<script>" not in rendered
    )

    without_tip = MealAnalysisResult(
        summary_title="Water",
        meal_type=MealType.SNACK,
        consumed_at_iso="2026-12-07T15:00:00-03:00",
        recommended_granularity="grouped",
        items=items,
        coach_tip="   ",
    )
    assert "Coach tip:" not in format_meal_preview(
        without_tip, granularity_mode="grouped", tz=tz, i18n=i18n
    )


@pytest.mark.asyncio
async def test_run_coach_chat_preinjects_context_sanitizes_snapshots_and_weekly_summary_single_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify run_coach_chat pre-injects/strips snapshots and generate_weekly_summary_text runs in 1 call."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(12345)
    await db.upsert_user_profile(
        12345,
        goal="Body recomposition",
        dietary_preferences="Whole foods",
        restrictions="",
        notes="Thursday soccer",
    )
    settings = _test_settings(tmp_path, coach_history_limit=6)
    gh_client = GoogleHealthClient(settings, db)
    deps = CoachDeps(
        settings=settings,
        db=db,
        gh_client=gh_client,
        telegram_user_id=12345,
        language="pt-BR",
        tz=ZoneInfo("America/Sao_Paulo"),
    )

    daily_spy = AsyncMock(
        return_value=DailyHealthSummary(
            day=date(2026, 12, 7),
            calories_consumed_kcal=1450.0,
            protein_grams=110.0,
            total_calories_kcal=2300.0,
            calorie_balance_kcal=-850.0,
        )
    )
    monkeypatch.setattr(coach_module, "get_daily_summary", daily_spy)
    agent = create_coach_agent(settings, language="pt-BR")
    try:
        with agent.override(model=TestModel(call_tools=[])):
            reply = await run_coach_chat(deps, text="Como está meu dia hoje?", agent=agent)
            assert isinstance(reply, str) and reply
        daily_spy.assert_awaited_once()

        saved_json = await db.get_coach_messages_json(12345)
        assert (
            saved_json is not None
            and "Thursday soccer" not in saved_json
            and "1450.0" not in saved_json
        )
        saved_msgs = ModelMessagesTypeAdapter.validate_json(saved_json.encode("utf-8"))
        user_parts = [p for p in saved_msgs[0].parts if isinstance(p, UserPromptPart)]
        assert (
            len(user_parts) == 1
            and isinstance(user_parts[0].content, list)
            and user_parts[0].content.count(OMITTED_SNAPSHOT_PLACEHOLDER) == 2
        )

        range_spy = AsyncMock(
            side_effect=AssertionError("should not call get_health_range_summary")
        )
        monkeypatch.setattr(coach_module, "get_health_range_summary", range_spy)
        weekly = WeeklyHealthSummary(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 7),
            avg_calories_kcal=1920.0,
            avg_protein_grams=142.0,
        )
        spy_agent = SimpleNamespace(
            run=AsyncMock(return_value=SimpleNamespace(output="Ótima semana!"))
        )
        out = await generate_weekly_summary_text(deps, preloaded_summary=weekly, agent=spy_agent)
        assert out == "Ótima semana!"
        spy_agent.run.assert_awaited_once()
        prompt_sent = spy_agent.run.await_args.args[0]
        assert "Body recomposition" in prompt_sent and "1920.0" in prompt_sent
        range_spy.assert_not_called()
    finally:
        await gh_client.close()
