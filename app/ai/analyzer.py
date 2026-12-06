from __future__ import annotations

import io
from datetime import datetime

from PIL import Image, ImageOps
from pydantic_ai import Agent, BinaryContent
from pydantic_ai.messages import ModelMessagesTypeAdapter

from app.ai.factory import ModelRole, build_model
from app.ai.models import MealAnalysisResult
from app.ai.prompts import build_analyzer_system_prompt
from app.config import Settings


def optimize_image_bytes(raw_bytes: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """Resize and normalize EXIF orientation of photos to save tokens."""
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


def create_analyzer_agent(
    settings: Settings,
    *,
    language: str = "en-US",
) -> Agent[None, MealAnalysisResult]:
    """Create the Pydantic AI agent responsible for meal and hydration analysis."""
    active_language = language.strip() or "en-US"
    return Agent(
        model=build_model(settings, role=ModelRole.DEFAULT),
        output_type=MealAnalysisResult,
        system_prompt=build_analyzer_system_prompt(active_language),
        retries=2,
    )


async def analyze_new_meal(
    settings: Settings,
    *,
    now_local: datetime,
    caption_or_text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    language: str = "en-US",
    iana_timezone: str = "UTC",
    agent: Agent[None, MealAnalysisResult] | None = None,
) -> tuple[MealAnalysisResult, str]:
    """Analyze a new meal (photo/audio/text) and return (result, message_history_json)."""
    analyzer = agent or create_analyzer_agent(settings, language=language)
    context_header = (
        f"User current local time: {now_local.isoformat()} "
        f"(timezone: {iana_timezone})."
    )
    parts: list[str | BinaryContent] = [context_header]
    if caption_or_text:
        parts.append(f"User text/caption: {caption_or_text}")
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
    language: str = "en-US",
    iana_timezone: str = "UTC",
    agent: Agent[None, MealAnalysisResult] | None = None,
) -> tuple[MealAnalysisResult, str]:
    """Refine an existing meal draft while preserving conversation history and active media."""
    analyzer = agent or create_analyzer_agent(settings, language=language)
    history = (
        ModelMessagesTypeAdapter.validate_json(previous_history_json.encode("utf-8"))
        if previous_history_json
        else None
    )

    parts: list[str | BinaryContent] = [
        (
            f"Current local time: {now_local.isoformat()} ({iana_timezone}). "
            f"Current draft JSON: {current_draft.model_dump_json()}. "
            "Apply the user's requested adjustment while keeping all other details consistent."
        )
    ]
    if refinement_text:
        parts.append(f"User adjustment: {refinement_text}")
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    result = await analyzer.run(parts, message_history=history)
    updated_history_json = result.all_messages_json().decode("utf-8")
    return result.output, updated_history_json
