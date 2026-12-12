from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from string import Formatter
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, field_validator
from telegram import BotCommand

from app.ai.factory import ModelRole
from app.ai.providers import UserLLMConfig
from app.i18n.translator import translate_all_catalogs

_DEFAULT_TRANSLATE_ALL_CATALOGS = translate_all_catalogs

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
COMMAND_ORDER = ("start", "barcode", "auth", "authcode", "today", "summary", "profile")

CatalogTranslatorFn = Callable[
    ..., Awaitable[tuple[dict[str, str], dict[str, str], dict[str, str]]]
]


class InstanceI18nConfig(BaseModel):
    """Persisted instance localization configuration locked after onboarding."""

    schema_version: int = 1
    language_code: str
    language_name: str
    iana_timezone: str
    onboarding_completed_at: str

    @field_validator("iana_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value


@dataclass(slots=True)
class OnboardingState:
    """Ephemeral onboarding state kept in memory until setup is confirmed."""

    stage: Literal["idle", "awaiting_input", "awaiting_confirmation"] = "idle"
    language_code: str | None = None
    language_name: str | None = None
    iana_timezone: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def reset(self) -> None:
        self.stage = "idle"
        self.language_code = None
        self.language_name = None
        self.iana_timezone = None


@dataclass(slots=True)
class LocaleRegenState:
    """Tracks background locale regeneration progress and failures after container rebuilds."""

    status: Literal["ready", "regenerating", "failed"] = "ready"
    attempt: int = 0
    max_attempts: int = 4
    notified_failure: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def is_english_code(language_code: str) -> bool:
    """Return True when the normalized BCP-47 tag represents English."""
    norm = language_code.strip().lower().replace("_", "-")
    return norm == "en" or norm.startswith("en-")


def _extract_format_fields(text: str) -> set[str] | None:
    """Extract `.format(...)` placeholder field names, returning None on syntax errors."""
    try:
        fields: set[str] = set()
        for _, field_name, format_spec, conversion in Formatter().parse(text):
            if field_name is None:
                continue
            if not field_name or format_spec or conversion:
                return None
            fields.add(field_name)
        return fields
    except ValueError:
        return None


_TELEGRAM_HTML_TAGS = frozenset(
    {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote"}
)
_TAG_TOKEN_RE = re.compile(r"<(/?)([a-zA-Z]+)(\s+[^<>]*)?>")
_A_HREF_ATTR_RE = re.compile(
    r"""^\s+href\s*=\s*(?:"[^"<>]+"|'[^'<>]+')\s*$""",
    re.IGNORECASE,
)

_UNTRANSLATED_STOPWORDS = frozenset(
    {
        "kcal",
        "ml",
        "mg",
        "kg",
        "km",
        "min",
        "bpm",
        "hrv",
        "bmi",
        "vo",
        "oauth",
        "google",
        "health",
        "mini",
        "coach",
        "tailscale",
        "ean",
        "ref",
    }
)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_PLACEHOLDER_STRIP_RE = re.compile(r"\{[^}]+\}")
_SLASH_CMD_STRIP_RE = re.compile(r"/[a-zA-Z_]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def _contains_telegram_html(text: str) -> bool:
    """Return True when the template contains at least one Telegram HTML tag."""
    return any(
        match.group(2).lower() in _TELEGRAM_HTML_TAGS for match in _TAG_TOKEN_RE.finditer(text)
    )


def _count_anchor_tags(text: str) -> int:
    """Count opening `<a>` tags in a template or candidate string."""
    return sum(
        1
        for match in _TAG_TOKEN_RE.finditer(text)
        if not match.group(1) and match.group(2).lower() == "a"
    )


def _is_valid_telegram_html(text: str) -> bool:
    """Validate that all `<...>` tokens form balanced, supported Telegram HTML tags."""
    stack: list[str] = []
    pos = 0
    while True:
        idx = text.find("<", pos)
        if idx == -1:
            break
        match = _TAG_TOKEN_RE.match(text, idx)
        if not match:
            return False
        closing, raw_tag, attrs = match.groups()
        tag = raw_tag.lower()
        if tag not in _TELEGRAM_HTML_TAGS:
            return False
        if closing == "/":
            if attrs or not stack or stack[-1] != tag:
                return False
            stack.pop()
        else:
            if tag == "a":
                if not attrs or not _A_HREF_ATTR_RE.match(attrs):
                    return False
            elif attrs:
                return False
            stack.append(tag)
        pos = match.end()
    return len(stack) == 0


def _diagnose_translation_issue(candidate: Any, base_text: str) -> str | None:
    """Return a concise failure reason when candidate is invalid, or None if valid."""
    if not isinstance(candidate, str) or not candidate.strip():
        return "missing or empty"
    expected_fields = _extract_format_fields(base_text)
    candidate_fields = _extract_format_fields(candidate)
    if candidate_fields is None:
        return "invalid .format() syntax"
    if candidate_fields != expected_fields:
        return (
            f"placeholder mismatch (expected {sorted(expected_fields or ())}, "
            f"got {sorted(candidate_fields)})"
        )
    if _contains_telegram_html(base_text):
        if not _is_valid_telegram_html(candidate):
            return "invalid Telegram HTML tags"
        expected_anchors = _count_anchor_tags(base_text)
        if expected_anchors > 0 and _count_anchor_tags(candidate) != expected_anchors:
            return f"anchor tag count mismatch (expected {expected_anchors})"
    return None


def _looks_untranslated(candidate: str, base_text: str) -> bool:
    """Detect non-English catalog entries returned verbatim in English."""
    if candidate.strip() != base_text.strip():
        return False
    stripped = _HTML_TAG_STRIP_RE.sub(" ", base_text)
    stripped = _PLACEHOLDER_STRIP_RE.sub(" ", stripped)
    stripped = _SLASH_CMD_STRIP_RE.sub(" ", stripped)
    stripped = re.sub(r"\bOpen Food Facts\b", " ", stripped)
    prose_words = [
        word
        for word in _ASCII_WORD_RE.findall(stripped)
        if word.lower() not in _UNTRANSLATED_STOPWORDS
    ]
    return len(prose_words) >= 2


def _normalize_translation(candidate: str, base_text: str) -> str:
    """Unescape common LLM double-escaped sequences (literal `\\n`, `\\"`) absent from base."""
    normalized = candidate.replace("\r\n", "\n")
    if "\\n" not in base_text:
        normalized = normalized.replace("\\r\\n", "\n").replace("\\n", "\n")
    if '\\"' not in base_text:
        normalized = normalized.replace('\\"', '"')
    return normalized


def _validate_catalog(
    translated: dict[str, str],
    template: dict[str, str],
    catalog_name: str,
) -> dict[str, str]:
    """Validate non-empty strings, `.format(...)` placeholders, and Telegram HTML with EN fallback."""
    validated: dict[str, str] = {}
    for key, base_text in template.items():
        raw_candidate = translated.get(key)
        candidate = (
            _normalize_translation(raw_candidate, base_text)
            if isinstance(raw_candidate, str)
            else raw_candidate
        )
        issue = _diagnose_translation_issue(candidate, base_text)
        if issue is None:
            assert isinstance(candidate, str)
            validated[key] = candidate
        else:
            logger.warning(
                "Invalid or missing translation for %s.%s (%s); falling back to English template.",
                catalog_name,
                key,
                issue,
            )
            validated[key] = base_text
    return validated


def _has_invalid_entries(translated: dict[str, str], template: dict[str, str]) -> bool:
    """Return True if any entry in a catalog fails hard validation."""
    return any(
        _diagnose_translation_issue(translated.get(key), base_text) is not None
        for key, base_text in template.items()
    )


def _collect_repair_entries(
    translated: dict[str, str],
    template: dict[str, str],
    catalog_name: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Collect failed or seemingly untranslated entries and diagnostic hints for targeted retry."""
    subset: dict[str, str] = {}
    hints: dict[str, str] = {}
    for key, base_text in template.items():
        raw_candidate = translated.get(key)
        candidate = (
            _normalize_translation(raw_candidate, base_text)
            if isinstance(raw_candidate, str)
            else raw_candidate
        )
        issue = _diagnose_translation_issue(candidate, base_text)
        if issue is not None:
            subset[key] = base_text
            hints[f"{catalog_name}.{key}"] = issue
        elif isinstance(candidate, str) and _looks_untranslated(candidate, base_text):
            subset[key] = base_text
            hints[f"{catalog_name}.{key}"] = "appears untranslated (identical to English)"
    return subset, hints


def _merge_repaired(
    original: dict[str, str],
    repaired: dict[str, str],
    retry_subset: dict[str, str],
) -> dict[str, str]:
    """Merge valid repaired entries into the original catalog without clobbering good entries."""
    merged = dict(original)
    for key, base_text in retry_subset.items():
        if key in repaired and isinstance(repaired[key], str):
            candidate = _normalize_translation(repaired[key], base_text)
            if _diagnose_translation_issue(candidate, base_text) is None:
                merged[key] = candidate
    return merged


def _restrict_path_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts; no-op elsewhere."""
    if os.name != "posix" or not path.exists():
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.warning("Could not set permissions %o on %s: %s", mode, path, exc)


def _atomic_write_json(
    path: Path, data: dict[str, Any], *, restrict_permissions: bool = False
) -> None:
    """Atomically write a UTF-8 JSON file using a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if restrict_permissions:
        _restrict_path_permissions(path.parent, 0o700)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        if restrict_permissions:
            _restrict_path_permissions(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _load_json_dict(path: Path) -> dict[str, str] | None:
    """Read a flat string dictionary from JSON, returning None if missing or invalid."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        return None
    return raw


class I18nService:
    """Manages onboarding state, atomic locale persistence, validation, and catalog lookups."""

    def __init__(self, config_dir: Path, locales_dir: Path) -> None:
        self.config_dir = config_dir
        self.locales_dir = locales_dir

        self._onboarding_templates = _load_json_dict(TEMPLATES_DIR / "onboarding.json") or {}
        self._base_buttons = _load_json_dict(TEMPLATES_DIR / "buttons.json") or {}
        self._base_commands = _load_json_dict(TEMPLATES_DIR / "commands.json") or {}
        self._base_messages = _load_json_dict(TEMPLATES_DIR / "messages.json") or {}

        self._buttons: dict[str, str] = dict(self._base_buttons)
        self._commands: dict[str, str] = dict(self._base_commands)
        self._messages: dict[str, str] = dict(self._base_messages)

        self._config: InstanceI18nConfig | None = None
        self._locales_ready: bool = False
        self.onboarding_state = OnboardingState()
        self.regen_state = LocaleRegenState()

    @property
    def config_path(self) -> Path:
        return self.config_dir / "config.json"

    def locale_dir_for(self, language_code: str) -> Path:
        return self.locales_dir / language_code

    @property
    def is_configured(self) -> bool:
        return self._config is not None

    @property
    def is_ready(self) -> bool:
        return self._config is not None and self._locales_ready

    @property
    def config(self) -> InstanceI18nConfig | None:
        return self._config

    @property
    def language_code(self) -> str:
        return self._config.language_code if self._config else "en-US"

    @property
    def language_name(self) -> str:
        return self._config.language_name if self._config else "English"

    @property
    def iana_timezone(self) -> str:
        return self._config.iana_timezone if self._config else "UTC"

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.iana_timezone)
        except ZoneInfoNotFoundError:
            return ZoneInfo("UTC")

    def _set_english_fallback_catalogs(self) -> None:
        self._buttons = dict(self._base_buttons)
        self._commands = dict(self._base_commands)
        self._messages = dict(self._base_messages)

    def _write_locale_files(
        self,
        language_code: str,
        buttons: dict[str, str],
        commands: dict[str, str],
        messages: dict[str, str],
    ) -> None:
        target_dir = self.locale_dir_for(language_code)
        _atomic_write_json(target_dir / "buttons.json", buttons)
        _atomic_write_json(target_dir / "commands.json", commands)
        _atomic_write_json(target_dir / "messages.json", messages)

    def _try_load_persisted_locales(self, language_code: str) -> bool:
        target_dir = self.locale_dir_for(language_code)
        loaded_buttons = _load_json_dict(target_dir / "buttons.json")
        loaded_commands = _load_json_dict(target_dir / "commands.json")
        loaded_messages = _load_json_dict(target_dir / "messages.json")

        if loaded_buttons is None or loaded_commands is None or loaded_messages is None:
            return False

        # Detect template additions/removals on local updates without _meta/hash files
        if (
            set(loaded_buttons.keys()) != set(self._base_buttons.keys())
            or set(loaded_commands.keys()) != set(self._base_commands.keys())
            or set(loaded_messages.keys()) != set(self._base_messages.keys())
        ):
            return False

        if not is_english_code(language_code) and (
            _has_invalid_entries(loaded_buttons, self._base_buttons)
            or _has_invalid_entries(loaded_commands, self._base_commands)
            or _has_invalid_entries(loaded_messages, self._base_messages)
        ):
            logger.warning(
                "Persisted locale %s contains invalid HTML or placeholder entries; scheduling regeneration.",
                language_code,
            )
            return False

        self._buttons = _validate_catalog(loaded_buttons, self._base_buttons, "buttons")
        self._commands = _validate_catalog(loaded_commands, self._base_commands, "commands")
        self._messages = _validate_catalog(loaded_messages, self._base_messages, "messages")
        return True

    def load(self) -> None:
        """Load persisted config.json and locale catalogs from disk."""
        if not self.config_path.is_file():
            self._config = None
            self._locales_ready = False
            self._set_english_fallback_catalogs()
            self.regen_state.status = "ready"
            return

        try:
            raw = self.config_path.read_text(encoding="utf-8")
            self._config = InstanceI18nConfig.model_validate_json(raw)
        except Exception as exc:
            logger.warning(
                "Invalid i18n config at %s (%s); onboarding required.", self.config_path, exc
            )
            self._config = None
            self._locales_ready = False
            self._set_english_fallback_catalogs()
            self.regen_state.status = "ready"
            return

        if self._try_load_persisted_locales(self._config.language_code):
            self._locales_ready = True
            self.regen_state.status = "ready"
            return

        if is_english_code(self._config.language_code):
            self._set_english_fallback_catalogs()
            self._write_locale_files(
                self._config.language_code,
                self._buttons,
                self._commands,
                self._messages,
            )
            self._locales_ready = True
            self.regen_state.status = "ready"
            return

        self._set_english_fallback_catalogs()
        self._locales_ready = False
        self.regen_state.status = "regenerating"

    async def generate_and_persist_locales(
        self,
        llm_config: UserLLMConfig | None,
        *,
        language_code: str,
        language_name: str,
        translator: CatalogTranslatorFn | None = None,
    ) -> None:
        """Generate (or copy for English), validate, and atomically persist the 3 JSON catalogs."""
        if is_english_code(language_code):
            buttons = dict(self._base_buttons)
            commands = dict(self._base_commands)
            messages = dict(self._base_messages)
        else:
            if llm_config is None and translator is None:
                raise RuntimeError(
                    "BYOK LLM configuration is required to translate non-English locales."
                )
            translate_fn = translator or translate_all_catalogs
            raw_buttons, raw_commands, raw_messages = await translate_fn(
                llm_config,
                language_code=language_code,
                language_name=language_name,
                buttons=self._base_buttons,
                commands=self._base_commands,
                messages=self._base_messages,
            )
            retry_buttons, button_hints = _collect_repair_entries(
                raw_buttons, self._base_buttons, "buttons"
            )
            retry_commands, command_hints = _collect_repair_entries(
                raw_commands, self._base_commands, "commands"
            )
            retry_messages, message_hints = _collect_repair_entries(
                raw_messages, self._base_messages, "messages"
            )
            repair_hints = {**button_hints, **command_hints, **message_hints}
            if repair_hints:
                logger.warning(
                    "Targeted i18n repair retry triggered for %s keys: %s",
                    language_code,
                    ", ".join(sorted(repair_hints)),
                )
                try:
                    if translator is None and translate_fn is _DEFAULT_TRANSLATE_ALL_CATALOGS:
                        assert llm_config is not None
                        rep_buttons, rep_commands, rep_messages = await translate_all_catalogs(
                            llm_config,
                            language_code=language_code,
                            language_name=language_name,
                            buttons=retry_buttons,
                            commands=retry_commands,
                            messages=retry_messages,
                            repair_hints=repair_hints,
                            role=ModelRole.DEFAULT,
                        )
                    else:
                        rep_buttons, rep_commands, rep_messages = await translate_fn(
                            llm_config,
                            language_code=language_code,
                            language_name=language_name,
                            buttons=retry_buttons,
                            commands=retry_commands,
                            messages=retry_messages,
                        )
                    raw_buttons = _merge_repaired(raw_buttons, rep_buttons, retry_buttons)
                    raw_commands = _merge_repaired(raw_commands, rep_commands, retry_commands)
                    raw_messages = _merge_repaired(raw_messages, rep_messages, retry_messages)
                except Exception as exc:
                    logger.warning(
                        "Targeted i18n repair retry failed for %s (%s); keeping valid partial translations.",
                        language_code,
                        exc,
                    )

            buttons = _validate_catalog(raw_buttons, self._base_buttons, "buttons")
            commands = _validate_catalog(raw_commands, self._base_commands, "commands")
            messages = _validate_catalog(raw_messages, self._base_messages, "messages")

        self._write_locale_files(language_code, buttons, commands, messages)
        self._buttons = buttons
        self._commands = commands
        self._messages = messages
        self._locales_ready = True
        self.regen_state.status = "ready"

    async def complete_onboarding(
        self,
        llm_config: UserLLMConfig | None,
        *,
        language_code: str,
        language_name: str,
        iana_timezone: str,
        translator: CatalogTranslatorFn | None = None,
    ) -> InstanceI18nConfig:
        """Translate/write locales first, then atomically persist config.json."""
        ZoneInfo(iana_timezone)
        await self.generate_and_persist_locales(
            llm_config,
            language_code=language_code,
            language_name=language_name,
            translator=translator,
        )
        config = InstanceI18nConfig(
            schema_version=1,
            language_code=language_code,
            language_name=language_name,
            iana_timezone=iana_timezone,
            onboarding_completed_at=datetime.now(UTC).isoformat(),
        )
        _atomic_write_json(
            self.config_path,
            config.model_dump(mode="json"),
            restrict_permissions=True,
        )
        self._config = config
        self._locales_ready = True
        self.regen_state.status = "ready"
        return config

    async def ensure_locales_generated(
        self,
        llm_config: UserLLMConfig | None,
        *,
        translator: CatalogTranslatorFn | None = None,
    ) -> bool:
        """Regenerate missing/outdated locale catalogs for a configured instance."""
        if not self._config or self._locales_ready:
            return True
        await self.generate_and_persist_locales(
            llm_config,
            language_code=self._config.language_code,
            language_name=self._config.language_name,
            translator=translator,
        )
        return True

    def onboarding(self, key: str, **kwargs: Any) -> str:
        """Render an English-only onboarding template string."""
        template = self._onboarding_templates.get(key, key)
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except Exception:
            return template

    def button(self, key: str) -> str:
        """Return a localized inline button label."""
        return self._buttons.get(key) or self._base_buttons.get(key, key)

    def command(self, key: str) -> str:
        """Return a localized Telegram slash command description."""
        return self._commands.get(key) or self._base_commands.get(key, key)

    def msg(self, key: str, **kwargs: Any) -> str:
        """Render a localized structural message with defensive English fallback."""
        template = self._messages.get(key) or self._base_messages.get(key, key)
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except Exception:
            fallback = self._base_messages.get(key, key)
            try:
                return fallback.format(**kwargs)
            except Exception:
                return fallback

    def bot_commands(self) -> list[BotCommand]:
        """Build Telegram BotCommand entries using localized descriptions."""
        return [
            BotCommand(command=cmd, description=self.command(cmd)[:256]) for cmd in COMMAND_ORDER
        ]
