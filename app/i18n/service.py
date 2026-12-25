"""Lazy BYOK UI catalog localization service built on LocalizedCacheBase."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import BotCommand

from app.ai.factory import ModelRole
from app.ai.providers import UserLLMConfig
from app.i18n._common import (
    TEMPLATES_DIR,
    LocalizedCacheBase,
    atomic_write_json,
    diagnose_translation_issue,
    hash_catalog,
    is_english_code,
    load_json_dict,
    looks_untranslated,
    normalize_language_code,
    normalize_translation,
)
from app.i18n.translator import translate_all_catalogs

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
_MAX_DEGRADED_LOCALE_RATIO = 0.10

CatalogTranslatorFn = Callable[
    ..., Awaitable[tuple[dict[str, str], dict[str, str], dict[str, str]]]
]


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


class I18nService(LocalizedCacheBase[LocaleCatalog]):
    """Thread/async-safe shared lazy-cache localization service keyed by language_code."""

    def __init__(self, locales_dir: Path) -> None:
        super().__init__(locales_dir, track_missing_disk=True)

        self._onboarding_templates = load_json_dict(TEMPLATES_DIR / "onboarding.json") or {}
        self._base_buttons = load_json_dict(TEMPLATES_DIR / "buttons.json") or {}
        self._base_commands = load_json_dict(TEMPLATES_DIR / "commands.json") or {}
        self._base_messages = load_json_dict(TEMPLATES_DIR / "messages.json") or {}

        self._base_catalog = LocaleCatalog(
            buttons=dict(self._base_buttons),
            commands=dict(self._base_commands),
            messages=dict(self._base_messages),
        )
        self._template_hashes: dict[str, str] = {
            "buttons": hash_catalog(self._base_buttons),
            "commands": hash_catalog(self._base_commands),
            "messages": hash_catalog(self._base_messages),
        }
        self._english_view = self.for_user("en-US", language_name="English", iana_timezone="UTC")

    @property
    def commands_template_hash(self) -> str:
        """Return the SHA-256 digest of the English ``commands.json`` template."""
        return self._template_hashes["commands"]

    def _load_persisted(self, norm_locale: str) -> LocaleCatalog | None:
        try:
            target_dir = self.locale_dir_for(norm_locale)
        except ValueError:
            return None

        loaded_manifest = load_json_dict(target_dir / "manifest.json")
        if loaded_manifest != self._template_hashes:
            logger.info(
                "Persisted locale %s template manifest mismatch or missing; scheduling regeneration.",
                norm_locale,
            )
            return None

        loaded_buttons = load_json_dict(target_dir / "buttons.json")
        loaded_commands = load_json_dict(target_dir / "commands.json")
        loaded_messages = load_json_dict(target_dir / "messages.json")
        if loaded_buttons is None or loaded_commands is None or loaded_messages is None:
            return None

        if (
            set(loaded_buttons.keys()) != set(self._base_buttons.keys())
            or set(loaded_commands.keys()) != set(self._base_commands.keys())
            or set(loaded_messages.keys()) != set(self._base_messages.keys())
        ):
            return None

        if not is_english_code(norm_locale) and (
            _has_invalid_entries(loaded_buttons, self._base_buttons)
            or _has_invalid_entries(loaded_commands, self._base_commands)
            or _has_invalid_entries(loaded_messages, self._base_messages)
        ):
            logger.warning(
                "Persisted locale %s contains invalid HTML or placeholder entries; scheduling regeneration.",
                norm_locale,
            )
            return None

        return LocaleCatalog(
            buttons=_validate_catalog(loaded_buttons, self._base_buttons, "buttons"),
            commands=_validate_catalog(loaded_commands, self._base_commands, "commands"),
            messages=_validate_catalog(loaded_messages, self._base_messages, "messages"),
        )

    def _write_persisted(self, norm_locale: str, value: LocaleCatalog) -> None:
        target_dir = self.locale_dir_for(norm_locale)
        atomic_write_json(target_dir / "buttons.json", value.buttons)
        atomic_write_json(target_dir / "commands.json", value.commands)
        atomic_write_json(target_dir / "messages.json", value.messages)
        atomic_write_json(target_dir / "manifest.json", self._template_hashes)

    def has_cached_locale(self, language_code: str | None) -> bool:
        """Return True when the locale is English or already cached validly in memory or on disk."""
        return self._has_cached_sync(language_code)

    def for_user(
        self,
        language_code: str | None = None,
        *,
        language_name: str | None = None,
        iana_timezone: str | None = None,
    ) -> UserI18nView:
        """Return an isolated localization view for a user (falling back to English if uncached)."""
        try:
            norm = normalize_language_code(language_code) if language_code else "en-US"
        except ValueError:
            logger.warning(
                "Rejecting unsafe language_code %r; falling back to en-US", language_code
            )
            norm = "en-US"

        tz_str = iana_timezone.strip() if iana_timezone and iana_timezone.strip() else "UTC"
        lang_label = (
            language_name.strip()
            if language_name and language_name.strip()
            else ("English" if is_english_code(norm) else norm)
        )

        if is_english_code(norm):
            catalog = self._base_catalog
        else:
            catalog = self._get_cached_sync(norm) or self._base_catalog

        return UserI18nView(
            language_code=norm,
            language_name=lang_label,
            iana_timezone=tz_str,
            catalog=catalog,
            base_catalog=self._base_catalog,
            onboarding_templates=self._onboarding_templates,
        )

    async def ensure_locale(
        self,
        language_code: str,
        *,
        language_name: str,
        iana_timezone: str = "UTC",
        llm_config: UserLLMConfig | None,
        translator: CatalogTranslatorFn | None = None,
        raise_on_error: bool = False,
    ) -> UserI18nView:
        """Ensure a language's catalogs are cached (translating lazily under a per-language lock)."""
        norm = normalize_language_code(language_code)
        ZoneInfo(iana_timezone)

        if is_english_code(norm) or await self._has_cached_async(norm):
            return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

        async with self._get_locale_lock(norm):
            if await self._has_cached_async(norm):
                return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

            if llm_config is None and translator is None:
                if raise_on_error:
                    raise RuntimeError(
                        "BYOK LLM configuration is required to translate non-English locales."
                    )
                return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

            try:
                use_default_translator = translator is None
                active_translator = translator or translate_all_catalogs
                raw_buttons, raw_commands, raw_messages = await active_translator(
                    llm_config,
                    language_code=norm,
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
                        norm,
                        ", ".join(sorted(repair_hints)),
                    )
                    try:
                        if use_default_translator:
                            if llm_config is None:
                                raise RuntimeError(
                                    "BYOK LLM configuration required for i18n repair retry."
                                )
                            rep_buttons, rep_commands, rep_messages = await active_translator(
                                llm_config,
                                language_code=norm,
                                language_name=language_name,
                                buttons=retry_buttons,
                                commands=retry_commands,
                                messages=retry_messages,
                                repair_hints=repair_hints,
                                role=ModelRole.DEFAULT,
                            )
                        else:
                            rep_buttons, rep_commands, rep_messages = await active_translator(
                                llm_config,
                                language_code=norm,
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
                            norm,
                            exc,
                        )

                _, post_button_hints = _collect_repair_entries(
                    raw_buttons, self._base_buttons, "buttons"
                )
                _, post_command_hints = _collect_repair_entries(
                    raw_commands, self._base_commands, "commands"
                )
                _, post_message_hints = _collect_repair_entries(
                    raw_messages, self._base_messages, "messages"
                )
                total_entries = (
                    len(self._base_buttons) + len(self._base_commands) + len(self._base_messages)
                )
                degraded_count = (
                    len(post_button_hints) + len(post_command_hints) + len(post_message_hints)
                )
                degraded_ratio = (degraded_count / total_entries) if total_entries else 0.0

                catalog = LocaleCatalog(
                    buttons=_validate_catalog(raw_buttons, self._base_buttons, "buttons"),
                    commands=_validate_catalog(raw_commands, self._base_commands, "commands"),
                    messages=_validate_catalog(raw_messages, self._base_messages, "messages"),
                )
                if degraded_ratio > _MAX_DEGRADED_LOCALE_RATIO:
                    logger.warning(
                        "Refusing to persist degraded locale %s (%s/%s entries invalid or untranslated, %.1f%%).",
                        norm,
                        degraded_count,
                        total_entries,
                        degraded_ratio * 100.0,
                    )
                    if raise_on_error:
                        raise RuntimeError(
                            f"Locale {norm} translation quality too low "
                            f"({degraded_count}/{total_entries} entries invalid or untranslated)."
                        )
                    return UserI18nView(
                        language_code=norm,
                        language_name=language_name.strip() or norm,
                        iana_timezone=iana_timezone.strip() or "UTC",
                        catalog=catalog,
                        base_catalog=self._base_catalog,
                        onboarding_templates=self._onboarding_templates,
                    )

                await asyncio.to_thread(self._write_persisted, norm, catalog)
                self._store_cached(norm, catalog)
            except Exception as exc:
                if raise_on_error:
                    raise
                logger.warning(
                    "Lazy locale regeneration failed for %s (%s); serving English fallback.",
                    norm,
                    exc,
                )
                return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

        return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

    def onboarding(self, key: str, **kwargs: Any) -> str:
        return self._english_view.onboarding(key, **kwargs)

    def button(self, key: str) -> str:
        return self._english_view.button(key)

    def msg(self, key: str, **kwargs: Any) -> str:
        return self._english_view.msg(key, **kwargs)

    def bot_commands(self, *, is_admin: bool = False) -> list[BotCommand]:
        return self._english_view.bot_commands(is_admin=is_admin)


__all__ = [
    "ADMIN_COMMAND_ORDER",
    "COMMAND_ORDER",
    "TEMPLATES_DIR",
    "CatalogTranslatorFn",
    "I18nService",
    "LocaleCatalog",
    "UserI18nView",
    "is_english_code",
    "normalize_language_code",
]
