"""Unit tests for hidden-text, invisible-layer, and Unicode deception detection."""

from __future__ import annotations

import io
from typing import Any

import pymupdf
import pytest
from PIL import Image

from pdf_checker.hidden_text import (
    BIDI_OVERRIDE_CHARS,
    CYRILLIC_CONFUSABLES,
    GREEK_CONFUSABLES,
    INVISIBLE_UNICODE_CHARS,
    detect_anomalies,
    is_bbox_off_page,
    is_near_white_color,
    lookup_homoglyph,
)
from pdf_checker.models import (
    AnomalyType,
    DocumentSide,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    RiskLevel,
    TextSpan,
)
from pdf_checker.security import PdfSecurityError


def _extract_for_test(
    data: bytes,
    *,
    filename: str = "contract.pdf",
    extraction_method: ExtractionMethod = ExtractionMethod.DIGITAL,
    include_off_page_spans: bool = False,
    populate_render_mode: bool = False,
) -> ExtractedDocument:
    """Lightweight test helper building ExtractedDocument directly via PyMuPDF."""
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        pages: list[ExtractedPage] = []
        for idx in range(doc.page_count):
            page = doc[idx]
            clip = pymupdf.INFINITE_RECT() if include_off_page_spans else page.rect
            text_dict = page.get_text(
                "dict",
                sort=True,
                flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
                clip=clip,
            )

            tr3_bboxes: list[tuple[float, float, float, float]] = []
            if populate_render_mode:
                for trace in page.get_texttrace():
                    if trace.get("type") == 3:
                        tb = trace["bbox"]
                        tr3_bboxes.append((float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])))

            spans: list[TextSpan] = []
            lines_out: list[str] = []
            for block in text_dict.get("blocks", ()):
                if block.get("type", 0) != 0:
                    continue
                for line in block.get("lines", ()):
                    line_parts: list[str] = []
                    for raw_span in line.get("spans", ()):
                        text = str(raw_span.get("text", ""))
                        line_parts.append(text)
                        rb = raw_span["bbox"]
                        bbox = (float(rb[0]), float(rb[1]), float(rb[2]), float(rb[3]))
                        render_mode: int | None = None
                        if populate_render_mode:
                            for tb in tr3_bboxes:
                                if (
                                    abs(tb[0] - bbox[0]) < 2.0
                                    and abs(tb[1] - bbox[1]) < 2.0
                                    and abs(tb[2] - bbox[2]) < 2.0
                                    and abs(tb[3] - bbox[3]) < 2.0
                                ):
                                    render_mode = 3
                                    break
                        spans.append(
                            TextSpan(
                                text=text,
                                bbox=bbox,
                                size=max(0.0, float(raw_span.get("size", 0.0))),
                                color=int(raw_span.get("color", 0)) & 0xFFFFFF,
                                font=str(raw_span.get("font", "")),
                                flags=int(raw_span.get("flags", 0)),
                                render_mode=render_mode,
                            )
                        )
                    lines_out.append("".join(line_parts))

            raw_text = "\n".join(lines_out)
            pages.append(
                ExtractedPage(
                    page_num=idx + 1,
                    width=float(page.rect.width),
                    height=float(page.rect.height),
                    raw_text=raw_text,
                    normalized_text=" ".join(raw_text.split()),
                    extraction_method=extraction_method,
                    spans=spans,
                    image_count=len(page.get_images(full=True)),
                )
            )
        return ExtractedDocument(filename=filename, page_count=len(pages), pages=pages)
    finally:
        doc.close()


def _make_synthetic_doc_for_raw_text(
    base_pdf_bytes: bytes,
    raw_text: str,
    *,
    extraction_method: ExtractionMethod = ExtractionMethod.DIGITAL,
    spans: list[TextSpan] | None = None,
) -> ExtractedDocument:
    return ExtractedDocument(
        filename="synthetic.pdf",
        page_count=1,
        pages=[
            ExtractedPage(
                page_num=1,
                width=595.0,
                height=842.0,
                raw_text=raw_text,
                normalized_text=" ".join(raw_text.split()),
                extraction_method=extraction_method,
                spans=spans or [],
            )
        ],
    )


