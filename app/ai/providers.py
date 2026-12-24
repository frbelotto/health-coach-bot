from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_ai import Agent

from app.ai.errors import AIErrorKind, classify_ai_error

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_OPENROUTER_VARIANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_FORBIDDEN_MODEL_PREFIXES = ("http:", "https:", "file:")


class AllowedProvider(StrEnum):
    """SSRF-safe allowlist of official cloud LLM providers with fixed endpoints."""

    GOOGLE = "google"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OPENROUTER = "openrouter"
    GROQ = "groq"
    MISTRAL = "mistral"


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    """Default 3-tier model preset and UX metadata for an allowlisted provider."""

    provider: AllowedProvider
    display_name: str
    hint: str
    default_model: str
    fast_model: str
    coach_model: str
    fallback_models: tuple[str, ...]


PROVIDER_PRESETS: dict[AllowedProvider, ProviderPreset] = {
    AllowedProvider.GOOGLE: ProviderPreset(
        provider=AllowedProvider.GOOGLE,
        display_name="Google Gemini (Free Tier)",
        hint="Get a free API key at aistudio.google.com",
        default_model="gemini-3.8-flash",
        fast_model="gemini-3.5-flash-lite",
        coach_model="gemini-4-hydrogen",
        fallback_models=("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-4-hydrogen"),
    ),
    AllowedProvider.OPENAI: ProviderPreset(
        provider=AllowedProvider.OPENAI,
        display_name="OpenAI",
        hint="platform.openai.com",
        default_model="gpt-4o",
        fast_model="gpt-4o-mini",
        coach_model="gpt-4o",
        fallback_models=("gpt-4o-mini",),
    ),
    AllowedProvider.ANTHROPIC: ProviderPreset(
        provider=AllowedProvider.ANTHROPIC,
        display_name="Anthropic",
        hint="console.anthropic.com",
        default_model="claude-sonnet-4-5",
        fast_model="claude-haiku-4-5",
        coach_model="claude-sonnet-4-5",
        fallback_models=("claude-haiku-4-5",),
    ),
    AllowedProvider.OPENROUTER: ProviderPreset(
        provider=AllowedProvider.OPENROUTER,
        display_name="OpenRouter",
        hint="openrouter.ai/keys",
        default_model="google/gemini-2.5-flash",
        fast_model="google/gemini-2.5-flash-lite",
        coach_model="anthropic/claude-sonnet-4.5",
        fallback_models=("google/gemini-2.5-flash-lite",),
    ),
    AllowedProvider.GROQ: ProviderPreset(
        provider=AllowedProvider.GROQ,
        display_name="Groq",
        hint="console.groq.com",
        default_model="llama-3.3-70b-versatile",
        fast_model="llama-3.1-8b-instant",
        coach_model="llama-3.3-70b-versatile",
        fallback_models=("llama-3.1-8b-instant",),
    ),
    AllowedProvider.MISTRAL: ProviderPreset(
        provider=AllowedProvider.MISTRAL,
        display_name="Mistral",
        hint="console.mistral.ai",
        default_model="mistral-large-latest",
        fast_model="mistral-small-latest",
        coach_model="mistral-large-latest",
        fallback_models=("mistral-small-latest",),
    ),
}


