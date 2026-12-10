from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr, ValidationError
from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.test import TestModel

import app.ai.coach as coach_module
import app.ai.factory as factory_module
import app.i18n.translator as translator_module
from app.ai.analyzer import create_analyzer_agent
from app.ai.coach import CoachDeps, create_coach_agent, generate_weekly_summary_text
from app.ai.factory import (
    ModelRole,
    build_model,
    ensure_provider_env,
    validate_configured_models,
)
from app.ai.router import create_router_agent
from app.config import Settings
from app.google_health.models import WeeklyHealthSummary
from app.i18n.translator import (
    create_catalog_translator_agent,
    create_onboarding_parser_agent,
)


@pytest.fixture
def clean_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure no provider API keys or base URLs leak from the host environment."""
    for key in Settings.provider_env_keys():
        monkeypatch.delenv(key, raising=False)


def _model_name_of(agent_model: Model | str | None) -> str:
    """Return the resolved model name regardless of whether Agent stores str or Model."""
    if isinstance(agent_model, str):
        return agent_model
    assert agent_model is not None
    return agent_model.model_name


def test_settings_captures_provider_env_from_dotenv_without_leaking_secrets(
    clean_provider_env: None,
    tmp_path: Path,
) -> None:
    """Load explicit .env provider fields and expose provider_env without leaking API secrets."""
    assert Settings.provider_env_keys() == (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "DEEPSEEK_API_KEY",
        "OLLAMA_BASE_URL",
    )

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "GEMINI_API_KEY=sk-gemini-secret-111",
                "GOOGLE_API_KEY=sk-google-secret-222",
                "OPENAI_API_KEY=sk-openai-secret-123",
                "OPENAI_BASE_URL=http://127.0.0.1:8000/v1",
                "anthropic_api_key=sk-ant-secret-456",
                "OPENROUTER_API_KEY=sk-openrouter-secret-333",
                "OLLAMA_BASE_URL=http://127.0.0.1:11434/v1",
                "DEEPSEEK_API_KEY=sk-deepseek-789",
                "GROQ_API_KEY=",
                "MISTRAL_API_KEY=   ",
                "UNRELATED_ENV_VAR=ignore-me",
                "LLM_MODEL=openai:gpt-4o-mini",
                "LLM_FAST_MODEL=groq:llama-3.1-8b-instant",
                "LLM_COACH_MODEL=anthropic:claude-3-5-sonnet-latest",
            ]
        ),
        encoding="utf-8",
    )

    settings = Settings(_env_file=env_file)

    assert settings.gemini_api_key.get_secret_value() == "sk-gemini-secret-111"
    assert settings.google_api_key.get_secret_value() == "sk-google-secret-222"
    assert settings.openai_api_key.get_secret_value() == "sk-openai-secret-123"
    assert isinstance(settings.openai_base_url, str)
    assert settings.openai_base_url == "http://127.0.0.1:8000/v1"
    assert settings.anthropic_api_key.get_secret_value() == "sk-ant-secret-456"
    assert settings.openrouter_api_key.get_secret_value() == "sk-openrouter-secret-333"
    assert isinstance(settings.ollama_base_url, str)
    assert settings.ollama_base_url == "http://127.0.0.1:11434/v1"
    assert settings.deepseek_api_key.get_secret_value() == "sk-deepseek-789"

    assert set(settings.provider_env.keys()) == {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "OLLAMA_BASE_URL",
        "DEEPSEEK_API_KEY",
    }
    assert isinstance(settings.provider_env["OPENAI_API_KEY"], SecretStr)
    assert isinstance(settings.provider_env["OPENAI_BASE_URL"], SecretStr)
    assert isinstance(settings.provider_env["OLLAMA_BASE_URL"], SecretStr)
    assert settings.provider_env["GEMINI_API_KEY"].get_secret_value() == "sk-gemini-secret-111"
    assert settings.provider_env["GOOGLE_API_KEY"].get_secret_value() == "sk-google-secret-222"
    assert settings.provider_env["OPENAI_API_KEY"].get_secret_value() == "sk-openai-secret-123"
    assert settings.provider_env["OPENAI_BASE_URL"].get_secret_value() == "http://127.0.0.1:8000/v1"
    assert settings.provider_env["ANTHROPIC_API_KEY"].get_secret_value() == "sk-ant-secret-456"
    assert (
        settings.provider_env["OPENROUTER_API_KEY"].get_secret_value() == "sk-openrouter-secret-333"
    )
    assert (
        settings.provider_env["OLLAMA_BASE_URL"].get_secret_value() == "http://127.0.0.1:11434/v1"
    )
    assert settings.provider_env["DEEPSEEK_API_KEY"].get_secret_value() == "sk-deepseek-789"
    assert "GROQ_API_KEY" not in settings.provider_env
    assert "MISTRAL_API_KEY" not in settings.provider_env
    assert "UNRELATED_ENV_VAR" not in settings.provider_env

    serialized = f"{repr(settings)} {str(settings)}"
    for leaked in (
        "sk-gemini-secret-111",
        "sk-google-secret-222",
        "sk-openai-secret-123",
        "sk-ant-secret-456",
        "sk-openrouter-secret-333",
        "sk-deepseek-789",
    ):
        assert leaked not in serialized

    assert "http://127.0.0.1:8000/v1" in repr(settings)
    assert "http://127.0.0.1:11434/v1" in repr(settings)

    trimmed = Settings(
        _env_file=None,
        openai_api_key="  sk-trimmed  ",
        groq_api_key="  gsk-trimmed  ",
        mistral_api_key="  msk-trimmed  ",
        ollama_base_url="  http://127.0.0.1:11434/v1  ",
    )
    assert set(trimmed.provider_env.keys()) == {
        "OPENAI_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "OLLAMA_BASE_URL",
    }
    assert trimmed.provider_env["OPENAI_API_KEY"].get_secret_value() == "sk-trimmed"
    assert trimmed.provider_env["GROQ_API_KEY"].get_secret_value() == "gsk-trimmed"
    assert trimmed.provider_env["MISTRAL_API_KEY"].get_secret_value() == "msk-trimmed"
    assert trimmed.provider_env["OLLAMA_BASE_URL"].get_secret_value() == "http://127.0.0.1:11434/v1"

    trimmed_serialized = f"{repr(trimmed)} {str(trimmed)}"
    assert "sk-trimmed" not in trimmed_serialized
    assert "gsk-trimmed" not in trimmed_serialized
    assert "msk-trimmed" not in trimmed_serialized


def test_settings_validation_error_hides_provider_secrets(
    clean_provider_env: None,
    tmp_path: Path,
) -> None:
    """Ensure ValidationError on invalid fields never leaks captured provider secrets."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENAI_API_KEY=sk-secret-value\nALLOWED_TELEGRAM_USER_ID=not-an-int\n",
        encoding="utf-8",
    )

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=env_file)

    assert "sk-secret-value" not in str(exc_info.value)


