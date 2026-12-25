from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from pydantic_ai.exceptions import ModelHTTPError, UserError
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel

from app.ai.analyzer import create_analyzer_agent
from app.ai.coach import CoachDeps, create_coach_agent, generate_weekly_summary_text
from app.ai.factory import ModelRole, _should_fallback_on_exception, build_model
from app.ai.providers import AllowedProvider, UserLLMConfig
from app.ai.router import create_router_agent
from app.db import Database
from app.google_health.models import WeeklyHealthSummary
from app.i18n.translator import create_catalog_translator_agent, create_onboarding_parser_agent
from tests.conftest import TEST_FERNET_KEY, make_test_settings


def test_build_model_routes_each_role_without_mutating_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    cfg = UserLLMConfig(
        provider=AllowedProvider.GOOGLE,
        api_key=SecretStr("AIzaUserSpecificKey12345"),
        default_model="gemini-3.8-flash",
        fast_model="gemini-3.5-flash-lite",
        coach_model="gemini-4-hydrogen",
        fallback_models=[],
    )

    m_default = build_model(cfg, role=ModelRole.DEFAULT)
    m_fast = build_model(cfg, role=ModelRole.FAST)
    m_coach = build_model(cfg, role=ModelRole.COACH)

    assert isinstance(m_default, GoogleModel)
    assert isinstance(m_fast, GoogleModel)
    assert isinstance(m_coach, GoogleModel)
    assert m_default.model_name == "gemini-3.8-flash"
    assert m_fast.model_name == "gemini-3.5-flash-lite"
    assert m_coach.model_name == "gemini-4-hydrogen"
    assert "GEMINI_API_KEY" not in os.environ
    assert "GOOGLE_API_KEY" not in os.environ


def test_build_model_fallback_order_and_deduplication() -> None:
    cfg = UserLLMConfig(
        provider=AllowedProvider.OPENAI,
        api_key=SecretStr("sk-openai-user-123456"),
        default_model="gpt-4o",
        fast_model="gpt-4o-mini",
        coach_model="gpt-4o",
        fallback_models=["gpt-4o", "gpt-4o-mini", "gpt-4o-mini", "gpt-4.1-mini"],
    )

    model = build_model(cfg, role=ModelRole.DEFAULT)
    assert isinstance(model, FallbackModel)
    names = [m.model_name for m in model.models]
    assert names == ["gpt-4o", "gpt-4o-mini", "gpt-4.1-mini"]
    assert all(isinstance(m, OpenAIChatModel) for m in model.models)


def test_should_fallback_skips_invalid_api_key_and_handles_transient_or_media() -> None:
    assert _should_fallback_on_exception(ModelHTTPError(401, "m", "Unauthorized")) is False
    assert _should_fallback_on_exception(ModelHTTPError(403, "m", "Forbidden")) is False
    assert _should_fallback_on_exception(UserError("API_KEY_INVALID")) is False

    assert _should_fallback_on_exception(ModelHTTPError(503, "m", "Overloaded")) is True
    assert _should_fallback_on_exception(UserError("Audio input is not supported")) is True
    assert _should_fallback_on_exception(UserError("Invalid schema output")) is False


def test_agents_use_expected_model_roles() -> None:
    cfg = UserLLMConfig(
        provider=AllowedProvider.GOOGLE,
        api_key=SecretStr("AIzaUserSpecificKey12345"),
        default_model="gemini-3.8-flash",
        fast_model="gemini-3.5-flash-lite",
        coach_model="gemini-4-hydrogen",
        fallback_models=["gemini-3.8-flash", "gemini-3.5-flash-lite"],
    )

    router = create_router_agent(cfg)
    onb_parser = create_onboarding_parser_agent(cfg)
    translator = create_catalog_translator_agent(cfg)
    analyzer = create_analyzer_agent(cfg, language="pt-BR")
    coach = create_coach_agent(cfg, language="pt-BR")

    assert isinstance(router.model, FallbackModel)
    assert router.model.models[0].model_name == "gemini-3.5-flash-lite"
    assert isinstance(onb_parser.model, FallbackModel)
    assert onb_parser.model.models[0].model_name == "gemini-3.5-flash-lite"
    assert isinstance(translator.model, FallbackModel)
    assert translator.model.models[0].model_name == "gemini-3.5-flash-lite"
    assert isinstance(analyzer.model, FallbackModel)
    assert analyzer.model.models[0].model_name == "gemini-3.8-flash"
    assert isinstance(coach.model, FallbackModel)
    assert coach.model.models[0].model_name == "gemini-4-hydrogen"


@pytest.mark.asyncio
async def test_generate_weekly_summary_uses_coach_role_with_preloaded_summary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    cfg = UserLLMConfig.from_preset(AllowedProvider.GOOGLE, "AIzaUserSpecificKey12345")
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    deps = CoachDeps(
        settings=settings,
        llm_config=cfg,
        db=db,
        gh_client=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_user_id=100,
        language="pt-BR",
    )
    from datetime import date

    from pydantic_ai.models.test import TestModel

    seen_roles: list[ModelRole] = []

    def spy_build_model(
        llm_config: UserLLMConfig, *, role: ModelRole = ModelRole.DEFAULT
    ) -> TestModel:
        seen_roles.append(role)
        return TestModel(custom_output_text="Resumo OK")

    monkeypatch.setattr("app.ai.coach.build_model", spy_build_model)
    summary = WeeklyHealthSummary(start_date=date(2026, 12, 1), end_date=date(2026, 12, 7))
    out = await generate_weekly_summary_text(deps, preloaded_summary=summary)
    assert out == "Resumo OK"
    assert seen_roles == [ModelRole.COACH]
