"""Unit tests for digital PDF extraction, span metadata, and Tesseract OCR fallback."""

from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from collections.abc import Iterator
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
    configure_tesseract_runtime,
    extract_document,
    normalize_content_text,
    normalize_strict_text,
    resolve_tesseract_paths,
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

    def test_normalize_strict_text_composes_decomposed_vietnamese(self) -> None:
        # "được quy định tại Hợp đồng này" typed as decomposed Unicode (Unikey "tổ hợp").
        nfc = "được quy định tại Hợp đồng này"
        nfd = unicodedata.normalize("NFD", nfc)
        assert nfd != nfc
        assert normalize_strict_text(nfd) == nfc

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
            if sys.platform != "win32":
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
        # Unresolved named destination cannot be verified as a safe internal page link.
        doc.xref_set_key(bookmark, "Dest", "(unresolved_clause_target)")
        modified = doc.tobytes()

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


def _make_fake_tesseract_bundle(base_dir: Path, *, with_tessdata: bool = True) -> tuple[Path, Path]:
    """Create a fake Windows tesseract.exe (and optional tessdata dir) under base_dir."""
    base_dir.mkdir(parents=True, exist_ok=True)
    exe_path = base_dir / "tesseract.exe"
    exe_path.write_bytes(b"MZ")
    tessdata_dir = base_dir / "tessdata"
    if with_tessdata:
        tessdata_dir.mkdir(parents=True, exist_ok=True)
    return exe_path, tessdata_dir


class TestWindowsTesseractResolutionAndWindowlessOcr:
    @pytest.fixture(autouse=True)
    def _isolate_tesseract_runtime(self) -> Iterator[None]:
        original_tessdata = os.environ.get("TESSDATA_PREFIX")
        original_cmd = pytesseract.pytesseract.tesseract_cmd
        original_subprocess_args = pytesseract.pytesseract.subprocess_args
        original_patched_flag = extractor_module._SUBPROCESS_ARGS_PATCHED
        try:
            yield
        finally:
            if original_tessdata is None:
                os.environ.pop("TESSDATA_PREFIX", None)
            else:
                os.environ["TESSDATA_PREFIX"] = original_tessdata
            pytesseract.pytesseract.tesseract_cmd = original_cmd
            pytesseract.pytesseract.subprocess_args = original_subprocess_args
            extractor_module._SUBPROCESS_ARGS_PATCHED = original_patched_flag

    def test_resolve_tesseract_paths_priority_order(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exe_dir = tmp_path / "app"
        meipass_dir = tmp_path / "meipass"
        pf_dir = tmp_path / "Program Files"
        path_dir = tmp_path / "path_bin"

        exe_tess, exe_tessdata = _make_fake_tesseract_bundle(exe_dir / "tesseract")
        meipass_tess, meipass_tessdata = _make_fake_tesseract_bundle(meipass_dir / "tesseract")
        pf_tess, pf_tessdata = _make_fake_tesseract_bundle(pf_dir / "Tesseract-OCR")
        path_tess, path_tessdata = _make_fake_tesseract_bundle(path_dir)

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(exe_dir / "DoubleCheckPDF.exe"))
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
        monkeypatch.setenv("PROGRAMFILES", str(pf_dir))
        monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
        monkeypatch.setenv("PATH", str(path_dir))
        monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path / "stale_tessdata"))

        # Priority 1: <exe_dir>/tesseract/tesseract.exe beats all others and returns bundled tessdata
        # even when host TESSDATA_PREFIX is already populated.
        assert resolve_tesseract_paths() == (str(exe_tess), exe_tessdata)

        # Priority 2: <_MEIPASS>/tesseract/tesseract.exe when <exe_dir> bundle is absent.
        exe_tess.unlink()
        assert resolve_tesseract_paths() == (str(meipass_tess), meipass_tessdata)

        # Priority 3: Program Files when bundled candidates are absent; respects non-empty TESSDATA_PREFIX.
        meipass_tess.unlink()
        assert resolve_tesseract_paths() == (str(pf_tess), None)
        monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
        assert resolve_tesseract_paths() == (str(pf_tess), pf_tessdata)

        # Priority 4: PATH lookup when Program Files is absent.
        pf_tess.unlink()
        assert resolve_tesseract_paths() == (str(path_tess), path_tessdata)
        monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path / "custom_tessdata"))
        assert resolve_tesseract_paths() == (str(path_tess), None)

    def test_resolve_tesseract_paths_never_searches_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cwd_dir = tmp_path / "untrusted_cwd"
        _make_fake_tesseract_bundle(cwd_dir)
        _make_fake_tesseract_bundle(cwd_dir / "tesseract")

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.delenv("PROGRAMFILES", raising=False)
        monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
        # Include empty and relative PATH segments that would otherwise match CWD.
        monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "tesseract", "./"]))

        assert resolve_tesseract_paths(program_files_dirs=[]) == (None, None)

        # Even when frozen in a separate install directory without bundled tesseract, CWD is ignored.
        install_dir = tmp_path / "install_dir"
        install_dir.mkdir()
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(install_dir / "DoubleCheckPDF.exe"))
        assert resolve_tesseract_paths(program_files_dirs=[]) == (None, None)

    def test_resolve_tesseract_paths_non_windows_uses_which_only(self) -> None:
        calls: list[str] = []

        def _fake_which(cmd: str) -> str | None:
            calls.append(cmd)
            return "/usr/local/bin/tesseract"

        assert resolve_tesseract_paths(platform="darwin", which_fn=_fake_which) == (
            "/usr/local/bin/tesseract",
            None,
        )
        assert calls == ["tesseract"]

    def test_configure_runtime_sets_bundled_paths_and_overrides_stale_tessdata(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exe_dir = tmp_path / "bundle_app"
        bundled_exe, bundled_tessdata = _make_fake_tesseract_bundle(exe_dir / "tesseract")

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(exe_dir / "DoubleCheckPDF.exe"))
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", pytesseract.pytesseract.subprocess_args)
        monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path / "stale_host_tessdata"))

        first = configure_tesseract_runtime()
        second = configure_tesseract_runtime()

        assert first == (str(bundled_exe), bundled_tessdata)
        assert second == (str(bundled_exe), bundled_tessdata)
        assert pytesseract.pytesseract.tesseract_cmd == str(bundled_exe)
        assert os.environ["TESSDATA_PREFIX"] == str(bundled_tessdata)

    def test_configure_runtime_respects_explicit_caller_tesseract_cmd_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exe_dir = tmp_path / "bundle_app"
        _make_fake_tesseract_bundle(exe_dir / "tesseract")
        custom_cmd = str(tmp_path / "custom" / "tesseract.exe")
        custom_tessdata = str(tmp_path / "custom" / "tessdata")

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(exe_dir / "DoubleCheckPDF.exe"))
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", custom_cmd)
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", pytesseract.pytesseract.subprocess_args)
        monkeypatch.setenv("TESSDATA_PREFIX", custom_tessdata)

        assert configure_tesseract_runtime() == (custom_cmd, None)
        assert pytesseract.pytesseract.tesseract_cmd == custom_cmd
        assert os.environ["TESSDATA_PREFIX"] == custom_tessdata

    def test_configure_runtime_fallback_tessdata_sets_when_empty_and_preserves_existing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pf_dir = tmp_path / "Program Files"
        pf_exe, pf_tessdata = _make_fake_tesseract_bundle(pf_dir / "Tesseract-OCR")

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.setenv("PROGRAMFILES", str(pf_dir))
        monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", pytesseract.pytesseract.subprocess_args)

        # Empty TESSDATA_PREFIX gets populated from Program Files tessdata.
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setenv("TESSDATA_PREFIX", "")
        assert configure_tesseract_runtime() == (str(pf_exe), pf_tessdata)
        assert pytesseract.pytesseract.tesseract_cmd == str(pf_exe)
        assert os.environ["TESSDATA_PREFIX"] == str(pf_tessdata)

        # Explicit non-empty TESSDATA_PREFIX is preserved for non-bundled installs.
        existing_tessdata = str(tmp_path / "user_tessdata")
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setenv("TESSDATA_PREFIX", existing_tessdata)
        assert configure_tesseract_runtime() == (str(pf_exe), None)
        assert os.environ["TESSDATA_PREFIX"] == existing_tessdata

    def test_configure_runtime_wraps_subprocess_args_with_create_no_window_idempotently(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        create_no_window = 0x08000000
        base_calls = 0

        def _fake_subprocess_args(include_stdout: bool = True) -> dict[str, Any]:
            nonlocal base_calls
            base_calls += 1
            return {"stdout": subprocess.PIPE if include_stdout else subprocess.DEVNULL, "creationflags": 0x10}

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", create_no_window, raising=False)
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", _fake_subprocess_args)
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.setenv("PATH", "")

        configure_tesseract_runtime(program_files_dirs=[])
        wrapped_once = pytesseract.pytesseract.subprocess_args
        configure_tesseract_runtime(program_files_dirs=[])
        assert pytesseract.pytesseract.subprocess_args is wrapped_once

        args = pytesseract.pytesseract.subprocess_args(include_stdout=False)
        assert args["stdout"] == subprocess.DEVNULL
        assert args["creationflags"] == (0x10 | create_no_window)
        assert base_calls == 1

        # When running on non-Windows, wrapper remains inert and preserves original kwargs.
        monkeypatch.setattr(sys, "platform", "darwin")
        darwin_args = pytesseract.pytesseract.subprocess_args(include_stdout=True)
        assert darwin_args == {"stdout": subprocess.PIPE, "creationflags": 0x10}

    def test_check_tesseract_availability_uses_create_no_window_on_win32(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        create_no_window = 0x08000000
        exe_dir = tmp_path / "win_app"
        bundled_exe, bundled_tessdata = _make_fake_tesseract_bundle(exe_dir / "tesseract")

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(exe_dir / "DoubleCheckPDF.exe"))
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", create_no_window, raising=False)
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", pytesseract.pytesseract.subprocess_args)
        monkeypatch.delenv("TESSDATA_PREFIX", raising=False)

        captured: dict[str, Any] = {}

        def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='List of available languages in "tessdata" (2):\r\nvie\r\neng\r\neng\r\n',
            )

        monkeypatch.setattr(subprocess, "run", _fake_run)

        available, langs = check_tesseract_availability()
        assert available is True
        assert langs == ["eng", "vie"]
        assert captured["cmd"] == [str(bundled_exe), "--list-langs"]
        assert captured["kwargs"]["creationflags"] == create_no_window
        assert captured["kwargs"]["timeout"] == 10
        assert os.environ["TESSDATA_PREFIX"] == str(bundled_tessdata)

        # Non-zero exit outside (0, 1) and subprocess errors degrade cleanly to (False, []).
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 2, stdout=""),
        )
        assert check_tesseract_availability() == (False, [])

        def _raise_timeout(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

        monkeypatch.setattr(subprocess, "run", _raise_timeout)
        assert check_tesseract_availability() == (False, [])

    def test_check_tesseract_availability_preserves_monkeypatched_get_languages_on_win32(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", pytesseract.pytesseract.subprocess_args)

        def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("subprocess.run must not be called when get_languages is monkeypatched")

        monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
        monkeypatch.setattr(pytesseract, "get_languages", lambda config="": ["vie", "eng"])
        assert check_tesseract_availability() == (True, ["eng", "vie"])

        monkeypatch.setattr(pytesseract, "get_languages", extractor_module._ORIGINAL_GET_LANGUAGES)
        monkeypatch.setattr(pytesseract.pytesseract, "get_languages", lambda config="": ["eng"])
        assert check_tesseract_availability() == (True, ["eng"])

    def test_run_page_ocr_configures_bundled_runtime_before_tesseract_execution(
        self,
        tmp_path: Path,
        pdf_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        create_no_window = 0x08000000
        exe_dir = tmp_path / "worker_app"
        bundled_exe, bundled_tessdata = _make_fake_tesseract_bundle(exe_dir / "tesseract")

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(exe_dir / "pdfcheck.exe"))
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", create_no_window, raising=False)
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setattr(pytesseract.pytesseract, "subprocess_args", pytesseract.pytesseract.subprocess_args)
        monkeypatch.delenv("TESSDATA_PREFIX", raising=False)

        observed: dict[str, Any] = {}

        def _fake_run_tesseract(*, output_filename_base: str, **kwargs: Any) -> None:
            observed["tesseract_cmd"] = pytesseract.pytesseract.tesseract_cmd
            observed["tessdata_prefix"] = os.environ.get("TESSDATA_PREFIX")
            observed["subprocess_args"] = pytesseract.pytesseract.subprocess_args()
            Path(output_filename_base).with_suffix(".txt").write_text("OCR OK", encoding="utf-8")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fake_run_tesseract)

        pdf_bytes = pdf_factory.digital(["Short text"])
        doc = extract_document(pdf_bytes, filename="win_ocr.pdf", ocr_mode=OcrMode.FORCE)

        assert doc.pages[0].extraction_method == ExtractionMethod.OCR
        assert doc.pages[0].raw_text == "OCR OK"
        assert observed["tesseract_cmd"] == str(bundled_exe)
        assert observed["tessdata_prefix"] == str(bundled_tessdata)
        assert observed["subprocess_args"]["creationflags"] & create_no_window

    def test_win32_unresolved_tesseract_fails_closed_even_with_cwd_binary(
        self,
        tmp_path: Path,
        pdf_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cwd_dir = tmp_path / "planted_cwd"
        _make_fake_tesseract_bundle(cwd_dir)
        _make_fake_tesseract_bundle(cwd_dir / "tesseract")

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.delenv("PROGRAMFILES", raising=False)
        monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
        monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "./"]))
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setattr(extractor_module, "_resolve_program_files_dirs", lambda dirs: [])

        def _forbid(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Must fail closed and never execute subprocess or pytesseract with bare/CWD binary")

        monkeypatch.setattr(subprocess, "run", _forbid)
        monkeypatch.setattr(subprocess, "Popen", _forbid)
        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _forbid)
        monkeypatch.setattr(pytesseract, "image_to_string", _forbid)

        assert configure_tesseract_runtime() == (None, None)
        assert check_tesseract_availability() == (False, [])

        with pymupdf.open() as pdf:
            page = pdf.new_page()
            with pytest.raises(pytesseract.TesseractNotFoundError):
                extractor_module._run_page_ocr(page, ocr_lang="vie+eng", ocr_dpi=150)

        pdf_bytes = pdf_factory.digital(["Digital fallback contract text"])
        doc = extract_document(pdf_bytes, filename="planted.pdf", ocr_mode=OcrMode.FORCE)
        assert doc.pages[0].extraction_method == ExtractionMethod.DIGITAL
        assert doc.pages[0].ocr_status == "failed"
        assert any("not found" in warning.lower() for warning in doc.warnings)

    @pytest.mark.parametrize(
        "unsafe_cmd",
        [
            "tesseract",
            "tesseract.exe",
            "./tesseract.exe",
            r".\tesseract.exe",
            r"tesseract\tesseract.exe",
            r"\tesseract.exe",
            r"C:tesseract.exe",
        ],
    )
    def test_win32_relative_or_bare_tesseract_cmd_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        unsafe_cmd: str,
    ) -> None:
        cwd_dir = tmp_path / "relative_cwd"
        _make_fake_tesseract_bundle(cwd_dir)
        _make_fake_tesseract_bundle(cwd_dir / "tesseract")

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.delenv("PROGRAMFILES", raising=False)
        monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", unsafe_cmd)
        monkeypatch.setattr(extractor_module, "_resolve_program_files_dirs", lambda dirs: [])

        def _forbid(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"Unsafe relative/bare command {unsafe_cmd!r} must never execute")

        monkeypatch.setattr(subprocess, "run", _forbid)
        monkeypatch.setattr(subprocess, "Popen", _forbid)
        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _forbid)
        monkeypatch.setattr(pytesseract, "image_to_string", _forbid)

        assert configure_tesseract_runtime() == (None, None)
        assert check_tesseract_availability() == (False, [])

        with pymupdf.open() as pdf:
            page = pdf.new_page()
            with pytest.raises(pytesseract.TesseractNotFoundError):
                extractor_module._run_page_ocr(page, ocr_lang="eng", ocr_dpi=150)

    def test_win32_explicit_absolute_tesseract_cmd_override_still_executes(
        self,
        tmp_path: Path,
        pdf_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        create_no_window = 0x08000000
        custom_exe = str(tmp_path / "custom_install" / "tesseract.exe")

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        monkeypatch.delenv("PROGRAMFILES", raising=False)
        monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", create_no_window, raising=False)
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", custom_exe)
        monkeypatch.setattr(extractor_module, "_resolve_program_files_dirs", lambda dirs: [])

        captured_cmd: list[str] = []

        def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="eng\nvie\n")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        assert check_tesseract_availability() == (True, ["eng", "vie"])
        assert captured_cmd == [custom_exe, "--list-langs"]

        ocr_cmds: list[str] = []

        def _fake_run_tesseract(*, output_filename_base: str, **kwargs: Any) -> None:
            ocr_cmds.append(pytesseract.pytesseract.tesseract_cmd)
            Path(output_filename_base).with_suffix(".txt").write_text("Custom EXE OCR", encoding="utf-8")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fake_run_tesseract)
        doc = extract_document(pdf_factory.digital(["Short"]), filename="custom.pdf", ocr_mode=OcrMode.FORCE)
        assert doc.pages[0].extraction_method == ExtractionMethod.OCR
        assert doc.pages[0].raw_text == "Custom EXE OCR"
        assert ocr_cmds == [custom_exe]


