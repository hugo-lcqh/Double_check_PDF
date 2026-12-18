"""PyMuPDF + Pillow visual page diffing with color-coded overlay PNGs and bounding boxes."""

from __future__ import annotations

import base64
import io
from collections import deque
from contextlib import closing

import pymupdf
from PIL import Image, ImageChops, ImageFilter

from pdf_checker.models import VisualDiffBox, VisualPageResult
from pdf_checker.security import (
    DEFAULT_DPI,
    MAX_RENDER_AXIS_PX,
    PdfSecurityError,
    clamp_render_dpi,
    validate_page_number,
)

DIFF_INTENSITY_THRESHOLD: int = 18
WHITE_BG_THRESHOLD: int = 220
MIN_CHANGED_PIXELS: int = 25
# Re-exported PDFs often re-justify identical text by a fraction of a point (0.2-0.5 pt), which
# moves anti-aliased glyph edges by 1-2 px. For regions/overlay only, a pixel near an ink edge
# (local contrast > EDGE_CONTRAST_THRESHOLD in the other render) is tolerated if it matches that
# render within +/-SHIFT_TOLERANCE_PX and EDGE_INTENSITY_THRESHOLD. Flat areas keep the strict
# DIFF_INTENSITY_THRESHOLD. Raw metrics and pixel_exact_match stay exact.
SHIFT_TOLERANCE_PX: int = 2
EDGE_CONTRAST_THRESHOLD: int = 64
EDGE_INTENSITY_THRESHOLD: int = 64
OVERLAY_BG_ALPHA: float = 0.35
GRID_COLS: int = 24
GRID_ROWS: int = 34

WHITE_RGB: tuple[int, int, int] = (255, 255, 255)
COLOR_REMOVED: tuple[int, int, int] = (0xEF, 0x44, 0x44)  # Crimson #EF4444
COLOR_ADDED: tuple[int, int, int] = (0x16, 0xA3, 0x4A)  # Emerald #16A34A
COLOR_MODIFIED: tuple[int, int, int] = (0xF5, 0x9E, 0x0B)  # Amber #F59E0B

_DIFF_LUT: list[int] = [255 if v > DIFF_INTENSITY_THRESHOLD else 0 for v in range(256)]
_LIGHT_BG_LUT: list[int] = [255 if v > WHITE_BG_THRESHOLD else 0 for v in range(256)]
_EDGE_CONTRAST_LUT: list[int] = [255 if v > EDGE_CONTRAST_THRESHOLD else 0 for v in range(256)]
_EDGE_DIFF_LUT: list[int] = [255 if v > EDGE_INTENSITY_THRESHOLD else 0 for v in range(256)]

_NEIGHBORS_8: tuple[tuple[int, int], ...] = (
    (-1, -1),
    (0, -1),
    (1, -1),
    (-1, 0),
    (1, 0),
    (-1, 1),
    (0, 1),
    (1, 1),
)


def encode_image_png_b64(image: Image.Image) -> str:
    """Encode a Pillow image as an optimized PNG base64 ASCII string."""
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def render_page_to_image(
    doc: pymupdf.Document,
    page_num: int,
    dpi: int = DEFAULT_DPI,
    *,
    max_axis_px: int = MAX_RENDER_AXIS_PX,
) -> Image.Image:
    """Render a 1-based PDF page safely to an RGB Pillow Image using clamped DPI."""
    if isinstance(dpi, bool) or not isinstance(dpi, int):
        raise ValueError("dpi must be an integer")

    validated_page = validate_page_number(page_num, doc.page_count, allow_none=False)
    assert validated_page is not None

    page = doc[validated_page - 1]
    rect = page.rect
    effective_dpi = clamp_render_dpi(
        dpi,
        rect.width,
        rect.height,
        max_axis_px=max_axis_px,
    )
    scale = effective_dpi / 72.0

    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale),
        colorspace=pymupdf.csRGB,
        alpha=False,
    )
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

    safe_max_axis = max(1, int(max_axis_px))
    if img.width > safe_max_axis or img.height > safe_max_axis:
        img.thumbnail((safe_max_axis, safe_max_axis), Image.Resampling.LANCZOS)

    return img


def pad_image_to_canvas(
    image: Image.Image,
    target_width: int,
    target_height: int,
) -> Image.Image:
    """Pad an image onto a white RGB canvas of (target_width, target_height) at (0, 0)."""
    rgb_img = image if image.mode == "RGB" else image.convert("RGB")
    if rgb_img.size == (target_width, target_height):
        return rgb_img.copy()

    canvas = Image.new("RGB", (target_width, target_height), color=WHITE_RGB)
    canvas.paste(rgb_img, (0, 0))
    if rgb_img is not image:
        rgb_img.close()
    return canvas


