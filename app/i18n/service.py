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

from app.config import Settings
from app.i18n.translator import translate_all_catalogs

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
COMMAND_ORDER = ("start", "barcode", "auth", "authcode", "today", "summary", "profile")

CatalogTranslatorFn = Callable[..., Awaitable[tuple[dict[str, str], dict[str, str], dict[str, str]]]]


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
        return {
            field_name
            for _, field_name, _, _ in Formatter().parse(text)
            if field_name is not None
        }
    except ValueError:
        return None


_TELEGRAM_HTML_TAGS = frozenset(
    {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote"}
)
_TAG_TOKEN_RE = re.compile(r"<(/?)([a-z]+)(\s+[^<>]*)?>")
_A_HREF_ATTR_RE = re.compile(r'^\s+href="[^"<>]+"$')


def _contains_telegram_html(text: str) -> bool:
    """Return True when the template contains at least one Telegram HTML tag."""
    return any(match.group(2) in _TELEGRAM_HTML_TAGS for match in _TAG_TOKEN_RE.finditer(text))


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
        closing, tag, attrs = match.groups()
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


def _validate_catalog(
    translated: dict[str, str],
    template: dict[str, str],
    catalog_name: str,
) -> dict[str, str]:
    """Validate non-empty strings, `.format(...)` placeholders, and Telegram HTML with EN fallback."""
    validated: dict[str, str] = {}
    for key, base_text in template.items():
        candidate = translated.get(key)
        expected_fields = _extract_format_fields(base_text)
        candidate_fields = _extract_format_fields(candidate) if isinstance(candidate, str) else None
        html_ok = (
            isinstance(candidate, str)
            and ((not _contains_telegram_html(base_text)) or _is_valid_telegram_html(candidate))
        )
        if (
            isinstance(candidate, str)
            and candidate.strip()
            and candidate_fields is not None
            and candidate_fields == expected_fields
            and html_ok
        ):
            validated[key] = candidate
        else:
            logger.warning(
                "Invalid or missing translation for %s.%s; falling back to English template.",
                catalog_name,
                key,
            )
            validated[key] = base_text
    return validated


def _restrict_path_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts; no-op elsewhere."""
    if os.name != "posix" or not path.exists():
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.warning("Could not set permissions %o on %s: %s", mode, path, exc)


def _atomic_write_json(path: Path, data: dict[str, Any], *, restrict_permissions: bool = False) -> None:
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
            logger.warning("Invalid i18n config at %s (%s); onboarding required.", self.config_path, exc)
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
        settings: Settings,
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
            translate_fn = translator or translate_all_catalogs
            raw_buttons, raw_commands, raw_messages = await translate_fn(
                settings,
                language_code=language_code,
                language_name=language_name,
                buttons=self._base_buttons,
                commands=self._base_commands,
                messages=self._base_messages,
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
        settings: Settings,
        *,
        language_code: str,
        language_name: str,
        iana_timezone: str,
        translator: CatalogTranslatorFn | None = None,
    ) -> InstanceI18nConfig:
        """Translate/write locales first, then atomically persist config.json."""
        ZoneInfo(iana_timezone)
        await self.generate_and_persist_locales(
            settings,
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
        settings: Settings,
        *,
        translator: CatalogTranslatorFn | None = None,
    ) -> bool:
        """Regenerate missing/outdated locale catalogs for a configured instance."""
        if not self._config or self._locales_ready:
            return True
        await self.generate_and_persist_locales(
            settings,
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
            BotCommand(command=cmd, description=self.command(cmd)[:256])
            for cmd in COMMAND_ORDER
        ]
