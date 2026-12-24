from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from string import Formatter
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import BotCommand

from app.ai.factory import ModelRole
from app.ai.providers import UserLLMConfig
from app.i18n.translator import translate_all_catalogs

_DEFAULT_TRANSLATE_ALL_CATALOGS = translate_all_catalogs

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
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

_SAFE_LANG_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")

CatalogTranslatorFn = Callable[
    ..., Awaitable[tuple[dict[str, str], dict[str, str], dict[str, str]]]
]


def normalize_language_code(raw: str) -> str:
    """Validate and normalize a BCP-47 language tag, preventing path traversal."""
    cleaned = raw.strip().replace("_", "-")
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not _SAFE_LANG_CODE_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid or unsafe language code: {raw!r}")
    parts = cleaned.split("-")
    normalized = [parts[0].lower()]
    for sub in parts[1:]:
        if len(sub) == 2 and sub.isalpha():
            normalized.append(sub.upper())
        elif len(sub) == 4 and sub.isalpha():
            normalized.append(sub.title())
        else:
            normalized.append(sub)
    return "-".join(normalized)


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
    r"""^\s+href\s*=\s*(?:"(?P<dq>[^"<>]+)"|'(?P<sq>[^'<>]+)')\s*$""",
    re.IGNORECASE,
)
_SAFE_HREF_RE = re.compile(r"^(?:https?://\S+|\{[A-Za-z_][A-Za-z0-9_]*\})$", re.IGNORECASE)
_BAD_HTML_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_MAX_DEGRADED_LOCALE_RATIO = 0.10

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
        "openai",
        "anthropic",
        "gemini",
        "openrouter",
        "groq",
        "mistral",
        "byok",
        "api",
        "llm",
        "utc",
        "iana",
        "heni",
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
    """Validate balanced Telegram HTML tags, safe href schemes, and HTML entities."""
    if _BAD_HTML_ENTITY_RE.search(text):
        return False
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
                href_match = _A_HREF_ATTR_RE.match(attrs) if attrs else None
                if href_match is None:
                    return False
                href_val = (href_match.group("dq") or href_match.group("sq") or "").strip()
                if not _SAFE_HREF_RE.match(href_val):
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
    elif "<" in candidate or ">" in candidate:
        return "unexpected angle brackets in plain-text entry"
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


