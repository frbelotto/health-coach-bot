"""Lazy BYOK translation and disk cache for the forwardable Telegram invite guide."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic_ai import Agent

from app.ai.errors import AIErrorClassification, AIErrorKind, classify_ai_error
from app.ai.factory import ModelRole, build_model
from app.ai.providers import UserLLMConfig
from app.i18n._common import (
    HTML_TAG_STRIP_RE,
    TEMPLATES_DIR,
    LocalizedCacheBase,
    atomic_write_json,
    diagnose_translation_issue,
    is_english_code,
    is_valid_telegram_html,
    load_json_dict,
    looks_untranslated,
    normalize_language_code,
    normalize_translation,
)

logger = logging.getLogger(__name__)

INVITE_GUIDE_TEMPLATE_PATH = TEMPLATES_DIR / "invite_guide.html"
TELEGRAM_MAX_MESSAGE_LEN = 4096
_INVITE_GUIDE_TIMEOUT_SECONDS = 60.0

_CODE_FENCE_RE = re.compile(r"^```(?:html)?\s*\n(.*?)\n```$", re.DOTALL | re.IGNORECASE)
_URL_TOKEN_RE = re.compile(r"https?://[^\s<>()\[\]`\"']+")
_SLASH_CMD_RE = re.compile(r"(?<![A-Za-z0-9_./<])(/[a-z][a-z0-9_]*)\b")
_MAX_SUMMARY_LEN = 180

INVITE_GUIDE_TRANSLATOR_SYSTEM_PROMPT = """
You are a professional software localization specialist translating a forwardable Telegram onboarding guide for Mini Health Coach.

