"""Deterministic A4 PDF renderer for onboarding guides powered by fpdf2.

Uses ``DejaVuSans`` / ``DejaVuSansMono`` (installed via ``fonts-dejavu-core`` in
the container) for full Unicode coverage, with automatic fallback to standard
PDF core fonts (``Helvetica`` / ``Courier``) when DejaVu fonts are absent outside
Docker. Produces byte-for-byte deterministic PDFs with a fixed creation date,
styled callout boxes, repeating table headers, orphan-heading protection, and
clickable URI link annotations.
"""

from __future__ import annotations

import re
import unicodedata
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from fpdf import FPDF

# A4 portrait dimensions in PostScript points (1/72 inch)
PAGE_WIDTH = 595.28
PAGE_HEIGHT = 841.89
MARGIN_X = 42.0
TOP_MARGIN = 44.0
BOTTOM_LIMIT = 56.0
FOOTER_RULE_Y = PAGE_HEIGHT - 40.0
FOOTER_TEXT_Y = PAGE_HEIGHT - 28.0
CONTENT_WIDTH = PAGE_WIDTH - 2 * MARGIN_X

# Color palette (0..255 RGB tuples for fpdf2)
_COLOR_TEAL = (15, 118, 110)  # #0F766E
_COLOR_TEAL_LIGHT = (204, 251, 241)  # #CCFBF1
_COLOR_TEAL_SOFT = (240, 253, 250)  # #F0FDFA
_COLOR_TEAL_RULE = (153, 246, 228)  # #99F6E4
_COLOR_AMBER = (217, 119, 6)  # #D97706
_COLOR_AMBER_SOFT = (255, 251, 235)  # #FFFBEB
_COLOR_INK = (15, 23, 42)  # #0F172A
_COLOR_BODY = (30, 41, 59)  # #1E293B
_COLOR_ITALIC_UNICODE = (71, 85, 105)  # #475569
_COLOR_MUTED = (100, 116, 139)  # #64748B
_COLOR_LINK = (3, 105, 161)  # #0369A1
_COLOR_PILL_BG = (241, 245, 249)  # #F1F5F9
_COLOR_ROW_ALT = (248, 250, 252)  # #F8FAFC
_COLOR_BORDER = (203, 213, 225)  # #CBD5E1
_COLOR_WHITE = (255, 255, 255)

_DETERMINISTIC_CREATION_DATE = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_CODE_PILL_PAD_X = 2.2

_DEJAVU_SEARCH_DIRS = (
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/TTF"),
    Path("/usr/local/share/fonts/dejavu"),
)

_CORE_TRANSLITERATIONS: dict[str, str] = {
    "→": "->",
    "←": "<-",
    "↔": "<->",
    "⇒": "=>",
    "≤": "<=",
    "≥": ">=",
    "≠": "!=",
    "×": "x",
    "−": "-",
    "‐": "-",
    "‑": "-",
    "\u00a0": " ",
}

_INLINE_TOKEN_RE = re.compile(
    r"\[(?P<link_label>[^\]\n]+)\]\((?P<link_url>https?://[^\s)\n]+)\)"
    r"|`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>[^*\n]+)\*\*"
    r"|\*(?P<italic>[^*\n]+)\*"
    r"|(?P<bare_url>https?://[^\s<>()\[\]\n]+)"
)


@dataclass(frozen=True, slots=True)
class DejaVuFontPaths:
    """TTF font paths shipped by ``fonts-dejavu-core`` (no oblique variant)."""

    regular: Path
    bold: Path
    mono: Path
    mono_bold: Path


@dataclass(frozen=True, slots=True)
class CalloutBlock:
    """Shaded notice box with colored left accent stripe."""

    title: str
    body: str
    tone: Literal["amber", "teal"] = "teal"


@dataclass(frozen=True, slots=True)
class HeadingBlock:
    """Major section heading with bottom accent rule."""

    text: str


@dataclass(frozen=True, slots=True)
class StepHeadingBlock:
    """Onboarding step heading featuring a teal badge pill and bold title."""

    badge: str
    title: str


