"""
Image rendering functionality for dictionary definitions with two-column layout.

Font strategy
-------------
Atkinson Hyperlegible is used for all text by default.  Text inside <noto> tags
is drawn with whichever font in the fallback chain (see font_fallback.py) has
each character, so any script can be wrapped in <noto> without choosing a font.

Inline text styling
-------------------
Wrap text in tags to style it.  Tags can be nested and combined:

    <b>bold</b>   <i>italic</i>   <u>underline</u>   <s>strikethrough</s>
    <noto>...</noto>   auto-pick a font per character (Greek, Arabic, CJK, runes...)

    e.g.  <b><i>bold italic</i></b>   or   <u><i>underlined italic</i></u>

Aliases: <strong>=<b>, <em>=<i>, <strike>/<del>=<s>.

Bold / italic use the real font files (e.g. ...-Bold.ttf, ...-Italic.ttf) when
they sit beside the regular font; otherwise a synthetic bold / slant is applied.

The IPA pronunciation line always uses the dedicated IPA font (Noto Sans).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, NamedTuple, Protocol, runtime_checkable

from PIL import Image, ImageDraw, ImageFont
from dictionary_data import DictionaryData


# ---------------------------------------------------------------------------
# Tag parsing  –  <b> <i> <u> <s> <noto>  →  list of styled spans
# ---------------------------------------------------------------------------

class Span(NamedTuple):
    """A run of text that shares one set of style flags."""
    text: str
    noto: bool = False
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False


# tag name (case-insensitive) -> Span field it switches on/off
_TAG_ALIASES: dict[str, str] = {
    "noto": "noto",
    "b": "bold", "strong": "bold",
    "i": "italic", "em": "italic",
    "u": "underline",
    "s": "strike", "strike": "strike", "del": "strike",
}
_FLAG_FIELDS = ("noto", "bold", "italic", "underline", "strike")
_FLAG_TAGS = ("noto", "b", "i", "u", "s")  # canonical tag per field, same order
_TAG_RE = re.compile(r"<(/?)(" + "|".join(_TAG_ALIASES) + r")>", re.IGNORECASE)

_NO_FLAGS = (False,) * len(_FLAG_FIELDS)


def parse_spans(text: str) -> list[Span]:
    """
    Split *text* into a list of styled spans.

    Opening a tag switches its style on, closing it switches it off, so tags
    nest (and even overlap) freely.  Unknown tags are left as literal text.
    """
    flags = dict.fromkeys(_FLAG_FIELDS, False)
    spans: list[Span] = []

    def add(chunk: str) -> None:
        # Neighbouring chunks with identical styling become one span, so
        # "<noto>a</noto><noto>b</noto>" is seen as the single run "ab".
        if spans and all(getattr(spans[-1], k) == v for k, v in flags.items()):
            spans[-1] = spans[-1]._replace(text=spans[-1].text + chunk)
        else:
            spans.append(Span(chunk, **flags))

    last = 0
    for m in _TAG_RE.finditer(text):
        if m.start() > last:
            add(text[last:m.start()])
        flags[_TAG_ALIASES[m.group(2).lower()]] = not m.group(1)
        last = m.end()
    if last < len(text):
        add(text[last:])
    return spans or [Span(text)]


def strip_tags(text: str) -> str:
    """Remove all style tags, returning plain text (for width measurement)."""
    return _TAG_RE.sub("", text)


# ---------------------------------------------------------------------------
# GeneratorProtocol
# ---------------------------------------------------------------------------

@runtime_checkable
class GeneratorProtocol(Protocol):
    """Protocol defining the interface expected by ImageRenderer."""

    bg_color: str
    text_color: str
    accent_color: str
    secondary_color: str
    divider_color: str

    margin: float
    line_spacing: float
    section_spacing: float

    font_main: Any
    font_large: Any
    font_small: Any
    font_ipa: Any

    # Font chain used inside <noto> tags (a font_fallback.FontFallback)
    noto_fallback: Any


# ---------------------------------------------------------------------------
# ImageRenderer
# ---------------------------------------------------------------------------

class ImageRenderer:
    """Handles the actual image generation and drawing operations."""

    LANGUAGE_COLORS = {
        "Latin": "#8B4513",
        "Greek": "#4169E1",
        "Old English": "#2F4F4F",
        "Middle English": "#556B2F",
        "French": "#4B0082",
        "German": "#B8860B",
        "Sanskrit": "#FF8C00",
        "Arabic": "#8B008B",
        "Hebrew": "#006400",
        "Italian": "#DC143C",
        "Spanish": "#FF6347",
        "Dutch": "#FF8C00",
        "Norse": "#4682B4",
        "Celtic": "#228B22",
        "Persian": "#9932CC",
        "Portuguese": "#CD853F",
    }

    def __init__(self, generator: GeneratorProtocol) -> None:
        self.generator = generator
        # (font path, size, bold, italic) -> (font, synthetic_bold, synthetic_italic)
        self._variant_cache: dict[tuple, tuple[Any, bool, bool]] = {}
        # Set by create_image(); needed to paste synthetic-italic glyphs
        self._image: Image.Image | None = None

    # ------------------------------------------------------------------
    # Font resolution helpers
    # ------------------------------------------------------------------

    def _primary_for(self, font: Any) -> Any:
        """Return *font* unchanged – it is always the Atkinson variant."""
        return font

    def _segments(self, font: Any, span: Span) -> list[tuple[str, Any, bool, bool]]:
        """
        Split one span into pieces that each use a single font.

        Returns [(text, font, synthetic_bold, synthetic_italic), ...].
        An ordinary span is one piece.  A <noto> span is cut wherever the best
        font changes, e.g. "Sanskrit पतिः" -> Noto Sans + Noto Sans Devanagari.
        """
        if not span.noto:
            f, bold, italic = self._style_variant(font, span)
            return [(span.text, f, bold, italic)]

        size = int(getattr(font, "size", 24))
        chain = getattr(self.generator, "noto_fallback", None)
        runs = (chain.split_runs(span.text, size, default=font)
                if chain is not None else [(span.text, font)])
        pieces = []
        for text, base in runs:
            f, bold, italic = self._style_variant(base, span)
            pieces.append((text, f, bold, italic))
        return pieces

    def _style_variant(self, base: Any, span: Span) -> tuple[Any, bool, bool]:
        """
        Apply bold / italic to *base*.

        Returns (font, synthetic_bold, synthetic_italic).  The synthetic flags
        are True only when no real bold/italic font file could be found.
        """
        if not (span.bold or span.italic):
            return base, False, False

        path = getattr(base, "path", None)
        size = getattr(base, "size", None)
        if path is None or size is None:
            return base, span.bold, span.italic

        # The face index is part of the key: one .ttc file holds several fonts.
        key = (str(path), getattr(base, "index", 0), size, span.bold, span.italic)
        if key not in self._variant_cache:
            self._variant_cache[key] = self._load_variant(
                base, str(path), size, span.bold, span.italic)
        return self._variant_cache[key]

    @staticmethod
    def _load_variant(base: Any, path: str, size: int,
                      bold: bool, italic: bool) -> tuple[Any, bool, bool]:
        exact = _find_variant(base, path, size, bold, italic)
        if exact is not None:
            return exact, False, False
        if bold and italic:
            # Half-real is better than fully fake.
            f = _find_variant(base, path, size, True, False)
            if f is not None:
                return f, False, True
            f = _find_variant(base, path, size, False, True)
            if f is not None:
                return f, True, False
        want = " ".join(w for w, on in (("bold", bold), ("italic", italic)) if on)
        print(f"[fonts] No real {want} file found for {Path(path).name} "
              f"({size}px) - using synthetic styling")
        return base, bold, italic

    @staticmethod
    def _advance(font: Any, text: str) -> float:
        """Horizontal advance of *text* in *font* (falls back to bbox width)."""
        try:
            return float(font.getlength(text))
        except AttributeError:
            bb = font.getbbox(text)
            return float(bb[2] - bb[0])

    def _span_advance(self, font: Any, text: str, synth_bold: bool) -> float:
        """Advance of a span, including the extra spacing synthetic bold needs."""
        adv = self._advance(font, text)
        if synth_bold:
            adv += len(text) * _synth_bold_stroke(font)
        return adv

    @staticmethod
    def _ascent(font: Any) -> float:
        try:
            return float(font.getmetrics()[0])
        except (AttributeError, TypeError):
            return 0.0

    # ------------------------------------------------------------------
    # Measurement helpers (tag-aware)
    # ------------------------------------------------------------------

    def _measure_text(self, text: str, font: Any) -> float:
        """
        Return the pixel width of *text*, which may contain style tags.
        Each span is measured with its actual rendering font.
        """
        total = 0.0
        for span in parse_spans(text):
            if not span.text:
                continue
            for piece, f, synth_bold, _ in self._segments(font, span):
                total += self._span_advance(f, piece, synth_bold)
        return total

    def line_height(self, font: Any) -> float:
        """Stable line height using a tall reference string."""
        bbox = font.getbbox("Ágjy")
        return (bbox[3] - bbox[1]) * self.generator.line_spacing

    # ------------------------------------------------------------------
    # Word-wrap  (tag-aware)
    # ------------------------------------------------------------------

    def wrap_text(self, text: str, font: Any, max_width: float) -> list[str]:
        """
        Wrap *text* (which may contain style tags) to fit within *max_width*.

        Tags are re-emitted around every word, so each returned line is
        self-contained and can be drawn without knowing about the others.
        """
        tokens = _split_into_tagged_tokens(text)

        def join(toks: list[tuple[str, str]]) -> str:
            out = ""
            for j, (word, sep) in enumerate(toks):
                out += word
                if j < len(toks) - 1:
                    out += sep  # keeps underline/strike running across spaces
            return out

        lines: list[str] = []
        current: list[tuple[str, str]] = []

        for token in tokens:
            if self._measure_text(join(current + [token]), font) <= max_width:
                current.append(token)
            else:
                if current:
                    lines.append(join(current))
                    current = [token]
                else:
                    lines.append(token[0])

        if current:
            lines.append(join(current))
        return lines

    # ------------------------------------------------------------------
    # Drawing
    # ------------------------------------------------------------------

    def _draw_segment(self, draw: Any, x: float, baseline: float, text: str,
                      font: Any, fill: str, synth_bold: bool,
                      synth_italic: bool) -> None:
        """Draw one single-style run with its baseline at *baseline*."""
        stroke = _synth_bold_stroke(font) if synth_bold else 0
        has_metrics = hasattr(font, "getmetrics")

        if synth_bold and len(text) > 1:
            # Space glyphs out by the stroke width so thickened letters don't touch.
            cx = x
            for ch in text:
                self._draw_segment(draw, cx, baseline, ch, font, fill, True, synth_italic)
                cx += self._advance(font, ch) + stroke
            return

        if not synth_italic or not has_metrics or self._image is None:
            if has_metrics:
                draw.text((x, baseline), text, font=font, fill=fill, anchor="ls",
                          stroke_width=stroke, stroke_fill=fill)
            else:
                draw.text((x, baseline - self._ascent(font)), text, font=font, fill=fill)
            return

        # Synthetic italic: draw onto a mask, shear it about the baseline,
        # then paste the fill colour through the sheared mask.
        shear = 0.2
        asc, desc = font.getmetrics()
        pad = 4 + stroke
        width = int(self._advance(font, text)) + 2 * pad + int(shear * (asc + pad)) + 2
        height = asc + desc + 2 * pad
        base_y = pad + asc

        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).text((pad, base_y), text, font=font, fill=255,
                                  anchor="ls", stroke_width=stroke, stroke_fill=255)
        mask = mask.transform(mask.size, Image.Transform.AFFINE,
                              (1, shear, -shear * base_y, 0, 1, 0),
                              resample=Image.Resampling.BICUBIC)
        self._image.paste(fill, (round(x - pad), round(baseline - base_y)), mask)

    def _draw_span_text(self, draw: Any, x: float, y: float,
                        text: str, font: Any, fill: str) -> float:
        """
        Draw *text* (possibly containing style tags) starting at (x, y).
        *y* is the visual top of the line (bbox[1] already cancelled by caller).
        All spans share one baseline, whatever font they use.
        Returns the new x position after drawing.
        """
        ref_top = font.getbbox(strip_tags(text) or "A")[1]
        baseline = (y - ref_top) + self._ascent(font)

        fsize = getattr(font, "size", 24)
        thick = max(1, round(fsize / 16))

        for span in parse_spans(text):
            if not span.text:
                continue
            span_start = x
            for piece, f, synth_bold, synth_italic in self._segments(font, span):
                adv = self._span_advance(f, piece, synth_bold)
                self._draw_segment(draw, x, baseline, piece, f, fill,
                                   synth_bold, synth_italic)
                x += adv

            # Underline / strikethrough once per span, across all its pieces.
            if span.underline:
                uy = round(baseline + max(2, fsize * 0.12))
                draw.rectangle([round(span_start), uy, round(x) - 1, uy + thick - 1], fill=fill)
            if span.strike:
                sy = round(baseline - fsize * 0.28)
                draw.rectangle([round(span_start), sy, round(x) - 1, sy + thick - 1], fill=fill)
        return x

    def draw_text_block(self, draw: Any, text: str, font: Any, color: str,
                        x: float, y: float, max_width: float) -> float:
        """Draw a (possibly tagged) block of text with wrapping and paragraph breaks."""
        current_y = y
        lh = self.line_height(font)

        paragraphs = text.split('\n\n') if '\n\n' in text else text.split('\n')

        for i, paragraph in enumerate(paragraphs):
            paragraph = paragraph.strip()
            if not paragraph:
                continue

            for line in self.wrap_text(paragraph, font, max_width):
                bb = font.getbbox(strip_tags(line) or "A")
                self._draw_span_text(draw, x, current_y - bb[1], line, font, color)
                current_y += lh

            if i < len(paragraphs) - 1:
                current_y += self.generator.section_spacing * 0.5

        return current_y

    def draw_language_badges(self, draw: Any, languages: list[str],
                             x: float, y: float, max_width: float) -> float:
        """Draw language origin badges and return the new y position."""
        if not languages:
            return y

        padding_x = 10
        padding_y = 4
        badge_spacing = 8
        current_x = x
        current_y = y

        sample_bbox = self.generator.font_small.getbbox("Ag")
        font_height = sample_bbox[3] - sample_bbox[1]
        badge_height = font_height + (padding_y * 2)

        for language in languages:
            bg_color = self.LANGUAGE_COLORS.get(language, "#666666")

            text_bbox = self.generator.font_small.getbbox(language)
            text_width = text_bbox[2] - text_bbox[0]
            badge_width = text_width + (2 * padding_x)

            if current_x + badge_width > x + max_width and current_x > x:
                current_x = x
                current_y += badge_height + badge_spacing

            draw.rounded_rectangle(
                [(current_x, current_y),
                 (current_x + badge_width, current_y + badge_height)],
                radius=4,
                fill=bg_color,
            )

            text_x = current_x + padding_x - text_bbox[0]
            text_y = current_y + padding_y - text_bbox[1]
            draw.text((text_x, text_y), language,
                      font=self.generator.font_small, fill="#FFFFFF")

            current_x += badge_width + badge_spacing

        return current_y + badge_height + (badge_spacing * 2)

    def draw_word_form_chips(self, draw: Any, word_forms: list[dict[str, str]],
                             x: float, y: float, max_width: float) -> float:
        """
        Draw related word-form chips (e.g. snobby (adj.), snobbery (n.)).

        Visually these are deliberately *not* colour-filled like the
        language-origin badges — they use an outlined/neutral style so the
        two badge types are easy to tell apart at a glance.
        """
        if not word_forms:
            return y

        padding_x = 10
        padding_y = 4
        chip_spacing = 8
        current_x = x
        current_y = y

        font = self.generator.font_small
        sample_bbox = font.getbbox("Ag")
        font_height = sample_bbox[3] - sample_bbox[1]
        chip_height = font_height + (padding_y * 2)

        for entry in word_forms:
            form = entry.get("form", "")
            label = entry.get("label", "")
            if not form:
                continue
            chip_text = f"{form} ({label})" if label else form

            text_bbox = font.getbbox(chip_text)
            text_width = text_bbox[2] - text_bbox[0]
            chip_width = text_width + (2 * padding_x)

            if current_x + chip_width > x + max_width and current_x > x:
                current_x = x
                current_y += chip_height + chip_spacing

            draw.rounded_rectangle(
                [(current_x, current_y),
                 (current_x + chip_width, current_y + chip_height)],
                radius=4,
                outline=self.generator.secondary_color,
                width=1,
            )

            text_x = current_x + padding_x - text_bbox[0]
            text_y = current_y + padding_y - text_bbox[1]
            draw.text((text_x, text_y), chip_text,
                      font=font, fill=self.generator.secondary_color)

            current_x += chip_width + chip_spacing

        return current_y + chip_height + (chip_spacing * 2)

    # ------------------------------------------------------------------
    # Etymology flow helpers (used for multi-column overflow)
    # ------------------------------------------------------------------

    def _etymology_flow_items(self, data: DictionaryData,
                              col_width: float) -> list[tuple[str, float, bool]]:
        """
        Pre-compute the etymology block as a flat list of drawable lines.

        Returns a list of (line_text, height, is_heading) tuples, in draw
        order, already wrapped for *col_width*. "is_heading" marks the
        "Etymology & Additional Etymology:" label line. Paragraph-break
        spacing is folded in as a preceding blank entry with empty text
        and the gap as its height — callers should still draw nothing for
        empty text, just advance y by its height.
        """
        items: list[tuple[str, float, bool]] = []
        combined_etymology = data.get_combined_etymology()
        if not combined_etymology:
            return items

        lh_small = self.line_height(self.generator.font_small)
        lh_main = self.line_height(self.generator.font_main)
        ss = self.generator.section_spacing

        label = "Etymology & Additional Etymology:"
        items.append((label, lh_small, True))

        paragraphs = (combined_etymology.split('\n\n')
                      if '\n\n' in combined_etymology
                      else combined_etymology.split('\n'))
        # Filter blank paragraphs up front so spacing logic matches draw_text_block
        paragraphs = [p.strip() for p in paragraphs if p.strip()]

        for i, paragraph in enumerate(paragraphs):
            for line in self.wrap_text(paragraph, self.generator.font_main, col_width - 20):
                items.append((line, lh_main, False))
            if i < len(paragraphs) - 1:
                items.append(("", ss * 0.5, False))

        return items

    def _flow_into_columns(self, items: list[tuple[str, float, bool]],
                           target_height: float) -> list[list[tuple[str, float, bool]]]:
        """
        Greedily distribute pre-measured flow *items* into as many columns
        as needed so that no column exceeds *target_height*.

        A heading line is never left stranded alone at the bottom of a
        column — if a heading wouldn't be followed by at least one more
        line in the same column, it's pushed to the next column instead.
        """
        columns: list[list[tuple[str, float, bool]]] = [[]]
        current_height = 0.0

        for idx, (text, height, is_heading) in enumerate(items):
            # Don't start a new column with a paragraph-break spacer.
            if not text and current_height == 0.0:
                continue

            # Avoid stranding a heading as the last line of a column.
            if is_heading and current_height + height >= target_height and current_height > 0:
                columns.append([])
                current_height = 0.0

            if current_height + height > target_height and current_height > 0:
                columns.append([])
                current_height = 0.0
                if not text:
                    continue

            columns[-1].append((text, height, is_heading))
            current_height += height

        return columns

    def _measure_flow_height(self, items: list[tuple[str, float, bool]]) -> float:
        return sum(h for _, h, _ in items)

    # ------------------------------------------------------------------
    # Column height estimation
    # ------------------------------------------------------------------

    def calculate_column_heights(self, data: DictionaryData,
                                  left_col_width: float,
                                  right_col_width: float) -> tuple[float, float]:
        lh_main  = self.line_height(self.generator.font_main)
        lh_large = self.line_height(self.generator.font_large)
        lh_small = self.line_height(self.generator.font_small)
        lh_ipa   = self.line_height(self.generator.font_ipa)
        ss = self.generator.section_spacing

        # ── Left column ──────────────────────────────────────────────
        left_height: float = 0

        left_height += lh_large
        if data.pronunciation:
            left_height += lh_ipa

        if data.origin_languages:
            sample_bbox = self.generator.font_small.getbbox("Ag")
            badge_h = (sample_bbox[3] - sample_bbox[1]) + 8
            badge_spacing = 8
            estimated_rows = max(1, (len(data.origin_languages) + 2) // 3)
            left_height += estimated_rows * (badge_h + badge_spacing)
            left_height += ss * 0.3

        left_height += ss

        for definition in data.definitions:
            left_height += lh_small
            def_lines = self.wrap_text(definition["definition"],
                                       self.generator.font_main, left_col_width - 10)
            left_height += len(def_lines) * lh_main
            if definition.get("usage"):
                left_height += ss * 0.3
                usage_lines = self.wrap_text(f'"{definition["usage"]}"',
                                             self.generator.font_small, left_col_width - 30)
                left_height += len(usage_lines) * lh_small
            left_height += ss

        if data.synonyms:
            left_height += lh_small
            syn_lines = self.wrap_text(", ".join(data.synonyms),
                                       self.generator.font_main, left_col_width - 10)
            left_height += len(syn_lines) * lh_main
            left_height += ss

        if data.word_forms:
            left_height += lh_small
            sample_bbox = self.generator.font_small.getbbox("Ag")
            chip_h = (sample_bbox[3] - sample_bbox[1]) + 8
            chip_spacing = 8
            # Rough estimate: assume ~2 chips per row at this column width.
            estimated_rows = max(1, (len(data.word_forms) + 1) // 2)
            left_height += estimated_rows * (chip_h + chip_spacing)
            left_height += ss * 0.3

        # ── Right column ─────────────────────────────────────────────
        right_height: float = 0
        combined_etymology = data.get_combined_etymology()
        if combined_etymology:
            right_height += lh_small

            paragraphs = (combined_etymology.split('\n\n')
                          if '\n\n' in combined_etymology
                          else combined_etymology.split('\n'))
            for i, paragraph in enumerate(paragraphs):
                paragraph = paragraph.strip()
                if not paragraph:
                    continue
                etym_lines = self.wrap_text(paragraph, self.generator.font_main,
                                            right_col_width - 20)
                right_height += len(etym_lines) * lh_main
                if i < len(paragraphs) - 1:
                    right_height += ss * 0.5

            right_height += ss

        return left_height, right_height

    # ------------------------------------------------------------------
    # Column rendering
    # ------------------------------------------------------------------

    def render_left_column(self, draw: Any, data: DictionaryData,
                           x: float, y: float, col_width: float) -> float:
        current_y = y

        # Word title
        bb = self.generator.font_large.getbbox(strip_tags(data.word) or "A")
        self._draw_span_text(draw, x, current_y - bb[1],
                             data.word, self.generator.font_large,
                             self.generator.accent_color)
        current_y += self.line_height(self.generator.font_large)

        # Pronunciation  (always IPA font – Noto, already has full coverage)
        if data.pronunciation:
            pronunciation = f"/{data.pronunciation}/"
            bb = self.generator.font_ipa.getbbox(pronunciation)
            draw.text((x, current_y - bb[1]), pronunciation,
                      font=self.generator.font_ipa,
                      fill=self.generator.secondary_color)
            current_y += self.line_height(self.generator.font_ipa)

        # Language badges
        if data.origin_languages:
            current_y += self.generator.section_spacing * 0.3
            current_y = self.draw_language_badges(draw, data.origin_languages,
                                                  x, current_y, col_width)

        current_y += self.generator.section_spacing

        # Definitions
        for definition in data.definitions:
            part_of_speech = definition.get("part_of_speech", "")
            if part_of_speech:
                label = f"- {part_of_speech}"
                bb = self.generator.font_small.getbbox(label)
                draw.text((x, current_y - bb[1]), label,
                          font=self.generator.font_small,
                          fill=self.generator.accent_color)
                current_y += self.line_height(self.generator.font_small)

            current_y = self.draw_text_block(
                draw, definition.get("definition", ""),
                self.generator.font_main, self.generator.text_color,
                x + 10, current_y, col_width - 10)

            if definition.get("usage"):
                current_y += self.generator.section_spacing * 0.3
                current_y = self.draw_text_block(
                    draw, f'"{definition["usage"]}"',
                    self.generator.font_small, self.generator.secondary_color,
                    x + 30, current_y, col_width - 30)

            current_y += self.generator.section_spacing

        # Synonyms
        if data.synonyms:
            bb = self.generator.font_small.getbbox("Synonyms:")
            draw.text((x, current_y - bb[1]), "Synonyms:",
                      font=self.generator.font_small,
                      fill=self.generator.accent_color)
            current_y += self.line_height(self.generator.font_small)

            current_y = self.draw_text_block(
                draw, ", ".join(data.synonyms),
                self.generator.font_main, self.generator.text_color,
                x + 10, current_y, col_width - 10)

            current_y += self.generator.section_spacing

        # Word forms (related grammatical forms, e.g. snobby (adj.))
        if data.word_forms:
            bb = self.generator.font_small.getbbox("Word Forms:")
            draw.text((x, current_y - bb[1]), "Word Forms:",
                      font=self.generator.font_small,
                      fill=self.generator.accent_color)
            current_y += self.line_height(self.generator.font_small)

            current_y = self.draw_word_form_chips(draw, data.word_forms,
                                                   x, current_y, col_width)

            current_y += self.generator.section_spacing * 0.3

        return current_y

    def render_etymology_column(self, draw: Any, column_items: list[tuple[str, float, bool]],
                                x: float, y: float) -> float:
        """Draw one column's worth of pre-flowed etymology lines."""
        current_y = y
        for text, height, is_heading in column_items:
            if not text:
                current_y += height
                continue
            if is_heading:
                bb = self.generator.font_small.getbbox(text)
                draw.text((x, current_y - bb[1]), text,
                          font=self.generator.font_small,
                          fill=self.generator.accent_color)
            else:
                bb = self.generator.font_main.getbbox(strip_tags(text) or "A")
                self._draw_span_text(draw, x, current_y - bb[1], text,
                                     self.generator.font_main, self.generator.text_color)
            current_y += height
        return current_y

    def render_right_column(self, draw: Any, data: DictionaryData,
                            x: float, y: float, col_width: float) -> float:
        current_y = y

        combined_etymology = data.get_combined_etymology()
        if combined_etymology:
            label = "Etymology & Additional Etymology:"
            bb = self.generator.font_small.getbbox(label)
            draw.text((x, current_y - bb[1]), label,
                      font=self.generator.font_small,
                      fill=self.generator.accent_color)
            current_y += self.line_height(self.generator.font_small)

            current_y = self.draw_text_block(
                draw, combined_etymology,
                self.generator.font_main, self.generator.text_color,
                x + 20, current_y, col_width - 20)

            current_y += self.generator.section_spacing

        return current_y

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def create_image(self, data: DictionaryData, width: int = 1400,
                     output_path: str = "dictionary_definition.png",
                     max_height_give: float = 0.35,
                     max_etymology_columns: int = 4) -> Image.Image:
        """
        Render the dictionary entry.

        The image height is capped to roughly the left column's height
        (plus *max_height_give* as a fraction of that height, so a column
        can finish a paragraph without being forced to split awkwardly).
        If the etymology text would overflow that height in a single
        right-hand column, it is reflowed across additional columns of
        the same width — growing the image *wider* instead of taller —
        up to *max_etymology_columns*.
        """
        col_gap: float = 50
        margin = self.generator.margin

        left_col_width: float = (width - (2 * margin) - col_gap) * 0.45
        etym_col_width: float = (width - (2 * margin) - col_gap) * 0.55

        left_height, _ = self.calculate_column_heights(data, left_col_width, etym_col_width)

        # Target height for the whole image: left column's natural height,
        # with some give so a column doesn't cut a paragraph off mid-thought.
        target_height = left_height * (1 + max_height_give)

        # Flow the etymology text at the standard column width and see how
        # many columns (at that width) are needed to fit inside target_height.
        etym_items = self._etymology_flow_items(data, etym_col_width)

        num_etym_cols = 1
        columns: list[list[tuple[str, float, bool]]] = [etym_items]
        if etym_items:
            total_etym_height = self._measure_flow_height(etym_items)
            # Greedy packing at target_height tells us the minimum column
            # count needed; cap it at max_etymology_columns.
            greedy_columns = self._flow_into_columns(etym_items, target_height)
            num_etym_cols = min(max(len(greedy_columns), 1), max_etymology_columns)

            # Re-balance evenly across exactly num_etym_cols columns so the
            # last column isn't left mostly empty — pack each column to
            # total_height / num_etym_cols rather than the looser
            # give-adjusted target used just to pick the count.
            balanced_target = max(total_etym_height / num_etym_cols, 1.0)
            columns = self._flow_into_columns(etym_items, balanced_target)

            # Rounding in the balance pass can occasionally produce one
            # extra column — if so, merge the overflow into the last
            # allowed column rather than exceeding the cap.
            if len(columns) > num_etym_cols:
                merged = columns[:num_etym_cols - 1]
                tail: list[tuple[str, float, bool]] = []
                for col in columns[num_etym_cols - 1:]:
                    tail.extend(col)
                merged.append(tail)
                columns = merged

        # Actual right-hand block height = tallest etymology column.
        right_height = max((self._measure_flow_height(c) for c in columns), default=0.0)

        total_height = max(left_height, right_height) + (2 * margin) + 20

        # Total width grows with extra etymology columns.
        total_width = (
            margin + left_col_width + col_gap
            + (num_etym_cols * etym_col_width)
            + ((num_etym_cols - 1) * col_gap)
            + margin
        )
        total_width = max(total_width, width)

        image = Image.new("RGB", (int(total_width), int(total_height)), self.generator.bg_color)
        draw = ImageDraw.Draw(image)
        self._image = image

        left_x = margin
        start_y = margin

        self.render_left_column(draw, data, left_x, start_y, left_col_width)

        # Render each etymology column, with a divider before each one
        # (including the one separating it from the left column).
        col_x = left_x + left_col_width + col_gap
        for column_items in columns:
            divider_x = int(col_x - (col_gap / 2))
            draw.line(
                [(divider_x, start_y), (divider_x, int(total_height - margin))],
                fill=self.generator.divider_color, width=2)

            self.render_etymology_column(draw, column_items, col_x, start_y)
            col_x += etym_col_width + col_gap

        # If there was no etymology at all, still draw the single divider
        # between left column and the (empty) right space.
        if not columns or not etym_items:
            divider_x = int(left_x + left_col_width + (col_gap / 2))
            draw.line(
                [(divider_x, start_y), (divider_x, int(total_height - margin))],
                fill=self.generator.divider_color, width=2)

        image.save(output_path, "PNG", quality=95)
        print(f"Dictionary definition image saved as: {output_path}")
        print(f"[layout] left_height={left_height:.0f} target_height={target_height:.0f} "
              f"etym_columns={num_etym_cols} final_size={int(total_width)}x{int(total_height)}")
        return image