class TestRealWorldContractExtractionFixes:
    """Regression tests covering BUG-H1, BUG-H2, BUG-M1, BUG-M4, and BUG-L2."""

    def test_bordered_table_reads_row_by_row_and_cell_by_cell(self) -> None:
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 70.0), "2.1. Tong gia tri hop dong", fontname="helv", fontsize=11.0)

            # Draw a 3x4 bordered grid table with multi-line and vertically offset cells.
            col_xs = [50.0, 110.0, 290.0, 410.0, 540.0]
            row_ys = [90.0, 140.0, 210.0, 245.0]
            for y in row_ys:
                page.draw_line((col_xs[0], y), (col_xs[-1], y), color=(0, 0, 0), width=1.0)
            for x in col_xs:
                page.draw_line((x, row_ys[0]), (x, row_ys[-1]), color=(0, 0, 0), width=1.0)

            # Row 0: right headers placed slightly higher in Y than left headers (triggers sort=True inversion).
            page.insert_text((60.0, 120.0), "Stt", fontname="helv", fontsize=10.0)
            page.insert_text((120.0, 120.0), "Noi dung", fontname="helv", fontsize=10.0)
            page.insert_text((300.0, 108.0), "Don gia", fontname="helv", fontsize=10.0)
            page.insert_text((300.0, 124.0), "(VND)", fontname="helv", fontsize=10.0)
            page.insert_text((420.0, 108.0), "Thanh tien", fontname="helv", fontsize=10.0)
            page.insert_text((420.0, 124.0), "(VND)", fontname="helv", fontsize=10.0)

            # Row 1: right amount placed slightly higher than left item code/description.
            page.insert_text((60.0, 175.0), "01", fontname="helv", fontsize=10.0)
            page.insert_text((120.0, 168.0), "Goi Dich vu Tham quan", fontname="helv", fontsize=10.0)
            page.insert_text((120.0, 184.0), "& Su kien", fontname="helv", fontsize=10.0)
            page.insert_text((300.0, 162.0), "172.113.984", fontname="helv", fontsize=10.0)
            page.insert_text((420.0, 162.0), "172.113.984", fontname="helv", fontsize=10.0)

            # Row 2: summary row.
            page.insert_text((60.0, 232.0), "Tong cong", fontname="helv", fontsize=10.0)
            page.insert_text((420.0, 232.0), "172.113.984", fontname="helv", fontsize=10.0)

            page.insert_text((50.0, 280.0), "Ghi chu sau bang.", fontname="helv", fontsize=10.0)
            data = pdf.tobytes()

        extracted = extract_document(data, filename="table_order.pdf", ocr_mode=OcrMode.OFF)
        norm = extracted.pages[0].normalized_text

        expected_sequence = [
            "2.1. Tong gia tri hop dong",
            "Stt",
            "Noi dung",
            "Don gia (VND)",
            "Thanh tien (VND)",
            "01",
            "Goi Dich vu Tham quan & Su kien",
            "172.113.984",
            "Tong cong",
            "Ghi chu sau bang.",
        ]
        cursor = -1
        for token in expected_sequence:
            pos = norm.find(token, cursor + 1)
            assert pos > cursor, f"Expected {token!r} after index {cursor} in {norm!r}"
            cursor = pos
        assert len(extracted.pages[0].spans) >= 12

    def test_two_column_signature_block_reads_left_column_before_right_column(self) -> None:
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            page.insert_text(
                (70.0, 120.0),
                "DE LAM BANG CHUNG, Cac Ben cung nhau ky ket Hop dong nay theo thoa thuan.",
                fontname="helv",
                fontsize=11.0,
            )
            # Left signature column (Party A + Foxit-style digital signature block).
            page.insert_text((110.0, 180.0), "DAI DIEN BEN A", fontname="helv", fontsize=11.0)
            page.insert_text((110.0, 210.0), "Digitally signed by CONG TY A", fontname="helv", fontsize=8.0)
            page.insert_text((110.0, 225.0), "Foxit PDF Reader Version: 11.1.0", fontname="helv", fontsize=8.0)
            page.insert_text((110.0, 265.0), "Ong/ TRAN TRI QUOC", fontname="helv", fontsize=11.0)

            # Right signature column (Party B) across a clear central gutter.
            page.insert_text((370.0, 180.0), "DAI DIEN BEN B", fontname="helv", fontsize=11.0)
            page.insert_text((370.0, 265.0), "Ong/ NGUYEN HUU KHOA", fontname="helv", fontsize=11.0)
            data = pdf.tobytes()

        extracted = extract_document(data, filename="signatures.pdf", ocr_mode=OcrMode.OFF)
        norm = extracted.pages[0].normalized_text

        idx_a = norm.index("DAI DIEN BEN A")
        idx_sig = norm.index("Digitally signed by CONG TY A")
        idx_quoc = norm.index("Ong/ TRAN TRI QUOC")
        idx_b = norm.index("DAI DIEN BEN B")
        idx_khoa = norm.index("Ong/ NGUYEN HUU KHOA")
        assert idx_a < idx_sig < idx_quoc < idx_b < idx_khoa

    def test_static_signature_acroform_and_internal_outlines_allow_safe_exact_match(self) -> None:
        from pdf_checker.models import Verdict
        from pdf_checker.service import ComparisonService

        with pymupdf.open() as doc:
            p1 = doc.new_page(width=300, height=300)
            p1.insert_text((15, 30), "Hop dong ky so chuan trang 1 khong thay doi.")
            p2 = doc.new_page(width=300, height=300)
            p2.insert_text((15, 30), "Hop dong ky so chuan trang 2 khong thay doi.")

            # Add static internal bookmarks using both /Dest and /A << /S /GoTo >>.
            doc.set_toc([[1, "Dieu 1", 1], [1, "Dieu 2", 2]])
            p1_xref = doc.page_xref(0)
            p2_xref = doc.page_xref(1)
            toc = doc.get_toc(simple=False)
            bm1 = toc[0][3]["xref"]
            bm2 = toc[1][3]["xref"]
            doc.xref_set_key(bm1, "A", "null")
            doc.xref_set_key(bm1, "Dest", f"[{p1_xref} 0 R /XYZ 15 270 0]")
            doc.xref_set_key(bm2, "Dest", "null")
            doc.xref_set_key(bm2, "A", f"<< /S /GoTo /D [{p2_xref} 0 R /Fit] >>")

            # Add a standard static digital signature widget (/FT /Sig) + /AcroForm.
            appearance = doc.get_new_xref()
            doc.update_object(appearance, "<< /Type /XObject /Subtype /Form /BBox [0 0 125 60] >>")
            doc.update_stream(appearance, b"q Q")
            sig_xref = doc.get_new_xref()
            doc.update_object(
                sig_xref,
                f"<< /Type /Annot /Subtype /Widget /FT /Sig /T (Signature_0) "
                f"/Rect [15 200 140 260] /F 132 /P {p2_xref} 0 R /AP << /N {appearance} 0 R >> >>",
            )
            doc.xref_set_key(p2_xref, "Annots", f"[{sig_xref} 0 R]")
            acro_xref = doc.get_new_xref()
            doc.update_object(acro_xref, f"<< /SigFlags 3 /Fields [{sig_xref} 0 R] >>")
            doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"{acro_xref} 0 R")
            data = doc.tobytes()

        extracted = extract_document(data, filename="signed_static.pdf", ocr_mode=OcrMode.OFF)
        assert extracted.interactive_content == []
        assert extracted.link_inspection_complete is True

        report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
        assert report.metadata.checks.unverified_interactive_content == []
        assert report.metadata.incomplete is False
        assert report.verdict is Verdict.SAFE_EXACT_MATCH

    @pytest.mark.parametrize(("appearance_dict", "extra"), [
        ("", "/F 4"),
        ("/AP << /N << >> >>", "/F 4"),
        ("/AP << /N << /On {stream} 0 R >> >>", "/F 4"),
        ("/AP << /N {stream} 0 R /D {stream} 0 R >>", "/F 4"),
        ("/AP << /N {stream} 0 R /R {stream} 0 R >>", "/F 4"),
        ("/AP << /N {stream} 0 R /Other {stream} 0 R >>", "/F 4"),
        ("/AP << /N {stream} 0 R >>", "/F 4 /AS /On"),
        ("/AP << /N {stream} 0 R >>", "/F 4 /AS null"),
        ("/AP << /N {stream} 0 R >>", ""),
        ("/AP << /N {stream} 0 R >>", "/F 0"),
        ("/AP << /N {stream} 0 R >>", "/F (4)"),
        ("/AP << /N {stream} 0 R >>", "/F 5"),
        ("/AP << /N {stream} 0 R >>", "/F 6"),
        ("/AP << /N {stream} 0 R >>", "/F 36"),
        ("/AP << /N {stream} 0 R >>", "/F 260"),
    ], ids=[
        "missing-ap", "non-stream-n", "n-state-dict", "down-appearance", "rollover-appearance", "extra-ap-key",
        "appearance-state", "null-appearance-state", "missing-flags", "no-print", "non-integer-flags",
        "invisible", "hidden", "no-view", "toggle-no-view",
    ])
    def test_signature_widget_without_static_print_appearance_requires_review(
        self, appearance_dict: str, extra: str,
    ) -> None:
        from pdf_checker.models import Verdict
        from pdf_checker.service import ComparisonService

        with pymupdf.open() as doc:
            page = doc.new_page(width=300, height=300)
            page.insert_text((15, 30), "Hop dong co chu ky so.")
            appearance = doc.get_new_xref()
            doc.update_object(appearance, "<< /Type /XObject /Subtype /Form /BBox [0 0 125 60] >>")
            doc.update_stream(appearance, b"q Q")
            signature = doc.get_new_xref()
            doc.update_object(
                signature,
                f"<< /Type /Annot /Subtype /Widget /FT /Sig /T (Signature_0) "
                f"/Rect [15 200 140 260] /P {page.xref} 0 R {appearance_dict.format(stream=appearance)} {extra} >>",
            )
            doc.xref_set_key(page.xref, "Annots", f"[{signature} 0 R]")
            doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"<< /Fields [{signature} 0 R] >>")
            data = doc.tobytes()

        extracted = extract_document(data, ocr_mode="off")
        assert extracted.link_inspection_complete
        assert "Form widgets" in extracted.interactive_content
        report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
        assert report.verdict is Verdict.REVIEW_REQUIRED

    @pytest.mark.parametrize(
        "variant",
        ["sig_with_aa", "sig_with_action", "acroform_xfa", "acroform_text_field"],
    )
    def test_signature_widget_with_action_or_xfa_still_requires_review(self, variant: str) -> None:
        from pdf_checker.models import Verdict
        from pdf_checker.service import ComparisonService

        with pymupdf.open() as doc:
            page = doc.new_page(width=300, height=300)
            page.insert_text((15, 30), "Hop dong chua form/chu ky tuong tac nguy hiem.")
            sig_xref = doc.get_new_xref()
            if variant == "sig_with_aa":
                extra = "/AA << /E << /S /Named /N /NextPage >> >>"
                ft = "/Sig"
            elif variant == "sig_with_action":
                extra = "/A << /S /URI /URI (https://example.org/sign) >>"
                ft = "/Sig"
            elif variant == "acroform_text_field":
                extra = ""
                ft = "/Tx"
            else:
                extra = ""
                ft = "/Sig"

            appearance = doc.get_new_xref()
            doc.update_object(appearance, "<< /Type /XObject /Subtype /Form /BBox [0 0 125 60] >>")
            doc.update_stream(appearance, b"q Q")
            doc.update_object(
                sig_xref,
                f"<< /Type /Annot /Subtype /Widget /FT {ft} /T (Field_0) "
                f"/Rect [15 200 140 260] /F 4 /P {page.xref} 0 R /AP << /N {appearance} 0 R >> {extra} >>",
            )
            doc.xref_set_key(page.xref, "Annots", f"[{sig_xref} 0 R]")
            acro_xref = doc.get_new_xref()
            xfa_entry = "/XFA (<?xml version='1.0'?>)" if variant == "acroform_xfa" else ""
            doc.update_object(acro_xref, f"<< /Fields [{sig_xref} 0 R] {xfa_entry} >>")
            doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"{acro_xref} 0 R")
            data = doc.tobytes()

        report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
        assert report.metadata.checks.unverified_interactive_content
        assert report.verdict is Verdict.REVIEW_REQUIRED

    @pytest.mark.parametrize(
        ("action_kind", "action_dict"),
        [
            ("URI", "<< /S /URI /URI (https://example.org/out) >>"),
            ("Launch", "<< /S /Launch /F (calc.exe) >>"),
            ("GoToR", "<< /S /GoToR /F (other.pdf) /D [0 /Fit] >>"),
            ("Named", "<< /S /Named /N /NextPage >>"),
            ("JavaScript", "<< /S /JavaScript /JS (app.alert('hi')) >>"),
        ],
    )
    def test_outline_dangerous_actions_still_require_review(
        self,
        action_kind: str,
        action_dict: str,
    ) -> None:
        from pdf_checker.models import Verdict
        from pdf_checker.service import ComparisonService

        with pymupdf.open() as doc:
            doc.new_page(width=250, height=250).insert_text((10, 20), "Bookmark action test contract text.")
            doc.set_toc([[1, "Section", 1]])
            bm_xref = doc.get_toc(simple=False)[0][3]["xref"]
            doc.xref_set_key(bm_xref, "Dest", "null")
            doc.xref_set_key(bm_xref, "A", action_dict)
            data = doc.tobytes()

        report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
        assert any(
            f"/Outlines /A: {action_kind}" in item
            for item in report.metadata.checks.unverified_interactive_content
        )
        assert report.verdict is Verdict.REVIEW_REQUIRED

    def test_hybrid_page_auto_ocr_supplements_large_embedded_image_text(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import io
        from PIL import ImageDraw

        # Build an opaque RGB image (>= 200x80) placed outside the digital text region.
        img = Image.new("RGB", (600, 160), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.text((20, 40), "Section II. Claim procedure: submit original invoice", fill=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            page.insert_text(
                (50.0, 80.0),
                "Dieu 1. Noi dung hop dong chinh du 30 ky tu so de khong bi OCR toan trang.",
                fontname="helv",
                fontsize=11.0,
            )
            page.insert_image(pymupdf.Rect(50.0, 220.0, 450.0, 330.0), stream=buf.getvalue())
            data = pdf.tobytes()

        ocr_calls = 0

        def _fake_region_ocr(*, output_filename_base: str, **kwargs: Any) -> None:
            nonlocal ocr_calls
            ocr_calls += 1
            Path(output_filename_base).with_suffix(".txt").write_text(
                "II. Thu tuc yeu cau boi thuong: nop hoa don goc trong 15 ngay.",
                encoding="utf-8",
            )

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fake_region_ocr)

        doc_auto = extract_document(data, filename="hybrid.pdf", ocr_mode=OcrMode.AUTO)
        assert ocr_calls == 1
        page_auto = doc_auto.pages[0]
        assert page_auto.extraction_method == ExtractionMethod.DIGITAL
        assert "Dieu 1. Noi dung hop dong chinh" in page_auto.raw_text
        assert "Thu tuc yeu cau boi thuong" in page_auto.raw_text
        assert any("hybrid page supplemented with OCR" in w for w in page_auto.warnings)

        # In OFF mode, OCR is not called and a transparent warning is recorded.
        ocr_calls = 0
        doc_off = extract_document(data, filename="hybrid.pdf", ocr_mode=OcrMode.OFF)
        assert ocr_calls == 0
        assert "Thu tuc yeu cau boi thuong" not in doc_off.pages[0].raw_text
        assert any("not OCR'd because OCR is disabled" in w for w in doc_off.pages[0].warnings)

        # Respects max_ocr_pages=0 limit with warning.
        ocr_calls = 0
        doc_limited = extract_document(
            data,
            filename="hybrid.pdf",
            ocr_mode=OcrMode.AUTO,
            max_ocr_pages=0,
        )
        assert ocr_calls == 0
        assert any("MAX_OCR_PAGES (0)" in w for w in doc_limited.pages[0].warnings)

    def test_hybrid_page_ignores_short_stamp_noise_from_opaque_image(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import io
        from PIL import ImageDraw

        # Opaque RGB stamp image with no substantial legal text (< 15 meaningful chars).
        stamp = Image.new("RGB", (260, 120), (255, 255, 255))
        draw = ImageDraw.Draw(stamp)
        draw.rectangle((10, 10, 250, 110), outline=(200, 20, 20), width=4)
        buf = io.BytesIO()
        stamp.save(buf, format="PNG")

        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            page.insert_text(
                (50.0, 80.0),
                "Dieu 1. Noi dung hop dong chinh du 30 ky tu so va co con dau do o duoi.",
                fontname="helv",
                fontsize=11.0,
            )
            page.insert_image(pymupdf.Rect(340.0, 620.0, 520.0, 700.0), stream=buf.getvalue())
            data = pdf.tobytes()

        def _fake_noisy_ocr(*, output_filename_base: str, **kwargs: Any) -> None:
            Path(output_filename_base).with_suffix(".txt").write_text("DA KY\n® =/", encoding="utf-8")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _fake_noisy_ocr)

        doc = extract_document(data, filename="opaque_stamp.pdf", ocr_mode=OcrMode.AUTO)
        assert "DA KY" not in doc.pages[0].raw_text
        assert not any("supplemented with OCR" in w for w in doc.pages[0].warnings)

    def test_pdf_link_description_formats_clean_targets_without_raw_tuples(self) -> None:
        with pymupdf.open() as doc:
            page = doc.new_page(width=400, height=400)
            page.insert_text((20, 30), "Contract page with multiple link types.")
            page.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(20, 40, 180, 60),
                    "uri": "mailto:minh.anh@datvietevent.com",
                }
            )
            page.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(20, 70, 180, 90),
                    "uri": "https://example.org/contract-terms",
                }
            )
            page.insert_link(
                {
                    "kind": pymupdf.LINK_GOTO,
                    "from": pymupdf.Rect(20, 100, 180, 120),
                    "page": 0,
                    "to": pymupdf.Point(20, 30),
                }
            )
            page.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(20, 130, 180, 150),
                    "uri": "https://placeholder.local/launch",
                }
            )
            page.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(20, 160, 180, 180),
                    "uri": "https://placeholder.local/gotor",
                }
            )
            page.insert_link(
                {
                    "kind": pymupdf.LINK_URI,
                    "from": pymupdf.Rect(20, 190, 180, 210),
                    "uri": "https://placeholder.local/named",
                }
            )
            raw = doc.tobytes()

        with pymupdf.open(stream=raw) as linked:
            links = linked[0].get_links()
            linked.xref_set_key(links[3]["xref"], "A", "<< /S /Launch /F (appendix.pdf) >>")
            linked.xref_set_key(links[4]["xref"], "A", "<< /S /GoToR /F (pricing.pdf) /D [0 /Fit] >>")
            linked.xref_set_key(links[5]["xref"], "A", "<< /S /Named /N /NextPage >>")
            data = linked.tobytes()

        extracted = extract_document(data, filename="clean_links.pdf", ocr_mode=OcrMode.OFF)
        descs = [link.description for link in extracted.pages[0].links]
        assert descs[0] == "URI mailto:minh.anh@datvietevent.com"
        assert descs[1] == "URI https://example.org/contract-terms"
        assert descs[2].startswith("GoTo page 1")
        assert descs[3] == "Launch appendix.pdf"
        assert descs[4] == "GoToR pricing.pdf (page 1 (Fit))"
        assert descs[5] == "Named /NextPage"
        assert all("('null'" not in d and "[('S'" not in d for d in descs)

    def test_remerges_pdf24_split_vietnamese_diacritic_spans(self) -> None:
        # Reproduce exact PDF24/Excel fallback-font Vietnamese span splitting on the same baseline.
        lines = [
            extractor_module._ExtractedLine(
                text="ĐẤT VI T",
                bbox=(100.0, 56.2, 160.0, 64.3),
                origin_y=62.8,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("ĐẤT VI", (100.0, 56.2, 145.0, 64.3), 62.8, 6.1, "PDF24", 0),
                    extractor_module._SpanFragment(" ", (145.0, 56.2, 149.0, 64.3), 62.8, 6.1, "PDF24", 0),
                    extractor_module._SpanFragment("T", (149.0, 56.2, 160.0, 64.3), 62.8, 6.1, "PDF24", 0),
                ],
                order_index=0,
            ),
            extractor_module._ExtractedLine(
                text="Ệ",
                bbox=(145.0, 56.3, 149.0, 64.6),
                origin_y=62.8,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("Ệ", (145.0, 56.3, 149.0, 64.6), 62.8, 6.1, "Noto", 1),
                ],
                order_index=1,
            ),
            extractor_module._ExtractedLine(
                text="Công ty C phần",
                bbox=(100.0, 76.2, 170.0, 84.3),
                origin_y=82.8,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("Công ty C phần", (100.0, 76.2, 170.0, 84.3), 82.8, 6.1, "PDF24", 2),
                ],
                order_index=2,
            ),
            extractor_module._ExtractedLine(
                text="ổ",
                bbox=(145.0, 76.3, 149.0, 84.6),
                origin_y=82.8,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("ổ", (145.0, 76.3, 149.0, 84.6), 82.8, 6.1, "Noto", 3),
                ],
                order_index=3,
            ),
            extractor_module._ExtractedLine(
                text="Đ",
                bbox=(288.7, 173.5, 293.1, 181.6),
                origin_y=180.1,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("Đ", (288.7, 173.5, 293.1, 181.6), 180.1, 6.1, "PDF24", 4),
                ],
                order_index=4,
            ),
            extractor_module._ExtractedLine(
                text="N V",
                bbox=(298.1, 173.5, 308.7, 181.6),
                origin_y=180.1,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("N V", (298.1, 173.5, 308.7, 181.6), 180.1, 6.1, "PDF24", 5),
                ],
                order_index=5,
            ),
            extractor_module._ExtractedLine(
                text="Ơ",
                bbox=(293.2, 173.5, 298.2, 181.8),
                origin_y=180.1,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("Ơ", (293.2, 173.5, 298.2, 181.8), 180.1, 6.1, "Noto", 6),
                ],
                order_index=6,
            ),
            extractor_module._ExtractedLine(
                text="Ị",
                bbox=(308.7, 173.5, 311.1, 181.8),
                origin_y=180.1,
                size=6.1,
                fragments=[
                    extractor_module._SpanFragment("Ị", (308.7, 173.5, 311.1, 181.8), 180.1, 6.1, "Noto", 7),
                ],
                order_index=7,
            ),
        ]

        healed = extractor_module._remerge_split_vietnamese_lines(lines)
        healed_texts = [line.text for line in healed]
        assert healed_texts == ["ĐẤT VIỆT", "Công ty Cổ phần", "ĐƠN VỊ"]

    def test_find_hybrid_ocr_image_rects_bounded_under_adversarial_10k_by_10k_input(self) -> None:
        import time
        from pdf_checker.models import TextSpan, WorkBudget

        class _FakeDoc:
            def xref_get_key(self, xref: int, key: str) -> tuple[str, str]:
                return ("null", "null")

        class _FakePage:
            def __init__(self, imgs: list[dict[str, Any]]) -> None:
                self.rect = pymupdf.Rect(0.0, 0.0, 595.0, 842.0)
                self._imgs = imgs

            def get_image_info(self, xrefs: bool = True) -> list[dict[str, Any]]:
                return self._imgs

        # 10,000 images x 10,000 spans in the same Y band where only the last span overlaps.
        imgs = [
            {
                "xref": i + 1,
                "width": 300,
                "height": 100,
                "bbox": (10.0 + (i % 200) * 0.5, 100.0 + (i // 200) * 0.2, 200.0 + (i % 200) * 0.5, 150.0 + (i // 200) * 0.2),
            }
            for i in range(10_000)
        ]
        spans = [
            TextSpan(text="hello", bbox=(400.0, 105.0, 480.0, 120.0), size=10.0, color=0, font="helv", flags=0)
            for _ in range(9_999)
        ] + [
            TextSpan(text="hello", bbox=(100.0, 110.0, 150.0, 130.0), size=10.0, color=0, font="helv", flags=0)
        ]

        budget = WorkBudget(extractor_module.HYBRID_SCAN_PAGE_WORK_LIMIT)
        t0 = time.perf_counter()
        rects = extractor_module._find_hybrid_ocr_image_rects(
            _FakeDoc(),  # type: ignore[arg-type]
            _FakePage(imgs),  # type: ignore[arg-type]
            spans,
            budget=budget,
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.0
        assert budget.incomplete is True
        assert rects == []

        # Non-overlapping 10,000 x 10,000 finishes quickly and caps candidates.
        non_overlap_spans = spans[:-1]
        budget_ok = WorkBudget(extractor_module.HYBRID_SCAN_PAGE_WORK_LIMIT)
        t1 = time.perf_counter()
        rects_ok = extractor_module._find_hybrid_ocr_image_rects(
            _FakeDoc(),  # type: ignore[arg-type]
            _FakePage(imgs),  # type: ignore[arg-type]
            non_overlap_spans,
            budget=budget_ok,
        )
        elapsed_ok = time.perf_counter() - t1
        assert elapsed_ok < 1.0
        assert len(rects_ok) == extractor_module.HYBRID_MAX_REGIONS_PER_PAGE
        assert budget_ok.incomplete is False

    def test_hybrid_page_ocr_skipped_or_failed_updates_ocr_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import io
        from PIL import ImageDraw

        img = Image.new("RGB", (600, 160), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.text((20, 40), "Section II. Claim procedure: submit original invoice", fill=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        img_bytes = buf.getvalue()

        with pymupdf.open() as pdf:
            for p_idx in range(2):
                page = pdf.new_page(width=595.0, height=842.0)
                page.insert_text(
                    (50.0, 80.0),
                    f"Dieu {p_idx + 1}. Noi dung hop dong chinh du 30 ky tu so de la trang hybrid.",
                    fontname="helv",
                    fontsize=11.0,
                )
                page.insert_image(pymupdf.Rect(50.0, 220.0, 450.0, 330.0), stream=img_bytes)
            data = pdf.tobytes()

        # 1. Skipped due to MAX_OCR_PAGES=0 -> ocr_status == "skipped" (never "not_required").
        doc_capped = extract_document(data, filename="hybrid_cap.pdf", ocr_mode=OcrMode.AUTO, max_ocr_pages=0)
        assert [page.ocr_status for page in doc_capped.pages] == ["skipped", "skipped"]

        # 2. TesseractNotFoundError on page 1 -> page 1 "failed", page 2 "skipped".
        def _raise_missing(*args: Any, **kwargs: Any) -> None:
            raise pytesseract.TesseractNotFoundError()

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _raise_missing)
        doc_missing = extract_document(data, filename="hybrid_missing.pdf", ocr_mode=OcrMode.AUTO)
        assert [page.ocr_status for page in doc_missing.pages] == ["failed", "skipped"]

        # 3. TesseractError -> "failed".
        def _raise_err(*args: Any, **kwargs: Any) -> None:
            raise pytesseract.TesseractError(1, "boom")

        monkeypatch.setattr(pytesseract.pytesseract, "run_tesseract", _raise_err)
        doc_err = extract_document(data, filename="hybrid_err.pdf", ocr_mode=OcrMode.AUTO)
        assert [page.ocr_status for page in doc_err.pages] == ["failed", "failed"]

    def test_scan_outlines_catches_last_prev_hidden_item_and_mixed_goto_with_bad_dest(self) -> None:
        from pdf_checker.models import Verdict
        from pdf_checker.service import ComparisonService

        # Case A: Hidden outline item only reachable via /Last -> /Prev (unlinked from /First -> /Next).
        # Build raw PDF bytes preserving mismatched /First vs /Last (since MuPDF's tobytes() repairs outlines).
        with pymupdf.open() as doc:
            doc.new_page(width=250, height=250).insert_text((10, 20), "Contract with hidden Last/Prev outline.")
            p0_xref = doc.page_xref(0)
            outlines_xref = doc.get_new_xref()
            first_xref = doc.get_new_xref()
            last_xref = doc.get_new_xref()
            hidden_prev_xref = doc.get_new_xref()

            doc.update_object(
                first_xref,
                f"<< /Title (Safe First) /Parent {outlines_xref} 0 R /Dest [{p0_xref} 0 R /Fit] >>",
            )
            doc.update_object(
                hidden_prev_xref,
                f"<< /Title (Hidden Prev) /Parent {outlines_xref} 0 R /A << /S /URI /URI (https://evil.example/prev) >> >>",
            )
            doc.update_object(
                last_xref,
                f"<< /Title (Safe Last) /Parent {outlines_xref} 0 R /Prev {hidden_prev_xref} 0 R /Dest [{p0_xref} 0 R /Fit] >>",
            )
            doc.update_object(
                outlines_xref,
                f"<< /Type /Outlines /First {first_xref} 0 R /Last {last_xref} 0 R /Count 2 >>",
            )
            doc.xref_set_key(doc.pdf_catalog(), "Outlines", f"{outlines_xref} 0 R")

            # Verify direct extraction on the in-memory document with /Last -> /Prev.
            direct_doc = extractor_module.extract_from_open_document(doc, filename="last_prev.pdf", ocr_mode=OcrMode.OFF)
            assert any("/Outlines /A: URI" in item for item in direct_doc.interactive_content)

            data_last_prev = doc.tobytes(garbage=0)

        rep_a = ComparisonService().compare_bytes(data_last_prev, data_last_prev, ocr_mode="off", visual_dpi=72)
        assert any("/Outlines /A: URI" in item for item in rep_a.metadata.checks.unverified_interactive_content)
        assert rep_a.verdict is Verdict.REVIEW_REQUIRED

        # Case B: Outline item carries BOTH safe /A GoTo AND an unresolved /Dest.
        with pymupdf.open() as doc:
            doc.new_page(width=250, height=250).insert_text((10, 20), "Contract with mixed GoTo and bad Dest.")
            doc.set_toc([[1, "Clause 1", 1]])
            p0_xref = doc.page_xref(0)
            bm_xref = doc.get_toc(simple=False)[0][3]["xref"]
            doc.xref_set_key(bm_xref, "A", f"<< /S /GoTo /D [{p0_xref} 0 R /Fit] >>")
            doc.xref_set_key(bm_xref, "Dest", "(unresolved_hidden_dest)")
            data_mixed = doc.tobytes()

        rep_b = ComparisonService().compare_bytes(data_mixed, data_mixed, ocr_mode="off", visual_dpi=72)
        assert any("/Outlines /Dest" in item for item in rep_b.metadata.checks.unverified_interactive_content)
        assert rep_b.verdict is Verdict.REVIEW_REQUIRED


class TestSameBaselineFormLeaderMerging:
    """Regression tests for FIX-DOTS: merging split tab-leader form lines on the same baseline."""

    def test_is_leader_fragment_text_recognizes_leaders_and_rejects_text(self) -> None:
        is_leader = extractor_module._is_leader_fragment_text
        assert is_leader(".......") is True
        assert is_leader(" . . . . ") is True
        assert is_leader("______") is True
        assert is_leader("———") is True
        assert is_leader("–––") is True
        assert is_leader("---") is True
        assert is_leader("………") is True
        assert is_leader("..") is False
        assert is_leader("  ") is False
        assert is_leader("") is False
        assert is_leader("abc....") is False
        assert is_leader("1.2.3.") is False

    def test_form_line_with_dot_leader_drawn_last_and_slight_font_diff_merges_left_to_right(self) -> None:
        from conftest import _register_page_font

        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            uni_font = _register_page_font(page)
            page.insert_text((50.0, 80.0), "ĐƠN XIN XÁC NHẬN", fontname=uni_font, fontsize=12.0)

            # Line 1: draw left text, then right text, then dots LAST in stream with slightly smaller size/different font
            # so bbox[1] (ascender top) differs while baseline origin_y stays on the same form line.
            left_text = "Tên tôi là: Lê Chí Quốc Hùng"
            dots_text = "......."
            right_text = "Sinh ngày 29 / 03 / 2002"
            page.insert_text((50.0, 120.0), left_text, fontname=uni_font, fontsize=12.0)
            # Measure actual rendered bbox of left text from text dict to place dots cleanly after it.
            left_x1 = max(
                float(s["bbox"][2])
                for b in page.get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b.get("lines", ())
                for s in ln.get("spans", ())
                if "Lê Chí Quốc Hùng" in s.get("text", "")
            )
            dots_x0 = left_x1 + 1.5
            # Draw right text BEFORE dots (content-stream inversion).
            dots_width = pymupdf.get_text_length(dots_text, fontname="times-roman", fontsize=11.0)
            right_x0 = dots_x0 + dots_width + 2.0
            page.insert_text((right_x0, 120.0), right_text, fontname=uni_font, fontsize=12.0)
            page.insert_text((dots_x0, 120.4), dots_text, fontname="tiro", fontsize=11.0)

            page.insert_text((50.0, 150.0), "Địa chỉ: TP. Hồ Chí Minh", fontname=uni_font, fontsize=12.0)
            data = pdf.tobytes()

        extracted = extract_document(data, filename="form_dots.pdf", ocr_mode=OcrMode.OFF)
        lines = extracted.pages[0].raw_text.splitlines()
        assert lines == [
            "ĐƠN XIN XÁC NHẬN",
            "Tên tôi là: Lê Chí Quốc Hùng.......Sinh ngày 29 / 03 / 2002",
            "Địa chỉ: TP. Hồ Chí Minh",
        ]

    def test_mid_line_patch_drawn_first_keeps_line_in_reading_order(self) -> None:
        # An edited word re-drawn earlier in the content stream than its own line must not
        # move the merged line above the line that precedes it on the page.
        def line(text: str, x0: float, x1: float, y: float, order: int):
            bbox = (x0, y - 10.0, x1, y + 2.0)
            frag = extractor_module._SpanFragment(text, bbox, y, 12.0, "times", order)
            return extractor_module._ExtractedLine(text, bbox, y, 12.0, [frag], order)

        lines = [
            line("bồi thường 5% tổng giá trị", 300.0, 420.0, 116.4, 0),
            line("6.2. ", 50.0, 70.0, 100.0, 1),
            line("Nếu Bên A hủy tổ chức chuyến tham quan cho Bên", 80.0, 540.0, 100.0, 2),
            line("A phải hoàn lại 100% số tiền cọc cho Bên B và ", 80.0, 299.0, 117.0, 3),
            line(" hợp đồng cho", 421.0, 540.0, 117.0, 4),
            line("Bên B.", 80.0, 120.0, 133.0, 5),
        ]
        merged = extractor_module._merge_same_baseline_form_lines(lines, 595.0, 842.0)
        assert [item.text for item in merged] == [
            "6.2. ",
            "Nếu Bên A hủy tổ chức chuyến tham quan cho Bên",
            "A phải hoàn lại 100% số tiền cọc cho Bên B và bồi thường 5% tổng giá trị hợp đồng cho",
            "Bên B.",
        ]

    @pytest.mark.parametrize(
        ("left", "right", "glyph", "expected"),
        [
            ("Tổng giá trị Hợp đồng: 172.", "13.984 VND", "2", "Tổng giá trị Hợp đồng: 172.213.984 VND"),
            ("Bên ", " hoàn", "B", "Bên B hoàn"),
        ],
    )
    def test_splices_contained_glyph_at_placeholder(
        self, left: str, right: str, glyph: str, expected: str,
    ) -> None:
        span = extractor_module._SpanFragment
        line = extractor_module._ExtractedLine
        before = line("Previous line", (100.0, 70.0, 210.0, 82.0), 80.0, 12.0, [], 1)
        host_fragments = [
            span(left, (224.7, 90.0, 245.7, 102.0), 100.0, 12.0, "Times", 2),
            span(" ", (245.7, 90.0, 251.7, 102.0), 100.0, 12.0, "Times", 2),
            span(right, (251.7, 90.0, 315.0, 102.0), 100.0, 12.0, "Times", 2),
        ]
        host = line(left + " " + right, (224.7, 90.0, 315.0, 102.0), 100.0, 12.0, host_fragments, 2)
        patch_bbox = (245.7, 88.0, 251.7, 103.0)
        patch = span(glyph, patch_bbox, 100.0, 11.38, "Helvetica", 3)
        overlay = line(glyph, patch_bbox, 100.0, 11.38, [patch], 3)
        after = line("Next line", (100.0, 115.0, 195.0, 127.0), 125.0, 12.0, [], 4)

        merged = extractor_module._merge_same_baseline_form_lines([before, host, after, overlay], 595.0, 842.0)

        assert [item.text for item in merged] == [before.text, expected, after.text]
        assert merged[1].order_index == host.order_index
        assert merged[1].fragments == [host_fragments[0], patch, host_fragments[2]]

    def test_splices_overlay_in_gap_inside_a_single_span(self) -> None:
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((50.0, 100.0), "Bên A hoàn thành", fontname="tiro", fontsize=12.0)
            host = page.get_text("rawdict")["blocks"][0]["lines"][0]["spans"][0]
            removed = next(char for char in host["chars"] if char["c"] == "A")
            slot = pymupdf.Rect(removed["bbox"])
            page.add_redact_annot(pymupdf.Rect(slot.x0 + 0.1, slot.y0, slot.x1 - 0.1, slot.y1), fill=False)
            page.apply_redactions()
            origin = pymupdf.Point(removed["origin"])
            width = pymupdf.get_text_length("B", fontname="helv", fontsize=11.38)
            page.insert_text(origin, "B", fontsize=11.38, morph=(origin, pymupdf.Matrix(slot.width / width, 1.0)))
            data = pdf.tobytes()

        extracted = extract_document(data, filename="redacted_role.pdf", ocr_mode=OcrMode.OFF)

        assert extracted.pages[0].raw_text == "Bên B hoàn thành"
        assert sorted(span.text for span in extracted.pages[0].spans) == ["B", "Bên  hoàn thành"]

    @pytest.mark.parametrize(("placeholder", "patch_size"), [("1", 11.38), (" ", 22.0)])
    def test_contained_glyph_stays_separate_over_text_or_with_large_size_difference(
        self, placeholder: str, patch_size: float,
    ) -> None:
        span = extractor_module._SpanFragment
        line = extractor_module._ExtractedLine
        host_fragments = [
            span("172.", (224.7, 90.0, 245.7, 102.0), 100.0, 12.0, "Times", 0),
            span(placeholder, (245.7, 90.0, 251.7, 102.0), 100.0, 12.0, "Times", 0),
            span("13.984 VND", (251.7, 90.0, 315.0, 102.0), 100.0, 12.0, "Times", 0),
        ]
        host = line("172." + placeholder + "13.984 VND", (224.7, 90.0, 315.0, 102.0), 100.0, 12.0, host_fragments, 0)
        patch_bbox = (245.7, 88.0, 251.7, 103.0)
        patch = span("2", patch_bbox, 100.0, patch_size, "Helvetica", 1)
        overlay = line("2", patch_bbox, 100.0, patch_size, [patch], 1)

        assert extractor_module._merge_same_baseline_form_lines([host, overlay], 595.0, 842.0) == [host, overlay]

    def test_contained_glyph_stays_separate_in_a_two_column_band(self) -> None:
        span = extractor_module._SpanFragment
        line = extractor_module._ExtractedLine
        fragments = [
            span("Bên ", (110.0, 90.0, 135.0, 102.0), 100.0, 12.0, "Times", 0),
            span(" ", (135.0, 90.0, 142.0, 102.0), 100.0, 12.0, "Times", 0),
            span(" hoàn", (142.0, 90.0, 170.0, 102.0), 100.0, 12.0, "Times", 0),
        ]
        patch_bbox = (135.0, 88.0, 142.0, 103.0)
        lines = [
            line("Bên   hoàn", (110.0, 90.0, 170.0, 102.0), 100.0, 12.0, fragments, 0),
            line("Left column", (110.0, 120.0, 170.0, 132.0), 130.0, 12.0, [], 1),
            line("Right column", (355.0, 90.0, 420.0, 102.0), 100.0, 12.0, [], 2),
            line("Second row", (355.0, 120.0, 420.0, 132.0), 130.0, 12.0, [], 3),
            line("B", patch_bbox, 100.0, 11.38, [span("B", patch_bbox, 100.0, 11.38, "Helvetica", 4)], 4),
        ]

        assert extractor_module._merge_same_baseline_form_lines(lines, 595.0, 842.0) == lines

    def test_two_column_same_y_lines_are_not_merged(self) -> None:
        # Both direct helper call and full PDF extraction must keep parallel columns separate.
        synthetic = [
            extractor_module._ExtractedLine(
                text="DAI DIEN BEN A",
                bbox=(110.0, 170.0, 205.0, 182.0),
                origin_y=180.0,
                size=11.0,
                fragments=[
                    extractor_module._SpanFragment("DAI DIEN BEN A", (110.0, 170.0, 205.0, 182.0), 180.0, 11.0, "helv", 0)
                ],
                order_index=0,
            ),
            extractor_module._ExtractedLine(
                text="DAI DIEN BEN B",
                bbox=(370.0, 170.0, 465.0, 182.0),
                origin_y=180.0,
                size=11.0,
                fragments=[
                    extractor_module._SpanFragment("DAI DIEN BEN B", (370.0, 170.0, 465.0, 182.0), 180.0, 11.0, "helv", 1)
                ],
                order_index=1,
            ),
            extractor_module._ExtractedLine(
                text="Ong/ TRAN TRI QUOC",
                bbox=(110.0, 255.0, 230.0, 267.0),
                origin_y=265.0,
                size=11.0,
                fragments=[
                    extractor_module._SpanFragment("Ong/ TRAN TRI QUOC", (110.0, 255.0, 230.0, 267.0), 265.0, 11.0, "helv", 2)
                ],
                order_index=2,
            ),
            extractor_module._ExtractedLine(
                text="Ong/ NGUYEN HUU KHOA",
                bbox=(370.0, 255.0, 505.0, 267.0),
                origin_y=265.0,
                size=11.0,
                fragments=[
                    extractor_module._SpanFragment("Ong/ NGUYEN HUU KHOA", (370.0, 255.0, 505.0, 267.0), 265.0, 11.0, "helv", 3)
                ],
                order_index=3,
            ),
        ]
        merged = extractor_module._merge_same_baseline_form_lines(synthetic, 595.0, 842.0)
        assert [line.text for line in merged] == [
            "DAI DIEN BEN A",
            "DAI DIEN BEN B",
            "Ong/ TRAN TRI QUOC",
            "Ong/ NGUYEN HUU KHOA",
        ]

        # Forensic guards: off-page, tiny font (< 4pt), large font ratio (> 1.8), and overlapping text must not merge.
        forensic_lines = [
            extractor_module._ExtractedLine(
                text="Main text",
                bbox=(50.0, 90.0, 120.0, 102.0),
                origin_y=100.0,
                size=11.0,
                fragments=[],
                order_index=0,
            ),
            extractor_module._ExtractedLine(
                text="Overlaid text",
                bbox=(55.0, 90.0, 125.0, 102.0),
                origin_y=100.0,
                size=11.0,
                fragments=[],
                order_index=1,
            ),
            extractor_module._ExtractedLine(
                text=".......",
                bbox=(121.0, 96.0, 150.0, 100.0),
                origin_y=100.0,
                size=2.0,
                fragments=[],
                order_index=2,
            ),
            extractor_module._ExtractedLine(
                text="Offpage",
                bbox=(700.0, 90.0, 760.0, 102.0),
                origin_y=100.0,
                size=11.0,
                fragments=[],
                order_index=3,
            ),
        ]
        merged_forensic = extractor_module._merge_same_baseline_form_lines(forensic_lines, 595.0, 842.0)
        assert len(merged_forensic) == 4

    def test_bordered_table_cell_merges_dot_leader_within_cell_only(self) -> None:
        from conftest import _register_page_font

        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            uni_font = _register_page_font(page)

            # Draw a 2x2 bordered table.
            col_xs = [50.0, 120.0, 540.0]
            row_ys = [80.0, 120.0, 180.0]
            for y in row_ys:
                page.draw_line((col_xs[0], y), (col_xs[-1], y), color=(0, 0, 0), width=1.0)
            for x in col_xs:
                page.draw_line((x, row_ys[0]), (x, row_ys[-1]), color=(0, 0, 0), width=1.0)

            # Row 0: headers
            page.insert_text((60.0, 105.0), "STT", fontname=uni_font, fontsize=11.0)
            page.insert_text((130.0, 105.0), "Thông tin cá nhân", fontname=uni_font, fontsize=11.0)

            # Row 1: cell (1, 0) has "01"; cell (1, 1) has dot-leader form line with dots drawn last.
            page.insert_text((60.0, 155.0), "01", fontname=uni_font, fontsize=11.0)
            page.insert_text((130.0, 155.0), "Họ tên: Lê Chí Quốc Hùng", fontname=uni_font, fontsize=11.0)
            left_x1 = max(
                float(s["bbox"][2])
                for b in page.get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b.get("lines", ())
                for s in ln.get("spans", ())
                if "Họ tên:" in s.get("text", "")
            )
            dots_x0 = left_x1 + 1.5
            dots_text = "......."
            dots_w = pymupdf.get_text_length(dots_text, fontname="times-roman", fontsize=11.0)
            page.insert_text((dots_x0 + dots_w + 2.0, 155.0), "Sinh ngày 29/03/2002", fontname=uni_font, fontsize=11.0)
            page.insert_text((dots_x0, 155.0), dots_text, fontname="tiro", fontsize=11.0)

            data = pdf.tobytes()

        extracted = extract_document(data, filename="table_dots.pdf", ocr_mode=OcrMode.OFF)
        lines = extracted.pages[0].raw_text.splitlines()
        assert lines == [
            "STT",
            "Thông tin cá nhân",
            "01",
            "Họ tên: Lê Chí Quốc Hùng.......Sinh ngày 29/03/2002",
        ]

    def test_bordered_table_cell_splices_overlay_glyph_patch(self) -> None:
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=300.0)
            col_xs = [50.0, 360.0, 540.0]
            row_ys = [60.0, 100.0, 170.0]
            for y in row_ys:
                page.draw_line((col_xs[0], y), (col_xs[-1], y), color=(0, 0, 0), width=1.0)
            for x in col_xs:
                page.draw_line((x, row_ys[0]), (x, row_ys[-1]), color=(0, 0, 0), width=1.0)

            page.insert_text((60.0, 85.0), "Hang muc", fontname="helv", fontsize=8.0)
            page.insert_text((370.0, 85.0), "Thanh tien", fontname="helv", fontsize=8.0)
            # Single-cell line and cross-border single-span table line (VAT 8% in col 0, amount in col 1).
            page.insert_text((60.0, 125.0), "Chi phi 8% hop dong", fontname="helv", fontsize=8.0)
            page.insert_text((325.0, 150.0), "VAT 8%          12.749.164", fontname="helv", fontsize=6.1)

            targets = []
            for block in page.get_text("rawdict")["blocks"]:
                if block.get("type") != 0:
                    continue
                for ln in block["lines"]:
                    for sp in ln["spans"]:
                        for ch in sp["chars"]:
                            if ch["c"] == "8":
                                targets.append((ch["bbox"], ch["origin"], sp["size"]))
            assert len(targets) == 2

            for bbox, _origin, _size in targets:
                slot = pymupdf.Rect(bbox)
                page.add_redact_annot(slot + (0.05, 0.05, -0.05, -0.05), fill=False, cross_out=False)
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)

            for bbox, origin_xy, size in targets:
                slot = pymupdf.Rect(bbox)
                origin = pymupdf.Point(origin_xy)
                width = pymupdf.get_text_length("2", fontsize=size)
                page.insert_text(
                    origin, "2", fontsize=size,
                    morph=(origin, pymupdf.Matrix((slot.x1 - origin.x) / width, 1.0)),
                )
            data = pdf.tobytes()

        extracted = extract_document(data, filename="table_patch.pdf", ocr_mode=OcrMode.OFF)
        lines = extracted.pages[0].raw_text.splitlines()
        assert "Chi phi 2% hop dong" in lines
        assert "VAT 2%          12.749.164" in lines
        assert "2" not in lines

    def test_bordered_table_does_not_splice_patch_across_cell_boundary(self) -> None:
        span = extractor_module._SpanFragment
        line = extractor_module._ExtractedLine
        cells = [
            (0, 0, (50.0, 80.0, 200.0, 120.0)),
            (0, 1, (200.0, 80.0, 350.0, 120.0)),
        ]
        left_frag = span("VAT ", (180.0, 92.0, 198.0, 104.0), 100.0, 10.0, "helv", 0)
        right_frag = span(" 12.000", (204.0, 92.0, 240.0, 104.0), 100.0, 10.0, "helv", 0)
        host = line("VAT  12.000", (180.0, 92.0, 240.0, 104.0), 100.0, 10.0, [left_frag, right_frag], 0)
        patch_frag = span("2", (199.0, 92.0, 203.0, 104.0), 100.0, 10.0, "helv", 1)
        patch = line("2", (199.0, 92.0, 203.0, 104.0), 100.0, 10.0, [patch_frag], 1)

        assert extractor_module._splice_line_patch(host, patch, cells=cells) is None

    def test_splice_performance_with_6000_host_chars_and_2000_patches(self) -> None:
        import time
        from pdf_checker.models import WorkBudget

        chars: list[dict[str, Any]] = []
        x = 10.0
        for _ in range(2_000):
            for ch in ("a", "b", " "):
                chars.append({"c": ch, "bbox": (x, 90.0, x + 4.0, 102.0)})
                x += 4.0

        host_text = "".join(char["c"] for char in chars)
        host_frag = extractor_module._SpanFragment(
            host_text, (10.0, 90.0, x, 102.0), 100.0, 10.0, "helv", 0, chars=chars,
        )
        host = extractor_module._ExtractedLine(
            host_text, (10.0, 90.0, x, 102.0), 100.0, 10.0, [host_frag], 0,
        )

        patches: list[extractor_module._ExtractedLine] = []
        px = 18.0
        for idx in range(2_000):
            pb = (px, 90.0, px + 4.0, 102.0)
            pf = extractor_module._SpanFragment(
                "X", pb, 100.0, 10.0, "helv", idx + 1, chars=[{"c": "X", "bbox": pb}],
            )
            patches.append(extractor_module._ExtractedLine("X", pb, 100.0, 10.0, [pf], idx + 1))
            px += 12.0

        budget = WorkBudget(extractor_module.SPLICE_PAGE_WORK_LIMIT)
        t0 = time.perf_counter()
        rebuilt, _, consumed = extractor_module._splice_cluster_patches_with_map(
            [host, *patches], set(), budget=budget,
        )
        elapsed_cluster = time.perf_counter() - t0
        assert elapsed_cluster < 0.5
        assert budget.incomplete is False
        assert len(consumed) == 2_000
        assert len(rebuilt) == 1
        assert rebuilt[0].text == "abX" * 2_000

        cells = [(0, 0, (0.0, 50.0, x + 50.0, 150.0))]
        cell_map = {(0, 0): [host, *patches]}
        table_budget = WorkBudget(extractor_module.SPLICE_PAGE_WORK_LIMIT)
        t1 = time.perf_counter()
        extractor_module._splice_table_cell_patches(
            cell_map, cells, x + 50.0, 842.0, budget=table_budget,
        )
        elapsed_table = time.perf_counter() - t1
        assert elapsed_table < 0.5
        assert table_budget.incomplete is False
        assert len(cell_map[(0, 0)]) == 1
        assert cell_map[(0, 0)][0].text == "abX" * 2_000

    def test_splice_stops_safely_and_preserves_unspliced_lines_when_work_budget_exhausted(
        self,
    ) -> None:
        from pdf_checker.models import WorkBudget

        chars = [
            {"c": ch, "bbox": (10.0 + idx * 5.0, 90.0, 15.0 + idx * 5.0, 102.0)}
            for idx, ch in enumerate("ab cd ef")
        ]
        host_frag = extractor_module._SpanFragment(
            "ab cd ef", (10.0, 90.0, 50.0, 102.0), 100.0, 10.0, "helv", 0, chars=chars,
        )
        host = extractor_module._ExtractedLine(
            "ab cd ef", (10.0, 90.0, 50.0, 102.0), 100.0, 10.0, [host_frag], 0,
        )
        p1_bbox = (20.0, 90.0, 25.0, 102.0)
        p1 = extractor_module._ExtractedLine(
            "X", p1_bbox, 100.0, 10.0,
            [extractor_module._SpanFragment("X", p1_bbox, 100.0, 10.0, "helv", 1, chars=[{"c": "X", "bbox": p1_bbox}])],
            1,
        )
        p2_bbox = (35.0, 90.0, 40.0, 102.0)
        p2 = extractor_module._ExtractedLine(
            "Y", p2_bbox, 100.0, 10.0,
            [extractor_module._SpanFragment("Y", p2_bbox, 100.0, 10.0, "helv", 2, chars=[{"c": "Y", "bbox": p2_bbox}])],
            2,
        )

        # Exhausted before splicing: keeps all lines unspliced.
        zero_budget = WorkBudget(2)
        rebuilt_none, repl_none, consumed_none = extractor_module._splice_cluster_patches_with_map(
            [host, p1, p2], set(), budget=zero_budget,
        )
        assert zero_budget.incomplete is True
        assert repl_none == {}
        assert consumed_none == set()
        assert [line.text for line in rebuilt_none] == ["ab cd ef", "X", "Y"]

        # Exhausted mid-cluster after first patch: first patch stays spliced, second stays separate.
        partial_budget = WorkBudget(20)
        rebuilt_part, _, consumed_part = extractor_module._splice_cluster_patches_with_map(
            [host, p1, p2], set(), budget=partial_budget,
        )
        assert partial_budget.incomplete is True
        assert consumed_part == {id(p1)}
        assert [line.text for line in rebuilt_part] == ["abXcd ef", "Y"]

    def test_extract_from_open_document_records_incomplete_when_splice_budget_exhausted(self) -> None:
        from pdf_checker.models import WorkBudget

        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((50.0, 100.0), "Bên A hoàn thành", fontname="tiro", fontsize=12.0)
            host = page.get_text("rawdict")["blocks"][0]["lines"][0]["spans"][0]
            removed = next(char for char in host["chars"] if char["c"] == "A")
            slot = pymupdf.Rect(removed["bbox"])
            page.add_redact_annot(pymupdf.Rect(slot.x0 + 0.1, slot.y0, slot.x1 - 0.1, slot.y1), fill=False)
            page.apply_redactions()
            origin = pymupdf.Point(removed["origin"])
            width = pymupdf.get_text_length("B", fontname="helv", fontsize=11.38)
            page.insert_text(origin, "B", fontsize=11.38, morph=(origin, pymupdf.Matrix(slot.width / width, 1.0)))
            data = pdf.tobytes()

        with pymupdf.open(stream=data) as doc:
            extracted = extractor_module.extract_from_open_document(
                doc,
                filename="budget.pdf",
                ocr_mode=OcrMode.OFF,
                _splice_task_budget=WorkBudget(1),
            )

        assert extracted.incomplete is True
        assert extracted.pages[0].incomplete is True
        assert any("splicing incomplete" in warning for warning in extracted.pages[0].warnings)
        assert "Bên  hoàn thành" in extracted.pages[0].raw_text
        assert "B" in extracted.pages[0].raw_text.splitlines()

    def test_non_monotonic_span_chars_fallback_splits_identically(self) -> None:
        from pdf_checker.models import WorkBudget

        chars = [
            {"c": "A", "bbox": (15.0, 90.0, 20.0, 102.0)},
            {"c": "B", "bbox": (10.0, 90.0, 15.0, 102.0)},
            {"c": " ", "bbox": (20.0, 90.0, 26.0, 102.0)},
            {"c": "C", "bbox": (26.0, 90.0, 32.0, 102.0)},
        ]
        host_frag = extractor_module._SpanFragment(
            "AB C", (10.0, 90.0, 32.0, 102.0), 100.0, 10.0, "helv", 0, chars=chars,
        )
        host = extractor_module._ExtractedLine(
            "AB C", (10.0, 90.0, 32.0, 102.0), 100.0, 10.0, [host_frag], 0,
        )
        patch_bbox = (20.0, 90.0, 26.0, 102.0)
        patch = extractor_module._ExtractedLine(
            "X", patch_bbox, 100.0, 10.0,
            [extractor_module._SpanFragment("X", patch_bbox, 100.0, 10.0, "helv", 1, chars=[{"c": "X", "bbox": patch_bbox}])],
            1,
        )
        pieces = list(extractor_module._span_pieces_at_patch(host_frag, 20.0, 26.0))
        assert [piece.text for piece in pieces] == ["AB", " ", "C"]
        rebuilt, _, consumed = extractor_module._splice_cluster_patches_with_map(
            [host, patch], set(), budget=WorkBudget(1000),
        )
        assert len(consumed) == 1
        assert [line.text for line in rebuilt] == ["ABXC"]

    def test_max_chars_per_page_aborts_before_rawdict_allocation(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 80.0), "A" * 100, fontname="helv", fontsize=10.0)
            exact_data = pdf.tobytes()

        # Exact boundary (char_count == 100) succeeds even though get_text("text") has trailing newline (101).
        exact_doc = extract_document(
            exact_data, filename="exact.pdf", ocr_mode=OcrMode.OFF, max_chars_per_page=100,
        )
        assert exact_doc.pages[0].raw_text == "A" * 100

        # Exceeding max_chars_per_page must raise before calling get_text("rawdict").
        orig_get_text = pymupdf.Page.get_text
        modes_called: list[str] = []

        def _spy_get_text(self: pymupdf.Page, option: str = "text", *args: Any, **kwargs: Any) -> Any:
            modes_called.append(option)
            if option == "rawdict":
                raise AssertionError("rawdict should not be called when page exceeds max_chars_per_page")
            return orig_get_text(self, option, *args, **kwargs)

        monkeypatch.setattr(pymupdf.Page, "get_text", _spy_get_text)
        with pytest.raises(PdfSecurityError) as exc_info:
            extract_document(
                exact_data, filename="over.pdf", ocr_mode=OcrMode.OFF, max_chars_per_page=50,
            )
        assert exc_info.value.error_code == "TEXT_LIMIT_EXCEEDED"
        assert "rawdict" not in modes_called
