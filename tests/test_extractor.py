"""Unit tests for digital PDF extraction, span metadata, and Tesseract OCR fallback."""

from __future__ import annotations

from pathlib import Path
from stat import S_IMODE
from typing import Any

import pymupdf
import pytesseract
import pytest
from PIL import Image

import pdf_checker.extractor as extractor_module
from pdf_checker.extractor import (
    check_tesseract_availability,
    extract_document,
    normalize_content_text,
    normalize_strict_text,
)
from pdf_checker.models import ExtractionMethod, OcrMode
from pdf_checker.security import MAX_RENDER_AXIS_PX, PdfSecurityError


class TestTextNormalization:
    def test_normalize_strict_text_normalizes_newlines_and_preserves_everything_else(self) -> None:
        raw = "Điều 1.\r\n  Giá\ttrị:\u200b  ５００\ufeff\rDòng 2\u202eABC  "
        result = normalize_strict_text(raw)
        assert result == "Điều 1.\n  Giá\ttrị:\u200b  ５００\ufeff\nDòng 2\u202eABC  "
        assert "\r" not in result
        assert "\u200b" in result
        assert "\ufeff" in result
        assert "\u202e" in result

    def test_normalize_strict_text_empty_string(self) -> None:
        assert normalize_strict_text("") == ""

    def test_normalize_content_text_nfkc_invisible_and_whitespace(self) -> None:
        raw = (
            "  Điều\u00a01.\r\n\tGiá\u200b\u200c\u200d\u200e\u200f trị:\u202f"
            "５００\u2060\ufeff\u00ad\u202a\u202e\u2066\u2069  ﬁnal   VNĐ \n\n "
        )
        assert normalize_content_text(raw) == "Điều 1. Giá trị: 500 final VNĐ"

    def test_normalize_content_text_empty_string(self) -> None:
        assert normalize_content_text("") == ""
        assert normalize_content_text(" \n\t\u200b\ufeff ") == ""


@pytest.mark.parametrize("limit", ["TRACE_PAGE_WORK_LIMIT", "TRACE_TASK_WORK_LIMIT"])
def test_dense_span_buckets_keep_text_when_trace_quota_runs_out(
    monkeypatch: pytest.MonkeyPatch, limit: str,
) -> None:
    with pymupdf.open() as pdf:
        for _ in range(2):
            page = pdf.new_page(width=300, height=300)
            for i in range(60):
                page.insert_text((25 + i % 3, 45), f"Span {i} text", fontsize=10)
        data = pdf.tobytes()

    full = extract_document(data, ocr_mode="off")
    assert not full.incomplete
    assert all(len(page.spans) > 10 for page in full.pages)
    monkeypatch.setattr(extractor_module, limit, 2_500)
    limited = extract_document(data, ocr_mode="off")
    assert limited.incomplete
    for page, full_page in zip(limited.pages, full.pages, strict=True):
        assert page.incomplete
        assert any("work budget" in warning for warning in page.warnings)
        assert page.raw_text == full_page.raw_text
        assert len(page.spans) == len(full_page.spans)
        assert any(span.render_mode is None for span in page.spans)