def test_settings_default_model_tiers(clean_provider_env: None) -> None:
    """Verify default values for the 3-tier model configuration and fallback list."""
    settings = Settings(_env_file=None)

    assert settings.llm_model == "google:gemini-3.8-flash"
    assert settings.llm_fast_model == "google:gemini-3.8-flash"
    assert settings.llm_coach_model == "google:gemini-3.8-flash"
    assert settings.fallback_model_list == [
        "google:gemini-3.8-flash",
        "google:gemini-3.5-flash-lite",
        "google:gemini-4-hydrogen",
    ]


def test_settings_normalizes_and_inherits_optional_llm_models(
    clean_provider_env: None,
) -> None:
    """Trim LLM model IDs and inherit llm_model when optional tier fields are empty or whitespace."""
    inherited = Settings(
        _env_file=None,
        llm_model="  openai:gpt-4o-mini  ",
        llm_fast_model="",
        llm_coach_model="   ",
    )
    assert inherited.llm_model == "openai:gpt-4o-mini"
    assert inherited.llm_fast_model == "openai:gpt-4o-mini"
    assert inherited.llm_coach_model == "openai:gpt-4o-mini"

    mixed = Settings(
        _env_file=None,
        llm_model="  openai:gpt-4o-mini  ",
        llm_fast_model="  groq:llama-3.1-8b-instant  ",
        llm_coach_model="  ",
    )
    assert mixed.llm_model == "openai:gpt-4o-mini"
    assert mixed.llm_fast_model == "groq:llama-3.1-8b-instant"
    assert mixed.llm_coach_model == "openai:gpt-4o-mini"


