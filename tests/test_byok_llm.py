from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from pydantic_ai.exceptions import ModelHTTPError, UserError
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.groq import GroqModel
from pydantic_ai.models.mistral import MistralModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.models.test import TestModel
from telegram.constants import ChatType
from telegram.ext import ApplicationHandlerStop

from app.ai.analyzer import create_analyzer_agent
from app.ai.coach import CoachDeps, create_coach_agent, generate_weekly_summary_text
from app.ai.errors import AIErrorKind, classify_ai_error
from app.ai.factory import (
    ModelRole,
    _should_fallback_on_exception,
    build_model,
    build_single_model,
    validate_provider_api_key,
)
from app.ai.router import create_router_agent
from app.config import Settings
from app.db import Database
from app.google_health.models import WeeklyHealthSummary
from app.i18n.service import I18nService
from app.i18n.translator import create_catalog_translator_agent, create_onboarding_parser_agent
from app.llm_types import (
    PROVIDER_PRESETS,
    AllowedProvider,
    KeyValidationStatus,
    UserLLMConfig,
    mask_api_key,
    sanitize_model_name,
)
from app.telegram.features.llm_setup import cmd_llm, handle_llm_callback, handle_llm_text_input
from app.telegram.features.onboarding import handle_onboarding_callback
from app.telegram.features.profile import cmd_profile
from app.telegram.handlers import handle_text
from tests.conftest import (
    make_callback_update,
    make_context,
    make_db,
    make_test_settings,
    make_update,
)


@pytest.mark.parametrize(
    ("provider", "expected_cls"),
    [
        (AllowedProvider.GOOGLE, GoogleModel),
        (AllowedProvider.OPENAI, OpenAIChatModel),
        (AllowedProvider.ANTHROPIC, AnthropicModel),
        (AllowedProvider.OPENROUTER, OpenRouterModel),
        (AllowedProvider.GROQ, GroqModel),
        (AllowedProvider.MISTRAL, MistralModel),
    ],
)
def test_all_allowlisted_providers_instantiate_explicit_models(
    provider: AllowedProvider,
    expected_cls: type[object],
) -> None:
    cfg = UserLLMConfig.from_preset(provider, "sk-test-provider-key-12345")
    model = build_single_model(provider, cfg.default_model, cfg.api_key.get_secret_value())
    assert isinstance(model, expected_cls)


@pytest.mark.asyncio
async def test_validate_provider_api_key_outcomes() -> None:
    cfg = UserLLMConfig.from_preset(AllowedProvider.GOOGLE, "AIzaTestKey1234567890")

    ok = await validate_provider_api_key(cfg, probe=AsyncMock(return_value="OK"))
    assert ok.status == KeyValidationStatus.VALID

    invalid_401 = await validate_provider_api_key(
        cfg, probe=AsyncMock(side_effect=ModelHTTPError(401, "m", "Unauthorized"))
    )
    assert invalid_401.status == KeyValidationStatus.INVALID_KEY

    invalid_gemini = await validate_provider_api_key(
        cfg,
        probe=AsyncMock(side_effect=ModelHTTPError(400, "m", "API_KEY_INVALID")),
    )
    assert invalid_gemini.status == KeyValidationStatus.INVALID_KEY
    assert classify_ai_error(ModelHTTPError(400, "m", "API_KEY_INVALID")).kind == (
        AIErrorKind.INVALID_API_KEY
    )

    transient = await validate_provider_api_key(
        cfg, probe=AsyncMock(side_effect=ModelHTTPError(429, "m", "Rate limit"))
    )
    assert transient.status == KeyValidationStatus.TRANSIENT_WARNING

    timed_out = await validate_provider_api_key(cfg, probe=AsyncMock(side_effect=TimeoutError()))
    assert timed_out.status == KeyValidationStatus.TRANSIENT_WARNING


