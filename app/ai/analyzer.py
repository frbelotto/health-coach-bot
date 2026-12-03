from __future__ import annotations

import io
from datetime import datetime

from PIL import Image, ImageOps
from pydantic_ai import Agent, BinaryContent
from pydantic_ai.messages import ModelMessagesTypeAdapter

from app.ai.factory import build_model
from app.ai.models import MealAnalysisResult
from app.ai.prompts import ANALYZER_SYSTEM_PROMPT
from app.config import Settings


def optimize_image_bytes(raw_bytes: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """Redimensiona e normaliza orientação EXIF de fotos do iPhone para economizar tokens."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        elif img.mode == "L":
            img = img.convert("RGB")
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


def create_analyzer_agent(settings: Settings) -> Agent[None, MealAnalysisResult]:
    return Agent(
        model=build_model(settings),
        output_type=MealAnalysisResult,
        system_prompt=ANALYZER_SYSTEM_PROMPT,
        output_retries=2,
    )


async def analyze_new_meal(
    settings: Settings,
    *,
    now_local: datetime,
    caption_or_text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[None, MealAnalysisResult] | None = None,
) -> tuple[MealAnalysisResult, str]:
    """Analisa uma nova refeição (foto/áudio/texto) e retorna (resultado, message_history_json)."""
    analyzer = agent or create_analyzer_agent(settings)
    context_header = (
        f"Horário atual do usuário: {now_local.isoformat()} "
        f"(fuso horário: {settings.user_timezone})."
    )
    parts: list[str | BinaryContent] = [context_header]
    if caption_or_text:
        parts.append(f"Texto/legenda do usuário: {caption_or_text}")
    if image_bytes:
        parts.append(BinaryContent(data=image_bytes, media_type="image/jpeg"))
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    result = await analyzer.run(parts)
    history_json = result.all_messages_json().decode("utf-8")
    return result.output, history_json


async def refine_meal(
    settings: Settings,
    *,
    now_local: datetime,
    previous_history_json: str | None,
    current_draft: MealAnalysisResult,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[None, MealAnalysisResult] | None = None,
) -> tuple[MealAnalysisResult, str]:
    """Refina um rascunho existente mantendo o histórico da conversa e mídia ativa."""
    analyzer = agent or create_analyzer_agent(settings)
    history = (
        ModelMessagesTypeAdapter.validate_json(previous_history_json.encode("utf-8"))
        if previous_history_json
        else None
    )

    parts: list[str | BinaryContent] = [
        (
            f"Horário atual: {now_local.isoformat()} ({settings.user_timezone}). "
            f"Rascunho atual JSON: {current_draft.model_dump_json()}. "
            "Aplique o ajuste solicitado pelo usuário mantendo os demais dados consistentes."
        )
    ]
    if refinement_text:
        parts.append(f"Ajuste do usuário: {refinement_text}")
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    result = await analyzer.run(parts, message_history=history)
    updated_history_json = result.all_messages_json().decode("utf-8")
    return result.output, updated_history_json
