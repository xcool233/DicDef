"""
Automatic font fallback for <noto> spans.

The problem
-----------
A font file can only draw the characters it contains.  Noto Sans covers Latin,
Greek and Cyrillic, but Devanagari, Arabic, Hebrew, Chinese, Japanese, runes,
hieroglyphs... each live in their own file.  There is no single font with
everything, so we need a *chain* of fonts and a way to choose between them.

The idea
--------
1. Discover every suitable font on the system (and in an optional ``fonts/``
   folder next to this file) and put them in an ordered chain.
2. For each character in a <noto> span, use the first font in the chain that
   actually has a glyph for it.
3. Group neighbouring characters that use the same font into "runs", so a
   whole Arabic or Devanagari word is drawn by one font in one go.  This
   matters: complex scripts are *shaped* (letters change form or reorder
   depending on their neighbours), and shaping can't happen across runs.

How do we know whether a font has a glyph?
------------------------------------------
Pillow has no "does this font contain X?" call.  But every font draws a
visible "missing glyph" box (often called .notdef or "tofu") for characters it
lacks.  So we render the character and a character no font ever contains
(U+FFFF).  If the two pictures are identical, the font doesn't have the glyph.

Try it from the command line
----------------------------
    python3 font_fallback.py                  # list the fonts that were found
    python3 font_fallback.py "日本語 مرحبا ᚠᚢᚦ"   # show which font draws what
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, features

# Han characters are shared between Chinese, Japanese and Korean, but each
# language draws some of them differently (骨, 直, 角...).  The code can't know
# which language you mean, so it guesses: kana -> Japanese, hangul -> Korean,
# otherwise it uses this default.  One of: JP, KR, SC (Simplified Chinese),
# TC (Traditional, Taiwan), HK (Traditional, Hong Kong).
DEFAULT_CJK_REGION = "JP"

# Fonts you drop in here are tried right after Noto Sans, and can have any name.
LOCAL_FONT_DIR = Path(__file__).resolve().parent / "fonts"

# System folders searched for Noto fonts (only files named Noto* are used here).
SYSTEM_FONT_DIRS = [
    Path.home() / ".local/share/fonts",
    Path.home() / ".fonts",
    Path("/usr/local/share/fonts"),
    Path("/usr/share/fonts"),
]

# Wide-coverage fonts used only if nothing in the Noto family has the glyph.
LAST_RESORT_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:\\Windows\\Fonts\\arial.ttf",
]

_FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc"}
_COLLECTIONS = {".ttc", ".otc"}   # one file holding several fonts ("faces")
_MISSING = "\uFFFF"               # a "noncharacter": no font contains it
_PROBE_SIZE = 32                  # glyph checks always render at this size

# Order of the chain.  Lower numbers are tried first.
_G_LATIN, _G_LOCAL, _G_NOTO, _G_CJK, _G_LAST = range(5)


@dataclass(frozen=True)
class FontFace:
    """One font we could use: a file, plus which face inside it."""
    path: str
    index: int = 0               # face number inside a .ttc collection
    group: int = _G_NOTO         # where it sits in the chain
    region: str | None = None    # "JP", "KR", "SC", "TC", "HK" for CJK faces


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _is_regular(stem: str) -> bool:
    """
    True for the Regular weight, so we don't also load Bold, Light, Italic...

    NotoSans-Regular               -> yes
    NotoSans-Italic                -> no
    NotoSansArabic[wdth,wght]      -> yes (a variable font; its default is Regular)
    NotoSansOldItalic-Regular      -> yes (a script that happens to be called Italic)
    """
    base = stem.split("[")[0]
    style = base.rsplit("-", 1)[1] if "-" in base else "regular"
    return style.lower() == "regular"


def _cjk_region(name: str) -> str | None:
    """'Noto Sans CJK JP' / 'NotoSansCJKjp-Regular' / 'NotoSansSC' -> 'JP' / 'JP' / 'SC'."""
    key = re.sub(r"[^a-z]", "", name.split("-")[0].split("[")[0].lower())
    if "cjk" in key or re.fullmatch(r"notosans(jp|kr|sc|tc|hk)", key):
        return key[-2:].upper()
    return None


def _expand_collection(path: Path) -> list[FontFace]:
    """Open every face in a .ttc (Noto CJK has JP, KR, SC, TC, HK) and label it."""
    faces: list[FontFace] = []
    for index in range(32):
        try:
            font = ImageFont.truetype(str(path), 12, index=index)
        except OSError:
            break                                   # ran out of faces
        family = font.getname()[0]
        if "mono" in family.lower():
            continue                                # Noto Sans Mono CJK: skip
        region = _cjk_region(family)
        faces.append(FontFace(str(path), index,
                              _G_CJK if region else _G_NOTO, region))
    return faces


def _faces_for_file(path: Path, group: int) -> list[FontFace]:
    if path.suffix.lower() in _COLLECTIONS:
        return _expand_collection(path)
    region = _cjk_region(path.stem)
    if region:
        group = _G_CJK
    elif re.match(r"notosans(\[|-)", path.name.lower()):
        group = _G_LATIN          # plain Noto Sans: Latin, Greek, Cyrillic, IPA
    return [FontFace(str(path), 0, group, region)]


def _render(font: Any, char: str) -> bytes:
    """Draw *char* on a small greyscale canvas and return its raw pixels."""
    size = int(getattr(font, "size", 24))
    canvas = Image.new("L", (size * 3, size * 3), 0)
    ImageDraw.Draw(canvas).text((size, size), char, font=font, fill=255)
    return canvas.tobytes()


# ---------------------------------------------------------------------------
# The fallback chain
# ---------------------------------------------------------------------------

class FontFallback:
    """An ordered chain of fonts that can draw (almost) any character."""

    def __init__(self, extra_dirs: list[str | Path] | None = None,
                 cjk_region: str = DEFAULT_CJK_REGION) -> None:
        self.cjk_region = cjk_region.upper()
        self._faces: list[FontFace] = self._discover(extra_dirs or [])
        # Caches: loading fonts and checking glyphs is slow, so do each once.
        self._fonts: dict[tuple[FontFace, int], Any] = {}
        self._notdef: dict[FontFace, bytes] = {}
        self._covers_cache: dict[tuple[FontFace, str], bool] = {}
        self._order_cache: dict[str, list[FontFace]] = {}
        self._run_cache: dict[tuple[str, int], list[tuple[str, FontFace | None]]] = {}
        self._warned: set[str] = set()

        if not self._faces:
            print("[fonts] WARNING: no fallback fonts found, so <noto> text will use the main font. "
                  f"Install Noto fonts, or put font files in {LOCAL_FONT_DIR}")
        if not features.check("raqm"):
            print("[fonts] NOTE: Pillow's Raqm layout engine is not available, so Arabic, "
                  "Hebrew and Indic scripts (Devanagari...) won't be shaped correctly. "
                  "Raqm needs the FriBiDi library installed on your system.")

    # -- discovery ---------------------------------------------------------

    def _discover(self, extra_dirs: list[str | Path]) -> list[FontFace]:
        seen: set[str] = set()
        faces: list[FontFace] = []

        def scan(directory: Path, anything_goes: bool, group: int) -> None:
            if not directory.is_dir():
                return
            for root, dirs, files in os.walk(directory, followlinks=True):
                dirs.sort()
                for name in sorted(files):
                    path = Path(root) / name
                    stem = path.stem.lower()
                    if path.suffix.lower() not in _FONT_EXTENSIONS or not _is_regular(path.stem):
                        continue
                    if not anything_goes:
                        # In system folders only take Noto, and skip the Mono
                        # fonts (they add nothing and clutter the chain).
                        if not stem.startswith(("notosans", "notoemoji", "notomusic")):
                            continue
                        if "mono" in stem:
                            continue
                    real = os.path.realpath(path)
                    if real in seen:
                        continue
                    seen.add(real)
                    faces.extend(_faces_for_file(path, group))

        for directory in extra_dirs:
            scan(Path(directory).expanduser(), True, _G_LOCAL)
        scan(LOCAL_FONT_DIR, True, _G_LOCAL)
        for directory in SYSTEM_FONT_DIRS:
            scan(directory, False, _G_NOTO)

        for candidate in LAST_RESORT_FONTS:
            path = Path(candidate)
            if path.exists() and os.path.realpath(path) not in seen:
                faces.append(FontFace(str(path), 0, _G_LAST))

        # sorted() is stable, so within a group the order found above is kept.
        return sorted(faces, key=lambda f: f.group)

    # -- loading and glyph checks -------------------------------------------

    def _font(self, face: FontFace, size: int) -> Any | None:
        key = (face, size)
        if key not in self._fonts:
            try:
                self._fonts[key] = ImageFont.truetype(face.path, size, index=face.index)
            except OSError:
                self._fonts[key] = None
        return self._fonts[key]

    def _covers(self, face: FontFace, char: str) -> bool:
        """Does *face* have a real glyph for *char*?"""
        # Spaces and invisible format characters (ZWJ, ZWNJ...) look blank in
        # every font, so the picture test can't judge them.  Treat as covered
        # so they stay inside the current run and don't break shaping.
        if char.isspace() or unicodedata.category(char) == "Cf":
            return True
        key = (face, char)
        if key not in self._covers_cache:
            # Always probe at the same size: the "missing glyph" picture and
            # the character's picture are only comparable at equal sizes.
            font = self._font(face, _PROBE_SIZE)
            if font is None:
                self._covers_cache[key] = False
            else:
                if face not in self._notdef:
                    self._notdef[face] = _render(font, _MISSING)
                self._covers_cache[key] = _render(font, char) != self._notdef[face]
        return self._covers_cache[key]

    def _ordered(self, region: str) -> list[FontFace]:
        """The chain, with CJK faces for *region* moved to the front of the CJK group."""
        if region not in self._order_cache:
            self._order_cache[region] = sorted(
                self._faces,
                key=lambda f: (f.group, 0 if f.region in (None, region) else 1))
        return self._order_cache[region]

    def _guess_region(self, text: str) -> str:
        """Pick which language's Han glyph shapes to prefer for this text."""
        for ch in text:
            cp = ord(ch)
            if 0x3040 <= cp <= 0x30FF or 0x31F0 <= cp <= 0x31FF:
                return "JP"                      # hiragana / katakana
            if 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF or 0x3130 <= cp <= 0x318F:
                return "KR"                      # hangul
            if 0x3100 <= cp <= 0x312F:
                return "TC"                      # bopomofo (Taiwan)
        return self.cjk_region

    # -- the public API ------------------------------------------------------

    def split_runs(self, text: str, size: int, default: Any = None) -> list[tuple[str, Any]]:
        """
        Split *text* into runs that each use a single font.

        Returns [(run_text, PIL font), ...].  Characters nobody can draw come
        back in *default* (usually the main font), which shows a "tofu" box
        and prints a warning once.
        """
        if not self._faces:                      # nothing found at all
            return [(text, default)]
        key = (text, size)
        if key not in self._run_cache:
            region = self._guess_region(text)
            runs: list[tuple[str, FontFace | None]] = []
            current: FontFace | None = None
            for ch in text:
                # "Sticky": keep the current font as long as it can draw the
                # character.  Spaces, digits and combining marks therefore stay
                # with the word around them instead of splitting it.
                if current is None or not self._covers(current, ch):
                    found = next((f for f in self._ordered(region)
                                  if self._covers(f, ch)), None)
                    if found is None:
                        self._warn_missing(ch)
                    current = found or current
                if runs and runs[-1][1] == current:
                    runs[-1] = (runs[-1][0] + ch, current)
                else:
                    runs.append((ch, current))
            self._run_cache[key] = runs

        out: list[tuple[str, Any]] = []
        for run_text, face in self._run_cache[key]:
            font = self._font(face, size) if face else None
            out.append((run_text, font or default))
        return out

    def _warn_missing(self, ch: str) -> None:
        if ch in self._warned:
            return
        self._warned.add(ch)
        name = unicodedata.name(ch, "unnamed character")
        print(f"[fonts] WARNING: no installed font can draw U+{ord(ch):04X} ({name}). "
              f"Install a Noto font for that script, or drop one into {LOCAL_FONT_DIR}")

    def describe(self) -> None:
        """Print the chain (used by `python3 font_fallback.py`)."""
        labels = {_G_LATIN: "latin", _G_LOCAL: "local", _G_NOTO: "noto",
                  _G_CJK: "cjk", _G_LAST: "last resort"}
        print(f"{len(self._faces)} fonts in the fallback chain (tried in this order):")
        for face in self._faces:
            extra = f"  [{face.region}]" if face.region else ""
            print(f"  {labels[face.group]:11} {Path(face.path).name}{extra}")
        if not any(f.group == _G_CJK for f in self._faces):
            print("\nNo CJK font found. Install Noto Sans CJK to draw Chinese, Japanese, Korean.")


if __name__ == "__main__":
    import sys

    fallback = FontFallback()
    if len(sys.argv) > 1:
        for run, font in fallback.split_runs(" ".join(sys.argv[1:]), 24):
            if font is None:
                print(f"{run!r:28} -> (no font found)")
            else:
                print(f"{run!r:28} -> {font.getname()[0]}  ({Path(font.path).name})")
    else:
        fallback.describe()