# ---------------------------------------------------------------------------
# Internal helper - tokenise a tagged string into word-level tokens
# ---------------------------------------------------------------------------

def _encode_chars(chars: list[tuple[str, tuple[bool, ...]]]) -> str:
    """Turn (char, flags) pairs back into a string with the minimum tags."""
    out: list[str] = []
    current = _NO_FLAGS
    for ch, flags in chars:
        if flags != current:
            for tag, was, now in zip(_FLAG_TAGS, current, flags):
                if was and not now:
                    out.append(f"</{tag}>")
            for tag, was, now in zip(_FLAG_TAGS, current, flags):
                if now and not was:
                    out.append(f"<{tag}>")
            current = flags
        out.append(ch)
    for tag, was in zip(_FLAG_TAGS, current):
        if was:
            out.append(f"</{tag}>")
    return "".join(out)


def _breaks_anywhere(ch: str) -> bool:
    """True for Han, kana and CJK punctuation: scripts written without spaces."""
    cp = ord(ch)
    return (0x3000 <= cp <= 0x30FF       # CJK punctuation, hiragana, katakana
            or 0x3400 <= cp <= 0x4DBF    # Han, extension A
            or 0x4E00 <= cp <= 0x9FFF    # Han
            or 0xFF00 <= cp <= 0xFFEF    # full-width forms
            or 0x20000 <= cp <= 0x2FFFF)  # Han, extensions B and up


