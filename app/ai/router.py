from __future__ import annotations

import asyncio

from pydantic_ai import Agent, BinaryContent

from app.ai.factory import ModelRole, build_model
from app.ai.models import IntentRoute
from app.ai.prompts import ROUTER_SYSTEM_PROMPT
from app.ai.providers import UserLLMConfig

_ROUTER_TIMEOUT_SECONDS = 30.0


def create_router_agent(llm_config: UserLLMConfig) -> Agent[None, IntentRoute]:
    """Create the Pydantic AI agent that classifies user messages into intents."""
    return Agent(
        model=build_model(llm_config, role=ModelRole.FAST),
        output_type=IntentRoute,
        system_prompt=ROUTER_SYSTEM_PROMPT,
        retries=2,
    )


async def classify_intent(
    llm_config: UserLLMConfig,
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[None, IntentRoute] | None = None,
) -> IntentRoute:
    """Classify free-form text or audio into meal logging, profile update, or coach chat."""
    router_agent = agent or create_router_agent(llm_config)
    parts: list[str | BinaryContent] = []
    if text:
        parts.append(text)
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))
    if not parts:
        parts.append("Hello")

    if agent is not None:
        result = await asyncio.wait_for(agent.run(parts), timeout=_ROUTER_TIMEOUT_SECONDS)
        return result.output

    async with router_agent:
        result = await asyncio.wait_for(router_agent.run(parts), timeout=_ROUTER_TIMEOUT_SECONDS)
        return result.output