class TestHelperPrimitives:
    def test_is_near_white_color_boundaries(self) -> None:
        assert is_near_white_color(0xFFFFFF) is True
        assert is_near_white_color(0xF0F0F0) is True
        assert is_near_white_color(0xF5FAFA) is True
        assert is_near_white_color(0xEFF0F0) is False
        assert is_near_white_color(0x000000) is False
        assert is_near_white_color(0xFFFF00) is False

    def test_is_bbox_off_page_with_tolerance(self) -> None:
        page_rect = (0.0, 0.0, 595.0, 842.0)
        assert is_bbox_off_page((50.0, 100.0, 200.0, 112.0), page_rect) is False
        assert is_bbox_off_page((595.5, 100.0, 620.0, 112.0), page_rect) is False  # within 1pt tol
        assert is_bbox_off_page((596.5, 100.0, 620.0, 112.0), page_rect) is True
        assert is_bbox_off_page((-120.0, 100.0, -2.0, 112.0), page_rect) is True
        assert is_bbox_off_page((50.0, -40.0, 200.0, -2.0), page_rect) is True
        assert is_bbox_off_page((50.0, 844.0, 200.0, 860.0), page_rect) is True

    def test_lookup_homoglyph_covers_cyrillic_greek_fullwidth_and_math(self) -> None:
        assert lookup_homoglyph("\u0430") == ("a", "Cyrillic")
        assert lookup_homoglyph("\u041d") == ("H", "Cyrillic")
        assert lookup_homoglyph("\u03bf") == ("o", "Greek")
        assert lookup_homoglyph("\u0391") == ("A", "Greek")
        assert lookup_homoglyph("\uff15") == ("5", "Fullwidth")
        assert lookup_homoglyph("\uff21") == ("A", "Fullwidth")
        assert lookup_homoglyph("\U0001d41a") == ("a", "Mathematical")
        assert lookup_homoglyph("\U0001d7ce") == ("0", "Mathematical")
        # Standard Latin and Vietnamese characters must never be flagged as homoglyphs.
        for ch in ("a", "Z", "5", "Đ", "đ", "ệ", "ư", "ồ"):
            assert lookup_homoglyph(ch) is None


class TestCleanDocumentsZeroAnomalies:
    def test_clean_contract_yields_zero_anomalies(
        self, sample_contract_original_bytes: bytes
    ) -> None:
        extracted = _extract_for_test(sample_contract_original_bytes)
        anomalies = detect_anomalies(sample_contract_original_bytes, extracted, "original")
        assert anomalies == []

    def test_white_text_on_dark_header_only_yields_zero_anomalies(
        self, make_hidden_text_pdf: Any
    ) -> None:
        pdf_bytes = make_hidden_text_pdf(
            visible_lines=("Điều 1. Giá trị hợp đồng: 500.000.000 VNĐ.",),
            white_on_dark_header_text="BẢNG BÁO GIÁ HỢP LỆ - NỀN TỐI",
        )
        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")
        assert anomalies == []

    def test_white_text_on_dark_raster_image_banner_not_flagged(self) -> None:
        dark_img = Image.new("RGB", (600, 100), color=(20, 35, 65))
        buf = io.BytesIO()
        dark_img.save(buf, format="PNG")

        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595.0, height=842.0)
            page.insert_image(pymupdf.Rect(40.0, 30.0, 555.0, 80.0), stream=buf.getvalue())
            page.insert_text(
                (60.0, 60.0),
                "OFFICIAL HEADER ON DARK IMAGE",
                fontname="helv",
                fontsize=12.0,
                color=(1.0, 1.0, 1.0),
            )
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "original")
        assert anomalies == []

    def test_four_pt_font_and_whitespace_tiny_span_not_flagged(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 100.0), "Exactly 4pt legal footnote.", fontsize=4.0)
            page.insert_text((50.0, 120.0), "   ", fontsize=1.0)
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "original")
        assert anomalies == []

    def test_pure_cyrillic_document_not_flagged_as_homoglyph(
        self, make_digital_pdf: Any
    ) -> None:
        base_pdf = make_digital_pdf(["Clean base page"])
        pure_russian = "Договор поставки товаров № 12345 от 01.03.2026 между сторонами."
        extracted = _make_synthetic_doc_for_raw_text(base_pdf, pure_russian)
        anomalies = detect_anomalies(base_pdf, extracted, "original")
        assert [a for a in anomalies if a.anomaly_type == AnomalyType.HOMOGLYPH_CHAR] == []


