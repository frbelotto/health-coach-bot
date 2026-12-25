"""Shared timeout and async context-manager runner for Pydantic AI agents."""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic_ai import Agent


async def run_agent_with_timeout[DepsT, OutputT](
    agent: Agent[DepsT, OutputT],
    prompt: Any,
    *,
    timeout: float,
    owns_agent: bool,
    deps: DepsT | None = None,
    message_history: Any = None,
    model_settings: Any = None,
) -> Any:
    """Execute a Pydantic AI agent run under a timeout, closing owned agents."""
    run_kwargs: dict[str, Any] = {}
    if deps is not None:
        run_kwargs["deps"] = deps
    if message_history is not None:
        run_kwargs["message_history"] = message_history
    if model_settings is not None:
        run_kwargs["model_settings"] = model_settings

    if owns_agent:
        async with agent:
            return await asyncio.wait_for(agent.run(prompt, **run_kwargs), timeout=timeout)
    return await asyncio.wait_for(agent.run(prompt, **run_kwargs), timeout=timeout)
