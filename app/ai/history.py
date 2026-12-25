"""Conversation history sanitization, trimming, and deserialization for AI agents."""

from __future__ import annotations

import logging
from dataclasses import replace

from pydantic import ValidationError
from pydantic_ai import BinaryContent
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelRequestPart,
    RetryPromptPart,
    SystemPromptPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)

OMITTED_MEDIA_PLACEHOLDER = "[Audio/media attachment omitted from history]"
OMITTED_SNAPSHOT_PLACEHOLDER = "[Previous Google Health snapshot omitted from history]"
OMITTED_TOOL_RETURN_PLACEHOLDER = "[Previous tool payload omitted from history]"
HEALTH_SNAPSHOT_PREFIX = "[Today's Google Health snapshot"
PROFILE_CONTEXT_PREFIX = "[User profile context:"
RECENT_TIPS_PREFIX = "[Recent saved meal coach tips:"
STRATEGY_CONTEXT_PREFIX = "[30-Day Strategy Telemetry:"
_MAX_STORED_TOOL_RETURN_CHARS = 1000

logger = logging.getLogger(__name__)


def _is_valid_history_start(msg: ModelMessage) -> bool:
    """Return True when a message can safely start a provider conversation history."""
    if not isinstance(msg, ModelRequest):
        return False
    has_user_prompt = any(isinstance(part, UserPromptPart) for part in msg.parts)
    has_tool_or_retry = any(
        isinstance(part, (ToolReturnPart, RetryPromptPart)) for part in msg.parts
    )
    return has_user_prompt and not has_tool_or_retry


def _trim_history_start(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Drop leading messages until history starts on a valid standalone user turn."""
    idx = 0
    while idx < len(messages) and not _is_valid_history_start(messages[idx]):
        idx += 1
    return messages[idx:]


def trim_history(messages: list[ModelMessage], limit: int) -> list[ModelMessage]:
    """Keep only the last N messages while ensuring history starts on a valid user request."""
    if len(messages) <= limit:
        return _trim_history_start(messages)
    return _trim_history_start(messages[-limit:])


def _is_snapshot_or_profile_part(text: str) -> bool:
    return (
        text.startswith(HEALTH_SNAPSHOT_PREFIX)
        or text.startswith(PROFILE_CONTEXT_PREFIX)
        or text.startswith(RECENT_TIPS_PREFIX)
        or text.startswith(STRATEGY_CONTEXT_PREFIX)
    )


def strip_system_prompt_parts(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Remove persisted SystemPromptPart entries so dynamic agent instructions always apply."""
    cleaned: list[ModelMessage] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            cleaned.append(msg)
            continue
        new_parts = [part for part in msg.parts if not isinstance(part, SystemPromptPart)]
        if not new_parts:
            continue
        if len(new_parts) != len(msg.parts):
            cleaned.append(replace(msg, parts=new_parts))
        else:
            cleaned.append(msg)
    return _trim_history_start(cleaned)


def load_sanitized_history(raw_history: str | None) -> list[ModelMessage] | None:
    """Deserialize persisted coach history JSON safely, recovering from corrupt payloads."""
    if not raw_history:
        return None
    try:
        parsed_history = ModelMessagesTypeAdapter.validate_json(raw_history.encode("utf-8"))
    except ValidationError, ValueError:
        logger.warning("Ignoring corrupt coach_messages JSON history from SQLite")
        return None
    return strip_system_prompt_parts(parsed_history) or None


def sanitize_history_for_storage(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Strip SystemPromptPart, BinaryContent, large snapshots, and oversized tool payloads."""
    sanitized: list[ModelMessage] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            sanitized.append(msg)
            continue

        new_parts: list[ModelRequestPart] = []
        parts_changed = False
        for part in msg.parts:
            if isinstance(part, SystemPromptPart):
                parts_changed = True
                continue
            if isinstance(part, ToolReturnPart):
                if len(str(part.content)) > _MAX_STORED_TOOL_RETURN_CHARS:
                    new_parts.append(replace(part, content=OMITTED_TOOL_RETURN_PLACEHOLDER))
                    parts_changed = True
                else:
                    new_parts.append(part)
                continue
            if isinstance(part, UserPromptPart):
                if isinstance(part.content, str):
                    if _is_snapshot_or_profile_part(part.content):
                        new_parts.append(replace(part, content=OMITTED_SNAPSHOT_PLACEHOLDER))
                        parts_changed = True
                    else:
                        new_parts.append(part)
                else:
                    new_content: list[UserContent] = []
                    content_changed = False
                    for item in part.content:
                        if isinstance(item, BinaryContent):
                            new_content.append(OMITTED_MEDIA_PLACEHOLDER)
                            content_changed = True
                        elif isinstance(item, str) and _is_snapshot_or_profile_part(item):
                            new_content.append(OMITTED_SNAPSHOT_PLACEHOLDER)
                            content_changed = True
                        else:
                            new_content.append(item)
                    if content_changed:
                        new_parts.append(replace(part, content=new_content))
                        parts_changed = True
                    else:
                        new_parts.append(part)
            else:
                new_parts.append(part)

        if not new_parts:
            continue
        if parts_changed:
            sanitized.append(replace(msg, parts=new_parts))
        else:
            sanitized.append(msg)

    return _trim_history_start(sanitized)
