from __future__ import annotations

import os
from enum import StrEnum

from pydantic_ai.exceptions import UserError
from pydantic_ai.models import Model, infer_model
from pydantic_ai.models.fallback import FallbackModel

from app.config import Settings


class ModelRole(StrEnum):
    """Logical model tier for quota optimization and task specialization."""

    FAST = "fast"
    DEFAULT = "default"
    COACH = "coach"


def ensure_provider_env(settings: Settings) -> None:
    """Export configured provider env vars without overwriting existing environment variables."""
    for raw_name, secret in settings.provider_env.items():
        env_name = raw_name.strip().upper()
        value = secret.get_secret_value().strip()
        if env_name and value:
            os.environ.setdefault(env_name, value)


def _resolve_primary_model(settings: Settings, role: ModelRole) -> str:
    """Resolve the primary model identifier for a given role, falling back to llm_model."""
    if role == ModelRole.FAST and settings.llm_fast_model.strip():
        return settings.llm_fast_model.strip()
    if role == ModelRole.COACH and settings.llm_coach_model.strip():
        return settings.llm_coach_model.strip()
    return settings.llm_model.strip()


def build_model(settings: Settings, *, role: ModelRole = ModelRole.DEFAULT) -> Model | str:
    """Resolve the primary model for the role and wrap it with FallbackModel if fallbacks are configured."""
    ensure_provider_env(settings)
    primary = _resolve_primary_model(settings, role)
    seen: set[str] = {primary}
    fallbacks: list[str] = []
    for fallback in settings.fallback_model_list:
        if fallback not in seen:
            seen.add(fallback)
            fallbacks.append(fallback)
    if not fallbacks:
        return primary
    return FallbackModel(primary, *fallbacks)


def validate_configured_models(settings: Settings) -> None:
    """Export provider env vars and fail fast if any configured model lacks a valid SDK or credentials."""
    ensure_provider_env(settings)
    primary_default = settings.llm_model.strip()
    if not primary_default:
        raise RuntimeError(
            "LLM_MODEL must be set in <provider>:<model> format (e.g., 'google:gemini-3.8-flash')."
        )

    candidates: list[str] = [primary_default]
    for raw in (settings.llm_fast_model, settings.llm_coach_model, *settings.fallback_model_list):
        model_id = raw.strip()
        if model_id:
            candidates.append(model_id)

    seen: set[str] = set()
    unique_models: list[str] = []
    for model_id in candidates:
        if model_id not in seen:
            seen.add(model_id)
            unique_models.append(model_id)

    for model_id in unique_models:
        try:
            infer_model(model_id)
        except ImportError as exc:
            raise RuntimeError(
                f"Configured model '{model_id}' requires an uninstalled provider SDK: {exc}. "
                "Install the matching pydantic-ai-slim extra or update LLM_* settings."
            ) from exc
        except (UserError, ValueError) as exc:
            raise RuntimeError(
                f"Invalid or unconfigured model '{model_id}': {exc}"
            ) from exc
