from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.test import TestModel

from app.ai.analyzer import analyze_new_meal, refine_meal
from app.ai.coach import CoachDeps, create_coach_agent, run_coach_chat
from app.ai.factory import build_model
from app.ai.models import IntentKind
from app.ai.router import classify_intent, create_router_agent
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient


def test_build_model_uses_fallback_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_model="google:gemini-4-hydrogen",
        llm_fallback_models="google-gla:gemini-3.8-flash,google:gemini-3.5-flash-lite",
    )
    model = build_model(settings)
    assert isinstance(model, FallbackModel)

    single_settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_model="google-gla:gemini-4-hydrogen",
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
    db = Database(tmp_path / "test.db")
    await db.init()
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