@dataclass(frozen=True, slots=True)
class SubheadingBlock:
    """Secondary section subheading."""

    text: str


@dataclass(frozen=True, slots=True)
class ParagraphBlock:
    """Rich-text paragraph block."""

    text: str


@dataclass(frozen=True, slots=True)
class BulletListBlock:
    """Bulleted list of rich-text items."""

    items: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TableBlock:
    """Styled table with repeating dark-teal header across page breaks."""

    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    col_ratios: tuple[float, ...]


Block = (
    CalloutBlock
    | HeadingBlock
    | StepHeadingBlock
    | SubheadingBlock
    | ParagraphBlock
    | BulletListBlock
    | TableBlock
)


@dataclass(frozen=True, slots=True)
class GuideDocument:
    """Top-level structured document input for ``render_guide_pdf``."""

    title: str
    subtitle: str
    badge: str
    pdf_title: str
    pdf_subject: str
    footer_left: str
    page_counter_template: str
    blocks: tuple[Block, ...]


@dataclass(frozen=True, slots=True)
class TextSpan:
    """Inline styled text fragment produced by ``parse_inline_spans``."""

    text: str
    style: Literal["regular", "bold", "italic", "code", "link"]
    url: str | None = None


@dataclass(frozen=True, slots=True)
class _LineSegment:
    text: str
    style: Literal["regular", "bold", "italic", "code", "link"]
    width: float
    url: str | None = None


def find_dejavu_fonts() -> DejaVuFontPaths | None:
    """Locate ``fonts-dejavu-core`` TTF files on disk if all four required faces exist."""
    for base_dir in _DEJAVU_SEARCH_DIRS:
        regular = base_dir / "DejaVuSans.ttf"
        bold = base_dir / "DejaVuSans-Bold.ttf"
        mono = base_dir / "DejaVuSansMono.ttf"
        mono_bold = base_dir / "DejaVuSansMono-Bold.ttf"
        if regular.is_file() and bold.is_file() and mono.is_file() and mono_bold.is_file():
            return DejaVuFontPaths(
                regular=regular,
                bold=bold,
                mono=mono,
                mono_bold=mono_bold,
            )
    return None


def strip_unsupported_symbols(text: str, *, allow_unicode: bool) -> str:
    """Normalize text for either DejaVu Unicode TTF fonts or WinAnsi core fonts."""
    if not text:
        return ""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code in (0xFE0E, 0xFE0F, 0x200D, 0x20E3):
            continue
        if ch in ("\n", "\r", "\t"):
            out.append(" " if ch == "\t" else ch)
            continue
        if allow_unicode:
            # DejaVuSans does not ship color emoji glyphs
            if code > 0xFFFF or unicodedata.category(ch) == "So":
                continue
            out.append("\u00a0" if ch == "\u00a0" else ch)
            continue

        if ch in _CORE_TRANSLITERATIONS:
            out.append(_CORE_TRANSLITERATIONS[ch])
            continue
        try:
            ch.encode("cp1252")
            out.append(ch)
            continue
        except UnicodeEncodeError:
            pass
        if code > 0xFFFF or unicodedata.category(ch) == "So":
            continue
        decomposed = unicodedata.normalize("NFKD", ch)
        kept = "".join(c for c in decomposed if not unicodedata.combining(c))
        if kept:
            try:
                kept.encode("cp1252")
                out.append(kept)
            except UnicodeEncodeError:
                pass

    cleaned = "".join(out)
    cleaned = re.sub(r" {2,}", " ", cleaned)
    return cleaned