def _hash_catalog(catalog: dict[str, str]) -> str:
    """Return a deterministic SHA-256 hex digest for an English base catalog.

    Intent:
        Detect any text edits in ``buttons.json``, ``commands.json``, or
        ``messages.json`` even when the set of keys remains unchanged.
    """
    canonical = json.dumps(catalog, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_json_dict(path: Path) -> dict[str, str] | None:
    """Read a flat string dictionary from JSON, returning None if missing or invalid."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        return None
    return raw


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
        except Exception:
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
        except Exception:
            fallback = self.base_catalog.messages.get(key, key)
            try:
                return fallback.format(**kwargs)
            except Exception:
                return fallback

    def bot_commands(self, *, is_admin: bool = False) -> list[BotCommand]:
        """Build Telegram BotCommand entries using localized descriptions."""
        order = COMMAND_ORDER + ADMIN_COMMAND_ORDER if is_admin else COMMAND_ORDER
        return [BotCommand(command=cmd, description=self.command(cmd)[:256]) for cmd in order]


class I18nService:
    """Thread/async-safe shared lazy-cache localization service keyed by language_code."""

    def __init__(self, locales_dir: Path) -> None:
        self.locales_dir = locales_dir

        self._onboarding_templates = _load_json_dict(TEMPLATES_DIR / "onboarding.json") or {}
        self._base_buttons = _load_json_dict(TEMPLATES_DIR / "buttons.json") or {}
        self._base_commands = _load_json_dict(TEMPLATES_DIR / "commands.json") or {}
        self._base_messages = _load_json_dict(TEMPLATES_DIR / "messages.json") or {}

        self._base_catalog = LocaleCatalog(
            buttons=dict(self._base_buttons),
            commands=dict(self._base_commands),
            messages=dict(self._base_messages),
        )
        self._template_hashes: dict[str, str] = {
            "buttons": _hash_catalog(self._base_buttons),
            "commands": _hash_catalog(self._base_commands),
            "messages": _hash_catalog(self._base_messages),
        }
        self._cache: dict[str, LocaleCatalog] = {}
        self._missing_disk_locales: set[str] = set()
        self._lang_locks: dict[str, asyncio.Lock] = {}
        self._english_view = self.for_user("en-US", language_name="English", iana_timezone="UTC")

    @property
    def commands_template_hash(self) -> str:
        """Return the SHA-256 digest of the English ``commands.json`` template."""
        return self._template_hashes["commands"]

    def locale_dir_for(self, language_code: str) -> Path:
        """Resolve the on-disk locale directory safely inside locales_dir."""
        safe_code = normalize_language_code(language_code)
        base_dir = self.locales_dir.resolve()
        candidate = (base_dir / safe_code).resolve()
        if not candidate.is_relative_to(base_dir) or candidate == base_dir:
            raise ValueError(f"Unsafe locale directory outside locales_dir: {language_code!r}")
        return candidate

    def _try_load_persisted_locales(self, language_code: str) -> LocaleCatalog | None:
        try:
            target_dir = self.locale_dir_for(language_code)
        except ValueError:
            return None

        loaded_manifest = _load_json_dict(target_dir / "manifest.json")
        if loaded_manifest != self._template_hashes:
            logger.info(
                "Persisted locale %s template manifest mismatch or missing; scheduling regeneration.",
                language_code,
            )
            return None

        loaded_buttons = _load_json_dict(target_dir / "buttons.json")
        loaded_commands = _load_json_dict(target_dir / "commands.json")
        loaded_messages = _load_json_dict(target_dir / "messages.json")
        if loaded_buttons is None or loaded_commands is None or loaded_messages is None:
            return None

        if (
            set(loaded_buttons.keys()) != set(self._base_buttons.keys())
            or set(loaded_commands.keys()) != set(self._base_commands.keys())
            or set(loaded_messages.keys()) != set(self._base_messages.keys())
        ):
            return None

        if not is_english_code(language_code) and (
            _has_invalid_entries(loaded_buttons, self._base_buttons)
            or _has_invalid_entries(loaded_commands, self._base_commands)
            or _has_invalid_entries(loaded_messages, self._base_messages)
        ):
            logger.warning(
                "Persisted locale %s contains invalid HTML or placeholder entries; scheduling regeneration.",
                language_code,
            )
            return None

        return LocaleCatalog(
            buttons=_validate_catalog(loaded_buttons, self._base_buttons, "buttons"),
            commands=_validate_catalog(loaded_commands, self._base_commands, "commands"),
            messages=_validate_catalog(loaded_messages, self._base_messages, "messages"),
        )

    def _write_locale_files(self, language_code: str, catalog: LocaleCatalog) -> None:
        target_dir = self.locale_dir_for(language_code)
        _atomic_write_json(target_dir / "buttons.json", catalog.buttons)
        _atomic_write_json(target_dir / "commands.json", catalog.commands)
        _atomic_write_json(target_dir / "messages.json", catalog.messages)
        _atomic_write_json(target_dir / "manifest.json", self._template_hashes)

    def has_cached_locale(self, language_code: str | None) -> bool:
        """Return True when the locale is English or already cached validly in memory or on disk."""
        if not language_code:
            return True
        try:
            norm = normalize_language_code(language_code)
        except ValueError:
            return False
        if is_english_code(norm):
            return True
        if norm in self._cache:
            return True
        if norm in self._missing_disk_locales:
            return False
        loaded = self._try_load_persisted_locales(norm)
        if loaded is not None:
            self._cache[norm] = loaded
            self._missing_disk_locales.discard(norm)
            return True
        self._missing_disk_locales.add(norm)
        return False

    async def _has_cached_locale_async(self, norm: str) -> bool:
        """Async variant of ``has_cached_locale`` that offloads disk I/O to a worker thread."""
        if is_english_code(norm):
            return True
        if norm in self._cache:
            return True
        if norm in self._missing_disk_locales:
            return False
        loaded = await asyncio.to_thread(self._try_load_persisted_locales, norm)
        if loaded is not None:
            self._cache[norm] = loaded
            self._missing_disk_locales.discard(norm)
            return True
        self._missing_disk_locales.add(norm)
        return False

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
        elif norm in self._cache:
            catalog = self._cache[norm]
        elif norm in self._missing_disk_locales:
            catalog = self._base_catalog
        else:
            loaded = self._try_load_persisted_locales(norm)
            if loaded is not None:
                self._cache[norm] = loaded
                self._missing_disk_locales.discard(norm)
                catalog = loaded
            else:
                self._missing_disk_locales.add(norm)
                catalog = self._base_catalog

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

        if is_english_code(norm):
            return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

        if await self._has_cached_locale_async(norm):
            return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

        lock = self._lang_locks.setdefault(norm, asyncio.Lock())
        async with lock:
            if await self._has_cached_locale_async(norm):
                return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

            if llm_config is None and translator is None:
                if raise_on_error:
                    raise RuntimeError(
                        "BYOK LLM configuration is required to translate non-English locales."
                    )
                return self.for_user(norm, language_name=language_name, iana_timezone=iana_timezone)

            try:
                translate_fn = translator or translate_all_catalogs
                raw_buttons, raw_commands, raw_messages = await translate_fn(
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
                        if translator is None and translate_fn is _DEFAULT_TRANSLATE_ALL_CATALOGS:
                            assert llm_config is not None
                            rep_buttons, rep_commands, rep_messages = await translate_all_catalogs(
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
                            rep_buttons, rep_commands, rep_messages = await translate_fn(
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

                post_buttons, post_button_hints = _collect_repair_entries(
                    raw_buttons, self._base_buttons, "buttons"
                )
                post_commands, post_command_hints = _collect_repair_entries(
                    raw_commands, self._base_commands, "commands"
                )
                post_messages, post_message_hints = _collect_repair_entries(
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

                await asyncio.to_thread(self._write_locale_files, norm, catalog)
                self._cache[norm] = catalog
                self._missing_disk_locales.discard(norm)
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

    # Default English convenience proxies for unscoped callers
    @property
    def language_code(self) -> str:
        return self._english_view.language_code

    @property
    def language_name(self) -> str:
        return self._english_view.language_name

    @property
    def iana_timezone(self) -> str:
        return self._english_view.iana_timezone

    @property
    def tz(self) -> ZoneInfo:
        return self._english_view.tz

    def onboarding(self, key: str, **kwargs: Any) -> str:
        return self._english_view.onboarding(key, **kwargs)

    def button(self, key: str) -> str:
        return self._english_view.button(key)

    def command(self, key: str) -> str:
        return self._english_view.command(key)

    def msg(self, key: str, **kwargs: Any) -> str:
        return self._english_view.msg(key, **kwargs)

    def bot_commands(self, *, is_admin: bool = False) -> list[BotCommand]:
        return self._english_view.bot_commands(is_admin=is_admin)
