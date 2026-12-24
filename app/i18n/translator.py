from __future__ import annotations

import asyncio
import json

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.ai.factory import ModelRole, build_model
from app.ai.providers import UserLLMConfig

_PARSE_TIMEOUT_SECONDS = 30.0
_CATALOG_TIMEOUT_SECONDS = 90.0
_ANNOUNCEMENT_TIMEOUT_SECONDS = 30.0

ONBOARDING_PARSER_SYSTEM_PROMPT = """
You are an onboarding assistant that extracts a user's preferred language and timezone from natural language.

Rules:
- Normalize `language_code` to a valid BCP-47 tag (e.g., `pt-BR`, `en-US`, `es-ES`, `fr-FR`, `de-DE`).
  If the user gives a generic language without region (e.g., "Portuguese", "English", "Spanish"),
  choose the most standard/widely used tag (e.g., `pt-BR` or `pt-PT` based on city/context, `en-US`, `es-ES`).
- Set `language_name` to the human-readable native name of that language (e.g., `Português (Brasil)`, `English (US)`, `Español`).
- Resolve `iana_timezone` to a valid IANA timezone identifier (e.g., `America/Sao_Paulo`, `Europe/Lisbon`, `America/New_York`, `UTC`)
  from any city, country, region, UTC offset, or timezone name mentioned.
- If `existing_language_code`, `existing_language_name`, or `existing_timezone` are provided in the context,
  preserve them unless the user explicitly provides a replacement or correction.
- Set `missing_language=true` if no language can be determined (and none was already provided).
- Set `missing_timezone=true` if no timezone/city can be determined (and none was already provided).
- If a city/timezone is ambiguous or unclear, set `missing_timezone=true`, leave `iana_timezone=null`,
  and explain briefly in `ambiguity_note`.
""".strip()

CATALOG_TRANSLATOR_SYSTEM_PROMPT = """
You are a professional software localization specialist translating the UI of a personal Telegram health assistant.

Strict rules:
- Translate all entries in `buttons`, `commands`, and `messages` into the requested target language (`language_name` / `language_code`).
- Keep the exact `key` string unchanged for every entry and return every single key provided in the input.
- Use natural, idiomatic, typo-free UI phrasing. Keep inline `buttons` concise and action-oriented.
- Preserve ALL Python `.format(...)` placeholders (such as `{status}`, `{calories}`, `{title}`, `{rollback_note}`) EXACTLY as written — do NOT translate or rename placeholder keys inside `{...}`.
- Preserve ALL literal Telegram slash commands (`/start`, `/barcode`, `/today`, `/summary`, `/profile`, `/profile clear`, `/llm`, `/auth`, `/disconnect`, `/delete_data`, `/cancel`, `/invite`, `/users`, `/revoke`, `/announce`) verbatim.
- Preserve ALL Telegram HTML tags (`<b>`, `</b>`, `<i>`, `</i>`, `<code>`, `</code>`, `<a href="...">`, `</a>`) and emojis intact.
- NEVER convert HTML `<a href="...">...</a>` tags into Markdown `[label](url)` links, and ensure every opening HTML tag is properly closed with matching `>` and `</tag>`.
- Use actual newline characters for line breaks — NEVER double-escape newlines or quotes as literal `\\n` or `\\"`.
- NEVER leave English UI prose untranslated when translating into a non-English target language (keep brand/product names such as `Open Food Facts`, `Google Health`, `Tailscale`, `HENI`, and `Mini Health Coach` intact, while translating all surrounding UI prose).
- Translate "7-Day Meal & Tip Memory" / "Meal & Tip Consistency" using clear memory/consistency wording (never billing/charging terms).
- Keep standard metric units (`kcal`, `g`, `ml`, `min`) natural for the target language.
""".strip()


class OnboardingParseResult(BaseModel):
    """Structured extraction of preferred language and IANA timezone from user input."""

    language_code: str | None = Field(
        default=None,
        description="Normalized BCP-47 language tag (e.g., 'pt-BR', 'en-US', 'es-ES').",
    )
    language_name: str | None = Field(
        default=None,
        description="Human-readable native language name (e.g., 'Português (Brasil)').",
    )
    iana_timezone: str | None = Field(
        default=None,
        description="Valid IANA timezone identifier (e.g., 'America/Sao_Paulo', 'Europe/Lisbon').",
    )
    missing_language: bool = Field(
        default=False,
        description="True when preferred language is still missing or unclear.",
    )
    missing_timezone: bool = Field(
        default=False,
        description="True when timezone/city is still missing, invalid, or ambiguous.",
    )
    ambiguity_note: str = Field(
        default="",
        description="Short English explanation when timezone or language is ambiguous.",
    )


class TranslationEntry(BaseModel):
    """Single key-text translation entry for provider-agnostic structured output."""

    key: str = Field(description="Exact catalog key from the English template.")
    text: str = Field(description="Translated text in the target language.")


class TranslatedCatalogs(BaseModel):
    """Single-call structured translation output for all three UI catalogs."""

    buttons: list[TranslationEntry]
    commands: list[TranslationEntry]
    messages: list[TranslationEntry]

    def to_dicts(self) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """Convert entry lists into clean key -> text dictionaries."""
        return (
            {entry.key: entry.text for entry in self.buttons},
            {entry.key: entry.text for entry in self.commands},
            {entry.key: entry.text for entry in self.messages},
        )


def create_onboarding_parser_agent(llm_config: UserLLMConfig) -> Agent[None, OnboardingParseResult]:
    """Create the Pydantic AI agent that parses natural-language onboarding input."""
    return Agent(
        model=build_model(llm_config, role=ModelRole.FAST),
        output_type=OnboardingParseResult,
        system_prompt=ONBOARDING_PARSER_SYSTEM_PROMPT,
        retries=2,
    )