def parse_inline_spans(text: str) -> list[TextSpan]:
    """Parse lightweight inline markup (links, code, bold, italic, bare URLs)."""
    spans: list[TextSpan] = []
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            spans.append(TextSpan(text=text[pos:start], style="regular"))

        if match.group("link_label") is not None:
            spans.append(
                TextSpan(
                    text=match.group("link_label"),
                    style="link",
                    url=match.group("link_url"),
                )
            )
        elif match.group("code") is not None:
            spans.append(TextSpan(text=match.group("code"), style="code"))
        elif match.group("bold") is not None:
            spans.append(TextSpan(text=match.group("bold"), style="bold"))
        elif match.group("italic") is not None:
            spans.append(TextSpan(text=match.group("italic"), style="italic"))
        elif match.group("bare_url") is not None:
            raw_url = match.group("bare_url")
            stripped_url = raw_url.rstrip(".,;:!?")
            trailing = raw_url[len(stripped_url) :]
            spans.append(TextSpan(text=stripped_url, style="link", url=stripped_url))
            if trailing:
                spans.append(TextSpan(text=trailing, style="regular"))
        pos = end

    if pos < len(text):
        spans.append(TextSpan(text=text[pos:], style="regular"))
    return [span for span in spans if span.text]


class _FontProfile:
    """Font resolution helper supporting DejaVu TTF and Helvetica/Courier fallback."""

    def __init__(self, pdf: FPDF, *, use_dejavu: bool) -> None:
        self.pdf = pdf
        self.use_dejavu = use_dejavu
        self.sans = "DejaVuSans" if use_dejavu else "Helvetica"
        self.mono = "DejaVuSansMono" if use_dejavu else "Courier"

    def clean(self, text: str) -> str:
        return strip_unsupported_symbols(text, allow_unicode=self.use_dejavu)

    def apply(
        self,
        style: Literal["regular", "bold", "italic", "code", "link"],
        base_size: float,
    ) -> tuple[float, tuple[int, int, int] | None]:
        size = max(7.0, base_size - 0.7) if style == "code" else base_size
        if style == "code":
            self.pdf.set_font(self.mono, "", size)
            return size, _COLOR_INK
        if style == "bold":
            self.pdf.set_font(self.sans, "B", size)
            return size, None
        if style == "italic":
            # fonts-dejavu-core omits DejaVuSans-Oblique.ttf, so never request style="I" for DejaVu
            if self.use_dejavu:
                self.pdf.set_font(self.sans, "", size)
                return size, _COLOR_ITALIC_UNICODE
            self.pdf.set_font(self.sans, "I", size)
            return size, None
        if style == "link":
            self.pdf.set_font(self.sans, "", size)
            return size, _COLOR_LINK
        self.pdf.set_font(self.sans, "", size)
        return size, None

    def measure(
        self,
        text: str,
        style: Literal["regular", "bold", "italic", "code", "link"],
        base_size: float,
    ) -> float:
        safe = self.clean(text)
        if not safe:
            return 0.0
        self.apply(style, base_size)
        return float(self.pdf.get_string_width(safe))


def _split_oversized_token(
    fonts: _FontProfile,
    token: str,
    style: Literal["regular", "bold", "italic", "code", "link"],
    base_size: float,
    max_width: float,
) -> list[str]:
    extra = 2 * _CODE_PILL_PAD_X if style == "code" else 0.0
    if fonts.measure(token, style, base_size) + extra <= max_width:
        return [token]

    chunks: list[str] = []
    current = ""
    for ch in token:
        candidate = current + ch
        if current and fonts.measure(candidate, style, base_size) + extra > max_width:
            chunks.append(current)
            current = ch
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [token]