@pytest.mark.asyncio
async def test_llm_full_chat_flow_customize_reset_and_remove(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    db: Database,
    i18n: I18nService,
) -> None:
    ctx = make_context(settings=settings, db=db, i18n=i18n)

    # 1. /llm opens provider selection
    reply_html = AsyncMock()
    await cmd_llm(make_update(reply_html=reply_html), ctx)
    assert "Configure Your AI Provider" in reply_html.await_args.args[0]

    # 2. User picks OpenAI
    edit_mock = AsyncMock()
    await handle_llm_callback(
        make_callback_update("llm:pick:openai", edit_message_text=edit_mock),
        ctx,
    )
    assert "Send your API key" in edit_mock.await_args.kwargs["text"]

    # 3. User sends key -> message is deleted immediately, validated, saved encrypted
    monkeypatch.setattr(
        "app.telegram.features.llm_setup.validate_provider_api_key",
        AsyncMock(return_value=SimpleNamespace(status=KeyValidationStatus.VALID, detail="")),
    )
    delete_mock = AsyncMock()
    key_reply_html = AsyncMock()
    raw_key = "sk-proj-RealLookingSecretKey9876"
    handled = await handle_llm_text_input(
        make_update(raw_key, delete=delete_mock, reply_html=key_reply_html),
        ctx,
    )
    assert handled is True
    delete_mock.assert_awaited_once()
    saved_panel = key_reply_html.await_args_list[0].args[0]
    assert mask_api_key(raw_key) in saved_panel
    assert raw_key not in saved_panel

    stored = await db.get_user_llm_config(100)
    assert stored is not None
    assert stored.provider == AllowedProvider.OPENAI
    assert stored.default_model == "gpt-4o"

    # 4. Customize FAST tier -> gpt-4.1-mini
    await handle_llm_callback(make_callback_update("llm:tier:fast"), ctx)
    await handle_llm_text_input(make_update("openai:gpt-4.1-mini"), ctx)
    updated = await db.get_user_llm_config(100)
    assert updated is not None and updated.fast_model == "gpt-4.1-mini"

    # 5. Reset presets restores gpt-4o-mini
    await handle_llm_callback(make_callback_update("llm:reset"), ctx)
    reset = await db.get_user_llm_config(100)
    assert reset is not None and reset.fast_model == "gpt-4o-mini"

    # 6. Remove key -> 0-LLM /profile still works, AI handle_text prompts /llm
    await handle_llm_callback(make_callback_update("llm:delete_confirm"), ctx)
    assert await db.get_user_llm_config(100) is None

    profile_reply = AsyncMock()
    await cmd_profile(make_update(reply_html=profile_reply), ctx)
    profile_reply.assert_awaited_once()

    ai_reply = AsyncMock()
    await handle_text(
        make_update("How many calories did I eat today?", reply_text=ai_reply),
        ctx,
    )
    ai_reply.assert_awaited_once()
    assert "/llm" in ai_reply.await_args.args[0]


def test_sanitize_model_name_openrouter_variant_tags() -> None:
    """OpenRouter allows one optional :variant suffix while other providers reject colons."""
    assert (
        sanitize_model_name("google/gemini-2.5-flash:free", AllowedProvider.OPENROUTER)
        == "google/gemini-2.5-flash:free"
    )
    assert (
        sanitize_model_name("openrouter:google/gemini-2.5-flash:beta", AllowedProvider.OPENROUTER)
        == "google/gemini-2.5-flash:beta"
    )
    with pytest.raises(ValueError):
        sanitize_model_name("gpt-4o:free", AllowedProvider.OPENAI)
    with pytest.raises(ValueError):
        sanitize_model_name("google/gemini-2.5-flash:free:extra", AllowedProvider.OPENROUTER)
    with pytest.raises(ValueError):
        sanitize_model_name("http://evil/model:free", AllowedProvider.OPENROUTER)
    with pytest.raises(ValueError):
        sanitize_model_name("google/gemini-2.5-flash:", AllowedProvider.OPENROUTER)


@pytest.mark.asyncio
async def test_llm_callback_from_group_minus_one_avoids_redundant_user_lookup(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    db: Database,
    i18n: I18nService,
) -> None:
    """Group -1 should pass the authorized UserRecord into handle_llm_callback to avoid a 3rd DB lookup."""
    get_user_calls = 0
    original_get_user = db.get_user

    async def counting_get_user(user_id: int):
        nonlocal get_user_calls
        get_user_calls += 1
        return await original_get_user(user_id)

    monkeypatch.setattr(db, "get_user", counting_get_user)

    ctx = make_context(settings=settings, db=db, i18n=i18n)
    update = make_callback_update("llm:back", chat_type=ChatType.PRIVATE)

    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(update, ctx)

    assert get_user_calls <= 2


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
    settings = make_test_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=100, db_path=settings.database_path)
    cfg = UserLLMConfig.from_preset(AllowedProvider.GOOGLE, "AIzaUserSpecificKey12345")
    deps = CoachDeps(
        settings=settings,
        llm_config=cfg,
        db=db,
        gh_client=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_user_id=100,
        language="pt-BR",
    )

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


def test_google_preset_uses_gemini_helium_and_buffer_fallback_order() -> None:
    preset = PROVIDER_PRESETS[AllowedProvider.GOOGLE]
    assert preset.default_model == "gemini-helium"
    assert preset.fast_model == "gemini-3.5-flash-lite"
    assert preset.coach_model == "gemini-4-hydrogen"
    assert preset.fallback_models == (
        "gemini-3.8-flash",
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
    )

    cfg = UserLLMConfig.from_preset(AllowedProvider.GOOGLE, "AIzaUserSpecificKey12345")

    m_default = build_model(cfg, role=ModelRole.DEFAULT)
    m_coach = build_model(cfg, role=ModelRole.COACH)
    m_fast = build_model(cfg, role=ModelRole.FAST)

    assert isinstance(m_default, FallbackModel)
    assert [m.model_name for m in m_default.models] == [
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
    ]
    assert isinstance(m_coach, FallbackModel)
    assert [m.model_name for m in m_coach.models] == [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-helium",
        "gemini-3.5-flash-lite",
    ]
    assert isinstance(m_fast, FallbackModel)
    assert [m.model_name for m in m_fast.models] == [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-helium",
        "gemini-4-hydrogen",
    ]