async def parse_onboarding_input(
    llm_config: UserLLMConfig,
    user_text: str,
    *,
    existing_language_code: str | None = None,
    existing_language_name: str | None = None,
    existing_timezone: str | None = None,
    agent: Agent[None, OnboardingParseResult] | None = None,
) -> OnboardingParseResult:
    """Parse natural-language language and timezone input, preserving prior resolved fields."""
    context_lines = [f"User input: {user_text}"]
    if existing_language_code or existing_language_name:
        context_lines.append(
            f"Already resolved language: {existing_language_name or ''} ({existing_language_code or ''})"
        )
    if existing_timezone:
        context_lines.append(f"Already resolved timezone: {existing_timezone}")

    prompt = "\n".join(context_lines)
    if agent is not None:
        result = await asyncio.wait_for(agent.run(prompt), timeout=_PARSE_TIMEOUT_SECONDS)
    else:
        async with create_onboarding_parser_agent(llm_config) as parser:
            result = await asyncio.wait_for(parser.run(prompt), timeout=_PARSE_TIMEOUT_SECONDS)
    return result.output


def create_catalog_translator_agent(
    llm_config: UserLLMConfig,
    *,
    role: ModelRole = ModelRole.FAST,
) -> Agent[None, TranslatedCatalogs]:
    """Create the Pydantic AI agent that translates all UI catalogs in a single call."""
    return Agent(
        model=build_model(llm_config, role=role),
        output_type=TranslatedCatalogs,
        system_prompt=CATALOG_TRANSLATOR_SYSTEM_PROMPT,
        retries=2,
    )


async def translate_all_catalogs(
    llm_config: UserLLMConfig,
    *,
    language_code: str,
    language_name: str,
    buttons: dict[str, str],
    commands: dict[str, str],
    messages: dict[str, str],
    repair_hints: dict[str, str] | None = None,
    role: ModelRole = ModelRole.FAST,
    agent: Agent[None, TranslatedCatalogs] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Translate buttons, commands, and messages in one structured LLM call."""
    payload = {
        "target_language_code": language_code,
        "target_language_name": language_name,
        "buttons": [{"key": k, "text": v} for k, v in buttons.items()],
        "commands": [{"key": k, "text": v} for k, v in commands.items()],
        "messages": [{"key": k, "text": v} for k, v in messages.items()],
    }
    prompt_parts = [f"Translate all entries into {language_name} ({language_code})."]
    if repair_hints:
        hint_lines = "\n".join(f"- {key}: {reason}" for key, reason in repair_hints.items())
        prompt_parts.append(
            "Previous translation attempts for these keys failed validation or remained untranslated. "
            "Fix every listed issue carefully while preserving placeholders and valid Telegram HTML:\n"
            f"{hint_lines}"
        )
    prompt_parts.append(
        f"Input catalogs JSON:\n{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )
    prompt = "\n\n".join(prompt_parts)
    if agent is not None:
        result = await asyncio.wait_for(agent.run(prompt), timeout=_CATALOG_TIMEOUT_SECONDS)
    else:
        async with create_catalog_translator_agent(llm_config, role=role) as translator:
            result = await asyncio.wait_for(
                translator.run(prompt), timeout=_CATALOG_TIMEOUT_SECONDS
            )
    return result.output.to_dicts()


ANNOUNCEMENT_TRANSLATOR_SYSTEM_PROMPT = """
You are a professional localization assistant translating a short operational Telegram notice from a group administrator.

Rules:
- Translate the notice naturally and accurately into the requested target language (`language_name` / `language_code`).
- If the source text is already written in the target language, return it unchanged.
- Preserve all Telegram slash commands (e.g., `/profile`, `/auth`, `/today`), URLs, numbers, and emojis verbatim.
- Preserve paragraph breaks and return ONLY the translated plain text (no Markdown code fences, no commentary).
""".strip()


def create_announcement_translator_agent(
    llm_config: UserLLMConfig,
    *,
    role: ModelRole = ModelRole.FAST,
) -> Agent[None, str]:
    """Create the Pydantic AI agent used to translate admin /announce messages per locale.

    Intent:
        Allow an administrator's broadcast notice to be localized once per
        recipient language using the admin's BYOK key.
    """
    return Agent(
        model=build_model(llm_config, role=role),
        output_type=str,
        system_prompt=ANNOUNCEMENT_TRANSLATOR_SYSTEM_PROMPT,
        retries=1,
    )


async def translate_announcement_text(
    llm_config: UserLLMConfig,
    *,
    text: str,
    language_code: str,
    language_name: str,
    role: ModelRole = ModelRole.FAST,
    agent: Agent[None, str] | None = None,
) -> str:
    """Translate an ad-hoc admin announcement into a single target locale.

    Intent:
        Produce a clean localized version of an admin broadcast text for a
        group of users sharing ``language_code``.

    Constraints:
        - Returns plain text without surrounding code fences or extra framing.
    """
    prompt = f"Target language: {language_name} ({language_code})\n\nMessage to translate:\n{text}"
    if agent is not None:
        result = await asyncio.wait_for(agent.run(prompt), timeout=_ANNOUNCEMENT_TIMEOUT_SECONDS)
    else:
        async with create_announcement_translator_agent(llm_config, role=role) as translator:
            result = await asyncio.wait_for(
                translator.run(prompt), timeout=_ANNOUNCEMENT_TIMEOUT_SECONDS
            )
    return result.output.strip()