def _wrap_inline_text(
    fonts: _FontProfile,
    text: str,
    max_width: float,
    base_size: float,
    *,
    default_style: Literal["regular", "bold", "italic", "code", "link"] = "regular",
) -> list[list[_LineSegment]]:
    paragraphs = text.split("\n")
    all_lines: list[list[_LineSegment]] = []

    for para in paragraphs:
        if not para.strip():
            all_lines.append([])
            continue

        raw_spans = parse_inline_spans(para)
        if default_style != "regular":
            raw_spans = [
                TextSpan(
                    text=sp.text,
                    style=(default_style if sp.style == "regular" else sp.style),
                    url=sp.url,
                )
                for sp in raw_spans
            ]

        atoms: list[
            tuple[str, Literal["regular", "bold", "italic", "code", "link"], str | None]
        ] = []
        for sp in raw_spans:
            cleaned = fonts.clean(sp.text)
            if not cleaned:
                continue
            if sp.style == "code":
                atoms.append((cleaned, sp.style, sp.url))
                continue
            for piece in re.findall(r"\S+|\s+", cleaned):
                atoms.append((piece, sp.style, sp.url))

        lines: list[list[_LineSegment]] = [[]]
        current_width = 0.0

        for piece, style, url in atoms:
            is_space = piece.isspace()
            if is_space and not lines[-1]:
                continue

            sub_pieces = (
                [piece]
                if is_space
                else _split_oversized_token(fonts, piece, style, base_size, max_width)
            )
            for sub in sub_pieces:
                pill_extra = 2 * _CODE_PILL_PAD_X if style == "code" else 0.0
                piece_w = fonts.measure(sub, style, base_size) + pill_extra
                if lines[-1] and not is_space and current_width + piece_w > max_width + 0.01:
                    while lines[-1] and lines[-1][-1].text.isspace():
                        removed = lines[-1].pop()
                        current_width -= removed.width
                    lines.append([])
                    current_width = 0.0

                if (
                    lines[-1]
                    and lines[-1][-1].style == style
                    and lines[-1][-1].url == url
                    and style != "code"
                ):
                    prev = lines[-1][-1]
                    lines[-1][-1] = _LineSegment(
                        text=prev.text + sub,
                        style=style,
                        width=prev.width + piece_w,
                        url=url,
                    )
                else:
                    lines[-1].append(_LineSegment(text=sub, style=style, width=piece_w, url=url))
                current_width += piece_w

        for line in lines:
            while line and line[-1].text.isspace():
                line.pop()
        all_lines.extend(lines)

    return all_lines


def _create_guide_pdf_instance(doc: GuideDocument, *, use_dejavu: bool) -> tuple[Any, _FontProfile]:
    from fpdf import FPDF

    class _GuidePDF(FPDF):
        def __init__(self, footer_left: str, counter_tpl: str) -> None:
            super().__init__(orientation="P", unit="pt", format="A4")
            self._footer_left = footer_left
            self._counter_tpl = counter_tpl
            self._fonts: _FontProfile | None = None

        def footer(self) -> None:
            if self._fonts is None:
                return
            self.set_draw_color(*_COLOR_BORDER)
            self.set_line_width(0.5)
            self.line(MARGIN_X, FOOTER_RULE_Y, PAGE_WIDTH - MARGIN_X, FOOTER_RULE_Y)

            self.set_text_color(*_COLOR_MUTED)
            self.set_font(self._fonts.sans, "", 7.6)

            left_txt = self._fonts.clean(self._footer_left)
            self.set_xy(MARGIN_X, FOOTER_TEXT_Y)
            self.cell(w=CONTENT_WIDTH * 0.72, h=11.0, text=left_txt, align="L")

            right_txt = self._fonts.clean(
                self._counter_tpl.format(page=self.page_no(), total="{nb}")
            )
            self.set_xy(MARGIN_X + CONTENT_WIDTH * 0.72, FOOTER_TEXT_Y)
            self.cell(w=CONTENT_WIDTH * 0.28, h=11.0, text=right_txt, align="R")

    pdf = _GuidePDF(doc.footer_left, doc.page_counter_template)
    pdf.alias_nb_pages("{nb}")
    pdf.set_margins(MARGIN_X, TOP_MARGIN, MARGIN_X)
    pdf.set_auto_page_break(auto=False)
    pdf.c_margin = 0.0
    pdf.set_creation_date(_DETERMINISTIC_CREATION_DATE)

    dejavu = find_dejavu_fonts() if use_dejavu else None
    actual_dejavu = dejavu is not None
    if dejavu is not None:
        pdf.add_font("DejaVuSans", "", str(dejavu.regular))
        pdf.add_font("DejaVuSans", "B", str(dejavu.bold))
        pdf.add_font("DejaVuSansMono", "", str(dejavu.mono))
        pdf.add_font("DejaVuSansMono", "B", str(dejavu.mono_bold))

    fonts = _FontProfile(pdf, use_dejavu=actual_dejavu)
    pdf._fonts = fonts  # noqa: SLF001

    pdf.set_title(fonts.clean(doc.pdf_title))
    pdf.set_author("Mini Health Coach")
    pdf.set_subject(fonts.clean(doc.pdf_subject))
    pdf.set_creator("health-coach-bot")
    return pdf, fonts