class TestDigitalExtraction:
    def test_extracts_vietnamese_english_multipage_contract(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        doc = extract_document(
            sample_contract_original_bytes,
            filename="../../unsafe/hop_dong_goc.pdf",
            ocr_mode=OcrMode.AUTO,
        )

        assert doc.filename == "hop_dong_goc.pdf"
        assert doc.page_count == 2
        assert len(doc.pages) == 2
        assert doc.warnings == []

        page1 = doc.pages[0]
        assert page1.page_num == 1
        assert page1.width == pytest.approx(595.0)
        assert page1.height == pytest.approx(842.0)
        assert page1.extraction_method == ExtractionMethod.DIGITAL
        assert page1.image_count == 0
        assert page1.warnings == []
        assert "HỢP ĐỒNG CUNG CẤP DỊCH VỤ SỐ 01/2026/HĐDV" in page1.raw_text
        assert "500.000.000 VNĐ" in page1.raw_text
        assert "Bên B không được đơn phương chấm dứt hợp đồng trước thời hạn 12 tháng." in page1.raw_text
        assert page1.normalized_text == normalize_content_text(page1.raw_text)
        assert len(page1.spans) > 0

        page2 = doc.pages[1]
        assert page2.page_num == 2
        assert page2.extraction_method == ExtractionMethod.DIGITAL
        assert page2.image_count == 0
        assert "Đại diện Bên A                          Đại diện Bên B" in page2.raw_text
        assert "Đại diện Bên A Đại diện Bên B" in page2.normalized_text
        assert len(page2.spans) > 0

    def test_extracts_blocks_in_top_to_bottom_reading_order(self) -> None:
        pdf_doc = pymupdf.open()
        try:
            page = pdf_doc.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 220.0), "Third line in reading order", fontname="helv", fontsize=11.0)
            page.insert_text((50.0, 80.0), "First line in reading order", fontname="helv", fontsize=11.0)
            page.insert_text((50.0, 150.0), "Second line in reading order", fontname="helv", fontsize=11.0)
            data = pdf_doc.tobytes()
        finally:
            pdf_doc.close()

        extracted = extract_document(data, filename="order.pdf", ocr_mode=OcrMode.OFF)
        assert extracted.pages[0].raw_text.splitlines() == [
            "First line in reading order",
            "Second line in reading order",
            "Third line in reading order",
        ]

    def test_extracts_span_metadata_colors_sizes_bboxes_and_render_mode(
        self,
        sample_hidden_text_pdf_bytes: bytes,
    ) -> None:
        doc = extract_document(
            sample_hidden_text_pdf_bytes,
            filename="forensic.pdf",
            ocr_mode=OcrMode.AUTO,
        )
        assert doc.page_count == 1
        page = doc.pages[0]
        assert page.extraction_method == ExtractionMethod.DIGITAL

        # White-on-white and white-on-dark spans preserve 0xFFFFFF RGB color.
        white_spans = [s for s in page.spans if "Điều khoản ẩn" in s.text]
        assert white_spans
        assert white_spans[0].color == 0xFFFFFF
        assert white_spans[0].size == pytest.approx(11.0, abs=0.1)

        header_spans = [s for s in page.spans if "TIÊU ĐỀ HỢP LỆ" in s.text]
        assert header_spans
        assert header_spans[0].color == 0xFFFFFF

        # Microscopic tiny font span preserves exact small font size.
        tiny_spans = [s for s in page.spans if "siêu nhỏ" in s.text]
        assert tiny_spans
        assert tiny_spans[0].size == pytest.approx(1.5, abs=0.1)

        # Off-page clipped span is captured with bbox outside page width (595 pt).
        off_page_spans = [s for s in page.spans if "outside page bounds" in s.text]
        assert off_page_spans
        assert off_page_spans[0].bbox[0] >= 749.0

        # Render mode 3 (invisible text) is mapped via get_texttrace while normal text is 0.
        tr3_spans = [s for s in page.spans if "Hidden Tr3 invisible clause." in s.text]
        assert tr3_spans
        assert tr3_spans[0].render_mode == 3

        visible_spans = [s for s in page.spans if "HỢP ĐỒNG MUA BÁN THIẾT BỊ" in s.text]
        assert visible_spans
        assert visible_spans[0].color == 0x000000
        assert visible_spans[0].render_mode == 0

        # Zero-width and Bidi characters stay in raw_text but are stripped in normalized_text.
        assert "\u200b" in page.raw_text
        assert "\u202e" in page.raw_text
        assert "\u200b" not in page.normalized_text
        assert "\u202e" not in page.normalized_text

    def test_zero_opacity_text_mapped_to_invisible_render_mode(self) -> None:
        pdf_doc = pymupdf.open()
        try:
            page = pdf_doc.new_page(width=595.0, height=842.0)
            page.insert_text(
                (50.0, 80.0),
                "Visible clause text for contract.",
                fontname="helv",
                fontsize=11.0,
            )
            page.insert_text(
                (50.0, 120.0),
                "Zero opacity hidden clause",
                fontname="helv",
                fontsize=11.0,
                fill_opacity=0.0,
            )
            data = pdf_doc.tobytes()
        finally:
            pdf_doc.close()

        extracted = extract_document(data, filename="opacity.pdf", ocr_mode=OcrMode.OFF)
        spans = extracted.pages[0].spans
        hidden = [s for s in spans if "Zero opacity hidden clause" in s.text]
        visible = [s for s in spans if "Visible clause" in s.text]
        assert hidden and hidden[0].render_mode == 3
        assert visible and visible[0].render_mode == 0

    def test_blank_page_extracted_as_empty_in_auto_and_off_modes(self) -> None:
        pdf_doc = pymupdf.open()
        try:
            pdf_doc.new_page(width=595.0, height=842.0)
            data = pdf_doc.tobytes()
        finally:
            pdf_doc.close()

        doc_off = extract_document(data, filename="blank.pdf", ocr_mode=OcrMode.OFF)
        assert doc_off.pages[0].extraction_method == ExtractionMethod.EMPTY
        assert doc_off.pages[0].raw_text == ""

        doc_auto = extract_document(data, filename="blank.pdf", ocr_mode=OcrMode.AUTO)
        assert doc_auto.pages[0].extraction_method == ExtractionMethod.EMPTY
        assert doc_auto.pages[0].raw_text == ""

    def test_stamped_digital_contract_does_not_trigger_auto_ocr(
        self,
        sample_contract_stamped_bytes: bytes,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _fail_if_called(*args: object, **kwargs: object) -> str:
            raise AssertionError("OCR should not run on text-rich stamped digital pages")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fail_if_called)

        doc = extract_document(
            sample_contract_stamped_bytes,
            filename="stamped.pdf",
            ocr_mode=OcrMode.AUTO,
        )
        assert doc.pages[0].extraction_method == ExtractionMethod.DIGITAL
        assert doc.pages[1].extraction_method == ExtractionMethod.DIGITAL
        assert doc.pages[1].image_count >= 1