def _split_into_tagged_tokens(text: str) -> list[tuple[str, str]]:
    """
    Split *text* into (word, separator) tokens, preserving style tags.

    The separator is the single space that followed the word, carrying the
    style it had in the source (so <u>two words</u> underlines the gap too).
    The last token's separator is "".

    e.g. 'a <i>b c</i>' -> [('a', ' '), ('<i>b</i>', '<i> </i>'), ('<i>c</i>', '')]
    """
    chars: list[tuple[str, tuple[bool, ...]]] = []
    for span in parse_spans(text):
        flags = tuple(getattr(span, field) for field in _FLAG_FIELDS)
        chars.extend((ch, flags) for ch in span.text)

    tokens: list[tuple[str, str]] = []
    word: list[tuple[str, tuple[bool, ...]]] = []
    for ch, flags in chars:
        if ch == " ":
            if word:  # ignore leading / repeated spaces
                tokens.append((_encode_chars(word), _encode_chars([(" ", flags)])))
                word = []
            elif tokens and tokens[-1][1] == "":
                # A space right after a CJK character: it becomes that token's separator.
                tokens[-1] = (tokens[-1][0], _encode_chars([(" ", flags)]))
        elif _breaks_anywhere(ch):
            # Chinese / Japanese text has no spaces, so each character is its
            # own token (with no separator) and a line may break between any two.
            if word:
                tokens.append((_encode_chars(word), ""))
                word = []
            tokens.append((_encode_chars([(ch, flags)]), ""))
        else:
            word.append((ch, flags))
    if word:
        tokens.append((_encode_chars(word), ""))
    return tokens