class TestWhiteAndCamouflagedText:
    def test_white_on_white_flagged_critical_while_dark_header_ignored(
        self, make_hidden_text_pdf: Any
    ) -> None:
        pdf_bytes = make_hidden_text_pdf(
            white_on_dark_header_text="CÔNG TY TNHH MINH AN - TIÊU ĐỀ HỢP LỆ",
            white_on_white_text="Điều khoản ẩn màu trắng trên nền trắng.",
        )
        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")

        white_anoms = [
            a for a in anomalies if a.anomaly_type == AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
        ]
        assert len(white_anoms) == 1
        anom = white_anoms[0]
        assert anom.risk_level == RiskLevel.CRITICAL
        assert anom.document_side == "modified"
        assert anom.page_num == 1
        assert "Điều khoản ẩn" in anom.snippet
        assert "TIÊU ĐỀ HỢP LỆ" not in anom.snippet
        assert anom.bbox is not None

    def test_near_white_text_on_light_gray_background_flagged(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595.0, height=842.0)
            page.draw_rect(
                pymupdf.Rect(40.0, 180.0, 520.0, 220.0),
                color=(0.94, 0.94, 0.94),
                fill=(0.94, 0.94, 0.94),
            )
            page.insert_text(
                (55.0, 205.0),
                "Near white camouflaged penalty 99%",
                fontname="helv",
                fontsize=11.0,
                color=(0.96, 0.96, 0.96),
            )
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")
        assert len(anomalies) == 1
        assert anomalies[0].anomaly_type == AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
        assert anomalies[0].risk_level == RiskLevel.CRITICAL

    def test_white_text_on_oversized_pixel_bomb_page_clamped_safely(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=10_000.0, height=10_000.0)
            page.insert_text(
                (200.0, 400.0),
                "Hidden white clause on giant page",
                fontname="helv",
                fontsize=24.0,
                color=(1.0, 1.0, 1.0),
            )
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")
        assert len(anomalies) == 1
        assert anomalies[0].anomaly_type == AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
        assert anomalies[0].risk_level == RiskLevel.CRITICAL


class TestTinyFontDetection:
    def test_microscopic_font_under_2pt_is_high_and_2_to_4pt_is_medium(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 100.0), "Normal 11pt clause", fontsize=11.0)
            page.insert_text((50.0, 140.0), "Microscopic 1.2pt waiver", fontsize=1.2)
            page.insert_text((50.0, 180.0), "Small 3.2pt hidden note", fontsize=3.2)
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")
        tiny = [a for a in anomalies if a.anomaly_type == AnomalyType.TINY_FONT_TEXT]
        assert len(tiny) == 2

        by_snippet = {a.snippet: a for a in tiny}
        assert by_snippet["Microscopic 1.2pt waiver"].risk_level == RiskLevel.HIGH
        assert by_snippet["Small 3.2pt hidden note"].risk_level == RiskLevel.MEDIUM


