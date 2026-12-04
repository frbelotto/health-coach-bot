from __future__ import annotations

import os

from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel

from app.config import Settings


def ensure_provider_env(settings: Settings) -> None:
    """Garante que variáveis de ambiente esperadas pelos provedores (GOOGLE_API_KEY / GEMINI_API_KEY) estejam populadas."""
    if settings.gemini_api_key:
        os.environ.setdefault("GOOGLE_API_KEY", settings.gemini_api_key)
        os.environ.setdefault("GEMINI_API_KEY", settings.gemini_api_key)


def _normalize_model_name(name: str) -> str:
    cleaned = name.strip()
    if cleaned.startswith("google-gla:"):
        return "google:" + cleaned.removeprefix("google-gla:")
    return cleaned


def build_model(settings: Settings, *, for_coach: bool = False) -> Model | str:
    """Resolve o modelo principal e envolve com FallbackModel se houver fallbacks configurados."""
    ensure_provider_env(settings)
    raw_primary = (
        settings.llm_coach_model
        if for_coach and settings.llm_coach_model.strip()
        else settings.llm_model
    )
    primary = _normalize_model_name(raw_primary)
    fallbacks = [
        _normalize_model_name(m)
        for m in settings.fallback_model_list
        if _normalize_model_name(m) != primary
    ]
    if not fallbacks:
        return primary
    return FallbackModel(primary, *fallbacks)