def test_ensure_provider_env_exports_without_overwriting_existing(
    clean_provider_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Export provider_env via setdefault so existing container/host env vars take precedence."""
    monkeypatch.setenv("OPENAI_API_KEY", "docker-key")
    settings = Settings(
        _env_file=None,
        openai_api_key="dotenv-key",
        anthropic_api_key="ant-key",
    )

    ensure_provider_env(settings)

    assert os.environ["OPENAI_API_KEY"] == "docker-key"
    assert os.environ["ANTHROPIC_API_KEY"] == "ant-key"


def test_build_model_routes_each_role_and_inherits_default_when_empty(
    clean_provider_env: None,
) -> None:
    """Route FAST, DEFAULT, and COACH roles independently and fall back to llm_model when empty."""
    tiered = Settings(
        _env_file=None,
        llm_model="google:gemini-3.8-flash",
        llm_fast_model="google:gemini-3.5-flash-lite",
        llm_coach_model="google:gemini-4-hydrogen",
        llm_fallback_models="",
    )
    assert build_model(tiered, role=ModelRole.FAST) == "google:gemini-3.5-flash-lite"
    assert build_model(tiered, role=ModelRole.DEFAULT) == "google:gemini-3.8-flash"
    assert build_model(tiered, role=ModelRole.COACH) == "google:gemini-4-hydrogen"

    inherited = Settings(
        _env_file=None,
        llm_model="google:gemini-3.8-flash",
        llm_fast_model="",
        llm_coach_model="",
        llm_fallback_models="",
    )
    assert build_model(inherited, role=ModelRole.FAST) == "google:gemini-3.8-flash"
    assert build_model(inherited, role=ModelRole.DEFAULT) == "google:gemini-3.8-flash"
    assert build_model(inherited, role=ModelRole.COACH) == "google:gemini-3.8-flash"


def test_build_model_option1_fallback_order_and_deduplication(
    clean_provider_env: None,
) -> None:
    """Build FallbackModel in Option 1 resilience order with deduplication."""
    settings = Settings(
        _env_file=None,
        gemini_api_key="test-key",
        llm_model="google:gemini-3.8-flash",
        llm_fast_model="google:gemini-3.5-flash-lite",
        llm_coach_model="google:gemini-4-hydrogen",
        llm_fallback_models=(
            "google:gemini-3.8-flash,"
            "google:gemini-3.5-flash-lite,"
            "google:gemini-4-hydrogen,"
            "google:gemini-3.8-flash"
        ),
    )

    coach_model = build_model(settings, role=ModelRole.COACH)
    default_model = build_model(settings, role=ModelRole.DEFAULT)
    fast_model = build_model(settings, role=ModelRole.FAST)

    assert isinstance(coach_model, FallbackModel)
    assert isinstance(default_model, FallbackModel)
    assert isinstance(fast_model, FallbackModel)

    assert [m.model_name for m in coach_model.models] == [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
    ]
    assert [m.model_name for m in default_model.models] == [
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
    ]
    assert [m.model_name for m in fast_model.models] == [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
    ]


def test_build_model_supports_cross_provider_without_google_key(
    clean_provider_env: None,
) -> None:
    """Allow mixing non-Google primary and fallback providers with no Gemini key configured."""
    settings = Settings(
        _env_file=None,
        openai_api_key="sk-test",
        anthropic_api_key="sk-ant-test",
        llm_model="openai:gpt-4o-mini",
        llm_fallback_models="anthropic:claude-3-5-haiku-latest",
    )

    model = build_model(settings)

    assert isinstance(model, FallbackModel)
    assert [m.model_name for m in model.models] == [
        "gpt-4o-mini",
        "claude-3-5-haiku-latest",
    ]


def test_validate_configured_models_deduplicates_and_succeeds(
    clean_provider_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate each unique configured model once at startup."""
    settings = Settings(
        _env_file=None,
        openai_api_key="sk-test",
        llm_model="openai:gpt-4o-mini",
        llm_fast_model="openai:gpt-4o-mini",
        llm_coach_model="openai:gpt-4o",
        llm_fallback_models="openai:gpt-4o-mini,openai:gpt-4o",
    )

    real_infer = factory_module.infer_model
    seen_calls: list[str] = []

    def spy_infer(model_id: str) -> object:
        seen_calls.append(model_id)
        return real_infer(model_id)

    monkeypatch.setattr(factory_module, "infer_model", spy_infer)

    validate_configured_models(settings)

    assert seen_calls == ["openai:gpt-4o-mini", "openai:gpt-4o"]


def test_settings_fails_fast_on_empty_llm_model(
    clean_provider_env: None,
    tmp_path: Path,
) -> None:
    """Fail fast with ValidationError when LLM_MODEL is empty or whitespace without leaking secrets."""
    with pytest.raises(ValidationError, match="LLM_MODEL"):
        Settings(_env_file=None, llm_model="", llm_fallback_models="")

    with pytest.raises(ValidationError, match="LLM_MODEL"):
        Settings(_env_file=None, llm_model="   ", llm_fallback_models="")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENAI_API_KEY=sk-secret-value\nLLM_MODEL=   \n",
        encoding="utf-8",
    )

    with pytest.raises(ValidationError, match="LLM_MODEL") as exc_info:
        Settings(_env_file=env_file)

    assert "sk-secret-value" not in str(exc_info.value)


