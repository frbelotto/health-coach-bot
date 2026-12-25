"""Shared locale cache base class, path guards, JSON I/O, and HTML/format validators."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from string import Formatter
from typing import Any

from app.fs_utils import restrict_path_permissions as _restrict_path_permissions

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_SAFE_LANG_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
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
HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_PLACEHOLDER_STRIP_RE = re.compile(r"\{[^}]+\}")
_SLASH_CMD_STRIP_RE = re.compile(r"/[a-zA-Z_]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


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


def extract_format_fields(text: str) -> set[str] | None:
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


def contains_telegram_html(text: str) -> bool:
    """Return True when the template contains at least one Telegram HTML tag."""
    return any(
        match.group(2).lower() in _TELEGRAM_HTML_TAGS for match in _TAG_TOKEN_RE.finditer(text)
    )


def count_anchor_tags(text: str) -> int:
    """Count opening `<a>` tags in a template or candidate string."""
    return sum(
        1
        for match in _TAG_TOKEN_RE.finditer(text)
        if not match.group(1) and match.group(2).lower() == "a"
    )


def is_valid_telegram_html(text: str) -> bool:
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


def diagnose_translation_issue(candidate: Any, base_text: str) -> str | None:
    """Return a concise failure reason when candidate is invalid, or None if valid."""
    if not isinstance(candidate, str) or not candidate.strip():
        return "missing or empty"
    expected_fields = extract_format_fields(base_text)
    candidate_fields = extract_format_fields(candidate)
    if candidate_fields is None:
        return "invalid .format() syntax"
    if candidate_fields != expected_fields:
        return (
            f"placeholder mismatch (expected {sorted(expected_fields or ())}, "
            f"got {sorted(candidate_fields)})"
        )
    if contains_telegram_html(base_text):
        if not is_valid_telegram_html(candidate):
            return "invalid Telegram HTML tags"
        expected_anchors = count_anchor_tags(base_text)
        if expected_anchors > 0 and count_anchor_tags(candidate) != expected_anchors:
            return f"anchor tag count mismatch (expected {expected_anchors})"
    elif "<" in candidate or ">" in candidate:
        return "unexpected angle brackets in plain-text entry"
    return None


def looks_untranslated(candidate: str, base_text: str) -> bool:
    """Detect non-English catalog entries returned verbatim in English."""
    if candidate.strip() != base_text.strip():
        return False
    stripped = HTML_TAG_STRIP_RE.sub(" ", base_text)
    stripped = _PLACEHOLDER_STRIP_RE.sub(" ", stripped)
    stripped = _SLASH_CMD_STRIP_RE.sub(" ", stripped)
    stripped = re.sub(r"\bOpen Food Facts\b", " ", stripped)
    prose_words = [
        word
        for word in _ASCII_WORD_RE.findall(stripped)
        if word.lower() not in _UNTRANSLATED_STOPWORDS
    ]
    return len(prose_words) >= 2


def normalize_translation(candidate: str, base_text: str) -> str:
    """Unescape common LLM double-escaped sequences (literal `\\n`, `\\"`) absent from base."""
    normalized = candidate.replace("\r\n", "\n")
    if "\\n" not in base_text:
        normalized = normalized.replace("\\r\\n", "\n").replace("\\n", "\n")
    if '\\"' not in base_text:
        normalized = normalized.replace('\\"', '"')
    return normalized


def atomic_write_json(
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


def hash_catalog(catalog: dict[str, str]) -> str:
    """Return a deterministic SHA-256 hex digest for an English base catalog."""
    canonical = json.dumps(catalog, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_json_dict(path: Path) -> dict[str, str] | None:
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


class LocalizedCacheBase[T](ABC):
    """Generic disk-backed, per-locale locked cache shared by i18n services."""

    def __init__(self, locales_dir: Path, *, track_missing_disk: bool = False) -> None:
        self.locales_dir = locales_dir
        self._cache: dict[str, T] = {}
        self._lang_locks: dict[str, asyncio.Lock] = {}
        self._track_missing_disk = track_missing_disk
        self._missing_disk_locales: set[str] = set()

    def locale_dir_for(self, language_code: str) -> Path:
        """Resolve the on-disk locale directory safely inside locales_dir."""
        safe_code = normalize_language_code(language_code)
        base_dir = self.locales_dir.resolve()
        candidate = (base_dir / safe_code).resolve()
        if not candidate.is_relative_to(base_dir) or candidate == base_dir:
            raise ValueError(f"Unsafe locale directory outside locales_dir: {language_code!r}")
        return candidate

    def _get_locale_lock(self, norm: str) -> asyncio.Lock:
        return self._lang_locks.setdefault(norm, asyncio.Lock())

    @abstractmethod
    def _load_persisted(self, norm_locale: str) -> T | None:
        """Load and validate a cached entry from disk, or return None."""

    @abstractmethod
    def _write_persisted(self, norm_locale: str, value: T) -> None:
        """Persist a validated entry to disk atomically."""

    def _store_cached(self, norm: str, value: T) -> None:
        self._cache[norm] = value
        self._missing_disk_locales.discard(norm)

    def _get_cached_sync(self, norm: str) -> T | None:
        if norm in self._cache:
            return self._cache[norm]
        if self._track_missing_disk and norm in self._missing_disk_locales:
            return None
        loaded = self._load_persisted(norm)
        if loaded is not None:
            self._store_cached(norm, loaded)
            return loaded
        if self._track_missing_disk:
            self._missing_disk_locales.add(norm)
        return None

    async def _get_cached_async(self, norm: str) -> T | None:
        if norm in self._cache:
            return self._cache[norm]
        if self._track_missing_disk and norm in self._missing_disk_locales:
            return None
        loaded = await asyncio.to_thread(self._load_persisted, norm)
        if loaded is not None:
            self._store_cached(norm, loaded)
            return loaded
        if self._track_missing_disk:
            self._missing_disk_locales.add(norm)
        return None

    def _has_cached_sync(self, language_code: str | None) -> bool:
        if not language_code or not language_code.strip():
            return True
        try:
            norm = normalize_language_code(language_code)
        except ValueError:
            return False
        if is_english_code(norm):
            return True
        return self._get_cached_sync(norm) is not None

    async def _has_cached_async(self, norm: str) -> bool:
        if is_english_code(norm):
            return True
        return (await self._get_cached_async(norm)) is not None