class TestOffPageTextDetection:
    @pytest.mark.parametrize("include_off_page_spans", [False, True])
    def test_off_page_detected_once_regardless_of_extractor_clip(
        self, make_hidden_text_pdf: Any, include_off_page_spans: bool
    ) -> None:
        pdf_bytes = make_hidden_text_pdf(off_page_text="Hidden clause outside page bounds.")
        extracted = _extract_for_test(pdf_bytes, include_off_page_spans=include_off_page_spans)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")

        off_page = [a for a in anomalies if a.anomaly_type == AnomalyType.OFF_PAGE_TEXT]
        assert len(off_page) == 1
        assert off_page[0].risk_level == RiskLevel.HIGH
        assert "Hidden clause outside page bounds." in off_page[0].snippet
        assert off_page[0].bbox is not None
        assert off_page[0].bbox[0] > 595.0

    def test_off_page_in_all_four_directions(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 100.0), "Visible text", fontsize=11.0)
            page.insert_text((-250.0, 120.0), "Left off-page", fontsize=11.0)
            page.insert_text((700.0, 120.0), "Right off-page", fontsize=11.0)
            page.insert_text((50.0, -40.0), "Top off-page", fontsize=11.0)
            page.insert_text((50.0, 920.0), "Bottom off-page", fontsize=11.0)
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes, include_off_page_spans=False)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")
        off_page = [a for a in anomalies if a.anomaly_type == AnomalyType.OFF_PAGE_TEXT]
        snippets = {a.snippet for a in off_page}
        assert snippets == {"Left off-page", "Right off-page", "Top off-page", "Bottom off-page"}


class TestInvisibleRenderModeDetection:
    @pytest.mark.parametrize("populate_render_mode", [False, True])
    def test_tr3_invisible_detected_once_on_digital_page(
        self, make_hidden_text_pdf: Any, populate_render_mode: bool
    ) -> None:
        pdf_bytes = make_hidden_text_pdf(invisible_render_text="Hidden Tr3 invisible clause.")
        extracted = _extract_for_test(pdf_bytes, populate_render_mode=populate_render_mode)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")

        inv = [a for a in anomalies if a.anomaly_type == AnomalyType.INVISIBLE_RENDER_MODE]
        assert len(inv) == 1
        assert inv[0].risk_level == RiskLevel.HIGH
        assert "Hidden Tr3 invisible clause." in inv[0].snippet

    def test_tr3_skipped_on_ocr_pages(self, make_hidden_text_pdf: Any) -> None:
        pdf_bytes = make_hidden_text_pdf(invisible_render_text="Legitimate OCR Tr3 layer.")
        extracted = _extract_for_test(
            pdf_bytes,
            extraction_method=ExtractionMethod.OCR,
            populate_render_mode=True,
        )
        anomalies = detect_anomalies(pdf_bytes, extracted, "original")
        assert [a for a in anomalies if a.anomaly_type == AnomalyType.INVISIBLE_RENDER_MODE] == []

    def test_zero_opacity_detected_while_hollow_outlined_text_not_flagged(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595.0, height=842.0)
            page.insert_text(
                (50.0, 120.0),
                "Zero opacity hidden clause",
                fontsize=11.0,
                fill_opacity=0.0,
                stroke_opacity=0.0,
            )
            page.insert_text(
                (50.0, 160.0),
                "Hollow outlined visible heading",
                fontsize=14.0,
                render_mode=2,
                fill_opacity=0.0,
                stroke_opacity=1.0,
            )
            pdf_bytes = doc.tobytes()
        finally:
            doc.close()

        extracted = _extract_for_test(pdf_bytes)
        anomalies = detect_anomalies(pdf_bytes, extracted, "modified")
        inv = [a for a in anomalies if a.anomaly_type == AnomalyType.INVISIBLE_RENDER_MODE]
        assert len(inv) == 1
        assert "Zero opacity hidden clause" in inv[0].snippet