def test_validate_configured_models_fails_fast_on_missing_credentials(
    clean_provider_env: None,
) -> None:
    """Fail fast when the configured provider lacks required credentials in env."""
    settings = Settings(
        _env_file=None,
        llm_model="openai:gpt-4o-mini",
        llm_fallback_models="",
    )

    with pytest.raises(RuntimeError, match="Invalid or unconfigured model"):
        validate_configured_models(settings)


def test_validate_configured_models_fails_fast_on_missing_sdk(
    clean_provider_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail fast with an actionable message when a provider SDK extra is missing."""
    settings = Settings(
        _env_file=None,
        openai_api_key="sk-test",
        llm_model="openai:gpt-4o-mini",
        llm_fallback_models="",
    )

    def raise_import_error(model_id: str) -> object:
        raise ImportError("missing extra")

    monkeypatch.setattr(factory_module, "infer_model", raise_import_error)

    with pytest.raises(RuntimeError, match="uninstalled provider SDK"):
        validate_configured_models(settings)


def test_agents_use_expected_model_roles(clean_provider_env: None) -> None:
    """Ensure every agent factory binds to its designated ModelRole tier."""
    settings = Settings(
        _env_file=None,
        openai_api_key="sk-test",
        llm_fast_model="openai:gpt-4o-mini",
        llm_model="openai:gpt-4.1-mini",
        llm_coach_model="openai:gpt-4o",
        llm_fallback_models="",
    )

    router_agent = create_router_agent(settings)
    onboarding_agent = create_onboarding_parser_agent(settings)
    analyzer_agent = create_analyzer_agent(settings, language="pt-BR")
    translator_agent = create_catalog_translator_agent(settings)
    coach_agent = create_coach_agent(settings, language="pt-BR")

    assert _model_name_of(router_agent.model) == "gpt-4o-mini"
    assert _model_name_of(onboarding_agent.model) == "gpt-4o-mini"
    assert _model_name_of(analyzer_agent.model) == "gpt-4.1-mini"
    assert _model_name_of(translator_agent.model) == "gpt-4o-mini"
    assert _model_name_of(coach_agent.model) == "gpt-4o"


def test_catalog_translator_uses_fast_role(
    clean_provider_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify create_catalog_translator_agent requests ModelRole.FAST from build_model."""
    settings = Settings(_env_file=None, llm_fallback_models="")
    recorded_roles: list[ModelRole] = []

    def fake_build_model(
        cfg: Settings,
        *,
        role: ModelRole = ModelRole.DEFAULT,
    ) -> TestModel:
        recorded_roles.append(role)
        return TestModel()

    monkeypatch.setattr(translator_module, "build_model", fake_build_model)

    agent = create_catalog_translator_agent(settings)

    assert recorded_roles == [ModelRole.FAST]
    assert isinstance(agent.model, TestModel)


@pytest.mark.asyncio
async def test_generate_weekly_summary_uses_coach_role_with_preloaded_summary(
    clean_provider_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify generate_weekly_summary_text requests ModelRole.COACH and runs tool-free."""
    settings = Settings(_env_file=None, llm_fallback_models="")
    recorded_roles: list[ModelRole] = []

    def fake_build_model(
        cfg: Settings,
        *,
        role: ModelRole = ModelRole.DEFAULT,
    ) -> TestModel:
        recorded_roles.append(role)
        return TestModel()

    monkeypatch.setattr(coach_module, "build_model", fake_build_model)

    deps = CoachDeps(
        settings=settings,
        db=SimpleNamespace(get_user_profile=AsyncMock(return_value=None)),
        gh_client=SimpleNamespace(),
        telegram_user_id=1,
        language="pt-BR",
    )
    summary = WeeklyHealthSummary(start_date=date(2026, 12, 1), end_date=date(2026, 12, 7))

    output = await generate_weekly_summary_text(deps, preloaded_summary=summary)

    assert recorded_roles == [ModelRole.COACH]
    assert isinstance(output, str)
    assert output