class TestOcrAndModes:
    def test_check_tesseract_availability_reports_vie_and_eng(self) -> None:
        available, langs = check_tesseract_availability()
        assert available is True
        assert "vie" in langs
        assert "eng" in langs

    def test_check_tesseract_availability_handles_missing_binary(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _raise_missing(*args: object, **kwargs: object) -> list[str]:
            raise pytesseract.TesseractNotFoundError()

        monkeypatch.setattr(pytesseract, "get_languages", _raise_missing)
        assert check_tesseract_availability() == (False, [])

    def test_scanned_pdf_auto_mode_runs_tesseract_vie_eng(
        self,
        sample_scanned_contract_bytes: bytes,
    ) -> None:
        doc = extract_document(
            sample_scanned_contract_bytes,
            filename="scanned_contract.pdf",
            ocr_mode=OcrMode.AUTO,
            ocr_lang="vie+eng",
        )
        assert doc.page_count == 1
        assert doc.warnings == []
        page = doc.pages[0]
        assert page.extraction_method == ExtractionMethod.OCR
        assert page.image_count == 1
        assert "Hợp đồng dịch vụ số 01/2026" in page.raw_text
        assert "500,000,000 VND" in page.raw_text
        assert "15 days" in page.raw_text
        assert "8%" in page.raw_text
        assert "500,000,000 VND" in page.normalized_text

    def test_scanned_pdf_off_mode_skips_ocr_and_marks_empty(
        self,
        sample_scanned_contract_bytes: bytes,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _fail_if_called(*args: object, **kwargs: object) -> str:
            raise AssertionError("OCR must not be called when ocr_mode=OFF")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fail_if_called)

        doc = extract_document(
            sample_scanned_contract_bytes,
            filename="scanned.pdf",
            ocr_mode=OcrMode.OFF,
        )
        page = doc.pages[0]
        assert page.extraction_method == ExtractionMethod.EMPTY
        assert page.raw_text == ""
        assert page.normalized_text == ""
        assert page.image_count == 1
        assert page.ocr_status == "disabled"

    def test_digital_pdf_force_mode_executes_ocr(self, pdf_factory: Any) -> None:
        pdf_bytes = pdf_factory.digital(
            [
                "Hợp đồng dịch vụ số 99/2026\nTotal contract value: 250,000,000 VND",
            ],
            fontsize=14.0,
        )
        doc = extract_document(
            pdf_bytes,
            filename="force_ocr.pdf",
            ocr_mode=OcrMode.FORCE,
            ocr_lang="vie+eng",
        )
        page = doc.pages[0]
        assert page.extraction_method == ExtractionMethod.OCR
        assert "99/2026" in page.raw_text
        assert "250,000,000 VND" in page.raw_text

    def test_low_text_page_with_drawings_triggers_auto_ocr(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pdf_doc = pymupdf.open()
        try:
            page = pdf_doc.new_page(width=595.0, height=842.0)
            page.draw_rect(pymupdf.Rect(40, 40, 500, 120), color=(0, 0, 0))
            page.insert_text((50, 60), "Page 1", fontname="helv", fontsize=10)
            data = pdf_doc.tobytes()
        finally:
            pdf_doc.close()

        calls: list[str] = []

        def _fake_ocr(*, output_filename_base: str, lang: str, config: str, **kwargs: Any) -> None:
            calls.append(f"{lang}|{config}")
            Path(output_filename_base).with_suffix(".txt").write_text(
                "Extracted vector outline text via OCR\x0c", encoding="utf-8"
            )

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fake_ocr)

        doc = extract_document(data, filename="vector_text.pdf", ocr_mode=OcrMode.AUTO)
        assert calls == ["vie+eng|--psm 6"]
        assert doc.pages[0].extraction_method == ExtractionMethod.OCR
        assert doc.pages[0].raw_text == "Extracted vector outline text via OCR"
        assert "\x0c" not in doc.pages[0].raw_text


class TestOcrErrorHandlingAndLimits:
    def test_missing_tesseract_degrades_gracefully_with_warning(
        self,
        pdf_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        scanned_2p = pdf_factory.scanned(["Page one scan", "Page two scan"])
        call_count = 0

        def _raise_not_found(*args: object, **kwargs: object) -> str:
            nonlocal call_count
            call_count += 1
            raise pytesseract.TesseractNotFoundError()

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _raise_not_found)

        doc = extract_document(scanned_2p, filename="no_tess.pdf", ocr_mode=OcrMode.AUTO)
        # Should stop invoking Tesseract after first missing-binary error.
        assert call_count == 1
        assert doc.page_count == 2
        assert len(doc.warnings) == 1
        assert "not found" in doc.warnings[0].lower()
        assert doc.pages[0].extraction_method == ExtractionMethod.EMPTY
        assert doc.pages[1].extraction_method == ExtractionMethod.EMPTY
        assert doc.pages[0].warnings
        assert doc.pages[1].warnings
        assert [page.ocr_status for page in doc.pages] == ["failed", "skipped"]

    def test_tesseract_runtime_error_falls_back_to_digital_text_with_warning(
        self,
        sample_contract_original_bytes: bytes,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        scratch_dirs: list[Path] = []

        def _raise_tess_error(*, input_filename: str, output_filename_base: str, **kwargs: Any) -> None:
            input_path = Path(input_filename)
            output_path = Path(output_filename_base)
            assert input_path.is_file()
            assert input_path.parent == output_path.parent
            assert S_IMODE(input_path.parent.stat().st_mode) == 0o700
            scratch_dirs.append(input_path.parent)
            output_path.with_suffix(".txt").write_text("partial OCR output", encoding="utf-8")
            raise pytesseract.TesseractError(1, f"private stderr: {input_path}")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _raise_tess_error)

        doc = extract_document(
            sample_contract_original_bytes,
            filename="force_fail.pdf",
            ocr_mode=OcrMode.FORCE,
        )
        assert doc.page_count == 2
        assert len(doc.warnings) == 2
        assert all("failed" in w.lower() for w in doc.warnings)
        assert all("private stderr" not in warning for page in doc.pages for warning in page.warnings)
        assert "private stderr" not in caplog.text
        assert "force_fail.pdf" not in caplog.text
        assert len(set(scratch_dirs)) == 2 and not any(path.exists() for path in scratch_dirs)
        # Falls back cleanly to extracted digital text.
        assert doc.pages[0].extraction_method == ExtractionMethod.DIGITAL
        assert "500.000.000 VNĐ" in doc.pages[0].raw_text

    def test_max_ocr_pages_cap_limits_ocr_and_emits_warning(
        self,
        pdf_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        scanned_3p = pdf_factory.scanned(["Scan 1", "Scan 2", "Scan 3"])
        ocr_calls = 0

        def _fake_ocr(*, output_filename_base: str, **kwargs: Any) -> None:
            nonlocal ocr_calls
            ocr_calls += 1
            Path(output_filename_base).with_suffix(".txt").write_text(
                f"OCR text page {ocr_calls}", encoding="utf-8"
            )

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fake_ocr)

        doc = extract_document(
            scanned_3p,
            filename="many_scans.pdf",
            ocr_mode=OcrMode.AUTO,
            max_ocr_pages=1,
        )
        assert ocr_calls == 1
        assert doc.pages[0].extraction_method == ExtractionMethod.OCR
        assert doc.pages[0].raw_text == "OCR text page 1"
        assert doc.pages[1].extraction_method == ExtractionMethod.EMPTY
        assert doc.pages[2].extraction_method == ExtractionMethod.EMPTY
        assert any("OCR page limit (1)" in w for w in doc.warnings)
        assert doc.pages[1].warnings
        assert doc.pages[2].warnings
        assert [page.ocr_status for page in doc.pages] == ["completed", "skipped", "skipped"]

    def test_oversized_page_ocr_clamps_rendered_image_dimensions(
        self,
        pdf_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        oversized_bytes = pdf_factory.oversized_page(page_width=12_000.0, page_height=12_000.0)
        captured_sizes: list[tuple[int, int]] = []

        def _inspect_img(*, input_filename: str, output_filename_base: str, **kwargs: Any) -> None:
            with Image.open(input_filename) as image:
                captured_sizes.append(image.size)
            Path(output_filename_base).with_suffix(".txt").write_text("Pixel bomb page", encoding="utf-8")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _inspect_img)

        doc = extract_document(
            oversized_bytes,
            filename="pixel_bomb.pdf",
            ocr_mode=OcrMode.FORCE,
        )
        assert len(captured_sizes) == 1
        width, height = captured_sizes[0]
        assert width <= MAX_RENDER_AXIS_PX
        assert height <= MAX_RENDER_AXIS_PX
        assert doc.pages[0].extraction_method == ExtractionMethod.OCR

    def test_text_limits_raise_security_error(self, pdf_factory: Any) -> None:
        pdf_bytes = pdf_factory.digital(["A" * 100, "B" * 100])

        with pytest.raises(PdfSecurityError) as page_exc:
            extract_document(
                pdf_bytes,
                filename="too_long_page.pdf",
                ocr_mode=OcrMode.OFF,
                max_chars_per_page=50,
            )
        assert page_exc.value.error_code == "TEXT_LIMIT_EXCEEDED"
        assert page_exc.value.status_code == 413

        with pytest.raises(PdfSecurityError) as total_exc:
            extract_document(
                pdf_bytes,
                filename="too_long_total.pdf",
                ocr_mode=OcrMode.OFF,
                max_chars_per_page=150,
                max_total_chars=150,
            )
        assert total_exc.value.error_code == "TEXT_LIMIT_EXCEEDED"
        assert total_exc.value.status_code == 413

    def test_invalid_inputs_rejected_at_trust_boundary(
        self,
        sample_contract_original_bytes: bytes,
        sample_encrypted_pdf_bytes: bytes,
        sample_corrupt_pdf_bytes: bytes,
        sample_non_pdf_bytes: bytes,
    ) -> None:
        with pytest.raises(PdfSecurityError) as lang_exc:
            extract_document(
                sample_contract_original_bytes,
                filename="contract.pdf",
                ocr_lang="vie;rm -rf /",
            )
        assert lang_exc.value.error_code == "INVALID_OCR_LANG"

        with pytest.raises(PdfSecurityError) as enc_exc:
            extract_document(sample_encrypted_pdf_bytes, filename="enc.pdf")
        assert enc_exc.value.error_code == "ENCRYPTED_PDF"

        with pytest.raises(PdfSecurityError) as corrupt_exc:
            extract_document(sample_corrupt_pdf_bytes, filename="corrupt.pdf")
        assert corrupt_exc.value.error_code == "CORRUPT_PDF"

        with pytest.raises(PdfSecurityError) as magic_exc:
            extract_document(sample_non_pdf_bytes, filename="spoof.pdf")
        assert magic_exc.value.error_code == "INVALID_PDF_MAGIC"


@pytest.mark.parametrize(
    "feature", ["widget", "annotation", "embedded", "javascript", "open", "aa", "Collection", "RichMedia", "3D"],
)
def test_interactive_pdf_features_require_review(feature: str) -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged.")
        if feature == "widget":
            widget = pymupdf.Widget()
            widget.field_name = "approval"
            widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            widget.rect = pymupdf.Rect(10, 30, 120, 60)
            page.add_widget(widget)
        elif feature == "annotation":
            page.add_text_annot((15, 35), "Review note")
        elif feature == "embedded":
            doc.embfile_add("note.txt", b"Review note")
        elif feature == "javascript":
            doc.xref_set_key(doc.pdf_catalog(), "Names", "<< /JavaScript << /Names [(empty) << /S /JavaScript /JS () >>] >> >>")
        elif feature == "open":
            doc.xref_set_key(doc.pdf_catalog(), "OpenAction", f"[{page.xref} 0 R /Fit]")
        elif feature == "Collection":
            doc.xref_set_key(doc.pdf_catalog(), feature, "<< /View /D >>")
        elif feature in {"RichMedia", "3D"}:
            doc.xref_set_key(page.xref, feature, "<< >>")
        else:
            doc.xref_set_key(page.xref, "AA", "<< /O << /S /Named /N /NextPage >> >>")
        data = doc.tobytes(use_objstms=1)

    report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
    assert report.metadata.checks.visual_exact_match is True
    assert report.metadata.checks.unverified_interactive_content
    assert report.metadata.incomplete
    assert report.verdict is Verdict.REVIEW_REQUIRED


def test_changed_nested_bookmark_destination_requires_review() -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        for clause in ("Payment", "Delivery"):
            doc.new_page(width=250, height=250).insert_text((10, 20), f"{clause} provisions remain unchanged.")
        doc.set_toc([[1, "Terms", 1], [2, "Payment", 1]])
        bookmark = doc.get_toc(simple=False)[1][3]["xref"]
        doc.xref_set_key(bookmark, "A", "null")
        doc.xref_set_key(bookmark, "Dest", f"[{doc.page_xref(0)} 0 R /Fit]")
        original = doc.tobytes(use_objstms=1)
        doc.xref_set_key(bookmark, "Dest", f"[{doc.page_xref(1)} 0 R /Fit]")
        modified = doc.tobytes()

    with pymupdf.open(stream=original) as before, pymupdf.open(stream=modified) as after:
        assert before.get_toc()[1][2] == 1
        assert after.get_toc()[1][2] == 2

    report = ComparisonService().compare_bytes(original, modified, ocr_mode="off", visual_dpi=72)
    checks = report.metadata.checks
    assert report.similarity.strict_exact_match and checks.visual_exact_match is True
    assert checks.link_inspection_complete
    assert any("/Outlines /Dest" in item for item in checks.unverified_interactive_content)
    assert report.verdict is Verdict.REVIEW_REQUIRED


def test_identical_pdf_with_bookmark_action_requires_review() -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        doc.new_page().insert_text((10, 20), "This contract contains a bookmark.")
        doc.set_toc([[1, "Contract", 1], [2, "Reference", 1]])
        bookmark = doc.get_toc(simple=False)[1][3]["xref"]
        doc.xref_set_key(bookmark, "A", "<< /S /URI /URI (https://example.org/reference) >>")
        data = doc.tobytes()

    report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
    assert any("/Outlines /A: URI" in item for item in report.metadata.checks.unverified_interactive_content)
    assert report.verdict is Verdict.REVIEW_REQUIRED


@pytest.mark.parametrize(
    ("key", "value", "warning"),
    [
        ("AP", "<< /N {form} 0 R >>", "/AP"),
        ("AP", "<< /R {form} 0 R >>", "/AP"),
        ("AP", "<< /D {form} 0 R >>", "/AP"),
        ("F", "1", "/F"),
        ("F", "2", "/F"),
        ("F", "36", "/F"),
        ("F", "256", "/F"),
        ("OC", "<< >>", "/OC"),
        (None, "", None),
        ("F", "4", None),
    ],
)
def test_link_appearance_and_visibility_require_review(key: str | None, value: str, warning: str | None) -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged.")
        page.insert_link({
            "kind": pymupdf.LINK_URI,
            "from": pymupdf.Rect(10, 30, 100, 50),
            "uri": "https://example.org/reference",
        })
        link = doc.reload_page(page).get_links()[0]["xref"]
        if key == "AP":
            form = doc.get_new_xref()
            doc.update_object(form, "<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] >>")
            doc.update_stream(form, b"q Q")
            value = value.format(form=form)
        if key is not None:
            doc.xref_set_key(link, key, value)
        data = doc.tobytes(use_objstms=1)

    report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
    checks = report.metadata.checks
    assert report.similarity.strict_exact_match and checks.visual_exact_match is True
    assert checks.link_inspection_complete
    if warning is None:
        assert checks.unverified_interactive_content == []
        assert report.verdict is Verdict.SAFE_EXACT_MATCH
    else:
        assert any(warning in item for item in checks.unverified_interactive_content)
        assert report.verdict is Verdict.REVIEW_REQUIRED


def test_default_off_optional_content_requires_review_with_exact_text_and_pixels() -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged.")
        original = doc.tobytes()
        layer = doc.add_ocg("Appendix", on=0)
        page.insert_text((10, 65), "Appendix shown when enabled.", oc=layer)
        modified = doc.tobytes(use_objstms=1)

    with pymupdf.open(stream=modified) as reopened:
        assert not reopened.get_ocgs()[layer]["on"]

    report = ComparisonService().compare_bytes(original, modified, ocr_mode="off", visual_dpi=72)
    assert report.similarity.strict_exact_match
    assert report.metadata.checks.visual_exact_match is True
    assert any("/OCProperties" in item for item in report.metadata.checks.unverified_interactive_content)
    assert any("chưa xác minh" in warning and "/OCProperties" in warning for warning in report.metadata.warnings)
    assert report.verdict is Verdict.REVIEW_REQUIRED


def test_stream_preflight_precedes_both_native_text_extractors(monkeypatch: pytest.MonkeyPatch) -> None:
    from pdf_checker import security

    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((15, 30), "Ordinary contract content")
        xref = page.get_contents()[0]
        doc.update_stream(xref, doc.xref_stream(xref) + b"% " + b"ordinary comment " * 1000)
        data = doc.tobytes(deflate=True)

    def forbid_text(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Native text extraction was called before stream validation.")

    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", 1024)
    monkeypatch.setattr(pymupdf.Page, "get_text", forbid_text)
    monkeypatch.setattr(pymupdf.Page, "get_texttrace", forbid_text)
    with pytest.raises(PdfSecurityError) as error:
        extract_document(data, "contract.pdf", ocr_mode="off")
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


@pytest.mark.parametrize(
    ("variant", "expected_fragment"),
    [
        ("image_alternates", "/Alternates"),
        ("default_for_printing", "/DefaultForPrinting"),
        ("form_ref", "/Ref"),
        ("image_opi", "/OPI"),
        ("form_opi", "/OPI"),
    ],
)
def test_alternate_printing_ref_and_opi_xobjects_require_review(
    variant: str, expected_fragment: str,
) -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged and long enough.")
        if variant in {"image_alternates", "image_opi"}:
            img_xref = doc.get_new_xref()
            extra = (
                f"/Alternates [ << /Image {img_xref} 0 R /DefaultForPrinting true >> ]"
                if variant == "image_alternates"
                else "/OPI << /1.3 << /F (highres.tif) >> >>"
            )
            doc.update_object(
                img_xref,
                f"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 {extra} >>",
            )
            doc.update_stream(img_xref, b"\xff")
        elif variant == "default_for_printing":
            alt_xref = doc.get_new_xref()
            doc.update_object(alt_xref, "<< /DefaultForPrinting true >>")
        else:
            form_xref = doc.get_new_xref()
            extra = (
                "/Ref << /F (external.pdf) /Page 0 >>"
                if variant == "form_ref"
                else "/OPI << /2.0 << /F (highres.eps) >> >>"
            )
            doc.update_object(
                form_xref,
                f"<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] {extra} >>",
            )
            doc.update_stream(form_xref, b"q Q")
        data = doc.tobytes(use_objstms=1)

    report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
    checks = report.metadata.checks
    assert checks.visual_exact_match is True
    assert checks.ocr_required is False
    assert any(expected_fragment in item for item in checks.unverified_interactive_content)
    assert report.metadata.incomplete
    assert report.verdict is Verdict.REVIEW_REQUIRED


def test_null_alternates_ref_and_opi_keys_do_not_trigger_review() -> None:
    from pdf_checker.models import Verdict
    from pdf_checker.service import ComparisonService

    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged and long enough.")
        img_xref = doc.get_new_xref()
        doc.update_object(
            img_xref,
            "<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 /Alternates null /OPI null >>",
        )
        doc.update_stream(img_xref, b"\xff")
        form_xref = doc.get_new_xref()
        doc.update_object(
            form_xref,
            "<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] /Ref null /OPI null >>",
        )
        doc.update_stream(form_xref, b"q Q")
        data = doc.tobytes(use_objstms=1)

    report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
    assert report.metadata.checks.unverified_interactive_content == []
    assert report.verdict is Verdict.SAFE_EXACT_MATCH
