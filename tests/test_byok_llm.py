from __future__ import annotations

from pathlib import Path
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
from app.ai.providers import (
    AllowedProvider,
    KeyValidationStatus,
    UserLLMConfig,
    mask_api_key,
)
from app.db import Database
from app.i18n.service import I18nService
from app.telegram.features.llm_setup import cmd_llm, handle_llm_callback, handle_llm_text_input
from app.telegram.features.profile import cmd_profile
from app.telegram.handlers import handle_text
from tests.conftest import TEST_FERNET_KEY, make_test_settings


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
    tmp_path: Path,
) -> None:
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    i18n = I18nService(settings.i18n_locales_dir)

    bot_data = {"settings": settings, "db": db, "i18n": i18n}
    ctx = SimpleNamespace(bot_data=bot_data, args=[])

    # 1. /llm opens provider selection
    reply_html = AsyncMock()
    await cmd_llm(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=reply_html),
        ),
        ctx,
    )
    assert "Configure Your AI Provider" in reply_html.await_args.args[0]

    # 2. User picks OpenAI
    edit_mock = AsyncMock()
    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="llm:pick:openai",
                answer=AsyncMock(),
                edit_message_text=edit_mock,
            ),
        ),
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
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text=raw_key,
                delete=delete_mock,
                reply_html=key_reply_html,
                reply_text=AsyncMock(),
            ),
        ),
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
    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="llm:tier:fast",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    await handle_llm_text_input(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text="openai:gpt-4.1-mini",
                reply_html=AsyncMock(),
                reply_text=AsyncMock(),
                chat=SimpleNamespace(send_action=AsyncMock()),
            ),
        ),
        ctx,
    )
    updated = await db.get_user_llm_config(100)
    assert updated is not None and updated.fast_model == "gpt-4.1-mini"

    # 5. Reset presets restores gpt-4o-mini
    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="llm:reset",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    reset = await db.get_user_llm_config(100)
    assert reset is not None and reset.fast_model == "gpt-4o-mini"

    # 6. Remove key -> 0-LLM /profile still works, AI handle_text prompts /llm
    await handle_llm_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="llm:delete_confirm",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    assert await db.get_user_llm_config(100) is None

    profile_reply = AsyncMock()
    await cmd_profile(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=profile_reply, reply_text=AsyncMock()),
        ),
        ctx,
    )
    profile_reply.assert_awaited_once()

    ai_reply = AsyncMock()
    await handle_text(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text="How many calories did I eat today?",
                reply_text=ai_reply,
                chat=SimpleNamespace(send_action=AsyncMock()),
            ),
        ),
        ctx,
    )
    ai_reply.assert_awaited_once()
    assert "/llm" in ai_reply.await_args.args[0]


def test_sanitize_model_name_openrouter_variant_tags() -> None:
    """OpenRouter allows one optional :variant suffix while other providers reject colons."""
    from app.ai.providers import sanitize_model_name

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
    tmp_path: Path,
) -> None:
    """Group -1 should pass the authorized UserRecord into handle_llm_callback to avoid a 3rd DB lookup."""
    from telegram.constants import ChatType
    from telegram.ext import ApplicationHandlerStop

    from app.telegram.features.onboarding import handle_onboarding_callback

    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    i18n = I18nService(settings.i18n_locales_dir)

    get_user_calls = 0
    original_get_user = db.get_user

    async def counting_get_user(user_id: int):
        nonlocal get_user_calls
        get_user_calls += 1
        return await original_get_user(user_id)

    monkeypatch.setattr(db, "get_user", counting_get_user)

    ctx = SimpleNamespace(bot_data={"settings": settings, "db": db, "i18n": i18n})
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(type=ChatType.PRIVATE),
        callback_query=SimpleNamespace(
            data="llm:back",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=SimpleNamespace(chat=SimpleNamespace(type=ChatType.PRIVATE)),
        ),
    )

    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(update, ctx)

    assert get_user_calls <= 2
