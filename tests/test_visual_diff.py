"""Unit and integration tests for PyMuPDF + Pillow visual page diffing."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image, ImageDraw

from pdf_checker.security import MAX_RENDER_AXIS_PX, PdfSecurityError, open_pdf_safely
from pdf_checker.visual_diff import (
    COLOR_ADDED,
    COLOR_MODIFIED,
    COLOR_REMOVED,
    DIFF_INTENSITY_THRESHOLD,
    MIN_CHANGED_PIXELS,
    WHITE_RGB,
    compute_diff_boxes,
    compute_image_visual_diff,
    render_page_to_image,
    render_single_pdf_page_preview,
    render_visual_page_diff,
)


def _decode_b64_png(payload: str | None) -> Image.Image:
    assert payload is not None
    raw = base64.b64decode(payload, validate=True)
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(raw))
    img.load()
    return img


def _count_exact_rgb(image: Image.Image, target_rgb: tuple[int, int, int]) -> int:
    rgb = image.convert("RGB")
    colors = rgb.getcolors(maxcolors=rgb.width * rgb.height)
    if colors is None:
        return sum(1 for px in rgb.getdata() if px == target_rgb)
    return sum(count for count, color in colors if color == target_rgb)


class TestVisualDiffPdfScenarios:
    """End-to-end visual diff tests on programmatic contract PDFs."""

    def test_identical_pages_produce_zero_diff(
        self,
        sample_contract_original_bytes: bytes,
        sample_contract_identical_bytes: bytes,
    ) -> None:
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        doc_b = open_pdf_safely(sample_contract_identical_bytes)
        try:
            result = render_visual_page_diff(doc_a, doc_b, 1, 1, dpi=120, include_images=True)
        finally:
            doc_a.close()
            doc_b.close()

        assert result.page_original == 1
        assert result.page_modified == 1
        assert result.pixel_exact_match is True
        assert result.diff_pixel_ratio == 0.0
        assert result.has_visual_diff is False
        assert result.size_mismatch is False
        assert result.width > 0
        assert result.height > 0
        assert result.diff_boxes == []

        orig_img = _decode_b64_png(result.original_png_b64)
        mod_img = _decode_b64_png(result.modified_png_b64)
        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            assert orig_img.size == (result.width, result.height)
            assert mod_img.size == (result.width, result.height)
            assert diff_img.size == (result.width, result.height)
            assert _count_exact_rgb(diff_img, COLOR_REMOVED) == 0
            assert _count_exact_rgb(diff_img, COLOR_ADDED) == 0
            assert _count_exact_rgb(diff_img, COLOR_MODIFIED) == 0
        finally:
            orig_img.close()
            mod_img.close()
            diff_img.close()

    def test_include_images_false_omits_png_payloads(
        self,
        sample_contract_original_bytes: bytes,
        sample_contract_stamped_bytes: bytes,
    ) -> None:
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        doc_b = open_pdf_safely(sample_contract_stamped_bytes)
        try:
            result = render_visual_page_diff(doc_a, doc_b, 2, 2, dpi=100, include_images=False)
        finally:
            doc_a.close()
            doc_b.close()

        assert result.has_visual_diff is True
        assert result.diff_pixel_ratio > 0.0
        assert len(result.diff_boxes) >= 1
        assert result.original_png_b64 is None
        assert result.modified_png_b64 is None
        assert result.diff_png_b64 is None

    def test_signature_added_page_highlights_green_and_locates_stamp_box(
        self,
        sample_contract_original_bytes: bytes,
        sample_contract_stamped_bytes: bytes,
    ) -> None:
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        doc_b = open_pdf_safely(sample_contract_stamped_bytes)
        try:
            # Page 1 is untouched
            p1 = render_visual_page_diff(doc_a, doc_b, 1, 1, dpi=120, include_images=False)
            # Page 2 has the red signature/stamp image overlaid at (360, 680, 540, 760)
            p2 = render_visual_page_diff(doc_a, doc_b, 2, 2, dpi=120, include_images=True)
        finally:
            doc_a.close()
            doc_b.close()

        assert p1.has_visual_diff is False
        assert p1.diff_pixel_ratio == 0.0
        assert p1.diff_boxes == []

        assert p2.has_visual_diff is True
        assert p2.diff_pixel_ratio > 0.0
        assert p2.size_mismatch is False
        assert len(p2.diff_boxes) == 1

        stamp_box = p2.diff_boxes[0]
        # Stamp rect (360, 680, 540, 760) on 595x842 -> x in [0.605, 0.908], y in [0.808, 0.903]
        assert 0.55 <= stamp_box.x0 <= 0.65
        assert 0.85 <= stamp_box.x1 <= 0.95
        assert 0.75 <= stamp_box.y0 <= 0.84
        assert 0.87 <= stamp_box.y1 <= 0.95

        diff_img = _decode_b64_png(p2.diff_png_b64)
        try:
            assert _count_exact_rgb(diff_img, COLOR_ADDED) >= MIN_CHANGED_PIXELS
            assert _count_exact_rgb(diff_img, COLOR_REMOVED) == 0
        finally:
            diff_img.close()

    def test_text_altered_page_detects_visual_diff_and_highlight_colors(
        self,
        sample_contract_original_bytes: bytes,
        sample_contract_price_tampered_bytes: bytes,
    ) -> None:
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        doc_b = open_pdf_safely(sample_contract_price_tampered_bytes)
        try:
            result = render_visual_page_diff(doc_a, doc_b, 1, 1, dpi=120, include_images=True)
        finally:
            doc_a.close()
            doc_b.close()

        assert result.has_visual_diff is True
        assert result.diff_pixel_ratio > 0.0
        assert result.size_mismatch is False
        assert len(result.diff_boxes) >= 1

        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            removed_px = _count_exact_rgb(diff_img, COLOR_REMOVED)
            added_px = _count_exact_rgb(diff_img, COLOR_ADDED)
            modified_px = _count_exact_rgb(diff_img, COLOR_MODIFIED)
            # Replacing "500.000.000" -> "580.000.000" and "8%" -> "18%" removes old glyphs and
            # adds new glyphs. Overlapping anti-aliased edge pixels fall inside the shift
            # tolerance, so amber is not required here (covered by the synthetic amber test).
            assert removed_px > 0
            assert added_px > 0
        finally:
            diff_img.close()

    def test_tampered_image_clause_detected_visually(
        self,
        sample_contract_original_bytes: bytes,
        make_tampered_image_clause_pdf,
    ) -> None:
        tampered = make_tampered_image_clause_pdf(sample_contract_original_bytes, page_index=0)
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        doc_b = open_pdf_safely(tampered)
        try:
            result = render_visual_page_diff(doc_a, doc_b, 1, 1, dpi=100, include_images=True)
        finally:
            doc_a.close()
            doc_b.close()

        assert result.has_visual_diff is True
        assert result.diff_pixel_ratio > 0.0
        assert len(result.diff_boxes) >= 1
        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            assert _count_exact_rgb(diff_img, COLOR_ADDED) > 0
        finally:
            diff_img.close()

    def test_added_page_highlights_all_content_in_green(
        self,
        sample_contract_original_bytes: bytes,
        sample_contract_page_added_bytes: bytes,
    ) -> None:
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        doc_b = open_pdf_safely(sample_contract_page_added_bytes)
        try:
            result = render_visual_page_diff(doc_a, doc_b, None, 3, dpi=100, include_images=True)
        finally:
            doc_a.close()
            doc_b.close()

        assert result.page_original is None
        assert result.page_modified == 3
        assert result.size_mismatch is False
        assert result.has_visual_diff is True
        assert result.diff_pixel_ratio > 0.0
        assert len(result.diff_boxes) >= 1
        assert result.original_png_b64 is None
        assert result.modified_png_b64 is not None

        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            assert _count_exact_rgb(diff_img, COLOR_ADDED) >= MIN_CHANGED_PIXELS
            assert _count_exact_rgb(diff_img, COLOR_REMOVED) == 0
            assert _count_exact_rgb(diff_img, COLOR_MODIFIED) == 0
        finally:
            diff_img.close()

    def test_removed_page_highlights_all_content_in_red(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc_a = open_pdf_safely(sample_contract_original_bytes)
        try:
            result = render_visual_page_diff(doc_a, None, 2, None, dpi=100, include_images=True)
        finally:
            doc_a.close()

        assert result.page_original == 2
        assert result.page_modified is None
        assert result.size_mismatch is False
        assert result.has_visual_diff is True
        assert result.diff_pixel_ratio > 0.0
        assert len(result.diff_boxes) >= 1
        assert result.original_png_b64 is not None
        assert result.modified_png_b64 is None

        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            assert _count_exact_rgb(diff_img, COLOR_REMOVED) >= MIN_CHANGED_PIXELS
            assert _count_exact_rgb(diff_img, COLOR_ADDED) == 0
            assert _count_exact_rgb(diff_img, COLOR_MODIFIED) == 0
        finally:
            diff_img.close()


class TestDimensionPaddingAndSafetyLimits:
    """Tests for DPI clamping, pixel-bomb protection, and size-mismatch padding."""

    def test_mismatched_page_dimensions_pad_onto_white_canvas(
        self,
        make_digital_pdf,
    ) -> None:
        pdf_a4 = make_digital_pdf(["Contract line A"], page_width=595.0, page_height=842.0)
        pdf_letter = make_digital_pdf(["Contract line A"], page_width=612.0, page_height=792.0)

        doc_a = open_pdf_safely(pdf_a4)
        doc_b = open_pdf_safely(pdf_letter)
        try:
            img_a = render_page_to_image(doc_a, 1, dpi=96)
            img_b = render_page_to_image(doc_b, 1, dpi=96)
            expected_size = (max(img_a.width, img_b.width), max(img_a.height, img_b.height))
            img_a.close()
            img_b.close()

            result = render_visual_page_diff(doc_a, doc_b, 1, 1, dpi=96, include_images=True)
        finally:
            doc_a.close()
            doc_b.close()

        assert result.size_mismatch is True
        assert result.pixel_exact_match is False
        assert (result.width, result.height) == expected_size
        # Identical top-left text + white padding over blank margins -> no spurious diff
        assert result.has_visual_diff is False
        assert result.diff_pixel_ratio == 0.0

        orig_img = _decode_b64_png(result.original_png_b64)
        mod_img = _decode_b64_png(result.modified_png_b64)
        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            assert orig_img.size == expected_size
            assert mod_img.size == expected_size
            assert diff_img.size == expected_size
            # Bottom-right padded corners must be white
            assert orig_img.getpixel((expected_size[0] - 1, expected_size[1] - 1)) == WHITE_RGB
            assert mod_img.getpixel((expected_size[0] - 1, expected_size[1] - 1)) == WHITE_RGB
        finally:
            orig_img.close()
            mod_img.close()
            diff_img.close()

    def test_oversized_pixel_bomb_page_clamped_by_clamp_render_dpi(
        self,
        make_oversized_page_pdf,
    ) -> None:
        bomb_pdf = make_oversized_page_pdf(page_width=12_000.0, page_height=12_000.0)
        doc_a = open_pdf_safely(bomb_pdf)
        doc_b = open_pdf_safely(bomb_pdf)
        try:
            # Request extreme DPI and verify clamping prevents OOM
            result = render_visual_page_diff(
                doc_a,
                doc_b,
                1,
                1,
                dpi=500,
                include_images=False,
                max_axis_px=1000,
            )
            default_img = render_page_to_image(doc_a, 1, dpi=500)
            try:
                assert default_img.width <= MAX_RENDER_AXIS_PX
                assert default_img.height <= MAX_RENDER_AXIS_PX
            finally:
                default_img.close()
        finally:
            doc_a.close()
            doc_b.close()

        assert result.width <= 1000
        assert result.height <= 1000
        assert result.has_visual_diff is False
        assert result.diff_pixel_ratio == 0.0

    def test_low_and_high_dpi_clamped_to_security_bounds(
        self,
        make_digital_pdf,
    ) -> None:
        pdf_bytes = make_digital_pdf(["DPI clamp test"], page_width=595.0, page_height=842.0)
        doc = open_pdf_safely(pdf_bytes)
        try:
            img_min = render_page_to_image(doc, 1, dpi=10)  # Clamped up to MIN_DPI=72
            img_72 = render_page_to_image(doc, 1, dpi=72)
            img_max = render_page_to_image(doc, 1, dpi=600)  # Clamped down to MAX_DPI=250
            img_250 = render_page_to_image(doc, 1, dpi=250)
            try:
                assert img_min.size == img_72.size
                assert img_max.size == img_250.size
            finally:
                img_min.close()
                img_72.close()
                img_max.close()
                img_250.close()
        finally:
            doc.close()


class TestPixelClassificationAndThresholds:
    """Direct image-level tests for exact color classification, thresholds, and grid boxes."""

    def test_exact_pixel_classification_red_green_amber_and_faded_bg(self) -> None:
        img_a = Image.new("RGB", (200, 200), color=WHITE_RGB)
        img_b = Image.new("RGB", (200, 200), color=WHITE_RGB)

        draw_a = ImageDraw.Draw(img_a)
        draw_b = ImageDraw.Draw(img_b)

        # Region 1 (Removed): dark ink in A, white in B -> Crimson #EF4444
        draw_a.rectangle((10, 10, 29, 29), fill=(20, 20, 20))  # 20x20 = 400 px

        # Region 2 (Added): white in A, dark ink in B -> Emerald #16A34A
        draw_b.rectangle((60, 10, 79, 29), fill=(30, 30, 30))  # 20x20 = 400 px

        # Region 3 (Modified): medium gray in A (150), dark ink in B (40) -> Amber #F59E0B
        draw_a.rectangle((110, 10, 129, 29), fill=(150, 150, 150))  # 20x20 = 400 px
        draw_b.rectangle((110, 10, 129, 29), fill=(40, 40, 40))

        # Region 4 (Unchanged black ink): both (0, 0, 0) -> faded grayscale of B (~166)
        draw_a.rectangle((10, 150, 29, 169), fill=(0, 0, 0))
        draw_b.rectangle((10, 150, 29, 169), fill=(0, 0, 0))

        # Region 5 (Sub-threshold intensity delta <= 18): ignored as unchanged
        draw_a.rectangle((60, 150, 79, 169), fill=(100, 100, 100))
        draw_b.rectangle(
            (60, 150, 79, 169),
            fill=(100 + DIFF_INTENSITY_THRESHOLD, 100 + DIFF_INTENSITY_THRESHOLD, 100 + DIFF_INTENSITY_THRESHOLD),
        )

        result = compute_image_visual_diff(img_a, img_b, include_images=True)

        assert result.has_visual_diff is True
        # Exactly 1200 changed pixels out of 40,000 -> 3.0%
        assert result.diff_pixel_ratio == 3.0
        # Three separated regions -> 3 distinct diff boxes
        assert len(result.diff_boxes) == 3

        diff_img = _decode_b64_png(result.diff_png_b64)
        try:
            assert diff_img.getpixel((15, 15)) == COLOR_REMOVED
            assert diff_img.getpixel((65, 15)) == COLOR_ADDED
            assert diff_img.getpixel((115, 15)) == COLOR_MODIFIED
            assert _count_exact_rgb(diff_img, COLOR_REMOVED) == 400
            assert _count_exact_rgb(diff_img, COLOR_ADDED) == 400
            assert _count_exact_rgb(diff_img, COLOR_MODIFIED) == 400

            # Unchanged black pixel faded at alpha=0.35 over white: 255*0.65 + 0*0.35 ≈ 166
            faded_px = diff_img.getpixel((15, 155))
            assert 164 <= faded_px[0] <= 167
            assert faded_px[0] == faded_px[1] == faded_px[2]

            # Unchanged white background remains pure white
            assert diff_img.getpixel((190, 190)) == WHITE_RGB
        finally:
            diff_img.close()
            img_a.close()
            img_b.close()

    def test_subpixel_glyph_shift_draws_no_region_but_faint_flat_change_does(self) -> None:
        # Re-justified identical text: same glyphs moved by 1 px -> no region/overlay box.
        img_a = Image.new("RGB", (400, 60), color=WHITE_RGB)
        img_b = Image.new("RGB", (400, 60), color=WHITE_RGB)
        ImageDraw.Draw(img_a).text((10, 20), "the Manager shall not be exempt", fill=(0, 0, 0))
        ImageDraw.Draw(img_b).text((11, 20), "the Manager shall not be exempt", fill=(0, 0, 0))
        shifted = compute_image_visual_diff(img_a, img_b, include_images=False)
        assert shifted.has_visual_diff is True  # raw pixels still differ
        assert shifted.diff_boxes == []

        # A faint flat-area change (e.g. light watermark 200 -> 170) still gets a region.
        flat_a = Image.new("RGB", (200, 200), color=WHITE_RGB)
        flat_b = Image.new("RGB", (200, 200), color=WHITE_RGB)
        ImageDraw.Draw(flat_a).rectangle((50, 50, 99, 99), fill=(200, 200, 200))
        ImageDraw.Draw(flat_b).rectangle((50, 50, 99, 99), fill=(170, 170, 170))
        faint = compute_image_visual_diff(flat_a, flat_b, include_images=False)
        assert len(faint.diff_boxes) == 1

        for img in (img_a, img_b, flat_a, flat_b):
            img.close()

    def test_has_visual_diff_threshold_at_25_pixels(self) -> None:
        base = Image.new("RGB", (200, 200), color=WHITE_RGB)

        # 24 changed pixels (< 25) -> has_visual_diff False
        below = base.copy()
        for x in range(24):
            below.putpixel((10 + x, 10), (0, 0, 0))
        res_below = compute_image_visual_diff(base, below, include_images=False)
        assert res_below.has_visual_diff is False
        assert res_below.diff_boxes == []
        assert res_below.diff_pixel_ratio == round((24 / 40_000) * 100.0, 3)

        # 25 changed pixels (== 25) -> has_visual_diff True
        at_limit = base.copy()
        for x in range(MIN_CHANGED_PIXELS):
            at_limit.putpixel((10 + x, 10), (0, 0, 0))
        res_at = compute_image_visual_diff(base, at_limit, include_images=False)
        assert res_at.has_visual_diff is True
        assert len(res_at.diff_boxes) == 1
        assert res_at.diff_pixel_ratio == round((25 / 40_000) * 100.0, 3)

        base.close()
        below.close()
        at_limit.close()

    def test_compute_diff_boxes_groups_adjacent_and_separates_distant_regions(self) -> None:
        mask = Image.new("L", (240, 340), color=0)
        draw = ImageDraw.Draw(mask)
        # Top-left block spanning adjacent grid cells (col 1..2, row 1..2)
        draw.rectangle((12, 12, 28, 28), fill=255)
        # Bottom-right separate block (col 20..22, row 30..32)
        draw.rectangle((202, 302, 228, 328), fill=255)

        boxes = compute_diff_boxes(mask)
        mask.close()

        assert len(boxes) == 2
        assert boxes[0].x0 == pytest.approx(12 / 240, abs=1e-3)
        assert boxes[0].y0 == pytest.approx(12 / 340, abs=1e-3)
        assert boxes[0].x1 == pytest.approx(29 / 240, abs=1e-3)
        assert boxes[0].y1 == pytest.approx(29 / 340, abs=1e-3)

        assert boxes[1].x0 == pytest.approx(202 / 240, abs=1e-3)
        assert boxes[1].y0 == pytest.approx(302 / 340, abs=1e-3)
        assert boxes[1].x1 == pytest.approx(229 / 240, abs=1e-3)
        assert boxes[1].y1 == pytest.approx(329 / 340, abs=1e-3)


class TestTrustBoundaryValidation:
    """Validation tests for invalid page numbers, missing documents, and bad DPI inputs."""

    def test_both_pages_none_raises_security_error(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            with pytest.raises(PdfSecurityError) as exc_info:
                render_visual_page_diff(doc, doc, None, None)
            assert exc_info.value.error_code == "INVALID_PAGE_NUMBER"
            assert exc_info.value.status_code == 400
        finally:
            doc.close()

    def test_out_of_range_page_number_raises_security_error(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            for bad_page in (0, -1, 3, True):
                with pytest.raises(PdfSecurityError) as exc_info:
                    render_visual_page_diff(doc, doc, bad_page, 1)  # type: ignore[arg-type]
                assert exc_info.value.error_code == "INVALID_PAGE_NUMBER"
        finally:
            doc.close()

    def test_missing_document_when_page_specified_raises_security_error(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            with pytest.raises(PdfSecurityError) as exc_a:
                render_visual_page_diff(None, doc, 1, 1)
            assert exc_a.value.error_code == "INVALID_PAGE_NUMBER"

            with pytest.raises(PdfSecurityError) as exc_b:
                render_visual_page_diff(doc, None, 1, 1)
            assert exc_b.value.error_code == "INVALID_PAGE_NUMBER"
        finally:
            doc.close()

    def test_boolean_dpi_rejected(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            with pytest.raises(ValueError, match="dpi must be an integer"):
                render_page_to_image(doc, 1, dpi=True)  # type: ignore[arg-type]
        finally:
            doc.close()


class TestSinglePdfPagePreview:
    """Tests for clean single-page PDF previews used in Tier-2 (docx_vs_pdf) mode."""

    def test_preview_renders_clean_modified_png_without_overlays(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            result = render_single_pdf_page_preview(doc, 2, dpi=96, include_images=True)
        finally:
            doc.close()

        assert result.page_original is None
        assert result.page_modified == 2
        assert result.diff_pixel_ratio == 0.0
        assert result.has_visual_diff is False
        assert result.size_mismatch is False
        assert result.pixel_exact_match is None
        assert result.diff_boxes == []
        assert result.original_png_b64 is None
        assert result.diff_png_b64 is None
        assert result.width > 0
        assert result.height > 0

        img = _decode_b64_png(result.modified_png_b64)
        try:
            assert img.size == (result.width, result.height)
            # Pure black-on-white digital contract must contain zero fake diff overlay highlights.
            assert _count_exact_rgb(img, COLOR_ADDED) == 0
            assert _count_exact_rgb(img, COLOR_REMOVED) == 0
            assert _count_exact_rgb(img, COLOR_MODIFIED) == 0
        finally:
            img.close()

    def test_preview_include_images_false_omits_png_but_keeps_dimensions(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            result = render_single_pdf_page_preview(doc, 1, dpi=96, include_images=False)
        finally:
            doc.close()

        assert result.page_original is None
        assert result.page_modified == 1
        assert result.width > 0
        assert result.height > 0
        assert result.modified_png_b64 is None
        assert result.original_png_b64 is None
        assert result.diff_png_b64 is None
        assert result.has_visual_diff is False

    def test_preview_clamps_oversized_page_and_validates_inputs(
        self,
        sample_contract_original_bytes: bytes,
        make_oversized_page_pdf,
    ) -> None:
        bomb_pdf = make_oversized_page_pdf(page_width=12_000.0, page_height=12_000.0)
        bomb_doc = open_pdf_safely(bomb_pdf)
        try:
            clamped = render_single_pdf_page_preview(
                bomb_doc, 1, dpi=500, include_images=False, max_axis_px=800
            )
            assert clamped.width <= 800
            assert clamped.height <= 800
        finally:
            bomb_doc.close()

        with pytest.raises(PdfSecurityError) as exc_none_doc:
            render_single_pdf_page_preview(None, 1)
        assert exc_none_doc.value.error_code == "INVALID_PAGE_NUMBER"
        assert exc_none_doc.value.status_code == 400

        doc = open_pdf_safely(sample_contract_original_bytes)
        try:
            for bad_page in (0, -1, 3, True):
                with pytest.raises(PdfSecurityError) as exc_bad:
                    render_single_pdf_page_preview(doc, bad_page)  # type: ignore[arg-type]
                assert exc_bad.value.error_code == "INVALID_PAGE_NUMBER"

            with pytest.raises(ValueError, match="dpi must be an integer"):
                render_single_pdf_page_preview(doc, 1, dpi=True)  # type: ignore[arg-type]
        finally:
            doc.close()
