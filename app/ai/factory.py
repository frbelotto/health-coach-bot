from __future__ import annotations

import logging
from enum import StrEnum

from pydantic_ai.exceptions import ModelAPIError, UserError
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.groq import GroqModel
from pydantic_ai.models.mistral import MistralModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.groq import GroqProvider
from pydantic_ai.providers.mistral import MistralProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openrouter import OpenRouterProvider

from app.ai.errors import AIErrorKind, classify_ai_error
from app.ai.providers import AllowedProvider, UserLLMConfig

logger = logging.getLogger(__name__)

_UNSUPPORTED_MEDIA_MARKERS = ("audio", "binary content", "not supported", "unsupported")


def _should_fallback_on_exception(exc: Exception) -> bool:
    """Return True when FallbackModel should advance to the next model and log a warning."""
    if classify_ai_error(exc).kind == AIErrorKind.INVALID_API_KEY:
        return False

    should_fallback = isinstance(exc, (ModelAPIError, NotImplementedError)) or (
        isinstance(exc, (UserError, RuntimeError))
        and any(marker in str(exc).lower() for marker in _UNSUPPORTED_MEDIA_MARKERS)
    )
    if not should_fallback:
        return False

    model_name = getattr(exc, "model_name", None)
    status_code = getattr(exc, "status_code", None)
    if isinstance(model_name, str) and model_name.strip():
        detail = (
            str(status_code)
            if isinstance(status_code, int) and status_code > 0
            else exc.__class__.__name__
        )
        label = f"{model_name.strip()}={detail}"
    else:
        label = f"{exc.__class__.__name__}: {str(exc)[:120]}"
    logger.warning("Model fallback triggered (%s); trying next model...", label)
    return True


class ModelRole(StrEnum):
    """Logical model tier for quota optimization and task specialization."""

    FAST = "fast"
    DEFAULT = "default"
    COACH = "coach"


def build_single_model(provider: AllowedProvider, model_name: str, api_key: str) -> Model:
    """Instantiate an explicit SSRF-safe Model/Provider pair without touching os.environ."""
    if provider == AllowedProvider.GOOGLE:
        return GoogleModel(model_name, provider=GoogleProvider(api_key=api_key))
    if provider == AllowedProvider.OPENAI:
        return OpenAIChatModel(model_name, provider=OpenAIProvider(api_key=api_key))
    if provider == AllowedProvider.ANTHROPIC:
        return AnthropicModel(model_name, provider=AnthropicProvider(api_key=api_key))
    if provider == AllowedProvider.OPENROUTER:
        return OpenRouterModel(model_name, provider=OpenRouterProvider(api_key=api_key))
    if provider == AllowedProvider.GROQ:
        return GroqModel(model_name, provider=GroqProvider(api_key=api_key))
    if provider == AllowedProvider.MISTRAL:
        return MistralModel(model_name, provider=MistralProvider(api_key=api_key))
    raise ValueError(f"Unsupported LLM provider '{provider}'.")


def _resolve_primary_model_name(llm_config: UserLLMConfig, role: ModelRole) -> str:
    """Resolve the primary model identifier for a given role from a user's BYOK config."""
    if role == ModelRole.FAST:
        return llm_config.fast_model
    if role == ModelRole.COACH:
        return llm_config.coach_model
    return llm_config.default_model


def build_model(llm_config: UserLLMConfig, *, role: ModelRole = ModelRole.DEFAULT) -> Model:
    """Build a per-request Model or FallbackModel using the user's explicit BYOK credentials."""
    api_key = llm_config.api_key.get_secret_value()
    primary_name = _resolve_primary_model_name(llm_config, role)
    primary = build_single_model(llm_config.provider, primary_name, api_key)

    seen: set[str] = {primary_name}
    fallbacks: list[Model] = []
    for fallback_name in llm_config.fallback_models:
        if fallback_name not in seen:
            seen.add(fallback_name)
            fallbacks.append(build_single_model(llm_config.provider, fallback_name, api_key))

    if not fallbacks:
        return primary
    return FallbackModel(primary, *fallbacks, fallback_on=_should_fallback_on_exception)
