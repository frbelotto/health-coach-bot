from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.groq import GroqModel
from pydantic_ai.models.mistral import MistralModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openrouter import OpenRouterModel

from app.ai.errors import AIErrorKind, classify_ai_error
from app.ai.factory import build_single_model, validate_provider_api_key
from app.config import Settings
from app.db import Database
from app.i18n.service import I18nService
from app.llm_types import (
    AllowedProvider,
    KeyValidationStatus,
    UserLLMConfig,
    mask_api_key,
)
from app.telegram.features.llm_setup import cmd_llm, handle_llm_callback, handle_llm_text_input
from app.telegram.features.profile import cmd_profile
from app.telegram.handlers import handle_text
from tests.conftest import make_callback_update, make_context, make_update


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
    from app.llm_types import sanitize_model_name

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
    from telegram.constants import ChatType
    from telegram.ext import ApplicationHandlerStop

    from app.telegram.features.onboarding import handle_onboarding_callback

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
