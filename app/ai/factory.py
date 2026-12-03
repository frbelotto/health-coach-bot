from __future__ import annotations

import os

from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel

from app.config import Settings


def ensure_provider_env(settings: Settings) -> None:
    """Garante que variáveis de ambiente esperadas pelos provedores (ex.: GEMINI_API_KEY) estejam populadas."""
    if settings.gemini_api_key and not os.environ.get("GEMINI_API_KEY"):
        os.environ["GEMINI_API_KEY"] = settings.gemini_api_key


def build_model(settings: Settings, *, for_coach: bool = False) -> Model | str:
    """Resolve o modelo principal e envolve com FallbackModel se houver fallbacks configurados."""
    ensure_provider_env(settings)
    primary = (
        settings.llm_coach_model.strip()
        if for_coach and settings.llm_coach_model.strip()
        else settings.llm_model.strip()
    )
    fallbacks = [m for m in settings.fallback_model_list if m != primary]
    if not fallbacks:
        return primary
    return FallbackModel(primary, *fallbacks)