def rgb_pixels_match(img_a: Image.Image, img_b: Image.Image) -> bool:
    """Compare unpadded RGB renders before applying the grayscale overlay threshold."""
    if img_a.size != img_b.size:
        return False
    with closing(ImageChops.difference(img_a, img_b)) as difference:
        return difference.getbbox() is None


def compute_diff_boxes(
    diff_mask: Image.Image,
    *,
    grid_cols: int = GRID_COLS,
    grid_rows: int = GRID_ROWS,
) -> list[VisualDiffBox]:
    """Group active cells on a 24x34 grid into normalized [0.0..1.0] axis-aligned boxes."""
    width, height = diff_mask.size
    if width <= 0 or height <= 0:
        return []

    overall_bbox = diff_mask.getbbox()
    if overall_bbox is None:
        return []

    cols = max(1, min(grid_cols, width))
    rows = max(1, min(grid_rows, height))

    bx0, by0, bx1, by1 = overall_bbox
    min_col = max(0, (bx0 * cols) // width)
    max_col = min(cols - 1, ((bx1 - 1) * cols) // width)
    min_row = max(0, (by0 * rows) // height)
    max_row = min(rows - 1, ((by1 - 1) * rows) // height)

    active_cells: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for row in range(min_row, max_row + 1):
        cy0 = (row * height) // rows
        cy1 = ((row + 1) * height) // rows
        if cy1 <= cy0:
            continue
        for col in range(min_col, max_col + 1):
            cx0 = (col * width) // cols
            cx1 = ((col + 1) * width) // cols
            if cx1 <= cx0:
                continue
            cell_crop = diff_mask.crop((cx0, cy0, cx1, cy1))
            sub_bbox = cell_crop.getbbox()
            cell_crop.close()
            if sub_bbox is not None:
                active_cells[(col, row)] = (
                    cx0 + sub_bbox[0],
                    cy0 + sub_bbox[1],
                    cx0 + sub_bbox[2],
                    cy0 + sub_bbox[3],
                )

    if not active_cells:
        return []

    visited: set[tuple[int, int]] = set()
    boxes: list[VisualDiffBox] = []

    for cell in active_cells:
        if cell in visited:
            continue

        queue: deque[tuple[int, int]] = deque([cell])
        visited.add(cell)

        px0, py0, px1, py1 = active_cells[cell]

        while queue:
            col, row = queue.popleft()
            cx0, cy0, cx1, cy1 = active_cells[(col, row)]
            if cx0 < px0:
                px0 = cx0
            if cy0 < py0:
                py0 = cy0
            if cx1 > px1:
                px1 = cx1
            if cy1 > py1:
                py1 = cy1

            for dc, dr in _NEIGHBORS_8:
                neighbor = (col + dc, row + dr)
                if neighbor in active_cells and neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)

        norm_x0 = max(0.0, min(1.0, round(px0 / width, 4)))
        norm_y0 = max(0.0, min(1.0, round(py0 / height, 4)))
        norm_x1 = max(norm_x0, min(1.0, round(px1 / width, 4)))
        norm_y1 = max(norm_y0, min(1.0, round(py1 / height, 4)))

        boxes.append(
            VisualDiffBox(
                x0=norm_x0,
                y0=norm_y0,
                x1=norm_x1,
                y1=norm_y1,
            )
        )

    boxes.sort(key=lambda b: (b.y0, b.x0, b.y1, b.x1))
    return boxes


def shift_tolerant_diff_mask(
    gray_a: Image.Image,
    gray_b: Image.Image,
    radius: int = SHIFT_TOLERANCE_PX,
) -> Image.Image:
    """Mask pixels that a small glyph shift cannot explain, comparing each image to the other's window."""
    if radius <= 0:
        return ImageChops.difference(gray_a, gray_b).point(_DIFF_LUT, mode="L")
    size = 2 * radius + 1
    mask: Image.Image | None = None
    for src, other in ((gray_a, gray_b), (gray_b, gray_a)):
        other_min = other.filter(ImageFilter.MinFilter(size))
        other_max = other.filter(ImageFilter.MaxFilter(size))
        too_dark = ImageChops.subtract(other_min, src)
        too_light = ImageChops.subtract(src, other_max)
        outside = ImageChops.lighter(too_dark, too_light)
        contrast = ImageChops.subtract(other_max, other_min)
        edge = contrast.point(_EDGE_CONTRAST_LUT, mode="L")
        strict = outside.point(_DIFF_LUT, mode="L")
        flat_hits = ImageChops.subtract(strict, edge)
        edge_hits = outside.point(_EDGE_DIFF_LUT, mode="L")
        part = ImageChops.lighter(flat_hits, edge_hits)
        for tmp in (other_min, other_max, too_dark, too_light, outside, contrast, edge, strict,
                    flat_hits, edge_hits):
            tmp.close()
        if mask is None:
            mask = part
        else:
            merged = ImageChops.lighter(mask, part)
            mask.close()
            part.close()
            mask = merged
    assert mask is not None
    return mask


def _build_overlay_image(
    gray_a: Image.Image,
    gray_b: Image.Image,
    diff_mask: Image.Image,
) -> Image.Image:
    """Build faded grayscale-of-B composite overlay with red/green/amber diff highlights."""
    width, height = gray_b.size
    box = (0, 0, width, height)

    darker_in_a = ImageChops.subtract(gray_b, gray_a).point(_DIFF_LUT, mode="L")
    b_is_light = gray_b.point(_LIGHT_BG_LUT, mode="L")
    removed_raw = ImageChops.darker(darker_in_a, b_is_light)
    removed_mask = ImageChops.darker(removed_raw, diff_mask)

    darker_in_b = ImageChops.subtract(gray_a, gray_b).point(_DIFF_LUT, mode="L")
    a_is_light = gray_a.point(_LIGHT_BG_LUT, mode="L")
    added_raw = ImageChops.darker(darker_in_b, a_is_light)
    added_mask = ImageChops.darker(added_raw, diff_mask)

    removed_or_added = ImageChops.lighter(removed_mask, added_mask)
    modified_mask = ImageChops.subtract(diff_mask, removed_or_added)

    white_canvas = Image.new("RGB", (width, height), color=WHITE_RGB)
    gray_b_rgb = gray_b.convert("RGB")
    overlay = Image.blend(white_canvas, gray_b_rgb, alpha=OVERLAY_BG_ALPHA)

    overlay.paste(COLOR_MODIFIED, box, modified_mask)
    overlay.paste(COLOR_REMOVED, box, removed_mask)
    overlay.paste(COLOR_ADDED, box, added_mask)

    for tmp in (
        darker_in_a,
        b_is_light,
        removed_raw,
        removed_mask,
        darker_in_b,
        a_is_light,
        added_raw,
        added_mask,
        removed_or_added,
        modified_mask,
        white_canvas,
        gray_b_rgb,
    ):
        tmp.close()

    return overlay


def compute_image_visual_diff(
    img_a: Image.Image,
    img_b: Image.Image,
    *,
    page_original: int | None = 1,
    page_modified: int | None = 1,
    include_images: bool = True,
    encode_original: bool = True,
    encode_modified: bool = True,
    size_mismatch_override: bool | None = None,
) -> VisualPageResult:
    """Compute pixel-level diff metrics, bounding boxes, and optional overlay PNGs for two images."""
    size_mismatch = (
        size_mismatch_override
        if size_mismatch_override is not None
        else (img_a.size != img_b.size)
    )
    target_w = max(img_a.width, img_b.width)
    target_h = max(img_a.height, img_b.height)

    canvas_a = pad_image_to_canvas(img_a, target_w, target_h)
    canvas_b = pad_image_to_canvas(img_b, target_w, target_h)

    gray_a: Image.Image | None = None
    gray_b: Image.Image | None = None
    abs_diff: Image.Image | None = None
    diff_mask: Image.Image | None = None
    region_mask: Image.Image | None = None
    overlay: Image.Image | None = None

    try:
        gray_a = canvas_a.convert("L")
        gray_b = canvas_b.convert("L")

        abs_diff = ImageChops.difference(gray_a, gray_b)
        diff_mask = abs_diff.point(_DIFF_LUT, mode="L")

        total_pixels = target_w * target_h
        changed_pixels = diff_mask.histogram()[255] if total_pixels > 0 else 0
        diff_pixel_ratio = (
            min(100.0, max(0.0, round((changed_pixels / total_pixels) * 100.0, 3)))
            if total_pixels > 0
            else 0.0
        )
        has_visual_diff = changed_pixels >= MIN_CHANGED_PIXELS

        region_mask = shift_tolerant_diff_mask(gray_a, gray_b) if has_visual_diff else None
        # Stray edge pixels below the same minimum as the raw check draw no region.
        region_hits = region_mask.histogram()[255] if region_mask is not None else 0
        diff_boxes = compute_diff_boxes(region_mask) if region_hits >= MIN_CHANGED_PIXELS else []

        original_png_b64: str | None = None
        modified_png_b64: str | None = None
        diff_png_b64: str | None = None

        if include_images:
            overlay = _build_overlay_image(
                gray_a, gray_b, region_mask if region_mask is not None else diff_mask
            )
            if encode_original:
                original_png_b64 = encode_image_png_b64(canvas_a)
            if encode_modified:
                modified_png_b64 = encode_image_png_b64(canvas_b)
            diff_png_b64 = encode_image_png_b64(overlay)

        return VisualPageResult(
            page_original=page_original,
            page_modified=page_modified,
            diff_pixel_ratio=diff_pixel_ratio,
            has_visual_diff=has_visual_diff,
            size_mismatch=size_mismatch,
            width=target_w,
            height=target_h,
            diff_boxes=diff_boxes,
            original_png_b64=original_png_b64,
            modified_png_b64=modified_png_b64,
            diff_png_b64=diff_png_b64,
        )
    finally:
        for img in (canvas_a, canvas_b, gray_a, gray_b, abs_diff, diff_mask, region_mask, overlay):
            if img is not None:
                img.close()


def render_visual_page_diff(
    doc_a: pymupdf.Document | None,
    doc_b: pymupdf.Document | None,
    page_a: int | None,
    page_b: int | None,
    dpi: int = DEFAULT_DPI,
    include_images: bool = True,
    *,
    max_axis_px: int = MAX_RENDER_AXIS_PX,
) -> VisualPageResult:
    """Render and visually diff a paired (or single added/removed) page from two PDF documents."""
    if page_a is None and page_b is None:
        raise PdfSecurityError(
            "At least one of page_a or page_b must be provided for visual diffing.",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        )

    img_a: Image.Image | None = None
    img_b: Image.Image | None = None

    try:
        if page_a is not None:
            if doc_a is None:
                raise PdfSecurityError(
                    "Original PDF document is required when page_a is specified.",
                    error_code="INVALID_PAGE_NUMBER",
                    status_code=400,
                )
            img_a = render_page_to_image(doc_a, page_a, dpi=dpi, max_axis_px=max_axis_px)

        if page_b is not None:
            if doc_b is None:
                raise PdfSecurityError(
                    "Modified PDF document is required when page_b is specified.",
                    error_code="INVALID_PAGE_NUMBER",
                    status_code=400,
                )
            img_b = render_page_to_image(doc_b, page_b, dpi=dpi, max_axis_px=max_axis_px)

        pixel_exact = rgb_pixels_match(img_a, img_b) if img_a is not None and img_b is not None else None
        if img_a is None:
            assert img_b is not None
            img_a = Image.new("RGB", img_b.size, color=WHITE_RGB)
            size_mismatch_override: bool | None = False
        elif img_b is None:
            img_b = Image.new("RGB", img_a.size, color=WHITE_RGB)
            size_mismatch_override = False
        else:
            size_mismatch_override = img_a.size != img_b.size

        result = compute_image_visual_diff(
            img_a,
            img_b,
            page_original=page_a,
            page_modified=page_b,
            include_images=include_images,
            encode_original=page_a is not None,
            encode_modified=page_b is not None,
            size_mismatch_override=size_mismatch_override,
        )
        result.pixel_exact_match = pixel_exact
        if pixel_exact is False and not result.size_mismatch:
            result.has_visual_diff = True
        return result
    finally:
        if img_a is not None:
            img_a.close()
        if img_b is not None:
            img_b.close()


def render_single_pdf_page_preview(
    doc: pymupdf.Document | None,
    page_num: int,
    dpi: int = DEFAULT_DPI,
    include_images: bool = True,
    *,
    max_axis_px: int = MAX_RENDER_AXIS_PX,
) -> VisualPageResult:
    """Render a clean single-page preview of a modified PDF page without diff overlays."""
    if doc is None:
        raise PdfSecurityError(
            "Modified PDF document is required for single-page preview.",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        )

    with closing(render_page_to_image(doc, page_num, dpi=dpi, max_axis_px=max_axis_px)) as img:
        modified_png_b64 = encode_image_png_b64(img) if include_images else None
        return VisualPageResult(
            page_original=None,
            page_modified=int(page_num),
            diff_pixel_ratio=0.0,
            has_visual_diff=False,
            size_mismatch=False,
            width=img.width,
            height=img.height,
            diff_boxes=[],
            original_png_b64=None,
            modified_png_b64=modified_png_b64,
            diff_png_b64=None,
            pixel_exact_match=None,
        )


__all__ = [
    "COLOR_ADDED",
    "COLOR_MODIFIED",
    "COLOR_REMOVED",
    "DIFF_INTENSITY_THRESHOLD",
    "GRID_COLS",
    "GRID_ROWS",
    "MIN_CHANGED_PIXELS",
    "OVERLAY_BG_ALPHA",
    "WHITE_BG_THRESHOLD",
    "WHITE_RGB",
    "compute_diff_boxes",
    "compute_image_visual_diff",
    "encode_image_png_b64",
    "pad_image_to_canvas",
    "render_page_to_image",
    "render_single_pdf_page_preview",
    "render_visual_page_diff",
    "rgb_pixels_match",
]
