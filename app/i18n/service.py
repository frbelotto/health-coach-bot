"""Lazy BYOK UI catalog localization service built on LocalizedCacheBase."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from telegram import BotCommand

from app.ai.factory import ModelRole
from app.i18n._common import (
    TEMPLATES_DIR,
    LocalizedCacheBase,
    atomic_write_json,
    hash_catalog,
    is_english_code,
    load_json_dict,
    normalize_language_code,
)
from app.i18n.translator import translate_all_catalogs
from app.i18n.validation import (
    ADMIN_COMMAND_ORDER,
    COMMAND_ORDER,
    LocaleCatalog,
    UserI18nView,
    _collect_repair_entries,
    _has_invalid_entries,
    _merge_repaired,
    _validate_catalog,
)
from app.llm_types import UserLLMConfig

logger = logging.getLogger(__name__)

_MAX_DEGRADED_LOCALE_RATIO = 0.10

CatalogTranslatorFn = Callable[
    ..., Awaitable[tuple[dict[str, str], dict[str, str], dict[str, str]]]
]


class UserLocaleProtocol(Protocol):
    """Structural interface for user objects carrying locale and timezone fields."""

    @property
    def language_code(self) -> str | None: ...

    @property
    def language_name(self) -> str | None: ...

    @property
    def iana_timezone(self) -> str | None: ...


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


I18nLike = I18nService | UserI18nView


def i18n_for_user(
    service: I18nService,
    user: UserLocaleProtocol | None,
) -> UserI18nView:
    """Resolve a UserI18nView from a user record, defaulting safely to en-US/UTC when None."""
    if user is None:
        return service.for_user(None)
    return service.for_user(
        user.language_code,
        language_name=user.language_name,
        iana_timezone=user.iana_timezone,
    )


__all__ = [
    "ADMIN_COMMAND_ORDER",
    "COMMAND_ORDER",
    "TEMPLATES_DIR",
    "CatalogTranslatorFn",
    "I18nLike",
    "I18nService",
    "LocaleCatalog",
    "UserI18nView",
    "UserLocaleProtocol",
    "i18n_for_user",
    "is_english_code",
    "normalize_language_code",
]