class TestUnicodeAndHomoglyphDetection:
    def test_all_bidi_override_codepoints_flagged_critical_and_sanitized_in_snippet(
        self, make_digital_pdf: Any
    ) -> None:
        base_pdf = make_digital_pdf(["Base page"])
        for ch in sorted(BIDI_OVERRIDE_CHARS):
            cp = f"U+{ord(ch):04X}"
            raw_text = f"Giá trị {ch}100.000 VNĐ"
            extracted = _make_synthetic_doc_for_raw_text(base_pdf, raw_text)
            anomalies = detect_anomalies(base_pdf, extracted, "modified")
            bidi = [a for a in anomalies if a.anomaly_type == AnomalyType.BIDI_OVERRIDE]
            assert len(bidi) == 1
            assert bidi[0].risk_level == RiskLevel.CRITICAL
            assert bidi[0].codepoints == [cp]
            assert f"[{cp}]" in bidi[0].snippet
            assert ch not in bidi[0].snippet

    def test_all_invisible_unicode_codepoints_flagged_high(self, make_digital_pdf: Any) -> None:
        base_pdf = make_digital_pdf(["Base page"])
        for ch in sorted(INVISIBLE_UNICODE_CHARS):
            cp = f"U+{ord(ch):04X}"
            raw_text = f"Điều khoản {ch}thanh toán"
            extracted = _make_synthetic_doc_for_raw_text(base_pdf, raw_text)
            anomalies = detect_anomalies(base_pdf, extracted, "modified")
            inv = [a for a in anomalies if a.anomaly_type == AnomalyType.INVISIBLE_UNICODE]
            assert len(inv) == 1
            assert inv[0].risk_level == RiskLevel.HIGH
            assert inv[0].codepoints == [cp]
            assert f"[{cp}]" in inv[0].snippet

    def test_cyrillic_greek_fullwidth_and_math_homoglyphs_detected(
        self, make_digital_pdf: Any
    ) -> None:
        base_pdf = make_digital_pdf(["Base page"])
        raw_text = "\n".join(
            [
                "Hợp đồng có chữ Cyrillic \u0430\u0435\u043e trong p\u0430yment.",
                "Clause \u0391: \u0392uyer pays \u03bf00 USD.",
                "Số tiền fullwidth: \uff15\uff10\uff10 triệu VNĐ.",
                "Mathematical lookalike: \U0001d41a\U0001d41b\U0001d41c clause.",
            ]
        )
        extracted = _make_synthetic_doc_for_raw_text(base_pdf, raw_text)
        anomalies = detect_anomalies(base_pdf, extracted, "modified")
        homoglyphs = [a for a in anomalies if a.anomaly_type == AnomalyType.HOMOGLYPH_CHAR]
        assert len(homoglyphs) >= 1
        all_codepoints = {cp for a in homoglyphs for cp in a.codepoints}
        all_descriptions = " ".join(a.description for a in homoglyphs)

        for expected_cp in (
            "U+0430",
            "U+0435",
            "U+043E",
            "U+0391",
            "U+0392",
            "U+03BF",
            "U+FF15",
            "U+FF10",
            "U+1D41A",
        ):
            assert expected_cp in all_codepoints
        assert "Cyrillic" in all_descriptions
        assert "Greek" in all_descriptions
        assert "Fullwidth" in all_descriptions
        assert "Mathematical" in all_descriptions
        assert all(a.risk_level == RiskLevel.HIGH for a in homoglyphs)

    def test_spec_required_cyrillic_and_greek_maps_present(self) -> None:
        required_cyrillic = "аеіорсхуАВЕКМНОРСТХ"
        for ch in required_cyrillic:
            assert ch in CYRILLIC_CONFUSABLES

        required_greek = "αβειορΑΒΕΖΗΙΚΜΝΟΡΤΧ"
        for ch in required_greek:
            assert ch in GREEK_CONFUSABLES


class TestEndToEndSampleHiddenTextFixture:
    def test_sample_hidden_text_pdf_detects_all_seven_anomaly_types_without_header_fp(
        self, sample_hidden_text_pdf_bytes: bytes
    ) -> None:
        extracted = _extract_for_test(sample_hidden_text_pdf_bytes)
        anomalies = detect_anomalies(sample_hidden_text_pdf_bytes, extracted, "modified")

        detected_types = {a.anomaly_type for a in anomalies}
        assert detected_types == {
            AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
            AnomalyType.TINY_FONT_TEXT,
            AnomalyType.OFF_PAGE_TEXT,
            AnomalyType.INVISIBLE_RENDER_MODE,
            AnomalyType.INVISIBLE_UNICODE,
            AnomalyType.BIDI_OVERRIDE,
            AnomalyType.HOMOGLYPH_CHAR,
        }

        # Legitimate white text inside dark header must NOT be flagged.
        white_anoms = [
            a for a in anomalies if a.anomaly_type == AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
        ]
        assert len(white_anoms) == 1
        assert "TIÊU ĐỀ HỢP LỆ" not in white_anoms[0].snippet

        # Verify sequential IDs, side tagging, and Pydantic JSON round-trip.
        assert [a.id for a in anomalies] == [
            f"anom-{idx:04d}" for idx in range(1, len(anomalies) + 1)
        ]
        assert all(a.document_side == "modified" for a in anomalies)
        assert all(a.page_num == 1 for a in anomalies)
        for anom in anomalies:
            assert anom.model_dump_json()