class _GuideLayout:
    """Flow layout engine building multi-page PDF documents via fpdf2."""

    def __init__(self, doc: GuideDocument, pdf: Any, fonts: _FontProfile) -> None:
        self.doc = doc
        self.pdf = pdf
        self.fonts = fonts
        self.y = TOP_MARGIN
        self._start_first_page()

    def _start_first_page(self) -> None:
        self.pdf.add_page()
        banner_h = 88.0
        self.pdf.set_fill_color(*_COLOR_TEAL)
        self.pdf.rect(0.0, 0.0, PAGE_WIDTH, banner_h, style="F")

        badge_txt = self.fonts.clean(self.doc.badge.upper())
        self.pdf.set_font(self.fonts.sans, "B", 7.5)
        badge_w = float(self.pdf.get_string_width(badge_txt)) + 14.0
        self.pdf.set_fill_color(*_COLOR_TEAL_LIGHT)
        self.pdf.rect(MARGIN_X, 14.0, badge_w, 14.0, style="F")
        self.pdf.set_text_color(*_COLOR_TEAL)
        self.pdf.set_xy(MARGIN_X + 7.0, 15.5)
        self.pdf.cell(w=badge_w - 7.0, h=11.0, text=badge_txt)

        self.pdf.set_font(self.fonts.sans, "B", 19.0)
        self.pdf.set_text_color(*_COLOR_WHITE)
        self.pdf.set_xy(MARGIN_X, 34.0)
        self.pdf.cell(w=CONTENT_WIDTH, h=22.0, text=self.fonts.clean(self.doc.title))

        sub_lines = _wrap_inline_text(self.fonts, self.doc.subtitle, CONTENT_WIDTH, 9.6)
        sub_y = 60.0
        for line in sub_lines[:2]:
            self._draw_segments(
                line, MARGIN_X, sub_y, base_size=9.6, line_h=12.0, base_color=_COLOR_TEAL_LIGHT
            )
            sub_y += 12.0

        self.y = banner_h + 16.0

    def _new_page(self) -> None:
        self.pdf.add_page()
        self.y = TOP_MARGIN

    def _ensure_space(self, needed_height: float) -> None:
        if self.y + needed_height > PAGE_HEIGHT - BOTTOM_LIMIT:
            self._new_page()

    def _draw_segments(
        self,
        segments: list[_LineSegment],
        x: float,
        y: float,
        *,
        base_size: float,
        line_h: float,
        base_color: tuple[int, int, int] = _COLOR_BODY,
    ) -> None:
        cursor = x
        for seg in segments:
            if not seg.text:
                continue
            size, override_color = self.fonts.apply(seg.style, base_size)
            color = override_color or base_color
            self.pdf.set_text_color(*color)
            if seg.style == "code":
                text_w = float(self.pdf.get_string_width(seg.text))
                pill_w = text_w + 2 * _CODE_PILL_PAD_X
                self.pdf.set_fill_color(*_COLOR_PILL_BG)
                self.pdf.rect(cursor, y + 0.5, pill_w, line_h - 1.5, style="F")
                self.pdf.set_xy(cursor + _CODE_PILL_PAD_X, y)
                self.pdf.cell(w=text_w, h=line_h, text=seg.text)
                cursor += pill_w
            elif seg.style == "link":
                text_w = float(self.pdf.get_string_width(seg.text))
                self.pdf.set_xy(cursor, y)
                self.pdf.cell(w=text_w, h=line_h, text=seg.text)
                self.pdf.set_draw_color(*_COLOR_LINK)
                self.pdf.set_line_width(0.45)
                underline_y = y + line_h - 2.0
                self.pdf.line(cursor, underline_y, cursor + text_w, underline_y)
                if seg.url:
                    self.pdf.link(cursor, y, text_w, line_h, seg.url)
                cursor += text_w
            else:
                text_w = float(self.pdf.get_string_width(seg.text))
                self.pdf.set_xy(cursor, y)
                self.pdf.cell(w=text_w, h=line_h, text=seg.text)
                cursor += text_w

    def _estimate_min_follow_height(self, block: Block | None) -> float:
        if block is None:
            return 0.0
        if isinstance(block, ParagraphBlock):
            return 26.0
        if isinstance(block, BulletListBlock):
            return 22.0
        if isinstance(block, TableBlock):
            return 54.0
        if isinstance(block, CalloutBlock):
            return 48.0
        return 28.0

    def render(self) -> None:
        blocks = self.doc.blocks
        for idx, block in enumerate(blocks):
            nxt = blocks[idx + 1] if idx + 1 < len(blocks) else None
            if isinstance(block, HeadingBlock):
                self._render_heading(block, next_block=nxt)
            elif isinstance(block, StepHeadingBlock):
                self._render_step_heading(block, next_block=nxt)
            elif isinstance(block, SubheadingBlock):
                self._render_subheading(block, next_block=nxt)
            elif isinstance(block, ParagraphBlock):
                self._render_paragraph(block)
            elif isinstance(block, BulletListBlock):
                self._render_bullets(block)
            elif isinstance(block, CalloutBlock):
                self._render_callout(block)
            elif isinstance(block, TableBlock):
                self._render_table(block)

    def _render_heading(self, block: HeadingBlock, *, next_block: Block | None) -> None:
        self._ensure_space(28.0 + self._estimate_min_follow_height(next_block))
        self.y += 4.0
        self.pdf.set_font(self.fonts.sans, "B", 12.2)
        self.pdf.set_text_color(*_COLOR_TEAL)
        self.pdf.set_xy(MARGIN_X, self.y)
        self.pdf.cell(w=CONTENT_WIDTH, h=15.0, text=self.fonts.clean(block.text))
        self.pdf.set_draw_color(*_COLOR_TEAL_RULE)
        self.pdf.set_line_width(1.0)
        self.pdf.line(MARGIN_X, self.y + 16.5, PAGE_WIDTH - MARGIN_X, self.y + 16.5)
        self.y += 22.0

    def _render_step_heading(self, block: StepHeadingBlock, *, next_block: Block | None) -> None:
        self._ensure_space(22.0 + self._estimate_min_follow_height(next_block))
        self.y += 3.0
        badge_txt = self.fonts.clean(block.badge.upper())
        self.pdf.set_font(self.fonts.sans, "B", 8.0)
        badge_w = float(self.pdf.get_string_width(badge_txt)) + 12.0
        self.pdf.set_fill_color(*_COLOR_TEAL)
        self.pdf.rect(MARGIN_X, self.y, badge_w, 14.5, style="F")
        self.pdf.set_text_color(*_COLOR_WHITE)
        self.pdf.set_xy(MARGIN_X + 6.0, self.y + 1.5)
        self.pdf.cell(w=badge_w - 6.0, h=11.5, text=badge_txt)

        self.pdf.set_font(self.fonts.sans, "B", 10.6)
        self.pdf.set_text_color(*_COLOR_INK)
        self.pdf.set_xy(MARGIN_X + badge_w + 8.0, self.y + 0.5)
        self.pdf.cell(
            w=CONTENT_WIDTH - badge_w - 8.0,
            h=14.0,
            text=self.fonts.clean(block.title),
        )
        self.y += 19.5

    def _render_subheading(self, block: SubheadingBlock, *, next_block: Block | None) -> None:
        self._ensure_space(18.0 + self._estimate_min_follow_height(next_block))
        self.y += 2.0
        self.pdf.set_font(self.fonts.sans, "B", 9.8)
        self.pdf.set_text_color(*_COLOR_INK)
        self.pdf.set_xy(MARGIN_X, self.y)
        self.pdf.cell(w=CONTENT_WIDTH, h=13.0, text=self.fonts.clean(block.text))
        self.y += 15.0

    def _render_paragraph(self, block: ParagraphBlock) -> None:
        line_h = 13.0
        lines = _wrap_inline_text(self.fonts, block.text, CONTENT_WIDTH, 9.2)
        for line in lines:
            self._ensure_space(line_h)
            if line:
                self._draw_segments(line, MARGIN_X, self.y, base_size=9.2, line_h=line_h)
            self.y += line_h
        self.y += 3.5

    def _render_bullets(self, block: BulletListBlock) -> None:
        line_h = 12.8
        indent = 12.0
        text_w = CONTENT_WIDTH - indent
        bullet_char = "•" if self.fonts.use_dejavu else "-"
        for item in block.items:
            lines = _wrap_inline_text(self.fonts, item, text_w, 9.1)
            if not lines:
                continue
            self._ensure_space(line_h * min(2, len(lines)))
            for line_idx, line in enumerate(lines):
                self._ensure_space(line_h)
                if line_idx == 0:
                    self.pdf.set_font(self.fonts.sans, "B", 9.2)
                    self.pdf.set_text_color(*_COLOR_TEAL)
                    self.pdf.set_xy(MARGIN_X + 2.0, self.y)
                    self.pdf.cell(w=8.0, h=line_h, text=bullet_char)
                if line:
                    self._draw_segments(
                        line, MARGIN_X + indent, self.y, base_size=9.1, line_h=line_h
                    )
                self.y += line_h
            self.y += 2.0
        self.y += 3.0

    def _render_callout(self, block: CalloutBlock) -> None:
        pad_x = 11.0
        pad_y = 8.0
        title_h = 12.5
        body_h = 12.0
        inner_w = CONTENT_WIDTH - 2 * pad_x - 3.0

        title_lines = _wrap_inline_text(self.fonts, block.title, inner_w, 9.0, default_style="bold")
        body_lines = _wrap_inline_text(self.fonts, block.body, inner_w, 8.6)
        total_h = pad_y * 2 + len(title_lines) * title_h + 2.0 + len(body_lines) * body_h
        self._ensure_space(total_h + 4.0)

        bg = _COLOR_AMBER_SOFT if block.tone == "amber" else _COLOR_TEAL_SOFT
        accent = _COLOR_AMBER if block.tone == "amber" else _COLOR_TEAL

        self.pdf.set_fill_color(*bg)
        self.pdf.set_draw_color(*_COLOR_BORDER)
        self.pdf.set_line_width(0.5)
        self.pdf.rect(MARGIN_X, self.y, CONTENT_WIDTH, total_h, style="DF")

        self.pdf.set_fill_color(*accent)
        self.pdf.rect(MARGIN_X, self.y, 3.2, total_h, style="F")

        cursor_y = self.y + pad_y
        for tline in title_lines:
            self._draw_segments(
                tline,
                MARGIN_X + pad_x + 2.0,
                cursor_y,
                base_size=9.0,
                line_h=title_h,
                base_color=accent,
            )
            cursor_y += title_h
        cursor_y += 2.0
        for bline in body_lines:
            if bline:
                self._draw_segments(
                    bline,
                    MARGIN_X + pad_x + 2.0,
                    cursor_y,
                    base_size=8.6,
                    line_h=body_h,
                    base_color=_COLOR_BODY,
                )
            cursor_y += body_h

        self.y += total_h + 8.0

    def _render_table(self, block: TableBlock) -> None:
        ratio_sum = sum(block.col_ratios) or 1.0
        col_widths = [CONTENT_WIDTH * (r / ratio_sum) for r in block.col_ratios]
        pad_x = 6.5
        pad_y = 4.5
        hdr_size = 8.4
        cell_size = 8.1
        line_h = 11.2

        def _measure_row(
            cells: tuple[str, ...],
            size: float,
            *,
            bold_default: bool = False,
        ) -> tuple[list[list[list[_LineSegment]]], float]:
            wrapped_cols: list[list[list[_LineSegment]]] = []
            max_lines = 1
            for idx, cell in enumerate(cells):
                col_w = max(24.0, col_widths[idx] - 2 * pad_x)
                lines = _wrap_inline_text(
                    self.fonts,
                    cell,
                    col_w,
                    size,
                    default_style="bold" if bold_default else "regular",
                )
                wrapped_cols.append(lines or [[]])
                max_lines = max(max_lines, len(lines))
            row_h = max_lines * line_h + 2 * pad_y
            return wrapped_cols, row_h

        hdr_cols, hdr_h = _measure_row(block.headers, hdr_size, bold_default=True)

        def _draw_header() -> None:
            self.pdf.set_fill_color(*_COLOR_TEAL)
            self.pdf.set_draw_color(*_COLOR_TEAL)
            self.pdf.set_line_width(0.5)
            self.pdf.rect(MARGIN_X, self.y, CONTENT_WIDTH, hdr_h, style="DF")
            col_x = MARGIN_X
            for idx, col_lines in enumerate(hdr_cols):
                text_y = self.y + pad_y
                for line in col_lines:
                    if line:
                        self._draw_segments(
                            line,
                            col_x + pad_x,
                            text_y,
                            base_size=hdr_size,
                            line_h=line_h,
                            base_color=_COLOR_WHITE,
                        )
                    text_y += line_h
                col_x += col_widths[idx]
            self.y += hdr_h

        first_row_h = _measure_row(block.rows[0], cell_size)[1] if block.rows else 0.0
        self._ensure_space(hdr_h + first_row_h + 4.0)
        _draw_header()

        for row_idx, row in enumerate(block.rows):
            row_cols, row_h = _measure_row(row, cell_size)
            if self.y + row_h > PAGE_HEIGHT - BOTTOM_LIMIT:
                self._new_page()
                _draw_header()

            bg = _COLOR_ROW_ALT if row_idx % 2 == 1 else _COLOR_WHITE
            self.pdf.set_fill_color(*bg)
            self.pdf.set_draw_color(*_COLOR_BORDER)
            self.pdf.set_line_width(0.5)
            self.pdf.rect(MARGIN_X, self.y, CONTENT_WIDTH, row_h, style="DF")

            col_x = MARGIN_X
            for idx, col_lines in enumerate(row_cols):
                if idx > 0:
                    self.pdf.set_draw_color(*_COLOR_BORDER)
                    self.pdf.set_line_width(0.45)
                    self.pdf.line(col_x, self.y, col_x, self.y + row_h)
                text_y = self.y + pad_y
                for line in col_lines:
                    if line:
                        self._draw_segments(
                            line,
                            col_x + pad_x,
                            text_y,
                            base_size=cell_size,
                            line_h=line_h,
                            base_color=_COLOR_BODY,
                        )
                    text_y += line_h
                col_x += col_widths[idx]
            self.y += row_h

        self.y += 8.0


