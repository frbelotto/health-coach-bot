"""Guide assembly, live code-registry injection, lazy localization, and caching."""

from __future__ import annotations

import asyncio
import hashlib
import html
import importlib.metadata
import json
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from string import Formatter
from typing import Any

from app.ai.factory import ModelRole
from app.ai.providers import PROVIDER_PRESETS, AllowedProvider, UserLLMConfig
from app.config import Settings
from app.guide.renderer import (
    Block,
    BulletListBlock,
    CalloutBlock,
    GuideDocument,
    HeadingBlock,
    ParagraphBlock,
    StepHeadingBlock,
    SubheadingBlock,
    TableBlock,
    find_dejavu_fonts,
    render_guide_pdf,
)
from app.guide.translator import translate_guide_catalog
from app.i18n.service import (
    COMMAND_ORDER,
    I18nService,
    is_english_code,
    normalize_language_code,
)

logger = logging.getLogger(__name__)

GUIDE_RENDER_VERSION = 1
DEFAULT_ENGLISH_LOCALE = "en-US"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
BASE_GUIDE_PATH = TEMPLATES_DIR / "guide.json"
COMMANDS_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1] / "i18n" / "templates" / "commands.json"
)

_DEFAULT_TRANSLATE_GUIDE_CATALOG = translate_guide_catalog
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_DOMAIN_IN_HINT_RE = re.compile(
    r"(?<!https://)(?<!http://)\b([a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=-]*)?)"
)
_URL_TOKEN_RE = re.compile(r"https?://[^\s<>()\[\]`\"']+")
_SLASH_CMD_RE = re.compile(r"(?<![A-Za-z0-9_./])(/[a-z][a-z0-9_]*)\b")
_TELEGRAM_HTML_TAGS = frozenset(
    {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote"}
)
_TAG_TOKEN_RE = re.compile(r"<(/?)([a-zA-Z]+)(\s+[^<>]*)?>")
_A_HREF_ATTR_RE = re.compile(r"""^\s+href\s*=\s*(?:"[^"<>]+"|'[^'<>]+')\s*$""", re.IGNORECASE)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_PLACEHOLDER_STRIP_RE = re.compile(r"\{[^}]+\}")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_UNTRANSLATED_STOPWORDS = frozenset(
    {
        "mini",
        "health",
        "coach",
        "google",
        "gemini",
        "open",
        "food",
        "facts",
        "openai",
        "anthropic",
        "openrouter",
        "groq",
        "mistral",
        "tailscale",
        "zoneinfo",
        "byok",
        "api",
        "llm",
        "oauth",
        "vpn",
        "pdf",
        "default",
        "fast",
        "fallbacks",
        "hh",
        "mm",
        "kcal",
        "ml",
        "mg",
        "vo",
        "hr",
        "hrv",
        "bmi",
        "testing",
        "free",
        "tier",
        "start",
        "confirm",
        "cancel",
        "undo",
        "telegram",
    }
)

GuideTranslatorFn = Callable[..., Awaitable[tuple[dict[str, str], dict[str, str]]]]


@dataclass(frozen=True, slots=True)
class ProviderRow:
    """Normalized provider display data derived directly from ``PROVIDER_PRESETS``."""

    provider: AllowedProvider
    display_name: str
    raw_hint: str
    hint_markdown: str
    models_summary: str


@dataclass(frozen=True, slots=True)
class GuideArtifact:
    """Rendered onboarding guide PDF and matching caption templates."""

    locale: str
    content_hash: str
    build_id: str
    filename: str
    pdf_bytes: bytes
    invite_caption_templates: dict[str, str]
    is_fallback_english: bool = False


def _load_json_dict(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise ValueError(f"Expected flat string dictionary in {path}")
    return dict(raw)


def load_base_guide_catalog() -> dict[str, str]:
    """Load the canonical English onboarding guide template catalog."""
    return _load_json_dict(BASE_GUIDE_PATH)


def load_base_commands_catalog() -> dict[str, str]:
    """Load canonical English Telegram command descriptions."""
    return _load_json_dict(COMMANDS_TEMPLATE_PATH)


def resolve_build_id(*, repo_root: Path | None = None) -> str:
    """Resolve package version and optional git short SHA without environment variables."""
    try:
        version = importlib.metadata.version("health-coach-bot")
    except importlib.metadata.PackageNotFoundError:
        version = "0.1.0"

    root = repo_root or Path(__file__).resolve().parents[2]
    sha = _read_git_short_sha(root)
    if sha:
        return f"v{version} ({sha})"
    return f"v{version}"


def _read_git_short_sha(repo_root: Path) -> str | None:
    """Read short commit hash from ``.git/HEAD`` in pure Python when available."""
    dot_git = repo_root / ".git"
    git_dir: Path | None = None
    if dot_git.is_dir():
        git_dir = dot_git
    elif dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if content.startswith("gitdir:"):
            candidate = Path(content.removeprefix("gitdir:").strip())
            git_dir = candidate if candidate.is_absolute() else (repo_root / candidate).resolve()

    if git_dir is None or not git_dir.is_dir():
        return None

    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return None
    try:
        head = head_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None

    if _HEX_SHA_RE.fullmatch(head):
        return head[:7].lower()

    if head.startswith("ref: "):
        ref_name = head.removeprefix("ref: ").strip()
        ref_path = git_dir / ref_name
        if ref_path.is_file():
            try:
                sha = ref_path.read_text(encoding="utf-8").strip()
                if _HEX_SHA_RE.fullmatch(sha):
                    return sha[:7].lower()
            except OSError:
                return None
        packed_refs = git_dir / "packed-refs"
        if packed_refs.is_file():
            try:
                for line in packed_refs.read_text(encoding="utf-8").splitlines():
                    if line.startswith("#") or line.startswith("^"):
                        continue
                    parts = line.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() == ref_name:
                        sha = parts[0].strip()
                        if _HEX_SHA_RE.fullmatch(sha):
                            return sha[:7].lower()
            except OSError:
                return None
    return None


def _linkify_hint(hint: str) -> str:
    """Convert host/path tokens in ``ProviderPreset.hint`` into clickable HTTPS links."""
    return _DOMAIN_IN_HINT_RE.sub(lambda m: f"[{m.group(1)}](https://{m.group(1)})", hint)


def get_provider_rows() -> list[ProviderRow]:
    """Build ordered provider rows directly from ``AllowedProvider`` and ``PROVIDER_PRESETS``."""
    rows: list[ProviderRow] = []
    for provider in AllowedProvider:
        preset = PROVIDER_PRESETS[provider]
        if preset.default_model == preset.coach_model:
            models_summary = f"`{preset.default_model}`"
        else:
            models_summary = f"`{preset.default_model}` / `{preset.coach_model}`"
        rows.append(
            ProviderRow(
                provider=provider,
                display_name=preset.display_name,
                raw_hint=preset.hint,
                hint_markdown=_linkify_hint(preset.hint),
                models_summary=models_summary,
            )
        )
    return rows


def get_non_admin_commands(
    *,
    localized_commands: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Return ordered non-admin ``(command, description)`` pairs from ``commands.json``."""
    base_commands = load_base_commands_catalog()
    overrides = localized_commands or {}
    return [(cmd, overrides.get(cmd) or base_commands.get(cmd, cmd)) for cmd in COMMAND_ORDER]


def _extract_caption_templates(catalog: dict[str, str]) -> dict[str, str]:
    return {
        "header": catalog["invite_caption.header"],
        "body": catalog["invite_caption.body"],
        "validity": catalog["invite_caption.validity"],
        "guide_hint": catalog["invite_caption.guide_hint"],
    }


def _safe_fmt(template: str, fallback: str, **kwargs: object) -> str:
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except Exception:
        return fallback.format(**kwargs)


def build_guide_document(
    *,
    catalog: dict[str, str],
    base_catalog: dict[str, str],
    locale: str,
    settings: Settings,
    localized_commands: dict[str, str] | None = None,
    build_id: str | None = None,
    using_dejavu_fonts: bool | None = None,
) -> tuple[GuideDocument, str]:
    """Build a structured ``GuideDocument`` and deterministic SHA-256 ``content_hash``."""
    ttl_days = settings.invite_ttl_days
    undo_days = settings.undo_retention_days
    resolved_build_id = build_id or resolve_build_id()

    def t(key: str, **kwargs: object) -> str:
        raw = catalog.get(key) or base_catalog[key]
        return _safe_fmt(raw, base_catalog[key], **kwargs)

    providers = get_provider_rows()
    commands = get_non_admin_commands(localized_commands=localized_commands)

    blocks: tuple[Block, ...] = (
        CalloutBlock(
            title=t("notice.title"),
            body=t("notice.body"),
            tone="amber",
        ),
        HeadingBlock(text=t("access.heading")),
        BulletListBlock(
            items=(
                t("access.invite_only", invite_ttl_days=ttl_days),
                t("access.byok"),
            )
        ),
        HeadingBlock(text=t("onboarding.heading")),
        ParagraphBlock(text=t("onboarding.intro")),
        StepHeadingBlock(badge=t("onboarding.step1.badge"), title=t("onboarding.step1.title")),
        ParagraphBlock(text=t("onboarding.step1.intro")),
        TableBlock(
            headers=(
                t("onboarding.step1.col_provider"),
                t("onboarding.step1.col_setup"),
                t("onboarding.step1.col_models"),
            ),
            rows=tuple(
                (f"**{row.display_name}**", row.hint_markdown, row.models_summary)
                for row in providers
            ),
            col_ratios=(0.26, 0.34, 0.40),
        ),
        BulletListBlock(
            items=(
                t("onboarding.step1.gemini_tip"),
                t("onboarding.step1.key_privacy"),
                t("onboarding.step1.customize_models"),
            )
        ),
        CalloutBlock(
            title=t("onboarding.step1.capabilities_title"),
            body=t("onboarding.step1.capabilities_body"),
            tone="teal",
        ),
        StepHeadingBlock(badge=t("onboarding.step2.badge"), title=t("onboarding.step2.title")),
        BulletListBlock(
            items=(
                t("onboarding.step2.natural_language"),
                t("onboarding.step2.confirm"),
                t("onboarding.step2.auto_localize"),
            )
        ),
        StepHeadingBlock(badge=t("onboarding.step3.badge"), title=t("onboarding.step3.title")),
        BulletListBlock(
            items=(
                t("onboarding.step3.prereq"),
                t("onboarding.step3.run_auth"),
                t("onboarding.step3.unverified_screen"),
                t("onboarding.step3.close_tab"),
            )
        ),
        CalloutBlock(
            title=t("onboarding.step3.not_linked_title"),
            body=t("onboarding.step3.not_linked_body"),
            tone="amber",
        ),
        HeadingBlock(text=t("usage.heading")),
        SubheadingBlock(text=t("usage.meal_heading")),
        ParagraphBlock(text=t("usage.meal_intro")),
        BulletListBlock(
            items=(
                t("usage.meal_photo"),
                t("usage.meal_label"),
                t("usage.meal_voice"),
                t("usage.meal_text"),
            )
        ),
        ParagraphBlock(text=t("usage.meal_preview_intro")),
        BulletListBlock(
            items=(
                t("usage.meal_save", undo_retention_days=undo_days),
                t("usage.meal_toggle"),
                t("usage.meal_refine"),
                t("usage.meal_cancel"),
            )
        ),
        SubheadingBlock(text=t("usage.barcode_heading")),
        BulletListBlock(
            items=(
                t("usage.barcode_step1"),
                t("usage.barcode_step2"),
            )
        ),
        SubheadingBlock(text=t("usage.today_heading")),
        ParagraphBlock(text=t("usage.today_intro")),
        BulletListBlock(
            items=(
                t("usage.today_nutrition"),
                t("usage.today_activity"),
                t("usage.today_sleep"),
                t("usage.today_workouts"),
                t("usage.today_body"),
            )
        ),
        SubheadingBlock(text=t("usage.coach_heading")),
        BulletListBlock(
            items=(
                t("usage.coach_ask"),
                t("usage.coach_profile"),
                t("usage.coach_summary"),
            )
        ),
        HeadingBlock(text=t("commands.heading")),
        ParagraphBlock(text=t("commands.intro")),
        TableBlock(
            headers=(t("commands.col_command"), t("commands.col_description")),
            rows=tuple((f"`/{cmd}`", desc) for cmd, desc in commands),
            col_ratios=(0.24, 0.76),
        ),
        HeadingBlock(text=t("account.heading")),
        ParagraphBlock(text=t("account.intro")),
        BulletListBlock(
            items=(
                t("account.lang_tz"),
                t("account.llm"),
                t("account.weekly_summary"),
                t("account.clear_profile"),
            )
        ),
        SubheadingBlock(text=t("account.privacy_heading")),
        ParagraphBlock(text=t("account.privacy_intro")),
        BulletListBlock(
            items=(
                t("account.disconnect"),
                t("account.delete_data"),
            )
        ),
        HeadingBlock(text=t("faq.heading")),
        TableBlock(
            headers=(t("faq.col_issue"), t("faq.col_action")),
            rows=tuple((t(f"faq.q{idx}"), t(f"faq.a{idx}")) for idx in range(1, 7)),
            col_ratios=(0.32, 0.68),
        ),
    )

    caption_templates = _extract_caption_templates(
        {
            k: (catalog.get(k) or base_catalog[k])
            for k in base_catalog
            if k.startswith("invite_caption.")
        }
    )
    font_mode = (
        ("dejavu" if using_dejavu_fonts else "core")
        if using_dejavu_fonts is not None
        else ("dejavu" if find_dejavu_fonts() is not None else "core")
    )

    canonical_payload = {
        "render_version": GUIDE_RENDER_VERSION,
        "font_mode": font_mode,
        "locale": locale,
        "build_id": resolved_build_id,
        "title": t("meta.title"),
        "subtitle": t("meta.subtitle"),
        "badge": t("meta.badge"),
        "pdf_title": t("meta.pdf_title"),
        "pdf_subject": t("meta.pdf_subject"),
        "footer_template": t("meta.footer_template", build_id=resolved_build_id, locale=locale),
        "page_counter_template": catalog.get("meta.page_counter_template")
        or base_catalog["meta.page_counter_template"],
        "caption_templates": caption_templates,
        "blocks": [asdict(block) for block in blocks],
    }
    content_hash = hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    footer_build_id = (
        resolved_build_id
        if "(" in resolved_build_id
        else f"{resolved_build_id} ({content_hash[:8]})"
    )
    footer_left = t("meta.footer_template", build_id=footer_build_id, locale=locale)

    doc = GuideDocument(
        title=t("meta.title"),
        subtitle=t("meta.subtitle"),
        badge=t("meta.badge"),
        pdf_title=t("meta.pdf_title"),
        pdf_subject=t("meta.pdf_subject"),
        footer_left=footer_left,
        page_counter_template=catalog.get("meta.page_counter_template")
        or base_catalog["meta.page_counter_template"],
        blocks=blocks,
    )
    return doc, content_hash


def build_forwardable_invite_caption(
    artifact: GuideArtifact,
    *,
    invite_url: str,
    invite_ttl_days: int,
) -> str:
    """Format a clean, forwardable Telegram HTML caption matching the delivered guide PDF."""
    safe_url = html.escape(invite_url, quote=True)
    tpl = artifact.invite_caption_templates
    parts = [
        tpl["header"].strip(),
        tpl["body"].format(invite_url=safe_url).strip(),
        tpl["validity"].format(invite_ttl_days=invite_ttl_days).strip(),
        tpl["guide_hint"].strip(),
    ]
    caption = "\n\n".join(part for part in parts if part)
    if len(caption) > 1024:
        caption = "\n\n".join(parts[:3])[:1024]
    return caption


def _extract_format_fields(text: str) -> set[str] | None:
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


def _is_valid_telegram_html(text: str) -> bool:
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


def _count_anchor_tags(text: str) -> int:
    return sum(
        1
        for match in _TAG_TOKEN_RE.finditer(text)
        if not match.group(1) and match.group(2).lower() == "a"
    )


def _extract_urls(text: str) -> set[str]:
    return {m.group(0).rstrip(".,;:!?") for m in _URL_TOKEN_RE.finditer(text)}


def _extract_slash_commands(text: str) -> set[str]:
    return {m.group(1) for m in _SLASH_CMD_RE.finditer(text)}


def _normalize_translated_text(candidate: str, base_text: str) -> str:
    normalized = candidate.replace("\r\n", "\n")
    if "\\n" not in base_text:
        normalized = normalized.replace("\\r\\n", "\n").replace("\\n", "\n")
    if '\\"' not in base_text:
        normalized = normalized.replace('\\"', '"')
    return normalized


def _diagnose_guide_entry(key: str, candidate: Any, base_text: str) -> str | None:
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
    if key.startswith("invite_caption."):
        if not _is_valid_telegram_html(candidate):
            return "invalid Telegram HTML tags"
        expected_anchors = _count_anchor_tags(base_text)
        if expected_anchors > 0 and _count_anchor_tags(candidate) != expected_anchors:
            return f"anchor tag count mismatch (expected {expected_anchors})"
    else:
        expected_urls = _extract_urls(base_text)
        candidate_urls = _extract_urls(candidate)
        missing_urls = expected_urls - candidate_urls
        if missing_urls:
            return f"missing URLs {sorted(missing_urls)}"
        expected_cmds = _extract_slash_commands(base_text)
        candidate_cmds = _extract_slash_commands(candidate)
        missing_cmds = expected_cmds - candidate_cmds
        if missing_cmds:
            return f"missing slash commands {sorted(missing_cmds)}"
    return None


def _looks_untranslated(candidate: str, base_text: str) -> bool:
    if candidate.strip() != base_text.strip():
        return False
    stripped = _HTML_TAG_STRIP_RE.sub(" ", base_text)
    stripped = _PLACEHOLDER_STRIP_RE.sub(" ", stripped)
    stripped = _URL_TOKEN_RE.sub(" ", stripped)
    stripped = _SLASH_CMD_RE.sub(" ", stripped)
    prose_words = [
        word
        for word in _ASCII_WORD_RE.findall(stripped)
        if word.lower() not in _UNTRANSLATED_STOPWORDS
    ]
    return len(prose_words) >= 3


def _collect_guide_repair_entries(
    translated: dict[str, str],
    base_catalog: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    subset: dict[str, str] = {}
    hints: dict[str, str] = {}
    for key, base_text in base_catalog.items():
        raw = translated.get(key)
        candidate = _normalize_translated_text(raw, base_text) if isinstance(raw, str) else raw
        issue = _diagnose_guide_entry(key, candidate, base_text)
        if issue is not None:
            subset[key] = base_text
            hints[f"guide.{key}"] = issue
        elif isinstance(candidate, str) and _looks_untranslated(candidate, base_text):
            subset[key] = base_text
            hints[f"guide.{key}"] = "appears untranslated (identical to English)"
    return subset, hints


def _collect_command_repair_entries(
    translated: dict[str, str],
    base_commands: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    subset: dict[str, str] = {}
    hints: dict[str, str] = {}
    for key, base_text in base_commands.items():
        raw = translated.get(key)
        candidate = _normalize_translated_text(raw, base_text) if isinstance(raw, str) else raw
        issue = _diagnose_guide_entry(f"commands.{key}", candidate, base_text)
        if issue is not None:
            subset[key] = base_text
            hints[f"commands.{key}"] = issue
        elif isinstance(candidate, str) and _looks_untranslated(candidate, base_text):
            subset[key] = base_text
            hints[f"commands.{key}"] = "appears untranslated (identical to English)"
    return subset, hints


def _merge_repaired(
    original: dict[str, str],
    repaired: dict[str, str],
    retry_subset: dict[str, str],
    *,
    is_command: bool = False,
) -> dict[str, str]:
    merged = dict(original)
    for key, base_text in retry_subset.items():
        if key in repaired and isinstance(repaired[key], str):
            candidate = _normalize_translated_text(repaired[key], base_text)
            diag_key = f"commands.{key}" if is_command else key
            if _diagnose_guide_entry(diag_key, candidate, base_text) is None:
                merged[key] = candidate
    return merged


def _validate_entries(
    translated: dict[str, str],
    base_catalog: dict[str, str],
    *,
    is_command: bool = False,
) -> dict[str, str]:
    validated: dict[str, str] = {}
    for key, base_text in base_catalog.items():
        raw = translated.get(key)
        candidate = _normalize_translated_text(raw, base_text) if isinstance(raw, str) else raw
        diag_key = f"commands.{key}" if is_command else key
        issue = _diagnose_guide_entry(diag_key, candidate, base_text)
        if issue is None:
            assert isinstance(candidate, str)
            validated[key] = candidate
        else:
            logger.warning(
                "Invalid or missing guide translation for %s (%s); falling back to English.",
                diag_key,
                issue,
            )
            validated[key] = base_text
    return validated


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


class GuideService:
    """Thread/async-safe onboarding guide builder, lazy translator, and cache."""

    def __init__(
        self,
        locales_dir: Path,
        settings: Settings,
        *,
        i18n: I18nService | None = None,
        build_id: str | None = None,
    ) -> None:
        self.locales_dir = locales_dir
        self.settings = settings
        self.i18n = i18n
        self.build_id = build_id or resolve_build_id()
        self._base_catalog = load_base_guide_catalog()
        self._base_commands = {
            cmd: load_base_commands_catalog().get(cmd, cmd) for cmd in COMMAND_ORDER
        }
        self._lang_locks: dict[str, asyncio.Lock] = {}
        self._file_id_cache: dict[str, tuple[str, str]] = {}

    def _guide_dir_for(self, language_code: str) -> Path:
        safe_code = normalize_language_code(language_code)
        base_dir = self.locales_dir.resolve()
        candidate = (base_dir / safe_code).resolve()
        if not candidate.is_relative_to(base_dir) or candidate == base_dir:
            raise ValueError(f"Unsafe guide directory outside locales_dir: {language_code!r}")
        return candidate

    def _source_fingerprint(self) -> str:
        providers = [
            {
                "provider": p.provider.value,
                "display_name": p.display_name,
                "hint_markdown": p.hint_markdown,
                "models_summary": p.models_summary,
            }
            for p in get_provider_rows()
        ]
        payload = {
            "render_version": GUIDE_RENDER_VERSION,
            "build_id": self.build_id,
            "invite_ttl_days": self.settings.invite_ttl_days,
            "undo_retention_days": self.settings.undo_retention_days,
            "base_catalog": self._base_catalog,
            "base_commands": self._base_commands,
            "providers": providers,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    def _artifact_filename(self, catalog: dict[str, str], locale: str) -> str:
        prefix = catalog.get("meta.filename_prefix") or self._base_catalog["meta.filename_prefix"]
        safe_prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", prefix).strip("_") or "Onboarding_Guide"
        safe_locale = normalize_language_code(locale)
        return f"{safe_prefix}_{safe_locale}.pdf"

    def _read_disk_pdf_if_fresh(
        self,
        guide_dir: Path,
        expected_hash: str,
    ) -> bytes | None:
        pdf_path = guide_dir / "onboarding_guide.pdf"
        hash_path = guide_dir / "onboarding_guide.sha256"
        if not pdf_path.is_file() or not hash_path.is_file():
            return None
        try:
            stored_hash = hash_path.read_text(encoding="utf-8").strip()
            if stored_hash != expected_hash:
                return None
            pdf_bytes = pdf_path.read_bytes()
        except OSError:
            return None
        if not pdf_bytes.startswith(b"%PDF-"):
            return None
        return pdf_bytes

    def _persist_disk_pdf(
        self,
        guide_dir: Path,
        *,
        pdf_bytes: bytes,
        content_hash: str,
        translated_json: dict[str, Any] | None = None,
    ) -> None:
        try:
            if translated_json is not None:
                _atomic_write_text(
                    guide_dir / "onboarding_guide.json",
                    json.dumps(translated_json, ensure_ascii=False, indent=2) + "\n",
                )
            _atomic_write_bytes(guide_dir / "onboarding_guide.pdf", pdf_bytes)
            _atomic_write_text(guide_dir / "onboarding_guide.sha256", content_hash + "\n")
        except OSError as exc:
            logger.warning("Could not persist onboarding guide cache in %s: %s", guide_dir, exc)

    def _load_persisted_translation(
        self,
        guide_dir: Path,
        expected_fingerprint: str,
    ) -> tuple[dict[str, str], dict[str, str]] | None:
        json_path = guide_dir / "onboarding_guide.json"
        if not json_path.is_file():
            return None
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("source_fingerprint") != expected_fingerprint:
            return None
        entries = raw.get("entries")
        cmds = raw.get("command_descriptions")
        if not isinstance(entries, dict) or not isinstance(cmds, dict):
            return None
        if set(entries.keys()) != set(self._base_catalog.keys()):
            return None
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in entries.items()):
            return None
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in cmds.items()):
            return None
        if any(
            _diagnose_guide_entry(k, entries.get(k), base) is not None
            for k, base in self._base_catalog.items()
        ):
            return None
        return dict(entries), dict(cmds)

    def _cached_i18n_commands(self, norm_locale: str) -> dict[str, str] | None:
        if self.i18n is None or not self.i18n.has_cached_locale(norm_locale):
            return None
        view = self.i18n.for_user(norm_locale)
        return {cmd: view.command(cmd) for cmd in COMMAND_ORDER}

    def has_cached_guide(self, locale: str | None) -> bool:
        """Return True when the guide for ``locale`` is English or already cached validly on disk."""
        if not locale or not locale.strip():
            return True
        try:
            norm = normalize_language_code(locale)
        except ValueError:
            return False
        if is_english_code(norm):
            return True
        guide_dir = self._guide_dir_for(norm)
        loaded = self._load_persisted_translation(guide_dir, self._source_fingerprint())
        if loaded is None:
            return False
        entries, cmd_descs = loaded
        effective_cmds = self._cached_i18n_commands(norm) or cmd_descs
        _, content_hash = build_guide_document(
            catalog=entries,
            base_catalog=self._base_catalog,
            locale=norm,
            settings=self.settings,
            localized_commands=effective_cmds,
            build_id=self.build_id,
        )
        return self._read_disk_pdf_if_fresh(guide_dir, content_hash) is not None

    def get_or_build_english(self, *, force_core_fonts: bool = False) -> GuideArtifact:
        """Load or deterministically build the canonical English onboarding guide PDF."""
        locale = DEFAULT_ENGLISH_LOCALE
        guide_dir = self._guide_dir_for(locale)
        using_dejavu = (not force_core_fonts) and (find_dejavu_fonts() is not None)
        doc, content_hash = build_guide_document(
            catalog=self._base_catalog,
            base_catalog=self._base_catalog,
            locale=locale,
            settings=self.settings,
            localized_commands=self._base_commands,
            build_id=self.build_id,
            using_dejavu_fonts=using_dejavu,
        )
        cached_bytes = (
            None if force_core_fonts else self._read_disk_pdf_if_fresh(guide_dir, content_hash)
        )
        if cached_bytes is None:
            cached_bytes = render_guide_pdf(doc, force_core_fonts=force_core_fonts)
            if not force_core_fonts:
                self._persist_disk_pdf(guide_dir, pdf_bytes=cached_bytes, content_hash=content_hash)
        return GuideArtifact(
            locale=locale,
            content_hash=content_hash,
            build_id=self.build_id,
            filename=self._artifact_filename(self._base_catalog, locale),
            pdf_bytes=cached_bytes,
            invite_caption_templates=_extract_caption_templates(self._base_catalog),
            is_fallback_english=False,
        )

    async def get_or_build(
        self,
        locale: str | None = None,
        *,
        language_name: str | None = None,
        llm_config: UserLLMConfig | None = None,
        translator: GuideTranslatorFn | None = None,
        force_core_fonts: bool = False,
    ) -> GuideArtifact:
        """Get cached guide PDF for ``locale``, translating lazily if needed with English fallback."""
        if not locale or not locale.strip():
            return self.get_or_build_english(force_core_fonts=force_core_fonts)

        norm = normalize_language_code(locale)
        if is_english_code(norm):
            return self.get_or_build_english(force_core_fonts=force_core_fonts)

        guide_dir = self._guide_dir_for(norm)
        fingerprint = self._source_fingerprint()
        using_dejavu = (not force_core_fonts) and (find_dejavu_fonts() is not None)

        def _build_from_loaded(
            entries: dict[str, str], stored_cmds: dict[str, str]
        ) -> GuideArtifact:
            effective_cmds = self._cached_i18n_commands(norm) or stored_cmds
            doc, content_hash = build_guide_document(
                catalog=entries,
                base_catalog=self._base_catalog,
                locale=norm,
                settings=self.settings,
                localized_commands=effective_cmds,
                build_id=self.build_id,
                using_dejavu_fonts=using_dejavu,
            )
            pdf_bytes = (
                None if force_core_fonts else self._read_disk_pdf_if_fresh(guide_dir, content_hash)
            )
            if pdf_bytes is None:
                pdf_bytes = render_guide_pdf(doc, force_core_fonts=force_core_fonts)
                if not force_core_fonts:
                    self._persist_disk_pdf(
                        guide_dir,
                        pdf_bytes=pdf_bytes,
                        content_hash=content_hash,
                        translated_json={
                            "source_fingerprint": fingerprint,
                            "locale": norm,
                            "entries": entries,
                            "command_descriptions": effective_cmds,
                        },
                    )
            return GuideArtifact(
                locale=norm,
                content_hash=content_hash,
                build_id=self.build_id,
                filename=self._artifact_filename(entries, norm),
                pdf_bytes=pdf_bytes,
                invite_caption_templates=_extract_caption_templates(entries),
                is_fallback_english=False,
            )

        loaded = self._load_persisted_translation(guide_dir, fingerprint)
        if loaded is not None:
            return _build_from_loaded(*loaded)

        lock = self._lang_locks.setdefault(norm, asyncio.Lock())
        async with lock:
            loaded = self._load_persisted_translation(guide_dir, fingerprint)
            if loaded is not None:
                return _build_from_loaded(*loaded)

            if llm_config is None and translator is None:
                logger.info(
                    "No BYOK LLM config available to translate onboarding guide into %s; falling back to %s.",
                    norm,
                    DEFAULT_ENGLISH_LOCALE,
                )
                fallback = self.get_or_build_english(force_core_fonts=force_core_fonts)
                return GuideArtifact(
                    locale=fallback.locale,
                    content_hash=fallback.content_hash,
                    build_id=fallback.build_id,
                    filename=fallback.filename,
                    pdf_bytes=fallback.pdf_bytes,
                    invite_caption_templates=fallback.invite_caption_templates,
                    is_fallback_english=True,
                )

            target_lang_name = (language_name or "").strip() or norm
            cached_cmds = self._cached_i18n_commands(norm)
            cmds_to_translate = None if cached_cmds is not None else self._base_commands
            translate_fn = translator or translate_guide_catalog

            try:
                raw_entries, raw_cmds = await translate_fn(
                    llm_config,
                    language_code=norm,
                    language_name=target_lang_name,
                    entries=self._base_catalog,
                    command_descriptions=cmds_to_translate,
                )
                retry_entries, entry_hints = _collect_guide_repair_entries(
                    raw_entries, self._base_catalog
                )
                if cmds_to_translate is not None:
                    retry_cmds, cmd_hints = _collect_command_repair_entries(
                        raw_cmds, cmds_to_translate
                    )
                else:
                    retry_cmds, cmd_hints = {}, {}

                repair_hints = {**entry_hints, **cmd_hints}
                if repair_hints:
                    logger.warning(
                        "Targeted guide repair retry triggered for %s keys: %s",
                        norm,
                        ", ".join(sorted(repair_hints)),
                    )
                    try:
                        if translator is None and translate_fn is _DEFAULT_TRANSLATE_GUIDE_CATALOG:
                            assert llm_config is not None
                            rep_entries, rep_cmds = await translate_guide_catalog(
                                llm_config,
                                language_code=norm,
                                language_name=target_lang_name,
                                entries=retry_entries,
                                command_descriptions=retry_cmds or None,
                                repair_hints=repair_hints,
                                role=ModelRole.DEFAULT,
                            )
                        else:
                            rep_entries, rep_cmds = await translate_fn(
                                llm_config,
                                language_code=norm,
                                language_name=target_lang_name,
                                entries=retry_entries,
                                command_descriptions=retry_cmds or None,
                            )
                        raw_entries = _merge_repaired(raw_entries, rep_entries, retry_entries)
                        if retry_cmds:
                            raw_cmds = _merge_repaired(
                                raw_cmds, rep_cmds, retry_cmds, is_command=True
                            )
                    except Exception as exc:
                        logger.warning(
                            "Targeted guide repair retry failed for %s (%s); keeping valid entries.",
                            norm,
                            exc.__class__.__name__,
                        )

                validated_entries = _validate_entries(raw_entries, self._base_catalog)
                validated_cmds = (
                    cached_cmds
                    if cached_cmds is not None
                    else _validate_entries(raw_cmds, self._base_commands, is_command=True)
                )
                doc, content_hash = build_guide_document(
                    catalog=validated_entries,
                    base_catalog=self._base_catalog,
                    locale=norm,
                    settings=self.settings,
                    localized_commands=validated_cmds,
                    build_id=self.build_id,
                    using_dejavu_fonts=using_dejavu,
                )
                pdf_bytes = render_guide_pdf(doc, force_core_fonts=force_core_fonts)
                if not force_core_fonts:
                    self._persist_disk_pdf(
                        guide_dir,
                        pdf_bytes=pdf_bytes,
                        content_hash=content_hash,
                        translated_json={
                            "source_fingerprint": fingerprint,
                            "locale": norm,
                            "entries": validated_entries,
                            "command_descriptions": validated_cmds,
                        },
                    )
                return GuideArtifact(
                    locale=norm,
                    content_hash=content_hash,
                    build_id=self.build_id,
                    filename=self._artifact_filename(validated_entries, norm),
                    pdf_bytes=pdf_bytes,
                    invite_caption_templates=_extract_caption_templates(validated_entries),
                    is_fallback_english=False,
                )
            except Exception as exc:
                logger.warning(
                    "Lazy onboarding guide translation failed for %s (%s); falling back to %s.",
                    norm,
                    exc.__class__.__name__,
                    DEFAULT_ENGLISH_LOCALE,
                )
                fallback = self.get_or_build_english(force_core_fonts=force_core_fonts)
                return GuideArtifact(
                    locale=fallback.locale,
                    content_hash=fallback.content_hash,
                    build_id=fallback.build_id,
                    filename=fallback.filename,
                    pdf_bytes=fallback.pdf_bytes,
                    invite_caption_templates=fallback.invite_caption_templates,
                    is_fallback_english=True,
                )

    def get_cached_file_id(self, *, content_hash: str, locale: str) -> str | None:
        """Return cached Telegram ``file_id`` for ``(content_hash, locale)`` if present."""
        norm = normalize_language_code(locale)
        cached = self._file_id_cache.get(norm)
        if cached is not None and cached[0] == content_hash:
            return cached[1]
        return None

    def set_cached_file_id(
        self,
        *,
        content_hash: str,
        locale: str,
        telegram_file_id: str,
    ) -> None:
        """Store Telegram ``file_id`` in memory keyed by ``locale`` and ``content_hash``."""
        if not telegram_file_id:
            return
        norm = normalize_language_code(locale)
        self._file_id_cache[norm] = (content_hash, telegram_file_id)

    def invalidate_cached_file_id(self, *, content_hash: str, locale: str) -> None:
        """Remove a stale Telegram ``file_id`` from the in-memory cache."""
        norm = normalize_language_code(locale)
        cached = self._file_id_cache.get(norm)
        if cached is not None and cached[0] == content_hash:
            self._file_id_cache.pop(norm, None)
