"""Offline multi-resolution Windows `.ico` generator for Double Check PDF.

Draws a vector-style contract verification emblem (stacked navy document with a
folded corner and an emerald verification checkmark badge) using only Pillow
drawing primitives—no external files, system fonts, or network requests.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageDraw

DEFAULT_OUTPUT_PATH: Path = Path("build/windows/double_check_pdf.ico")

ICON_SIZES: tuple[tuple[int, int], ...] = (
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
)

_MASTER_CANVAS_SIZE: int = 1024

# Palette (RGBA)
_TRANSPARENT = (0, 0, 0, 0)
_BACK_SHEET_FILL = (37, 74, 118, 255)  # Steel navy secondary sheet
_DOC_FILL = (15, 42, 74, 255)  # Deep navy primary contract sheet
_DOC_BORDER = (43, 91, 148, 255)  # Crisp subtle document outline
_FOLD_FLAP_FILL = (59, 130, 246, 255)  # Bright slate-blue folded corner
_FOLD_SHADOW = (9, 26, 48, 150)  # Fold underside shadow
_HEADER_ACCENT = (56, 189, 248, 255)  # Sky accent title pill
_LINE_PRIMARY = (241, 245, 249, 255)  # Crisp light clause bar
_LINE_SECONDARY = (203, 213, 225, 255)  # Soft slate clause bar
_LINE_MUTED = (148, 163, 184, 255)  # Muted bottom clause bar
_BADGE_HALO = (255, 255, 255, 255)  # High-contrast ring for light/dark taskbars
_BADGE_RIM = (5, 150, 105, 255)  # Deep emerald badge rim
_BADGE_FILL = (16, 185, 129, 255)  # Emerald verification badge
_CHECKMARK_FILL = (255, 255, 255, 255)  # White checkmark


def _draw_rounded_polyline(
    draw: ImageDraw.ImageDraw,
    points: Sequence[tuple[int, int]],
    *,
    fill: tuple[int, int, int, int],
    width: int,
) -> None:
    """Draw a thick polyline with smooth rounded caps and joints."""
    radius = width / 2.0
    for start, end in zip(points, points[1:], strict=False):
        draw.line([start, end], fill=fill, width=width)
    for x, y in points:
        draw.ellipse(
            [x - radius, y - radius, x + radius, y + radius],
            fill=fill,
        )


def _render_master_canvas() -> Image.Image:
    """Render the 1024x1024 RGBA supersampled master emblem."""
    canvas = Image.new("RGBA", (_MASTER_CANVAS_SIZE, _MASTER_CANVAS_SIZE), _TRANSPARENT)
    draw = ImageDraw.Draw(canvas)

    # 1. Subtle back comparison document ("Double Check" motif)
    draw.rounded_rectangle(
        [76, 56, 696, 840],
        radius=68,
        fill=_BACK_SHEET_FILL,
    )

    # 2. Front navy rounded document with crisp cut top-right dog-ear corner
    doc_box = (144, 116, 788, 924)
    fold_size = 184
    fold_x = doc_box[2] - fold_size
    fold_y = doc_box[1] + fold_size

    doc_layer = Image.new("RGBA", (_MASTER_CANVAS_SIZE, _MASTER_CANVAS_SIZE), _TRANSPARENT)
    doc_draw = ImageDraw.Draw(doc_layer)
    doc_draw.rounded_rectangle(
        list(doc_box),
        radius=68,
        fill=_DOC_FILL,
        outline=_DOC_BORDER,
        width=12,
    )

    doc_mask = Image.new("L", (_MASTER_CANVAS_SIZE, _MASTER_CANVAS_SIZE), 255)
    mask_draw = ImageDraw.Draw(doc_mask)
    mask_draw.polygon(
        [(fold_x, doc_box[1] - 8), (doc_box[2] + 8, doc_box[1] - 8), (doc_box[2] + 8, fold_y)],
        fill=0,
    )
    clipped_doc = Image.new("RGBA", (_MASTER_CANVAS_SIZE, _MASTER_CANVAS_SIZE), _TRANSPARENT)
    clipped_doc.paste(doc_layer, (0, 0), doc_mask)
    canvas.alpha_composite(clipped_doc)

    # 3. Folded corner shadow + dog-ear flap
    fold_layer = Image.new("RGBA", (_MASTER_CANVAS_SIZE, _MASTER_CANVAS_SIZE), _TRANSPARENT)
    fold_draw = ImageDraw.Draw(fold_layer)
    fold_draw.polygon(
        [(fold_x, fold_y), (doc_box[2], fold_y), (doc_box[2], fold_y + 44)],
        fill=_FOLD_SHADOW,
    )
    fold_draw.polygon(
        [(fold_x, doc_box[1]), (fold_x, fold_y), (doc_box[2], fold_y)],
        fill=_FOLD_FLAP_FILL,
    )
    canvas.alpha_composite(fold_layer)

    # 4. Contract clause bars (high-contrast horizontal pills)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([224, 232, 512, 282], radius=25, fill=_HEADER_ACCENT)
    draw.rounded_rectangle([224, 356, 684, 400], radius=22, fill=_LINE_PRIMARY)
    draw.rounded_rectangle([224, 456, 640, 500], radius=22, fill=_LINE_SECONDARY)
    draw.rounded_rectangle([224, 556, 540, 600], radius=22, fill=_LINE_SECONDARY)
    draw.rounded_rectangle([224, 656, 464, 700], radius=22, fill=_LINE_MUTED)

    # 5. Prominent emerald verification badge with white halo & rounded checkmark
    cx, cy = 724, 724
    halo_r = 244
    rim_r = 218
    fill_r = 200
    draw.ellipse([cx - halo_r, cy - halo_r, cx + halo_r, cy + halo_r], fill=_BADGE_HALO)
    draw.ellipse([cx - rim_r, cy - rim_r, cx + rim_r, cy + rim_r], fill=_BADGE_RIM)
    draw.ellipse([cx - fill_r, cy - fill_r, cx + fill_r, cy + fill_r], fill=_BADGE_FILL)

    _draw_rounded_polyline(
        draw,
        [(618, 728), (696, 806), (836, 652)],
        fill=_CHECKMARK_FILL,
        width=56,
    )

    return canvas


def _validate_sizes(sizes: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    if not sizes:
        raise ValueError("sizes must contain at least one (width, height) tuple.")
    normalized: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for pair in sizes:
        if len(pair) != 2:
            raise ValueError(f"Invalid icon size entry: {pair!r}")
        width, height = pair
        if (
            isinstance(width, bool)
            or isinstance(height, bool)
            or not isinstance(width, int)
            or not isinstance(height, int)
        ):
            raise ValueError(f"Icon dimensions must be integers: {pair!r}")
        if not (1 <= width <= 256 and 1 <= height <= 256):
            raise ValueError(f"ICO dimensions must be between 1 and 256 px: {pair!r}")
        key = (width, height)
        if key not in seen:
            seen.add(key)
            normalized.append(key)
    normalized.sort()
    return normalized


def render_icon_image(size: int = 256) -> Image.Image:
    """Render the Double Check PDF emblem as an ``RGBA`` Pillow image of ``(size, size)``."""
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise ValueError(f"size must be a positive integer (got {size!r}).")
    master = _render_master_canvas()
    if size == _MASTER_CANVAS_SIZE:
        return master
    return master.resize((size, size), Image.Resampling.LANCZOS)


def generate_icon(
    output_path: Path = DEFAULT_OUTPUT_PATH,
    sizes: Sequence[tuple[int, int]] = ICON_SIZES,
) -> Path:
    """Generate a multi-resolution Windows ``.ico`` file at ``output_path``."""
    validated_sizes = _validate_sizes(sizes)
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    master = _render_master_canvas()
    frames = [master.resize(dim, Image.Resampling.LANCZOS) for dim in validated_sizes]

    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=".double-check-icon-",
            suffix=".ico",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            frames[-1].save(
                handle,
                format="ICO",
                sizes=validated_sizes,
                append_images=frames[:-1],
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return target


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for offline `.ico` generation."""
    parser = argparse.ArgumentParser(
        prog="generate_icon.py",
        description="Generate the offline multi-resolution Windows .ico asset for Double Check PDF.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output .ico file path (default: {DEFAULT_OUTPUT_PATH}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    written = generate_icon(args.output)
    print(f"Generated Windows icon: {written}")
    return 0


__all__ = [
    "DEFAULT_OUTPUT_PATH",
    "ICON_SIZES",
    "build_parser",
    "generate_icon",
    "main",
    "render_icon_image",
]

if __name__ == "__main__":
    raise SystemExit(main())