def render_guide_pdf(doc: GuideDocument, *, force_core_fonts: bool = False) -> bytes:
    """Render a ``GuideDocument`` deterministically into PDF bytes via ``fpdf2``."""
    pdf, fonts = _create_guide_pdf_instance(doc, use_dejavu=not force_core_fonts)
    _GuideLayout(doc, pdf, fonts).render()
    return bytes(pdf.output())


def extract_core_font_pdf_text(pdf_bytes: bytes) -> str:
    """Extract literal WinAnsi text from compressed content streams of a core-font PDF."""
    stream_re = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
    chunks: list[str] = []
    for match in stream_re.finditer(pdf_bytes):
        raw = match.group(1)
        try:
            stream = zlib.decompress(raw)
        except zlib.error:
            stream = raw
        i = 0
        n = len(stream)
        while i < n:
            if stream[i] == ord("("):
                i += 1
                start = i
                depth = 1
                while i < n and depth > 0:
                    if stream[i] == 0x5C:
                        i += 2
                        continue
                    if stream[i] == ord("("):
                        depth += 1
                    elif stream[i] == ord(")"):
                        depth -= 1
                        if depth == 0:
                            break
                    i += 1
                literal = stream[start:i]
                literal = (
                    literal.replace(b"\\\\", b"\\")
                    .replace(b"\\(", b"(")
                    .replace(b"\\)", b")")
                    .replace(b"\\n", b"\n")
                    .replace(b"\\r", b"\r")
                    .replace(b"\\t", b"\t")
                )
                chunks.append(literal.decode("cp1252", errors="replace"))
            i += 1
    return "\n".join(chunks)