def _synth_bold_stroke(font: Any) -> int:
    """Stroke width (px) used to fake bold for *font*."""
    return max(1, round(getattr(font, "size", 24) / 24))


def _variant_candidates(path: str, bold: bool, italic: bool) -> list[Path]:
    """Likely file names for the bold/italic sibling of the font at *path*."""
    p = Path(path)
    stem, ext, folder = p.stem, p.suffix, p.parent

    if bold and italic:
        names, short = ["BoldItalic", "Bold-Italic", "BoldOblique", "Bold_Italic"], ["bi"]
    elif bold:
        names, short = ["Bold"], ["bd"]
    else:
        names, short = ["Italic", "Oblique"], ["i"]

    out: list[Path] = []
    if re.search("regular", stem, re.IGNORECASE):
        # AtkinsonHyperlegible-Regular -> AtkinsonHyperlegible-Bold, NotoSans-Regular -> ...
        for n in names:
            out.append(folder / (re.sub("regular", n, stem, flags=re.IGNORECASE) + ext))
    else:
        # DejaVuSans -> DejaVuSans-Bold / -Oblique ; arial -> arialbd / ariali
        for n in names:
            out.append(folder / f"{stem}-{n}{ext}")
            out.append(folder / f"{stem}{n}{ext}")
        for s in short:
            out.append(folder / f"{stem}{s}{ext}")
    return out