class TestTrustBoundariesAndErrors:
    def test_invalid_document_side_rejected(self, sample_contract_original_bytes: bytes) -> None:
        extracted = _extract_for_test(sample_contract_original_bytes)
        bad_side: DocumentSide = "other"  # type: ignore[assignment]
        with pytest.raises(ValueError, match="document_side"):
            detect_anomalies(sample_contract_original_bytes, extracted, bad_side)

    def test_corrupt_and_encrypted_pdf_rejected(
        self,
        sample_corrupt_pdf_bytes: bytes,
        sample_encrypted_pdf_bytes: bytes,
    ) -> None:
        dummy_doc = ExtractedDocument(filename="bad.pdf", page_count=1, pages=[])
        with pytest.raises(PdfSecurityError) as exc_corrupt:
            detect_anomalies(sample_corrupt_pdf_bytes, dummy_doc, "original")
        assert exc_corrupt.value.error_code == "CORRUPT_PDF"

        with pytest.raises(PdfSecurityError) as exc_enc:
            detect_anomalies(sample_encrypted_pdf_bytes, dummy_doc, "modified")
        assert exc_enc.value.error_code == "ENCRYPTED_PDF"


def test_invisible_bbox_comparisons_charge_the_page_and_task_budgets() -> None:
    from pdf_checker.hidden_text import _collect_invisible_trace_spans
    from pdf_checker.models import WorkBudget

    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((15, 30), "Visible")
        page.insert_text((15, 90), "Marker", fill_opacity=0)
        trace = page.get_texttrace()
        trace_work = 1 + sum(1 + len(span["chars"]) for span in trace)

        task = WorkBudget(trace_work)
        page_budget = WorkBudget(trace_work + 10, task)
        assert _collect_invisible_trace_spans(page, page_budget) == []
        assert page_budget.incomplete and task.incomplete

        page_budget = WorkBudget(trace_work + 10)
        findings = _collect_invisible_trace_spans(page, page_budget)
        assert any(text == "Marker" and mode == "opacity 0%" for text, _, mode in findings)
        assert not page_budget.incomplete


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("USD \u202e100", AnomalyType.BIDI_OVERRIDE),
        ("USD \u200b100", AnomalyType.INVISIBLE_UNICODE),
        ("p\u0430yment", AnomalyType.HOMOGLYPH_CHAR),
    ],
)
@pytest.mark.parametrize("shared_limit", [False, True])
def test_unicode_bbox_lookup_honors_page_and_task_budgets(
    monkeypatch: pytest.MonkeyPatch, make_digital_pdf: Any, text: str, kind: AnomalyType, shared_limit: bool,
) -> None:
    from pdf_checker import hidden_text
    from pdf_checker.models import WorkBudget

    data = make_digital_pdf(["Contract text"])
    matching_span = TextSpan(text=text, bbox=(20, 40, 100, 56), size=12, color=0, font="Test", flags=0)
    unrelated_span = matching_span.model_copy(update={"text": "x" * 4096})
    extracted = _make_synthetic_doc_for_raw_text(data, text, spans=[unrelated_span, matching_span])
    findings = detect_anomalies(data, extracted, "modified")
    assert [(finding.anomaly_type, finding.bbox) for finding in findings] == [(kind, matching_span.bbox)]

    task = WorkBudget(500 if shared_limit else 10_000)
    if not shared_limit:
        monkeypatch.setattr(hidden_text, "HIDDEN_PAGE_WORK_LIMIT", 500)
    findings = detect_anomalies(data, extracted, "modified", _task_budget=task)
    assert [(finding.anomaly_type, finding.bbox) for finding in findings] == [(kind, None)]
    assert extracted.hidden_text_incomplete
    assert any("inspection incomplete" in warning for warning in extracted.pages[0].warnings)
    assert task.incomplete is shared_limit
