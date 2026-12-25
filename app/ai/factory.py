import asyncio
import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError, OutputTokenLimitExceeded, UserError
from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel
lazy from pydantic_ai.models.anthropic import AnthropicModel
lazy from pydantic_ai.models.google import GoogleModel
lazy from pydantic_ai.models.groq import GroqModel
lazy from pydantic_ai.models.mistral import MistralModel
lazy from pydantic_ai.models.openai import OpenAIChatModel
lazy from pydantic_ai.models.openrouter import OpenRouterModel
lazy from pydantic_ai.providers.anthropic import AnthropicProvider
lazy from pydantic_ai.providers.google import GoogleProvider
lazy from pydantic_ai.providers.groq import GroqProvider
lazy from pydantic_ai.providers.mistral import MistralProvider
lazy from pydantic_ai.providers.openai import OpenAIProvider
lazy from pydantic_ai.providers.openrouter import OpenRouterProvider

from app.ai.errors import AIErrorKind, classify_ai_error
from app.llm_types import (
    AllowedProvider,
    KeyValidationResult,
    KeyValidationStatus,
    UserLLMConfig,
)
from app.observability import mark_ai_fallback_triggered

logger = logging.getLogger(__name__)

_UNSUPPORTED_MEDIA_MARKERS = ("audio", "binary content", "not supported", "unsupported")


def _should_fallback_on_exception(exc: Exception) -> bool:
    """Return True when FallbackModel should advance to the next model and log a warning."""
    classification = classify_ai_error(exc)
    if classification.kind == AIErrorKind.INVALID_API_KEY:
        return False

    should_fallback = isinstance(exc, (ModelAPIError, NotImplementedError)) or (
        isinstance(exc, (UserError, RuntimeError))
        and any(marker in str(exc).lower() for marker in _UNSUPPORTED_MEDIA_MARKERS)
    )
    if not should_fallback:
        return False

    mark_ai_fallback_triggered()
    logger.warning(
        "Model fallback triggered (%s); trying next model...",
        classification.log_summary or exc.__class__.__name__,
    )
    return True


class ModelRole(StrEnum):
    """Logical model tier for quota optimization and task specialization."""

    FAST = "fast"
    DEFAULT = "default"
    COACH = "coach"


def _get_provider_spec(provider: AllowedProvider) -> tuple[type[Any], type[Model]]:
    match provider:
        case AllowedProvider.GOOGLE:
            return GoogleProvider, GoogleModel
        case AllowedProvider.OPENAI:
            return OpenAIProvider, OpenAIChatModel
        case AllowedProvider.ANTHROPIC:
            return AnthropicProvider, AnthropicModel
        case AllowedProvider.OPENROUTER:
            return OpenRouterProvider, OpenRouterModel
        case AllowedProvider.GROQ:
            return GroqProvider, GroqModel
        case AllowedProvider.MISTRAL:
            return MistralProvider, MistralModel
        case _:
            raise ValueError(f"Unsupported LLM provider '{provider}'.")


def _build_provider(provider: AllowedProvider, api_key: str) -> Any:
    """Instantiate a single per-request provider instance without touching os.environ."""
    provider_cls, _ = _get_provider_spec(provider)
    return provider_cls(api_key=api_key)


def _build_model_with_provider(
    provider: AllowedProvider,
    model_name: str,
    provider_instance: Any,
) -> Model:
    """Bind a model name to an existing provider instance to share one HTTP client pool."""
    _, model_cls = _get_provider_spec(provider)
    return model_cls(model_name, provider=provider_instance)  # type: ignore[call-arg]


def build_single_model(provider: AllowedProvider, model_name: str, api_key: str) -> Model:
    """Instantiate an explicit SSRF-safe Model/Provider pair without touching os.environ."""
    return _build_model_with_provider(
        provider,
        model_name,
        _build_provider(provider, api_key),
    )


def _resolve_primary_model_name(llm_config: UserLLMConfig, role: ModelRole) -> str:
    """Resolve the primary model identifier for a given role from a user's BYOK config."""
    if role == ModelRole.FAST:
        return llm_config.fast_model
    if role == ModelRole.COACH:
        return llm_config.coach_model
    return llm_config.default_model


def build_model(llm_config: UserLLMConfig, *, role: ModelRole = ModelRole.DEFAULT) -> Model:
    """Build a per-request Model or FallbackModel sharing a single Provider HTTP pool."""
    api_key = llm_config.api_key.get_secret_value()
    shared_provider = _build_provider(llm_config.provider, api_key)
    primary_name = _resolve_primary_model_name(llm_config, role)
    primary = _build_model_with_provider(llm_config.provider, primary_name, shared_provider)

    seen: set[str] = {primary_name}
    fallbacks: list[Model] = []
    for fallback_name in llm_config.fallback_models:
        if fallback_name not in seen:
            seen.add(fallback_name)
            fallbacks.append(
                _build_model_with_provider(llm_config.provider, fallback_name, shared_provider)
            )

    if not fallbacks:
        return primary
    return FallbackModel(primary, *fallbacks, fallback_on=_should_fallback_on_exception)


async def validate_provider_api_key(
    config: UserLLMConfig,
    *,
    probe: Callable[[UserLLMConfig], Awaitable[Any]] | None = None,
) -> KeyValidationResult:
    """Perform a lightweight online check against the configured provider without mutating os.environ."""

    async def _default_probe(cfg: UserLLMConfig) -> Any:
        model = build_single_model(
            cfg.provider,
            cfg.fast_model,
            cfg.api_key.get_secret_value(),
        )
        agent: Agent[None, str] = Agent(model=model, output_type=str, retries=0)
        async with agent:
            return await agent.run("Reply with OK.", model_settings={"max_tokens": 64})

    runner = probe or _default_probe
    try:
        await asyncio.wait_for(runner(config), timeout=15.0)
        return KeyValidationResult(status=KeyValidationStatus.VALID)
    except OutputTokenLimitExceeded:
        return KeyValidationResult(status=KeyValidationStatus.VALID)
    except TimeoutError:
        return KeyValidationResult(
            status=KeyValidationStatus.TRANSIENT_WARNING,
            detail="timeout",
        )
    except (ModelAPIError, UserError, RuntimeError, ValueError, OSError) as exc:
        classification = classify_ai_error(exc)
        if classification.kind == AIErrorKind.INVALID_API_KEY:
            return KeyValidationResult(
                status=KeyValidationStatus.INVALID_KEY,
                detail=classification.log_summary,
            )
        return KeyValidationResult(
            status=KeyValidationStatus.TRANSIENT_WARNING,
            detail=classification.log_summary or exc.__class__.__name__,
        )