def _fc_variant(base: Any, size: int, bold: bool, italic: bool) -> Any | None:
    """Ask fontconfig for a bold/italic sibling of *base*'s family (Linux)."""
    try:
        family, _ = base.getname()
        pattern = family + (":bold" if bold else "") + (":italic" if italic else "")
        found = subprocess.run(["fc-match", "--format=%{file}", pattern],
                               capture_output=True, text=True, timeout=2).stdout.strip()
        if not found or not Path(found).exists():
            return None
        font = ImageFont.truetype(found, size)
        fam, style = font.getname()
        style = (style or "").lower()
        if fam != family:
            return None
        if bold != ("bold" in style):
            return None
        if italic != ("italic" in style or "oblique" in style):
            return None
        return font
    except Exception:
        return None


def _find_variant(base: Any, path: str, size: int,
                  bold: bool, italic: bool) -> Any | None:
    """Locate and load a real bold/italic font file, or return None."""
    for cand in _variant_candidates(path, bold, italic):
        if cand.exists():
            font = _open_variant(cand, size, base)
            if font is not None:
                return font
    return _fc_variant(base, size, bold, italic)


def _open_variant(cand: Path, size: int, base: Any) -> Any | None:
    """
    Open the bold/italic sibling file *cand* of *base*.

    Collections (.ttc) hold several fonts, e.g. Noto CJK has JP, KR, SC...
    so we open the same face number as *base* and check the family matches.
    """
    try:
        font = ImageFont.truetype(str(cand), size, index=getattr(base, "index", 0))
    except Exception:
        return None
    if cand.suffix.lower() in (".ttc", ".otc") and font.getname()[0] != base.getname()[0]:
        return None
    return font
