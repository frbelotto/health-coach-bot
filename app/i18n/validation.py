"""Catalog validation, targeted repair helpers, and immutable per-user i18n view."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import BotCommand

from app.i18n._common import (
    diagnose_translation_issue,
    looks_untranslated,
    normalize_translation,
)

logger = logging.getLogger(__name__)

COMMAND_ORDER = (
    "start",
    "barcode",
    "today",
    "summary",
    "profile",
    "llm",
    "auth",
    "disconnect",
    "delete_data",
)
ADMIN_COMMAND_ORDER = ("invite", "users", "revoke", "announce")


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
            normalize_translation(raw_candidate, base_text)
            if isinstance(raw_candidate, str)
            else raw_candidate
        )
        issue = diagnose_translation_issue(candidate, base_text)
        if issue is None and isinstance(candidate, str):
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
        diagnose_translation_issue(translated.get(key), base_text) is not None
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
            normalize_translation(raw_candidate, base_text)
            if isinstance(raw_candidate, str)
            else raw_candidate
        )
        issue = diagnose_translation_issue(candidate, base_text)
        if issue is not None:
            subset[key] = base_text
            hints[f"{catalog_name}.{key}"] = issue
        elif isinstance(candidate, str) and looks_untranslated(candidate, base_text):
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
            candidate = normalize_translation(repaired[key], base_text)
            if diagnose_translation_issue(candidate, base_text) is None:
                merged[key] = candidate
    return merged


@dataclass(frozen=True, slots=True)
class LocaleCatalog:
    """Validated UI translation catalogs for a single language."""

    buttons: dict[str, str]
    commands: dict[str, str]
    messages: dict[str, str]


@dataclass(frozen=True, slots=True)
class UserI18nView:
    """Immutable per-user localization view bound to a language and ZoneInfo timezone."""

    language_code: str
    language_name: str
    iana_timezone: str
    catalog: LocaleCatalog
    base_catalog: LocaleCatalog
    onboarding_templates: dict[str, str]

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.iana_timezone)
        except ZoneInfoNotFoundError:
            return ZoneInfo("UTC")

    def onboarding(self, key: str, **kwargs: Any) -> str:
        """Render an English-only onboarding template string."""
        template = self.onboarding_templates.get(key, key)
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except KeyError, ValueError, IndexError:
            return template

    def button(self, key: str) -> str:
        """Return a localized inline button label."""
        return self.catalog.buttons.get(key) or self.base_catalog.buttons.get(key, key)

    def command(self, key: str) -> str:
        """Return a localized Telegram slash command description."""
        return self.catalog.commands.get(key) or self.base_catalog.commands.get(key, key)

    def msg(self, key: str, **kwargs: Any) -> str:
        """Render a localized structural message with defensive English fallback."""
        template = self.catalog.messages.get(key) or self.base_catalog.messages.get(key, key)
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except KeyError, ValueError, IndexError:
            fallback = self.base_catalog.messages.get(key, key)
            try:
                return fallback.format(**kwargs)
            except KeyError, ValueError, IndexError:
                return fallback

    def bot_commands(self, *, is_admin: bool = False) -> list[BotCommand]:
        """Build Telegram BotCommand entries using localized descriptions."""
        order = COMMAND_ORDER + ADMIN_COMMAND_ORDER if is_admin else COMMAND_ORDER
        return [BotCommand(command=cmd, description=self.command(cmd)[:256]) for cmd in order]
