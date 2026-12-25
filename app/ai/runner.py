"""Shared timeout, telemetry, and diagnostic trace runner for Pydantic AI agents."""

import asyncio
import time
from collections.abc import Callable
from typing import Any

from pydantic_ai import Agent

from app.ai.errors import AIErrorAction, classify_ai_error
from app.observability import (
    TelemetryEventType,
    TelemetryStatus,
    current_observability_hub,
    current_user_id,
    track_ai_fallback,
)


def _extract_token_counts(result: Any) -> tuple[int | None, int | None]:
    """Read input/output token counts from a Pydantic AI RunResult when available."""
    usage_fn = getattr(result, "usage", None)
    if not callable(usage_fn):
        return None, None
    usage = usage_fn()
    if usage is None:
        return None, None
    in_tokens = getattr(usage, "input_tokens", None)
    out_tokens = getattr(usage, "output_tokens", None)
    if in_tokens is None:
        in_tokens = getattr(usage, "request_tokens", None)
    if out_tokens is None:
        out_tokens = getattr(usage, "response_tokens", None)
    return (
        int(in_tokens) if isinstance(in_tokens, (int, float)) else None,
        int(out_tokens) if isinstance(out_tokens, (int, float)) else None,
    )


def _extract_model_name(result: Any, fallback_model_name: str | None) -> str | None:
    """Resolve the model name actually returned by the provider response."""
    response = getattr(result, "response", None)
    resp_model = getattr(response, "model_name", None)
    if isinstance(resp_model, str) and resp_model.strip():
        return resp_model.strip()
    return fallback_model_name


async def run_agent_with_timeout[DepsT, OutputT](
    agent: Agent[DepsT, OutputT],
    prompt: Any,
    *,
    timeout: float,
    owns_agent: bool,
    deps: DepsT | None = None,
    message_history: Any = None,
    model_settings: Any = None,
    flow_name: TelemetryEventType | str | None = None,
    provider: str | None = None,
    model_name: str | None = None,
    user_input_excerpt: str | None = None,
    output_excerpt_fn: Callable[[Any], str] | None = None,
) -> Any:
    """Execute a Pydantic AI agent run under a timeout with optional telemetry and diagnostics.

    Intent:
        Centralize agent lifecycle management, latency measurement, token usage
        capture, fallback detection, and lean diagnostic tracing in one place
        so every AI flow emits exactly one telemetry event.

    Constraints:
        - When ``flow_name`` is omitted or no ``ObservabilityHub`` is bound,
          no telemetry or diagnostic trace is emitted.
        - Must never swallow or alter exceptions raised by the agent run.
    """
    run_kwargs: dict[str, Any] = {}
    if deps is not None:
        run_kwargs["deps"] = deps
    if message_history is not None:
        run_kwargs["message_history"] = message_history
    if model_settings is not None:
        run_kwargs["model_settings"] = model_settings

    hub = current_observability_hub.get() if flow_name is not None else None
    user_id = current_user_id.get()
    started = time.monotonic()

    with track_ai_fallback() as fallback_flag:
        try:
            if owns_agent:
                async with agent:
                    result = await asyncio.wait_for(
                        agent.run(prompt, **run_kwargs), timeout=timeout
                    )
            else:
                result = await asyncio.wait_for(agent.run(prompt, **run_kwargs), timeout=timeout)
        except Exception as exc:
            if hub is not None and flow_name is not None:
                latency_ms = round((time.monotonic() - started) * 1000)
                classification = classify_ai_error(exc)
                status = (
                    TelemetryStatus.RETRY_QUEUED
                    if classification.action != AIErrorAction.NONE
                    else TelemetryStatus.ERROR
                )
                hub.record_interaction(
                    user_id=user_id,
                    flow=str(flow_name),
                    provider=provider,
                    model=model_name,
                    fallback_used=fallback_flag[0],
                    status=str(status),
                    error_kind=classification.kind.value,
                    error_summary=classification.log_summary or exc.__class__.__name__,
                    user_input_excerpt=user_input_excerpt,
                    bot_output_excerpt=None,
                )
                await hub.emit_telemetry(
                    telegram_user_id=user_id,
                    event_type=flow_name,
                    status=status,
                    latency_ms=latency_ms,
                    provider=provider,
                    model_name=model_name,
                    error_kind=classification.kind.value,
                )
            raise

        if hub is not None and flow_name is not None:
            latency_ms = round((time.monotonic() - started) * 1000)
            in_tokens, out_tokens = _extract_token_counts(result)
            resolved_model = _extract_model_name(result, model_name)
            fallback_used = fallback_flag[0]
            status = TelemetryStatus.FALLBACK if fallback_used else TelemetryStatus.OK
            output_excerpt = None
            if output_excerpt_fn is not None:
                output_excerpt = output_excerpt_fn(result.output)
            elif isinstance(result.output, str):
                output_excerpt = result.output

            hub.record_interaction(
                user_id=user_id,
                flow=str(flow_name),
                provider=provider,
                model=resolved_model,
                fallback_used=fallback_used,
                status=str(status),
                user_input_excerpt=user_input_excerpt,
                bot_output_excerpt=output_excerpt,
            )
            await hub.emit_telemetry(
                telegram_user_id=user_id,
                event_type=flow_name,
                status=status,
                latency_ms=latency_ms,
                provider=provider,
                model_name=resolved_model,
                input_tokens=in_tokens,
                output_tokens=out_tokens,
            )

        return result