Strict rules:
- Translate the entire Telegram HTML message into the requested target language (`language_name` / `language_code`).
- Preserve ALL Python `.format(...)` placeholders (`{invite_url}`, `{invite_ttl_days}`, `{undo_retention_days}`) EXACTLY as written — never translate or rename placeholder keys inside `{...}`.
- Preserve ALL literal Telegram slash commands (`/llm`, `/auth`, `/barcode`, `/today`, `/summary`, `/profile`, `/profile clear`, `/disconnect`, `/delete_data`) verbatim.
- Preserve ALL `https://...` URLs (`https://aistudio.google.com/`, `https://developers.google.com/health/setup`) intact.
- Preserve ALL Telegram HTML tags (`<b>`, `</b>`, `<i>`, `</i>`, `<code>`, `</code>`, `<a href="...">`, `</a>`, `&amp;`) and emojis intact — NEVER convert HTML `<a href="...">` tags into Markdown links.
- Keep brand/technical tokens intact: `Mini Health Coach`, `Google Health`, `Google Gemini`, `ACCOUNT_NOT_LINKED`.
- Use real newline characters and return ONLY the raw translated Telegram HTML string without Markdown code fences.
""".strip()

InviteGuideTranslatorFn = Callable[..., Awaitable[str]]


def _strip_code_fence(text: str) -> str:
    match = _CODE_FENCE_RE.match(text.strip())
    return match.group(1).strip() if match else text.strip()


def _extract_urls(text: str) -> set[str]:
    return {m.group(0).rstrip(".,;:!?/") for m in _URL_TOKEN_RE.finditer(text)}


def _extract_slash_commands(text: str) -> set[str]:
    stripped = HTML_TAG_STRIP_RE.sub(" ", text)
    stripped = _URL_TOKEN_RE.sub(" ", stripped)
    return {m.group(1) for m in _SLASH_CMD_RE.finditer(stripped)}


@dataclass(frozen=True, slots=True)
class RenderedInviteGuide:
    """Rendered Telegram HTML invite guide plus fallback metadata for admin alerts."""

    html: str
    locale: str
    fallback_reason: str | None = None

    @property
    def is_fallback_english(self) -> bool:
        """Return True when the rendered guide fell back to English."""
        return self.fallback_reason is not None


_AI_FALLBACK_LABELS: dict[AIErrorKind, str] = {
    AIErrorKind.HIGH_DEMAND: "AI provider temporarily overloaded (503 high demand: {summary})",
    AIErrorKind.RATE_LIMIT: "AI provider rate limit reached (429: {summary})",
    AIErrorKind.QUOTA_EXCEEDED: "AI provider usage quota exceeded ({summary})",
    AIErrorKind.INVALID_API_KEY: "AI API key rejected (invalid or expired — update via /llm; {summary})",
    AIErrorKind.SERVER_ERROR: "AI provider temporary server error ({summary})",
    AIErrorKind.CONNECTION: "AI provider connection or timeout error ({summary})",
}


def _describe_ai_fallback_reason(classification: AIErrorClassification) -> str:
    """Build a concise, secret-safe explanation from a classified AI error."""
    template = _AI_FALLBACK_LABELS.get(classification.kind, "AI translation error ({summary})")
    return template.format(summary=classification.log_summary[:_MAX_SUMMARY_LEN])


def _diagnose_invite_guide(candidate: Any, base_template: str) -> str | None:
    """Validate translated invite guide template against HTML, placeholder, URL, and length rules."""
    issue = diagnose_translation_issue(candidate, base_template)
    if issue is not None:
        return issue
    if not isinstance(candidate, str):
        return "missing or empty"

    missing_urls = _extract_urls(base_template) - _extract_urls(candidate)
    if missing_urls:
        return f"missing URLs {sorted(missing_urls)}"

    missing_cmds = _extract_slash_commands(base_template) - _extract_slash_commands(candidate)
    if missing_cmds:
        return f"missing slash commands {sorted(missing_cmds)}"

    sample_url = "https://t.me/health_coach_bot?start=inv_" + ("a" * 64)
    try:
        sample = candidate.format(
            invite_url=sample_url,
            invite_ttl_days=30,
            undo_retention_days=30,
        )
    except KeyError, ValueError, IndexError:
        return "invalid .format() rendering"

    if len(sample) > TELEGRAM_MAX_MESSAGE_LEN:
        return f"exceeds Telegram {TELEGRAM_MAX_MESSAGE_LEN}-char limit ({len(sample)})"
    if not is_valid_telegram_html(sample):
        return "invalid rendered Telegram HTML"
    if looks_untranslated(candidate, base_template):
        return "appears untranslated (identical to English)"
    return None


def create_invite_guide_translator_agent(
    llm_config: UserLLMConfig,
    *,
    role: ModelRole = ModelRole.FAST,
) -> Agent[None, str]:
    """Create the Pydantic AI agent that translates the invite guide HTML message."""
    return Agent(
        model=build_model(llm_config, role=role),
        output_type=str,
        system_prompt=INVITE_GUIDE_TRANSLATOR_SYSTEM_PROMPT,
        retries=2,
    )


async def translate_invite_guide(
    llm_config: UserLLMConfig,
    *,
    language_code: str,
    language_name: str,
    template: str,
    repair_hint: str | None = None,
    role: ModelRole = ModelRole.FAST,
    agent: Agent[None, str] | None = None,
) -> str:
    """Translate the English invite guide HTML template in a single LLM call."""
    prompt_parts = [
        f"Translate the following Telegram HTML onboarding message into "
        f"{language_name} ({language_code})."
    ]
    if repair_hint:
        prompt_parts.append(
            "Your previous translation attempt failed validation with this issue:\n"
            f"- {repair_hint}\n"
            "Fix this issue carefully while preserving ALL placeholders, URLs, "
            "slash commands, valid Telegram HTML tags, and keeping the formatted "
            f"message within {TELEGRAM_MAX_MESSAGE_LEN} characters."
        )
    prompt_parts.append(template)
    prompt = "\n\n".join(prompt_parts)
    if agent is not None:
        result = await asyncio.wait_for(agent.run(prompt), timeout=_INVITE_GUIDE_TIMEOUT_SECONDS)
    else:
        async with create_invite_guide_translator_agent(llm_config, role=role) as translator:
            result = await asyncio.wait_for(
                translator.run(prompt), timeout=_INVITE_GUIDE_TIMEOUT_SECONDS
            )
    return _strip_code_fence(result.output)


class InviteGuideService(LocalizedCacheBase[str]):
    """Lazy-translated, disk-cached forwardable invite guide message service."""

    def __init__(
        self,
        locales_dir: Path,
        *,
        template_path: Path | None = None,
    ) -> None:
        super().__init__(locales_dir, track_missing_disk=False)
        self._template_path = template_path or INVITE_GUIDE_TEMPLATE_PATH
        self._base_template = self._template_path.read_text(encoding="utf-8").strip()
        self._source_hash = hashlib.sha256(self._base_template.encode("utf-8")).hexdigest()

    def _cache_path_for(self, language_code: str) -> Path:
        return self.locale_dir_for(language_code) / "invite_guide.json"

    def _load_persisted(self, norm_locale: str) -> str | None:
        cache_path = self._cache_path_for(norm_locale)
        raw = load_json_dict(cache_path)
        if raw is None or raw.get("source_hash") != self._source_hash:
            return None
        candidate = raw.get("template")
        if not isinstance(candidate, str):
            return None
        normalized = normalize_translation(_strip_code_fence(candidate), self._base_template)
        if _diagnose_invite_guide(normalized, self._base_template) is not None:
            return None
        return normalized

    def _write_persisted(self, norm_locale: str, value: str) -> None:
        cache_path = self._cache_path_for(norm_locale)
        atomic_write_json(
            cache_path,
            {
                "source_hash": self._source_hash,
                "locale": norm_locale,
                "template": value,
            },
        )

    def has_cached_guide(self, locale: str | None) -> bool:
        """Return True when ``locale`` is English or already validly cached in memory or on disk."""
        return self._has_cached_sync(locale)

    async def _translate_and_validate(
        self,
        *,
        norm: str,
        language_name: str,
        llm_config: UserLLMConfig | None,
        translate_fn: InviteGuideTranslatorFn,
    ) -> tuple[str | None, str | None]:
        """Translate the base template and run a 1-shot DEFAULT repair retry on validation failure."""
        try:
            raw_translated = await translate_fn(
                llm_config,
                language_code=norm,
                language_name=language_name,
                template=self._base_template,
            )
        except Exception as exc:
            classification = classify_ai_error(exc)
            logger.warning(
                "Lazy invite guide translation failed for %s (%s: %s); falling back to English.",
                norm,
                classification.kind.value,
                classification.log_summary,
            )
            return None, _describe_ai_fallback_reason(classification)

        normalized = normalize_translation(_strip_code_fence(raw_translated), self._base_template)
        issue = _diagnose_invite_guide(normalized, self._base_template)
        if issue is None:
            return normalized, None

        logger.warning(
            "Initial invite guide translation for %s failed validation (%s); "
            "retrying once with DEFAULT model.",
            norm,
            issue,
        )
        try:
            raw_repaired = await translate_fn(
                llm_config,
                language_code=norm,
                language_name=language_name,
                template=self._base_template,
                repair_hint=issue,
                role=ModelRole.DEFAULT,
            )
        except Exception as exc:
            classification = classify_ai_error(exc)
            logger.warning(
                "Invite guide repair retry failed for %s (%s: %s) after validation issue (%s); "
                "falling back to English.",
                norm,
                classification.kind.value,
                classification.log_summary,
                issue,
            )
            return None, (
                f"Initial translation failed validation ({issue}); "
                f"repair retry failed: {_describe_ai_fallback_reason(classification)}"
            )

        repaired = normalize_translation(_strip_code_fence(raw_repaired), self._base_template)
        repair_issue = _diagnose_invite_guide(repaired, self._base_template)
        if repair_issue is not None:
            logger.warning(
                "Invalid translated invite guide for %s after repair retry (%s); "
                "falling back to English.",
                norm,
                repair_issue,
            )
            return None, f"Translated guide failed validation after retry ({repair_issue})"
        return repaired, None

    async def get_template(
        self,
        locale: str | None = None,
        *,
        language_name: str | None = None,
        llm_config: UserLLMConfig | None = None,
        translator: InviteGuideTranslatorFn | None = None,
    ) -> tuple[str, str | None]:
        """Return ``(template, fallback_reason)`` for ``locale``, translating lazily if needed."""
        if not locale or not locale.strip():
            return self._base_template, None

        norm = normalize_language_code(locale)
        if is_english_code(norm):
            return self._base_template, None

        cached = await self._get_cached_async(norm)
        if cached is not None:
            return cached, None

        async with self._get_locale_lock(norm):
            cached = await self._get_cached_async(norm)
            if cached is not None:
                return cached, None

            if llm_config is None and translator is None:
                logger.info(
                    "No BYOK LLM config available to translate invite guide into %s; falling back to en-US.",
                    norm,
                )
                return (
                    self._base_template,
                    "No BYOK AI provider configured (run /llm to enable guide translation)",
                )

            normalized, fallback_reason = await self._translate_and_validate(
                norm=norm,
                language_name=(language_name or "").strip() or norm,
                llm_config=llm_config,
                translate_fn=translator or translate_invite_guide,
            )
            if normalized is None:
                return self._base_template, fallback_reason

            try:
                await asyncio.to_thread(self._write_persisted, norm, normalized)
            except OSError as exc:
                logger.warning(
                    "Could not persist invite guide cache at %s: %s",
                    self._cache_path_for(norm),
                    exc,
                )

            self._store_cached(norm, normalized)
            return normalized, None

    async def render_invite_guide(
        self,
        *,
        locale: str | None,
        invite_url: str,
        invite_ttl_days: int,
        undo_retention_days: int,
        language_name: str | None = None,
        llm_config: UserLLMConfig | None = None,
        translator: InviteGuideTranslatorFn | None = None,
    ) -> RenderedInviteGuide:
        """Render the localized, ready-to-forward Telegram HTML invite guide message."""
        template, fallback_reason = await self.get_template(
            locale,
            language_name=language_name,
            llm_config=llm_config,
            translator=translator,
        )
        effective_locale = (
            "en-US" if not locale or not locale.strip() else normalize_language_code(locale)
        )
        kwargs = {
            "invite_url": html.escape(invite_url, quote=True),
            "invite_ttl_days": invite_ttl_days,
            "undo_retention_days": undo_retention_days,
        }
        render_issue: str | None = None
        try:
            rendered = template.format(**kwargs)
            if len(rendered) > TELEGRAM_MAX_MESSAGE_LEN:
                render_issue = f"exceeds Telegram {TELEGRAM_MAX_MESSAGE_LEN}-char limit"
            elif not is_valid_telegram_html(rendered):
                render_issue = "invalid rendered Telegram HTML"
            else:
                return RenderedInviteGuide(
                    html=rendered,
                    locale=effective_locale,
                    fallback_reason=fallback_reason,
                )
        except (KeyError, ValueError, IndexError) as exc:
            render_issue = f"formatting error ({exc.__class__.__name__})"

        logger.warning(
            "Invite guide render validation failed for %s (%s); falling back to English.",
            effective_locale,
            render_issue,
        )
        final_reason = (
            fallback_reason or f"Localized guide failed render validation ({render_issue})"
            if not is_english_code(effective_locale)
            else None
        )
        return RenderedInviteGuide(
            html=self._base_template.format(**kwargs),
            locale=effective_locale,
            fallback_reason=final_reason,
        )