def sanitize_model_name(raw_model: str, provider: AllowedProvider) -> str:
    """Normalize and validate a model identifier against SSRF/injection patterns."""
    cleaned = raw_model.strip()
    if not cleaned:
        raise ValueError("Model name cannot be empty.")
    lowered = cleaned.lower()
    if (
        any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
        or "://" in cleaned
        or ".." in cleaned
        or "@" in cleaned
        or lowered.startswith(_FORBIDDEN_MODEL_PREFIXES)
    ):
        raise ValueError(f"Invalid model identifier '{cleaned}'.")

    if ":" in cleaned:
        prefix, _, rest = cleaned.partition(":")
        if prefix.lower() == provider.value:
            cleaned = rest.strip()
            if not cleaned:
                raise ValueError(
                    f"Model '{raw_model.strip()}' does not match selected provider '{provider.value}'."
                )
        elif provider != AllowedProvider.OPENROUTER:
            raise ValueError(
                f"Model '{cleaned}' does not match selected provider '{provider.value}'."
            )

    variant_suffix = ""
    if ":" in cleaned:
        if provider != AllowedProvider.OPENROUTER:
            raise ValueError(
                f"Model '{raw_model.strip()}' does not match selected provider '{provider.value}'."
            )
        base_name, _, raw_variant = cleaned.partition(":")
        cleaned = base_name.strip()
        raw_variant = raw_variant.strip()
        if not cleaned or not raw_variant or not _OPENROUTER_VARIANT_RE.fullmatch(raw_variant):
            raise ValueError(f"Invalid model identifier '{raw_model.strip()}'.")
        variant_suffix = f":{raw_variant}"

    if cleaned.startswith("/") or cleaned.endswith("/") or not _MODEL_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid model identifier '{raw_model.strip()}'.")
    return f"{cleaned}{variant_suffix}"


def mask_api_key(secret: str | SecretStr) -> str:
    """Return a safe masked preview of an API key (e.g., 'AIza...9xQ2')."""
    raw = (secret.get_secret_value() if isinstance(secret, SecretStr) else secret).strip()
    if len(raw) >= 12:
        return f"{raw[:4]}...{raw[-4:]}"
    return "****"


class UserLLMConfig(BaseModel):
    """Per-user BYOK LLM configuration with strict SSRF-safe validation."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    provider: AllowedProvider
    api_key: SecretStr = Field(repr=False)
    default_model: str
    fast_model: str
    coach_model: str
    fallback_models: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_and_normalize(self) -> UserLLMConfig:
        raw_key = self.api_key.get_secret_value().strip()
        if not raw_key:
            raise ValueError("API key cannot be empty.")
        self.api_key = SecretStr(raw_key)
        self.default_model = sanitize_model_name(self.default_model, self.provider)
        self.fast_model = sanitize_model_name(self.fast_model, self.provider)
        self.coach_model = sanitize_model_name(self.coach_model, self.provider)

        deduped: list[str] = []
        seen: set[str] = set()
        for item in self.fallback_models:
            normalized = sanitize_model_name(item, self.provider)
            if normalized not in seen:
                seen.add(normalized)
                deduped.append(normalized)
        self.fallback_models = deduped
        return self

    @classmethod
    def from_preset(cls, provider: AllowedProvider, api_key: str) -> UserLLMConfig:
        """Build a UserLLMConfig initialized with the provider's recommended presets."""
        preset = PROVIDER_PRESETS[provider]
        return cls(
            provider=provider,
            api_key=SecretStr(api_key),
            default_model=preset.default_model,
            fast_model=preset.fast_model,
            coach_model=preset.coach_model,
            fallback_models=list(preset.fallback_models),
        )

    @property
    def masked_api_key(self) -> str:
        """Return a masked representation of the stored API key."""
        return mask_api_key(self.api_key)


class KeyValidationStatus(StrEnum):
    """Outcome of lightweight online BYOK API key verification."""

    VALID = "valid"
    INVALID_KEY = "invalid_key"
    TRANSIENT_WARNING = "transient_warning"


class KeyValidationResult(BaseModel):
    """Structured result from lightweight online BYOK key validation."""

    model_config = ConfigDict(frozen=True)

    status: KeyValidationStatus
    detail: str = ""


async def validate_provider_api_key(
    config: UserLLMConfig,
    *,
    probe: Callable[[UserLLMConfig], Awaitable[Any]] | None = None,
) -> KeyValidationResult:
    """Perform a lightweight online check against the configured provider without mutating os.environ."""
    from pydantic_ai.exceptions import OutputTokenLimitExceeded

    from app.ai.factory import build_single_model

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
    except Exception as exc:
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
