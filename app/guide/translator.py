"""Lazy BYOK structured translation for the user onboarding guide catalog."""

from __future__ import annotations

import json

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.ai.factory import ModelRole, build_model
from app.ai.providers import UserLLMConfig

GUIDE_TRANSLATOR_SYSTEM_PROMPT = """
You are a professional software localization specialist translating the user onboarding guide and Telegram invite caption of Mini Health Coach.

Strict rules:
- Translate every entry in `entries` (and every entry in `command_descriptions`, when provided) into the target language (`target_language_name` / `target_language_code`).
- Keep every `key` string EXACTLY unchanged and return every key provided in the input.
- Preserve ALL Python `.format(...)` placeholders (`{invite_url}`, `{invite_ttl_days}`, `{undo_retention_days}`, `{build_id}`, `{locale}`, `{page}`, `{total}`) EXACTLY as written — never translate or rename placeholder keys inside `{...}`.
- Preserve ALL literal Telegram slash commands (`/start`, `/barcode`, `/today`, `/summary`, `/profile`, `/profile clear`, `/llm`, `/auth`, `/disconnect`, `/delete_data`) verbatim.
- Preserve ALL Markdown formatting (`**bold**`, `` `code` ``, `[label](https://...)`) and ALL `https://...` URLs intact.
- For `invite_caption.*` keys only, preserve Telegram HTML tags (`<b>`, `</b>`, `<code>`, `</code>`, `<a href="...">`, `</a>`) and emojis intact — NEVER convert HTML `<a href="...">` tags into Markdown links.
- Keep brand/technical tokens intact: `Mini Health Coach`, `Google Health`, `Google Gemini`, `Open Food Facts`, `Tailscale`, `ZoneInfo`, `ACCOUNT_NOT_LINKED`, `BYOK`, `DEFAULT`, `FAST`, `COACH`, `FALLBACKS`, `HH:MM`.
- Use real newline characters (`\\n` in JSON strings, never literal double-escaped `\\\\n`).
- Never leave English prose untranslated when translating into a non-English target language.
""".strip()


class GuideTranslationEntry(BaseModel):
    """Single key-text translation entry for the onboarding guide catalog."""

    key: str = Field(description="Exact catalog key from the English guide template.")
    text: str = Field(description="Translated text in the target language.")


class TranslatedGuideCatalog(BaseModel):
    """Single-call structured translation output for the onboarding guide."""

    entries: list[GuideTranslationEntry]
    command_descriptions: list[GuideTranslationEntry] = Field(default_factory=list)

    def to_dicts(self) -> tuple[dict[str, str], dict[str, str]]:
        """Convert translated entry lists into key -> text mappings."""
        return (
            {entry.key: entry.text for entry in self.entries},
            {entry.key: entry.text for entry in self.command_descriptions},
        )


def create_guide_translator_agent(
    llm_config: UserLLMConfig,
    *,
    role: ModelRole = ModelRole.FAST,
) -> Agent[None, TranslatedGuideCatalog]:
    """Create the Pydantic AI agent that translates the onboarding guide catalog."""
    return Agent(
        model=build_model(llm_config, role=role),
        output_type=TranslatedGuideCatalog,
        system_prompt=GUIDE_TRANSLATOR_SYSTEM_PROMPT,
        retries=2,
    )


async def translate_guide_catalog(
    llm_config: UserLLMConfig,
    *,
    language_code: str,
    language_name: str,
    entries: dict[str, str],
    command_descriptions: dict[str, str] | None = None,
    repair_hints: dict[str, str] | None = None,
    role: ModelRole = ModelRole.FAST,
    agent: Agent[None, TranslatedGuideCatalog] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Translate onboarding guide strings (and optional command descriptions) in one LLM call."""
    translator = agent or create_guide_translator_agent(llm_config, role=role)
    payload: dict[str, object] = {
        "target_language_code": language_code,
        "target_language_name": language_name,
        "entries": [{"key": k, "text": v} for k, v in entries.items()],
    }
    if command_descriptions:
        payload["command_descriptions"] = [
            {"key": k, "text": v} for k, v in command_descriptions.items()
        ]

    prompt_parts = [f"Translate all guide entries into {language_name} ({language_code})."]
    if repair_hints:
        hint_lines = "\n".join(f"- {key}: {reason}" for key, reason in repair_hints.items())
        prompt_parts.append(
            "Previous translation attempts for these keys failed validation or remained untranslated. "
            "Fix every listed issue carefully while preserving placeholders, commands, URLs, and tags:\n"
            f"{hint_lines}"
        )
    prompt_parts.append(f"Input guide JSON:\n{json.dumps(payload, ensure_ascii=False, indent=2)}")
    result = await translator.run("\n\n".join(prompt_parts))
    return result.output.to_dicts()
