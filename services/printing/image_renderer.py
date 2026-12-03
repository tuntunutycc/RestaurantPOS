"""Render kitchen tickets and cashier receipts as thermal-friendly images."""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from services.printing.myanmar_shaper import (
    load_truetype,
    render_shaped_text,
    shaping_backend,
)
from services.printing.print_log import ensure_print_file_logging
from services.printing.ticket import (
    banner_text,
    emphasis_line,
    emphasis_text,
    is_banner_line,
    is_emphasis_line,
)

logger = logging.getLogger(__name__)

# Tuned for 80mm image-mode speed (kitchen + cashier): smaller raster → less
# ESC/POS data + faster thermal draw, while keeping Myanmar text readable.
DEFAULT_FONT_SIZE = 22
# Grand Total only: +2pt and a 1px stroke. Not the 44px inverted banner.
EMPHASIS_FONT_SIZE = DEFAULT_FONT_SIZE + 2
EMPHASIS_STROKE_PX = 1
LINE_GAP_PX = 4
# Banner lines (e.g. "COPY 2 / 3"): white text on a full-width black bar.
BANNER_FONT_SIZE = 44
BANNER_PADDING_Y_PX = 10
PADDING_X_PX = 12
PADDING_Y_PX = 10
PROJECT_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_FONT_DIRS = (
    PROJECT_ROOT / "assets" / "fonts",
    PROJECT_ROOT / "static" / "fonts",
)
PREFERRED_MYANMAR_FONT_NAMES = (
    "Pyidaungsu.ttf",
    "Pyidaungsu-2.5.3_Regular.ttf",
    "Pyidaungsu Regular.ttf",
    "NotoSansMyanmar-Regular.ttf",
    "NotoSansMyanmar.ttf",
    "NotoSerifMyanmar-Regular.ttf",
    "Myanmar3.ttf",
)
PREFERRED_LATIN_FONT_NAMES = (
    "NotoSans-Regular.ttf",
    "NotoSans.ttf",
    "DejaVuSans.ttf",
    "Arial.ttf",
)
SYSTEM_MYANMAR_FONT_PATHS = (
    "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansMyanmar-Regular.otf",
    "/Library/Fonts/NotoSansMyanmar-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)
SYSTEM_LATIN_FONT_PATHS = (
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    unique_paths: list[Path] = []
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique_paths.append(path)
    return unique_paths


def _looks_like_myanmar_font(path: Path) -> bool:
    """Match common Myanmar font downloads, including spaced/versioned names."""
    stem = path.stem.lower().replace(" ", "").replace("-", "").replace("_", "")
    return (
        "pyidaungsu" in stem
        or "myanmar" in stem
        or stem.startswith("myanmar3")
    )


def _candidate_font_paths(font_path: str | None) -> list[Path]:
    candidates: list[Path] = []
    if font_path:
        candidates.append(Path(font_path))

    for font_dir in BUNDLED_FONT_DIRS:
        candidates.extend(font_dir / name for name in PREFERRED_MYANMAR_FONT_NAMES)

    for font_dir in BUNDLED_FONT_DIRS:
        if not font_dir.exists():
            continue
        for path in sorted(font_dir.iterdir()):
            if path.suffix.lower() not in {".ttf", ".otf"}:
                continue
            if _looks_like_myanmar_font(path):
                candidates.append(path)

    candidates.extend(Path(path) for path in SYSTEM_MYANMAR_FONT_PATHS)
    return _dedupe_paths(candidates)


def _candidate_latin_font_paths() -> list[Path]:
    candidates: list[Path] = []
    for font_dir in BUNDLED_FONT_DIRS:
        candidates.extend(font_dir / name for name in PREFERRED_LATIN_FONT_NAMES)

    for font_dir in BUNDLED_FONT_DIRS:
        if not font_dir.exists():
            continue
        candidates.extend(sorted(font_dir.glob("*NotoSans*.ttf")))
        candidates.extend(sorted(font_dir.glob("*NotoSans*.otf")))
        candidates.extend(sorted(font_dir.glob("*DejaVuSans*.ttf")))
        candidates.extend(sorted(font_dir.glob("*DejaVuSans*.otf")))

    candidates.extend(Path(path) for path in SYSTEM_LATIN_FONT_PATHS)
    return _dedupe_paths(candidates)


def _load_first_font(
    paths: list[Path],
    *,
    size: int,
    label: str,
) -> tuple[ImageFont.ImageFont, Path] | None:
    ensure_print_file_logging()
    existing = [path for path in paths if path.exists()]
    logger.info(
        "Font search label=%s candidates=%s existing=%s",
        label,
        len(paths),
        [str(path) for path in existing[:8]],
    )
    for path in paths:
        if not path.exists():
            continue
        try:
            font = load_truetype(path, size=size)
            logger.info(
                "Loaded kitchen print %s font: %s shaping=%s",
                label,
                path,
                shaping_backend(),
            )
            return font, path
        except OSError as exc:
            logger.warning("Unable to load kitchen print font %s: %s", path, exc)
    return None


def _load_font(
    font_path: str | None, size: int = DEFAULT_FONT_SIZE
) -> tuple[ImageFont.ImageFont, Path | None]:
    ensure_print_file_logging()
    loaded = _load_first_font(
        _candidate_font_paths(font_path), size=size, label="Myanmar"
    )
    if loaded is not None:
        return loaded

    logger.warning(
        "No Myanmar-capable kitchen print font found; using Pillow default font. "
        "Place Pyidaungsu.ttf under assets/fonts and use render_mode=image."
    )
    return ImageFont.load_default(), None


def _load_font_chain(
    font_path: str | None,
    size: int = DEFAULT_FONT_SIZE,
) -> tuple[ImageFont.ImageFont, ImageFont.ImageFont, Path | None]:
    myanmar_font, myanmar_path = _load_font(font_path, size=size)
    latin_loaded = _load_first_font(
        _candidate_latin_font_paths(),
        size=size,
        label="Latin fallback",
    )
    if latin_loaded is None:
        logger.warning("No kitchen print Latin fallback font found; using Myanmar/default font")
        latin_font = myanmar_font
    else:
        latin_font, _latin_path = latin_loaded
    logger.info("Print text shaping backend=%s myanmar_font_path=%s", shaping_backend(), myanmar_path)
    return myanmar_font, latin_font, myanmar_path


def _is_myanmar_char(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x1000 <= codepoint <= 0x109F
        or 0xAA60 <= codepoint <= 0xAA7F
        or 0xA9E0 <= codepoint <= 0xA9FF
    )


def _font_for_char(
    char: str,
    myanmar_font: ImageFont.ImageFont,
    latin_font: ImageFont.ImageFont,
) -> ImageFont.ImageFont:
    if _is_myanmar_char(char):
        return myanmar_font
    return latin_font


def _line_runs(
    line: str,
    myanmar_font: ImageFont.ImageFont,
    latin_font: ImageFont.ImageFont,
) -> list[tuple[str, ImageFont.ImageFont]]:
    runs: list[tuple[str, ImageFont.ImageFont]] = []
    current_text = ""
    current_font: ImageFont.ImageFont | None = None
    for char in line:
        font = _font_for_char(char, myanmar_font, latin_font)
        if current_font is None or font is current_font:
            current_text += char
            current_font = font
            continue
        runs.append((current_text, current_font))
        current_text = char
        current_font = font
    if current_text and current_font is not None:
        runs.append((current_text, current_font))
    return runs


def _text_bbox(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
) -> tuple[int, int, int, int]:
    return draw.textbbox((0, 0), text or " ", font=font)


def _run_needs_myanmar_shaping(text: str) -> bool:
    return any(_is_myanmar_char(ch) for ch in text)


def _measure_run(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    *,
    myanmar_font_path: Path | None,
) -> tuple[int, int]:
    if myanmar_font_path is not None and _run_needs_myanmar_shaping(text):
        shaped = render_shaped_text(
            text,
            str(myanmar_font_path),
            size=DEFAULT_FONT_SIZE,
        )
        return shaped.size
    bbox = _text_bbox(draw, text, font)
    return max(bbox[2] - bbox[0], 0), max(bbox[3] - bbox[1], DEFAULT_FONT_SIZE)


def _measure_line(
    draw: ImageDraw.ImageDraw,
    line: str,
    myanmar_font: ImageFont.ImageFont,
    latin_font: ImageFont.ImageFont,
    *,
    myanmar_font_path: Path | None,
) -> tuple[int, int]:
    runs = _line_runs(line or " ", myanmar_font, latin_font)
    width = 0
    height = DEFAULT_FONT_SIZE
    for text, font in runs:
        run_w, run_h = _measure_run(
            draw, text, font, myanmar_font_path=myanmar_font_path
        )
        width += run_w
        height = max(height, run_h)
    return width, height


def _draw_line(
    draw: ImageDraw.ImageDraw,
    line: str,
    *,
    x: int,
    y: int,
    myanmar_font: ImageFont.ImageFont,
    latin_font: ImageFont.ImageFont,
    myanmar_font_path: Path | None,
    canvas: Image.Image,
) -> None:
    cursor_x = x
    for text, font in _line_runs(line or " ", myanmar_font, latin_font):
        if myanmar_font_path is not None and _run_needs_myanmar_shaping(text):
            shaped = render_shaped_text(
                text,
                str(myanmar_font_path),
                size=DEFAULT_FONT_SIZE,
            )
            canvas.paste(shaped, (cursor_x, y))
            cursor_x += shaped.size[0]
            continue
        bbox = _text_bbox(draw, text, font)
        draw.text((cursor_x - bbox[0], y - bbox[1]), text, fill=0, font=font)
        cursor_x += max(bbox[2] - bbox[0], 0)


def _banner_height(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> int:
    bbox = _text_bbox(draw, text or " ", font)
    return max(bbox[3] - bbox[1], DEFAULT_FONT_SIZE) + 2 * BANNER_PADDING_Y_PX


def _draw_banner(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    y: int,
    width: int,
    height: int,
    font: ImageFont.ImageFont,
) -> None:
    draw.rectangle((0, y, width, y + height), fill=0)
    bbox = _text_bbox(draw, text or " ", font)
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = max((width - text_w) // 2, 0)
    draw.text((x - bbox[0], y + (height - text_h) // 2 - bbox[1]), text, fill=255, font=font)


# --- line wrapping -----------------------------------------------------------
# The canvas is only 384/576 px wide. A long Burmese dish name (or a name plus a
# 7-digit price) used to be drawn past the right edge and silently cut off by the
# printer. Lines that do not fit are now wrapped; continuation lines are indented.
CONTINUATION_INDENT = "   "
_VIRAMA = "\u1039"  # stacks the next consonant under this one (never split)
_ASAT = "\u103a"  # kills the vowel of the preceding consonant (final consonant)


def _break_points(text: str) -> list[int]:
    """Indices ``i`` where ``text`` may be cut into ``text[:i]`` / ``text[i:]``.

    Burmese has no word spaces, so a cut must land on a syllable boundary:
    never before a combining mark (vowel sign, medial, tone mark, asat), never
    between a consonant and its virama / after a virama, and never before a
    final consonant that carries an asat (``န်``) or a stack (``က္က``).
    Latin text may also break after a space.
    """
    points: list[int] = []
    for i in range(1, len(text)):
        prev, cur = text[i - 1], text[i]
        if cur.isspace() or prev.isspace():
            points.append(i)
            continue
        if unicodedata.category(cur)[0] in ("M", "C"):
            continue
        if prev == _VIRAMA:
            continue
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if _is_myanmar_char(cur) and nxt in (_ASAT, _VIRAMA):
            continue
        points.append(i)
    return points


def _wrap_line(line: str, max_width: int, measure: Callable[[str], int]) -> list[str]:
    """Greedy wrap of one ticket line so every segment measures <= ``max_width``."""
    if not line or measure(line) <= max_width:
        return [line]
    leading = line[: len(line) - len(line.lstrip(" "))]
    prefix = leading + CONTINUATION_INDENT
    segments: list[str] = []
    rest = line.rstrip()
    first = True
    while rest:
        lead = "" if first else prefix
        if measure(lead + rest) <= max_width:
            segments.append(lead + rest)
            break
        points = _break_points(rest)
        if not points:
            segments.append(lead + rest)
            break
        # largest cut that still fits (binary search; width grows with the cut)
        lo, hi, best = 0, len(points) - 1, -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if measure(lead + rest[: points[mid]].rstrip()) <= max_width:
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        cut = points[best] if best >= 0 else points[0]  # a single glyph wider than the paper
        # prefer ending on a space when that wastes less than half of the line
        space_cuts = [p for p in points[: best + 1] if rest[p - 1].isspace()] if best >= 0 else []
        if space_cuts and space_cuts[-1] * 2 >= cut:
            cut = space_cuts[-1]
        head, rest = rest[:cut].rstrip(), rest[cut:].lstrip(" ")
        segments.append(lead + head)
        first = False
    return segments


def _line_measurer(
    myanmar_font: ImageFont.ImageFont,
    latin_font: ImageFont.ImageFont,
    myanmar_font_path: Path | None,
) -> Callable[[str], int]:
    probe = ImageDraw.Draw(Image.new("L", (8, 8), 255))

    def measure(text: str) -> int:
        return _measure_line(
            probe, text, myanmar_font, latin_font, myanmar_font_path=myanmar_font_path
        )[0]

    return measure


def measure_ticket_line(text: str, *, font_path: str | None = None) -> int:
    """Rendered pixel width of ``text`` on one line (same fonts as the ticket)."""
    myanmar_font, latin_font, myanmar_path = _load_font_chain(font_path)
    return _line_measurer(myanmar_font, latin_font, myanmar_path)(text)


def wrap_ticket_line(
    text: str, *, paper_width_px: int = 576, font_path: str | None = None
) -> list[str]:
    """Wrap ``text`` exactly as ``render_ticket_image`` does for this paper width."""
    width = paper_width_px if paper_width_px in (384, 576) else 576
    myanmar_font, latin_font, myanmar_path = _load_font_chain(font_path)
    measure = _line_measurer(myanmar_font, latin_font, myanmar_path)
    return _wrap_line(text, width - 2 * PADDING_X_PX, measure)


def _emphasis_bbox(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont
) -> tuple[int, int, int, int]:
    return draw.textbbox((0, 0), text or " ", font=font, stroke_width=EMPHASIS_STROKE_PX)


def _draw_emphasis(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    x: int,
    y: int,
    font: ImageFont.ImageFont,
) -> None:
    bbox = _emphasis_bbox(draw, text, font)
    draw.text(
        (x - bbox[0], y - bbox[1]),
        text or " ",
        fill=0,
        font=font,
        stroke_width=EMPHASIS_STROKE_PX,
        stroke_fill=0,
    )


def render_ticket_image(
    ticket_text: str,
    *,
    paper_width_px: int = 576,
    font_path: str | None = None,
) -> Image.Image:
    """Render ticket text to a 1-bit image suitable for ESC/POS raster printing."""
    width = paper_width_px if paper_width_px in (384, 576) else 576
    logger.info(
        "Rendering print image width_px=%s font_path_override=%s shaping=%s",
        width,
        font_path or "(auto)",
        shaping_backend(),
    )
    myanmar_font, latin_font, myanmar_font_path = _load_font_chain(font_path)
    raw_lines = ticket_text.rstrip("\n").splitlines() or [""]
    measure = _line_measurer(myanmar_font, latin_font, myanmar_font_path)
    max_text_width = width - 2 * PADDING_X_PX
    emphasis_font = _load_font_chain(font_path, EMPHASIS_FONT_SIZE)[1]
    probe = Image.new("L", (width, 10), 255)
    draw = ImageDraw.Draw(probe)

    def emphasis_width(text: str) -> int:
        bbox = _emphasis_bbox(draw, text, emphasis_font)
        return max(bbox[2] - bbox[0], 0)

    lines: list[str] = []
    for raw in raw_lines:
        if is_banner_line(raw):
            lines.append(raw)
        elif is_emphasis_line(raw):
            # Stroke sits outside the glyphs. Keep that inside the paper edge.
            visible = emphasis_text(raw)
            wrapped = _wrap_line(visible, max_text_width, emphasis_width)
            lines.extend(emphasis_line(part) for part in wrapped)
        else:
            lines.extend(_wrap_line(raw, max_text_width, measure))
    banner_font: ImageFont.ImageFont | None = None
    if any(is_banner_line(line) for line in lines):
        banner_font = _load_font_chain(font_path, BANNER_FONT_SIZE)[1]

    line_heights: list[int] = []
    for line in lines:
        if banner_font is not None and is_banner_line(line):
            line_heights.append(_banner_height(draw, banner_text(line), banner_font))
            continue
        if is_emphasis_line(line):
            bbox = _emphasis_bbox(draw, emphasis_text(line), emphasis_font)
            line_heights.append(max(bbox[3] - bbox[1], EMPHASIS_FONT_SIZE))
            continue
        _line_width, line_height = _measure_line(
            draw,
            line,
            myanmar_font,
            latin_font,
            myanmar_font_path=myanmar_font_path,
        )
        line_heights.append(line_height)

    height = PADDING_Y_PX * 2 + sum(line_heights) + (len(lines) - 1) * LINE_GAP_PX
    image = Image.new("L", (width, max(height, 1)), 255)
    draw = ImageDraw.Draw(image)

    y = PADDING_Y_PX
    for line, line_height in zip(lines, line_heights, strict=True):
        if banner_font is not None and is_banner_line(line):
            _draw_banner(
                draw, banner_text(line), y=y, width=width, height=line_height, font=banner_font
            )
            y += line_height + LINE_GAP_PX
            continue
        if is_emphasis_line(line):
            _draw_emphasis(
                draw, emphasis_text(line), x=PADDING_X_PX, y=y, font=emphasis_font
            )
            y += line_height + LINE_GAP_PX
            continue
        _draw_line(
            draw,
            line,
            x=PADDING_X_PX,
            y=y,
            myanmar_font=myanmar_font,
            latin_font=latin_font,
            myanmar_font_path=myanmar_font_path,
            canvas=image,
        )
        y += line_height + LINE_GAP_PX

    return image.convert("1")
