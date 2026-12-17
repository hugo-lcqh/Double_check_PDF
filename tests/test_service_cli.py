"""Unit and integration tests for ComparisonService, CLI (`pdfcheck`), and `python -m pdf_checker`."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from stat import S_IMODE
from typing import Any

import pymupdf
import pytest

import pdf_checker.cli as cli_module
import pdf_checker.diff_engine as diff_engine
import pdf_checker.extractor as extractor_module
import pdf_checker.reporter as reporter_module
import pdf_checker.service as service_module
from pdf_checker import __version__
from pdf_checker.cli import (
    EXIT_INVALID_INPUT,
    EXIT_OK,
    EXIT_THRESHOLD_EXCEEDED,
    format_terminal_summary,
    main,
    should_fail_report,
)
from pdf_checker.docx_converter import DocxConversionResult
from pdf_checker.models import (
    ComparisonReport,
    DocxMode,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    OcrMode,
    PageDiffSummary,
    PdfLink,
    RiskLevel,
    Verdict,
    VisualScope,
)
from pdf_checker.security import OLE2_MAGIC, PdfSecurityError
from pdf_checker.service import ComparisonService


class _CloseTrackingDocument:
    """Transparent proxy around pymupdf.Document that records close() calls."""

    def __init__(self, wrapped: Any, close_log: list[str], label: str) -> None:
        self._wrapped = wrapped
        self._close_log = close_log
        self._label = label
        self.closed_count = 0

    def close(self) -> None:
        self.closed_count += 1
        self._close_log.append(self._label)
        self._wrapped.close()

    def __getitem__(self, index: int) -> Any:
        return self._wrapped[index]

    def __len__(self) -> int:
        return len(self._wrapped)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


# ---------------------------------------------------------------------------
# ComparisonService tests
# ---------------------------------------------------------------------------


def test_service_identical_contracts_safe_exact_match(
    sample_contract_original_bytes: bytes,
    sample_contract_identical_bytes: bytes,
) -> None:
    svc = ComparisonService()

    report_changed_only = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_identical_bytes,
        orig_name="hop_dong_goc.pdf",
        mod_name="hop_dong_ky.pdf",
        visual_scope=VisualScope.CHANGED_ONLY,
    )
    assert report_changed_only.verdict is Verdict.SAFE_EXACT_MATCH
    assert report_changed_only.verdict_label == "AN TOÀN - KHỚP 100%"
    assert report_changed_only.similarity.strict_exact_match is True
    assert report_changed_only.similarity.strict_similarity == 100.0
    assert report_changed_only.similarity.normalized_similarity == 100.0
    assert report_changed_only.changes == []
    assert report_changed_only.anomalies == []
    assert report_changed_only.visual_pages == []
    assert report_changed_only.metadata.original_page_count == 2
    assert report_changed_only.metadata.modified_page_count == 2
    assert report_changed_only.metadata.page_count_diff == 0

    # Alias compare_pdfs with VisualScope.ALL renders every page pair.
    report_all = svc.compare_pdfs(
        sample_contract_original_bytes,
        sample_contract_identical_bytes,
        "hop_dong_goc.pdf",
        "hop_dong_ky.pdf",
        OcrMode.OFF,
        "vie+eng",
        VisualScope.ALL,
        96,
    )
    assert report_all.verdict is Verdict.SAFE_EXACT_MATCH
    assert len(report_all.visual_pages) == 2
    assert all(not vp.has_visual_diff for vp in report_all.visual_pages)
    assert all(vp.diff_png_b64 is not None for vp in report_all.visual_pages)


def test_service_price_tampered_high_risk_and_changed_only_visual(
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    svc = ComparisonService()
    report = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_price_tampered_bytes,
        orig_name="original.pdf",
        mod_name="tampered.pdf",
        visual_scope=VisualScope.CHANGED_ONLY,
        visual_dpi=96,
    )
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 1
    assert report.similarity.strict_exact_match is False
    assert report.similarity.strict_similarity < 100.0
    assert any("FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes for c in report.changes)

    # Only page 1 changed; page 2 is identical so CHANGED_ONLY only attaches page 1.
    assert len(report.visual_pages) == 1
    vp = report.visual_pages[0]
    assert vp.page_original == 1
    assert vp.page_modified == 1
    assert vp.has_visual_diff is True
    assert vp.original_png_b64 is not None
    assert vp.modified_png_b64 is not None
    assert vp.diff_png_b64 is not None

    # VisualScope.NONE skips all rendering.
    report_no_vis = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_price_tampered_bytes,
        visual_scope=VisualScope.NONE,
    )
    assert report_no_vis.visual_pages == []
    assert report_no_vis.verdict is Verdict.HIGH_RISK_ALERT


def test_service_negation_flip_and_page_added(
    sample_contract_original_bytes: bytes,
    sample_contract_negation_flipped_bytes: bytes,
    sample_contract_page_added_bytes: bytes,
) -> None:
    svc = ComparisonService()

    neg_report = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_negation_flipped_bytes,
        visual_scope=VisualScope.NONE,
    )
    assert neg_report.verdict is Verdict.HIGH_RISK_ALERT
    assert any("NEGATION_FLIP" in c.risk_codes for c in neg_report.changes)

    added_report = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_page_added_bytes,
        visual_scope=VisualScope.CHANGED_ONLY,
        visual_dpi=80,
    )
    assert added_report.verdict is Verdict.HIGH_RISK_ALERT
    assert added_report.metadata.page_count_diff == 1
    assert any("PAGE_ADDED" in c.risk_codes for c in added_report.changes)
    assert any(
        vp.page_original is None and vp.page_modified == 3 and vp.has_visual_diff
        for vp in added_report.visual_pages
    )


def test_service_detects_visual_only_stamp_under_changed_only(
    sample_contract_original_bytes: bytes,
    sample_contract_stamped_bytes: bytes,
) -> None:
    svc = ComparisonService()
    report = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_stamped_bytes,
        visual_scope=VisualScope.CHANGED_ONLY,
        visual_dpi=96,
    )
    assert report.similarity.strict_exact_match is True
    assert report.changes == []
    assert report.anomalies == []
    assert report.verdict is Verdict.REVIEW_REQUIRED
    assert "chữ ký/con dấu" in report.verdict_summary
    assert len(report.visual_pages) == 1
    assert report.visual_pages[0].page_original == 2
    assert report.visual_pages[0].page_modified == 2
    assert report.visual_pages[0].has_visual_diff is True
    assert report.visual_pages[0].diff_png_b64 is not None


def test_service_reindexes_anomalies_uniquely_across_both_sides(
    sample_hidden_text_pdf_bytes: bytes,
) -> None:
    svc = ComparisonService()
    report = svc.compare_bytes(
        sample_hidden_text_pdf_bytes,
        sample_hidden_text_pdf_bytes,
        visual_scope=VisualScope.NONE,
    )
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.anomaly_count == len(report.anomalies)
    assert len(report.anomalies) >= 2

    sides = {a.document_side for a in report.anomalies}
    assert sides == {"original", "modified"}

    ids = [a.id for a in report.anomalies]
    assert len(ids) == len(set(ids))
    assert ids == [f"anom-{idx:04d}" for idx in range(1, len(ids) + 1)]


def test_service_sanitizes_filenames_and_validates_inputs(
    sample_contract_original_bytes: bytes,
    sample_encrypted_pdf_bytes: bytes,
    sample_corrupt_pdf_bytes: bytes,
    sample_non_pdf_bytes: bytes,
) -> None:
    svc = ComparisonService()

    report = svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_original_bytes,
        orig_name="../../etc/passwd\x00orig.pdf",
        mod_name="C:\\temp\\..\\signed.pdf",
        visual_scope=VisualScope.NONE,
    )
    assert ".." not in report.metadata.original_filename
    assert "/" not in report.metadata.original_filename
    assert "\\" not in report.metadata.modified_filename
    assert report.metadata.modified_filename == "signed.pdf"

    with pytest.raises(PdfSecurityError) as exc_enc:
        svc.compare_bytes(sample_contract_original_bytes, sample_encrypted_pdf_bytes)
    assert exc_enc.value.error_code == "ENCRYPTED_PDF"

    with pytest.raises(PdfSecurityError) as exc_corrupt:
        svc.compare_bytes(sample_corrupt_pdf_bytes, sample_contract_original_bytes)
    assert exc_corrupt.value.error_code == "CORRUPT_PDF"

    with pytest.raises(PdfSecurityError) as exc_magic:
        svc.compare_bytes(sample_non_pdf_bytes, sample_contract_original_bytes)
    assert exc_magic.value.error_code == "INVALID_PDF_MAGIC"

    with pytest.raises(PdfSecurityError) as exc_lang:
        svc.compare_bytes(
            sample_contract_original_bytes,
            sample_contract_original_bytes,
            ocr_lang="vie;rm -rf /",
        )
    assert exc_lang.value.error_code == "INVALID_OCR_LANG"

    with pytest.raises(ValueError):
        svc.compare_bytes(
            sample_contract_original_bytes,
            sample_contract_original_bytes,
            visual_dpi=True,  # type: ignore[arg-type]
        )


def test_service_compare_files_and_file_limits(
    tmp_path: Path,
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    orig_file = tmp_path / "orig.pdf"
    mod_file = tmp_path / "mod.pdf"
    orig_file.write_bytes(sample_contract_original_bytes)
    mod_file.write_bytes(sample_contract_price_tampered_bytes)

    svc = ComparisonService()
    report = svc.compare_files(orig_file, mod_file, visual_scope=VisualScope.NONE)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.metadata.original_filename == "orig.pdf"
    assert report.metadata.modified_filename == "mod.pdf"

    with pytest.raises(FileNotFoundError):
        svc.compare_files(tmp_path / "missing.pdf", mod_file)

    with pytest.raises(PdfSecurityError) as exc_dir:
        svc.compare_files(tmp_path, mod_file)
    assert exc_dir.value.error_code == "CORRUPT_PDF"

    empty_file = tmp_path / "empty.pdf"
    empty_file.write_bytes(b"")
    with pytest.raises(PdfSecurityError) as exc_empty:
        svc.compare_files(empty_file, mod_file)
    assert exc_empty.value.error_code == "EMPTY_FILE"

    small_svc = ComparisonService(max_file_size_bytes=128)
    with pytest.raises(PdfSecurityError) as exc_big:
        small_svc.compare_files(orig_file, mod_file)
    assert exc_big.value.error_code == "FILE_TOO_LARGE"


def test_service_render_visual_page_on_demand(
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
    sample_contract_page_added_bytes: bytes,
) -> None:
    svc = ComparisonService()

    changed_vp = svc.render_visual_page(
        sample_contract_original_bytes,
        sample_contract_price_tampered_bytes,
        page_original=1,
        page_modified=1,
        dpi=96,
    )
    assert changed_vp.has_visual_diff is True
    assert changed_vp.original_png_b64 is not None
    assert changed_vp.modified_png_b64 is not None
    assert changed_vp.diff_png_b64 is not None

    same_vp = svc.render_visual_page(
        sample_contract_original_bytes,
        sample_contract_price_tampered_bytes,
        page_original=2,
        page_modified=2,
        dpi=96,
    )
    assert same_vp.has_visual_diff is False

    added_vp = svc.render_visual_page(
        sample_contract_original_bytes,
        sample_contract_page_added_bytes,
        page_original=None,
        page_modified=3,
        dpi=96,
    )
    assert added_vp.page_original is None
    assert added_vp.page_modified == 3
    assert added_vp.has_visual_diff is True
    assert added_vp.original_png_b64 is None
    assert added_vp.modified_png_b64 is not None
    assert added_vp.diff_png_b64 is not None

    with pytest.raises(PdfSecurityError) as exc_oob:
        svc.render_visual_page(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
            page_original=99,
            page_modified=1,
            dpi=96,
        )
    assert exc_oob.value.error_code == "INVALID_PAGE_NUMBER"

    with pytest.raises(PdfSecurityError) as exc_both_none:
        svc.render_visual_page(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
            page_original=None,
            page_modified=None,
        )
    assert exc_both_none.value.error_code == "INVALID_PAGE_NUMBER"


def test_service_closes_pdf_handles_on_success_and_error(
    monkeypatch: pytest.MonkeyPatch,
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    real_open = service_module.open_pdf_safely
    close_log: list[str] = []

    def tracking_open(data: bytes, **kwargs: Any) -> _CloseTrackingDocument:
        doc = real_open(data, **kwargs)
        return _CloseTrackingDocument(doc, close_log, str(kwargs.get("filename", "doc")))

    monkeypatch.setattr(service_module, "open_pdf_safely", tracking_open)

    svc = ComparisonService()
    svc.compare_bytes(
        sample_contract_original_bytes,
        sample_contract_price_tampered_bytes,
        orig_name="a.pdf",
        mod_name="b.pdf",
        visual_scope=VisualScope.NONE,
    )
    assert close_log == ["a.pdf", "b.pdf"]

    # Force a mid-pipeline exception after both handles are opened.
    close_log.clear()

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated diff failure")

    monkeypatch.setattr(service_module, "compute_diff", boom)
    with pytest.raises(RuntimeError, match="simulated diff failure"):
        svc.compare_bytes(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
            orig_name="err_a.pdf",
            mod_name="err_b.pdf",
            visual_scope=VisualScope.NONE,
        )
    assert close_log == ["err_a.pdf", "err_b.pdf"]

    # Also verify render_visual_page closes handles on downstream error.
    close_log.clear()
    monkeypatch.setattr(service_module, "render_visual_page_diff", boom)
    with pytest.raises(RuntimeError, match="simulated diff failure"):
        svc.render_visual_page(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
            page_original=1,
            page_modified=1,
            orig_name="vis_a.pdf",
            mod_name="vis_b.pdf",
        )
    assert close_log == ["vis_a.pdf", "vis_b.pdf"]


def test_service_ocr_auto_tracks_ocr_used_pages(
    monkeypatch: pytest.MonkeyPatch,
    sample_scanned_contract_bytes: bytes,
) -> None:
    # Mock _run_page_ocr so this unit test runs fast and deterministically.
    monkeypatch.setattr(
        extractor_module,
        "_run_page_ocr",
        lambda page, ocr_lang, ocr_dpi: "Hợp đồng dịch vụ số 01/2026\nGiá trị 500.000.000 VNĐ",
    )

    svc = ComparisonService()
    report = svc.compare_bytes(
        sample_scanned_contract_bytes,
        sample_scanned_contract_bytes,
        ocr_mode=OcrMode.AUTO,
        ocr_lang="vie+eng",
        visual_scope=VisualScope.NONE,
    )
    assert report.metadata.ocr_used_pages == ["original:1", "modified:1"]
    assert report.page_diffs[0].extraction_method_original is ExtractionMethod.OCR
    assert report.page_diffs[0].extraction_method_modified is ExtractionMethod.OCR
    assert report.verdict is Verdict.REVIEW_REQUIRED


@pytest.mark.parametrize("limit", ["bytes", "pixels"])
def test_report_image_budget_omits_later_pngs_but_keeps_checks_and_on_demand(
    limit: str, monkeypatch: pytest.MonkeyPatch, pdf_factory: Any,
) -> None:
    data = pdf_factory.digital(["This digital contract page agrees completely."] * 3)
    svc = ComparisonService()
    baseline = svc.compare_bytes(data, data, visual_scope="all", visual_dpi=72)
    first = baseline.visual_pages[0]
    if limit == "bytes":
        first_page_bytes = sum(len(getattr(first, field)) for field in reporter_module.VISUAL_PNG_FIELDS)
        monkeypatch.setattr(reporter_module, "REPORT_IMAGE_MAX_BASE64_BYTES", first_page_bytes + 1)
    else:
        monkeypatch.setattr(reporter_module, "REPORT_IMAGE_MAX_PIXELS", first.width * first.height * 3)
    real_visual_diff = service_module.compute_image_visual_diff
    encoded: list[bool] = []

    def track_encoding(*args: Any, include_images: bool, **kwargs: Any):
        encoded.append(include_images)
        return real_visual_diff(*args, include_images=include_images, **kwargs)

    monkeypatch.setattr(service_module, "compute_image_visual_diff", track_encoding)
    limited = svc.compare_bytes(data, data, visual_scope="all", visual_dpi=72)
    assert len(limited.visual_pages) == 3
    assert limited.verdict == Verdict.REVIEW_REQUIRED
    assert limited.metadata.checks.visual_exact_match is True
    assert limited.metadata.checks.png_budget_exhausted
    assert limited.metadata.incomplete
    assert limited.visual_pages[0].diff_png_b64
    for page in limited.visual_pages[1:]:
        assert all(getattr(page, field) is None for field in reporter_module.VISUAL_PNG_FIELDS)
    assert encoded == ([True, True, False] if limit == "bytes" else [True, False, False])
    assert any("/api/visual-page" in warning for warning in limited.metadata.warnings)
    assert svc.render_visual_page(data, data, 3, 3, dpi=72).diff_png_b64


def test_verdict_uses_rgb_pixels_and_physical_page_size() -> None:
    with pymupdf.open() as doc:
        page = doc.new_page(width=200, height=200)
        page.insert_text((15, 30), "This digital contract has matching text.", fontsize=8)
        original = doc.tobytes()
        page.draw_rect(pymupdf.Rect(120, 100, 125, 105), color=None, fill=(0.99, 0.99, 0.99))
        subtle_change = doc.tobytes()
    with pymupdf.open(stream=original, filetype="pdf") as doc:
        doc[0].set_mediabox(pymupdf.Rect(0, 0, 199.9, 200))
        resized = doc.tobytes()

    svc = ComparisonService()
    report = svc.compare_bytes(original, subtle_change, visual_dpi=72)
    assert report.similarity.strict_exact_match
    assert report.visual_pages[0].diff_pixel_ratio == 0.0
    assert report.visual_pages[0].has_visual_diff
    assert any("dưới ngưỡng tô màu" in warning for warning in report.metadata.warnings)
    assert report.metadata.checks.visual_exact_match is False
    assert report.verdict == Verdict.REVIEW_REQUIRED

    report = svc.compare_bytes(original, resized, visual_dpi=72)
    assert report.visual_pages[0].pixel_exact_match
    assert report.visual_pages[0].size_mismatch
    assert report.metadata.checks.page_sizes_match is False
    assert report.verdict == Verdict.REVIEW_REQUIRED
    assert should_fail_report(report, "any")


@pytest.mark.parametrize("ocr_mode", ["auto", "off"])
def test_unverified_scan_requires_review_even_when_pixels_match(
    ocr_mode: str, sample_scanned_contract_bytes: bytes,
) -> None:
    report = ComparisonService(max_ocr_pages=0).compare_bytes(
        sample_scanned_contract_bytes, sample_scanned_contract_bytes, ocr_mode=ocr_mode,
    )
    assert report.metadata.checks.visual_exact_match is True
    assert report.metadata.checks.ocr_required and not report.metadata.checks.ocr_complete
    assert report.metadata.incomplete
    assert report.verdict == Verdict.REVIEW_REQUIRED
    assert should_fail_report(report, "any")


def test_trace_budget_propagates_to_service_verdict(
    monkeypatch: pytest.MonkeyPatch, sample_contract_original_bytes: bytes,
) -> None:
    monkeypatch.setattr(extractor_module, "TRACE_PAGE_WORK_LIMIT", 1)
    report = ComparisonService().compare_bytes(sample_contract_original_bytes, sample_contract_original_bytes)
    assert report.metadata.checks.extraction_incomplete
    assert report.metadata.incomplete
    assert report.verdict == Verdict.REVIEW_REQUIRED


def test_diff_budget_propagates_to_service_verdict(
    monkeypatch: pytest.MonkeyPatch, pdf_factory: Any,
) -> None:
    monkeypatch.setattr(diff_engine, "DIFF_PAGE_WORK_LIMIT", 1)
    original = pdf_factory.digital(["Terms of the written agreement apply."])
    modified = pdf_factory.digital(["Terms of the written agreement apply!"])
    report = ComparisonService().compare_bytes(original, modified)
    assert report.metadata.checks.diff_incomplete
    assert report.metadata.incomplete
    assert any("limited linear comparison" in warning for warning in report.metadata.warnings)
    assert report.verdict == Verdict.REVIEW_REQUIRED


# ---------------------------------------------------------------------------
# CLI unit & integration tests
# ---------------------------------------------------------------------------


def test_cli_compare_identical_exit_0_and_summary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sample_contract_original_bytes: bytes,
    sample_contract_identical_bytes: bytes,
) -> None:
    orig = tmp_path / "orig.pdf"
    mod = tmp_path / "identical.pdf"
    orig.write_bytes(sample_contract_original_bytes)
    mod.write_bytes(sample_contract_identical_bytes)

    rc = main(["compare", str(orig), str(mod)])
    captured = capsys.readouterr()

    assert rc == EXIT_OK
    assert "AN TOÀN - KHỚP 100%" in captured.out
    assert "100.00%" in captured.out
    assert captured.err == ""


def test_cli_compare_fail_on_thresholds_all_levels(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    make_digital_pdf: Any,
    sample_hidden_text_pdf_bytes: bytes,
) -> None:
    # 1. LOW-only formatting/whitespace change
    low_a = tmp_path / "low_a.pdf"
    low_b = tmp_path / "low_b.pdf"
    make_digital_pdf(["Điều 1. Nội dung hợp đồng chuẩn mực."], dest=low_a)
    make_digital_pdf(["Điều 1. Nội dung  hợp đồng chuẩn mực."], dest=low_b)

    assert main(["compare", str(low_a), str(low_b), "--fail-on", "any"]) == EXIT_THRESHOLD_EXCEEDED
    summary = capsys.readouterr().out
    assert "Critical=0 | High=0 | Medium=0 | Low=0" in summary
    assert "1 khác biệt chỉ do khoảng trắng" in summary
    assert "Thay đổi nổi bật" not in summary
    assert main(["compare", str(low_a), str(low_b), "--quiet", "--fail-on", "medium"]) == EXIT_OK
    assert main(["compare", str(low_a), str(low_b), "--quiet", "--fail-on", "high"]) == EXIT_OK
    assert main(["compare", str(low_a), str(low_b), "--quiet", "--fail-on", "critical"]) == EXIT_OK

    # 2. MEDIUM-only plain word change (no numbers, no legal keywords, < 40 chars)
    med_a = tmp_path / "med_a.pdf"
    med_b = tmp_path / "med_b.pdf"
    make_digital_pdf(["Địa điểm giao hàng tại kho Hà Nội."], dest=med_a)
    make_digital_pdf(["Địa điểm giao hàng tại kho Đà Nẵng."], dest=med_b)

    assert main(["compare", str(med_a), str(med_b), "--quiet", "--fail-on", "any"]) == EXIT_THRESHOLD_EXCEEDED
    assert main(["compare", str(med_a), str(med_b), "--quiet", "--fail-on", "medium"]) == EXIT_THRESHOLD_EXCEEDED
    assert main(["compare", str(med_a), str(med_b), "--quiet", "--fail-on", "high"]) == EXIT_OK
    assert main(["compare", str(med_a), str(med_b), "--quiet", "--fail-on", "critical"]) == EXIT_OK

    # 3. HIGH-only date/number change in non-financial context
    high_a = tmp_path / "high_a.pdf"
    high_b = tmp_path / "high_b.pdf"
    make_digital_pdf(["Biên bản họp giao ban vào ngày 10/04/2026 tại văn phòng."], dest=high_a)
    make_digital_pdf(["Biên bản họp giao ban vào ngày 25/04/2026 tại văn phòng."], dest=high_b)

    assert main(["compare", str(high_a), str(high_b), "--quiet", "--fail-on", "high"]) == EXIT_THRESHOLD_EXCEEDED
    assert main(["compare", str(high_a), str(high_b), "--quiet", "--fail-on", "critical"]) == EXIT_OK

    # 4. CRITICAL hidden text anomaly triggers even with --fail-on critical
    hid = tmp_path / "hidden.pdf"
    hid.write_bytes(sample_hidden_text_pdf_bytes)
    assert main(["compare", str(hid), str(hid), "--quiet", "--fail-on", "critical"]) == EXIT_THRESHOLD_EXCEEDED


def test_cli_compare_identical_pdfs_with_amount_mismatch_fail_critical(
    tmp_path: Path, make_digital_pdf: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    pdf = tmp_path / "amount.pdf"
    make_digital_pdf(["1.000 VNĐ (Bằng chữ: Hai nghìn đồng chẵn)"], dest=pdf)

    assert main(["compare", str(pdf), str(pdf), "--fail-on", "critical"]) == EXIT_THRESHOLD_EXCEEDED
    summary = capsys.readouterr().out
    assert "Văn bản ẩn / Bất thường (2" in summary
    assert "amount_words_mismatch" in summary
    assert "Thay đổi nổi bật" not in summary


def test_cli_compare_exports_json_and_html_and_visual_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
    sample_contract_stamped_bytes: bytes,
) -> None:
    orig = tmp_path / "orig.pdf"
    tampered = tmp_path / "tampered.pdf"
    stamped = tmp_path / "stamped.pdf"
    orig.write_bytes(sample_contract_original_bytes)
    tampered.write_bytes(sample_contract_price_tampered_bytes)
    stamped.write_bytes(sample_contract_stamped_bytes)

    json_out = tmp_path / "reports" / "diff.json"
    html_out = tmp_path / "reports" / "diff.html"

    # Passing --output-html without --visual defaults to visual enabled (CHANGED_ONLY).
    rc = main(
        [
            "compare",
            str(orig),
            str(tampered),
            "--ocr",
            "off",
            "--ocr-lang",
            "vie+eng",
            "--dpi",
            "96",
            "--output-json",
            str(json_out),
            "--output-html",
            str(html_out),
        ]
    )
    out = capsys.readouterr().out
    assert rc == EXIT_THRESHOLD_EXCEEDED
    assert "CẢNH BÁO RỦI RO CAO" in out
    assert json_out.is_file()
    assert html_out.is_file()

    parsed = ComparisonReport.model_validate_json(json_out.read_text(encoding="utf-8"))
    assert parsed.verdict is Verdict.HIGH_RISK_ALERT
    assert parsed.metadata.ocr_mode is OcrMode.OFF
    assert len(parsed.visual_pages) == 1

    html_content = html_out.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in html_content
    assert "data:image/png;base64," in html_content

    # Explicit --no-visual with --output-html omits embedded visual diffs.
    html_no_vis = tmp_path / "reports" / "diff_no_vis.html"
    json_no_vis = tmp_path / "reports" / "diff_no_vis.json"
    rc_novis = main(
        [
            "compare",
            str(orig),
            str(tampered),
            "--no-visual",
            "--quiet",
            "--output-json",
            str(json_no_vis),
            "--output-html",
            str(html_no_vis),
        ]
    )
    quiet_captured = capsys.readouterr()
    assert rc_novis == EXIT_THRESHOLD_EXCEEDED
    assert quiet_captured.out == ""
    parsed_novis = ComparisonReport.model_validate_json(json_no_vis.read_text(encoding="utf-8"))
    assert parsed_novis.visual_pages == []
    assert "data:image/png;base64," not in html_no_vis.read_text(encoding="utf-8")

    assert main(["compare", str(orig), str(stamped), "--quiet"]) == EXIT_THRESHOLD_EXCEEDED
    assert main(["compare", str(orig), str(stamped), "--visual", "--dpi", "96", "--quiet"]) == EXIT_THRESHOLD_EXCEEDED
    assert main(["compare", str(orig), str(orig), "--no-visual", "--quiet"]) == EXIT_THRESHOLD_EXCEEDED


def test_cli_report_replaces_file_atomically_with_private_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    output = tmp_path / "report.json"
    output.write_text("previous", encoding="utf-8")
    if sys.platform != "win32":
        output.chmod(0o644)
    real_replace = cli_module.os.replace

    def fail_replace(source: Path, destination: Path) -> None:
        assert source.parent == destination.parent
        if sys.platform != "win32":
            assert S_IMODE(source.stat().st_mode) == 0o600
        assert source.read_text(encoding="utf-8") == "new"
        raise OSError("simulated replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(cli_module.os, "replace", fail_replace)
        with pytest.raises(OSError, match="simulated replace failure"):
            cli_module._write_report_file(output, "new")
    assert cli_module.os.replace is real_replace
    assert output.read_text(encoding="utf-8") == "previous"
    assert list(tmp_path.iterdir()) == [output]

    cli_module._write_report_file(output, "new")
    assert output.read_text(encoding="utf-8") == "new"
    if sys.platform != "win32":
        assert S_IMODE(output.stat().st_mode) == 0o600


def test_terminal_strips_controls_from_report_metadata(sample_contract_original_bytes: bytes) -> None:
    report = ComparisonService().compare_bytes(sample_contract_original_bytes, sample_contract_original_bytes)
    report.metadata.original_filename = "secret\x1b[31m\x9b\u202e.pdf"
    report.metadata.warnings.append("warning\nspoof\u2066")
    preview = cli_module.format_terminal_summary(report)
    assert "secret[31m.pdf" in preview
    assert not any(char in preview for char in "\x1b\x9b\u202e\u2066")
    assert "\nspoof" not in preview


def test_cli_compare_invalid_inputs_return_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sample_contract_original_bytes: bytes,
    sample_corrupt_pdf_bytes: bytes,
    sample_encrypted_pdf_bytes: bytes,
    sample_non_pdf_bytes: bytes,
) -> None:
    orig = tmp_path / "orig.pdf"
    corrupt = tmp_path / "corrupt.pdf"
    encrypted = tmp_path / "encrypted.pdf"
    spoof = tmp_path / "spoof.pdf"
    orig.write_bytes(sample_contract_original_bytes)
    corrupt.write_bytes(sample_corrupt_pdf_bytes)
    encrypted.write_bytes(sample_encrypted_pdf_bytes)
    spoof.write_bytes(sample_non_pdf_bytes)

    # Missing file
    assert main(["compare", str(tmp_path / "nope.pdf"), str(orig)]) == EXIT_INVALID_INPUT
    # Corrupt PDF
    assert main(["compare", str(orig), str(corrupt)]) == EXIT_INVALID_INPUT
    # Encrypted PDF
    assert main(["compare", str(orig), str(encrypted)]) == EXIT_INVALID_INPUT
    # Non-PDF magic
    assert main(["compare", str(orig), str(spoof)]) == EXIT_INVALID_INPUT
    # Invalid OCR lang
    assert main(["compare", str(orig), str(orig), "--ocr-lang", "bad_lang!"]) == EXIT_INVALID_INPUT
    # Out-of-bounds DPI
    assert main(["compare", str(orig), str(orig), "--dpi", "10"]) == EXIT_INVALID_INPUT
    assert main(["compare", str(orig), str(orig), "--dpi", "999"]) == EXIT_INVALID_INPUT
    # Unwritable output path (directory)
    out_dir = tmp_path / "existing_dir"
    out_dir.mkdir()
    assert main(["compare", str(orig), str(orig), "--output-json", str(out_dir)]) == EXIT_INVALID_INPUT
    # Unknown CLI flag
    assert main(["compare", str(orig), str(orig), "--unknown-flag"]) == EXIT_INVALID_INPUT
    # Missing required subcommand
    assert main([]) == EXIT_INVALID_INPUT

    captured = capsys.readouterr()
    assert captured.err != ""


def test_cli_serve_lazy_import_and_validation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Invalid port / host returns exit code 2 without invoking uvicorn.
    assert main(["serve", "--port", "0"]) == EXIT_INVALID_INPUT
    assert main(["serve", "--port", "70000"]) == EXIT_INVALID_INPUT
    assert main(["serve", "--host", "   "]) == EXIT_INVALID_INPUT
    assert capsys.readouterr().err != ""

    # Missing pdf_checker.api returns exit code 2 gracefully.
    real_import_module = __import__("importlib").import_module

    def missing_api(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pdf_checker.api":
            raise ModuleNotFoundError("No module named 'pdf_checker.api'")
        return real_import_module(name, *args, **kwargs)

    monkeypatch.setattr("pdf_checker.cli.importlib.import_module", missing_api)
    assert main(["serve", "--host", "127.0.0.1", "--port", "8080"]) == EXIT_INVALID_INPUT
    assert "pdf_checker.api" in capsys.readouterr().err

    # When pdf_checker.api & uvicorn are available, serve binds a socket and launches uvicorn.Server cleanly.
    fake_api = types.ModuleType("pdf_checker.api")
    fake_api.app = object()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pdf_checker.api", fake_api)
    monkeypatch.setattr("pdf_checker.cli.importlib.import_module", lambda name: fake_api)

    launched: dict[str, Any] = {}
    bound_sockets: list[Any] = []

    class _FakeBoundSocket:
        def __init__(self, host: str, port: int) -> None:
            self.host = host
            self.port = port
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def fake_bind_serve_socket(host: str, port: int) -> _FakeBoundSocket:
        sock = _FakeBoundSocket(host, port)
        bound_sockets.append(sock)
        return sock

    class _FakeConfig:
        def __init__(self, app: Any, **kwargs: Any) -> None:
            self.app = app
            self.kwargs = kwargs

    class _FakeServer:
        def __init__(self, config: _FakeConfig) -> None:
            self.config = config

        def run(self, *, sockets: list[Any] | None = None) -> None:
            launched["app"] = self.config.app
            launched["host"] = self.config.kwargs["host"]
            launched["port"] = self.config.kwargs["port"]
            launched["log_level"] = self.config.kwargs["log_level"]
            launched["access_log"] = self.config.kwargs["access_log"]
            launched["sockets"] = sockets

    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.Config = _FakeConfig  # type: ignore[attr-defined]
    fake_uvicorn.Server = _FakeServer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(cli_module, "_bind_serve_socket", fake_bind_serve_socket)

    rc = main(["serve", "--host", "127.0.0.1", "--port", "8765"])
    assert rc == EXIT_OK
    assert launched == {
        "app": fake_api.app,
        "host": "127.0.0.1",
        "port": 8765,
        "log_level": "warning",
        "access_log": False,
        "sockets": [bound_sockets[0]],
    }
    assert bound_sockets[0].closed is True
    assert main(["serve", "--host", "0.0.0.0"]) == EXIT_INVALID_INPUT
    assert main(["serve", "--host", "example.com"]) == EXIT_INVALID_INPUT
    assert launched["host"] == "127.0.0.1"
    assert main(["serve", "--host", "::1"]) == EXIT_OK
    assert launched["host"] == "::1"
    assert bound_sockets[-1].closed is True
    assert main(["serve", "--host", "0.0.0.0", "--allow-non-loopback"]) == EXIT_OK
    assert launched["host"] == "0.0.0.0"
    assert bound_sockets[-1].closed is True


def test_python_module_and_console_script_subprocesses(
    tmp_path: Path,
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    orig = tmp_path / "orig.pdf"
    mod = tmp_path / "mod.pdf"
    orig.write_bytes(sample_contract_original_bytes)
    mod.write_bytes(sample_contract_price_tampered_bytes)

    # 1. python -m pdf_checker --version
    ver_proc = subprocess.run(
        [sys.executable, "-m", "pdf_checker", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ver_proc.returncode == EXIT_OK
    assert __version__ in ver_proc.stdout

    # 2. python -m pdf_checker compare identical -> exit 0
    ok_proc = subprocess.run(
        [sys.executable, "-m", "pdf_checker", "compare", str(orig), str(orig)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ok_proc.returncode == EXIT_OK
    assert "AN TOÀN - KHỚP 100%" in ok_proc.stdout

    # 3. python -m pdf_checker compare tampered -> exit 1 + valid JSON
    json_path = tmp_path / "sub_report.json"
    diff_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pdf_checker",
            "compare",
            str(orig),
            str(mod),
            "--output-json",
            str(json_path),
            "--quiet",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert diff_proc.returncode == EXIT_THRESHOLD_EXCEEDED
    assert diff_proc.stdout == ""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["verdict"] == "HIGH_RISK_ALERT"

    # 4. Console script `pdfcheck` installed in .venv
    pdfcheck_name = "pdfcheck.exe" if sys.platform == "win32" else "pdfcheck"
    pdfcheck_bin = Path(sys.executable).parent / pdfcheck_name
    if pdfcheck_bin.is_file():
        err_proc = subprocess.run(
            [str(pdfcheck_bin), "compare", str(tmp_path / "does_not_exist.pdf"), str(orig)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert err_proc.returncode == EXIT_INVALID_INPUT
        assert err_proc.stderr != ""


def test_should_fail_report_rejects_unknown_threshold(
    sample_contract_original_bytes: bytes,
) -> None:
    report = ComparisonService().compare_bytes(
        sample_contract_original_bytes,
        sample_contract_original_bytes,
        visual_scope=VisualScope.NONE,
    )
    assert should_fail_report(report, "any") is True
    with pytest.raises(ValueError):
        should_fail_report(report, "invalid_level")


@pytest.mark.parametrize(
    ("action", "before", "after"),
    [
        ("URI", "/URI (https://example.org/a)", "/URI (https://example.org/b)"),
        ("Launch", "/F (appendix-a.pdf)", "/F (appendix-b.pdf)"),
        ("GoToR", "/F (appendix-a.pdf) /D [0 /Fit]", "/F (appendix-b.pdf) /D [0 /Fit]"),
        ("Named", "/N /NextPage", "/N /PrevPage"),
        ("GoTo", "/D [PAGE /XYZ 0 200 0]", "/D [PAGE /XYZ 0 180 0]"),
    ],
)
def test_link_action_changes_with_exact_text_and_pixels(action: str, before: str, after: str, tmp_path: Path) -> None:
    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This text and its pixels are unchanged.")
        page.insert_link({
            "kind": pymupdf.LINK_URI, "from": pymupdf.Rect(10, 25, 110, 50), "uri": "https://example.org",
        })
        with pymupdf.open(stream=doc.tobytes()) as linked:
            xref = linked[0].get_links()[0]["xref"]
            page_ref = f"{linked[0].xref} 0 R"
            linked.xref_set_key(xref, "A", f"<< /S /{action} {before.replace('PAGE', page_ref)} >>")
            original = linked.tobytes(use_objstms=1)
            linked.xref_set_key(xref, "A", f"<< /S /{action} {after.replace('PAGE', page_ref)} >>")
            modified = linked.tobytes()

    svc = ComparisonService()
    report = svc.compare_bytes(original, modified, visual_dpi=72, ocr_mode="off")
    checks = report.metadata.checks
    assert report.similarity.strict_exact_match
    assert checks.visual_exact_match is True
    assert checks.link_inspection_complete
    assert len(checks.link_changes) == 1 and action in checks.link_changes[0]
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert should_fail_report(report, "high")
    assert not should_fail_report(report, "critical")
    if action == "URI":
        assert svc.compare_bytes(original, original, visual_dpi=72).verdict is Verdict.SAFE_EXACT_MATCH
        file_a, file_b = tmp_path / "original.pdf", tmp_path / "modified.pdf"
        file_a.write_bytes(original)
        file_b.write_bytes(modified)
        args = ["compare", str(file_a), str(file_b), "--quiet", "--ocr", "off", "--dpi", "72", "--fail-on"]
        assert main([*args, "high"]) == EXIT_THRESHOLD_EXCEEDED
        assert main([*args, "critical"]) == EXIT_OK


def test_cli_any_fails_when_matching_scan_used_completed_ocr(
    tmp_path: Path, sample_scanned_contract_bytes: bytes,
) -> None:
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(sample_scanned_contract_bytes)
    output = tmp_path / "report.json"
    code = main(["compare", str(scan), str(scan), "--ocr", "auto", "--ocr-lang", "eng",
                 "--quiet", "--fail-on", "any", "--output-json", str(output)])
    assert code == EXIT_THRESHOLD_EXCEEDED
    report = ComparisonReport.model_validate_json(output.read_bytes())
    assert report.similarity.strict_exact_match
    assert report.metadata.checks.visual_exact_match is True
    assert report.metadata.checks.ocr_complete
    assert report.metadata.ocr_used_pages == ["original:1", "modified:1"]
    assert report.verdict is Verdict.REVIEW_REQUIRED


_REAL_COMPARE_FILES = ComparisonService.compare_files


def _compare_files_in_limited_child(service: ComparisonService, **kwargs: Any) -> ComparisonReport:
    import multiprocessing
    import os
    import sys as _sys

    from pdf_checker import security as security_module
    from pdf_checker.security import PDF_WORKER_MEMORY_BYTES

    assert os.getppid() == service.parent_pid
    assert multiprocessing.get_start_method() == "spawn"
    if _sys.platform == "win32":
        import ctypes

        assert security_module._WORKER_JOB_HANDLE is not None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int32)]
        kernel32.IsProcessInJob.restype = ctypes.c_int32
        in_job = ctypes.c_int32(0)
        assert kernel32.IsProcessInJob(
            kernel32.GetCurrentProcess(),
            ctypes.c_void_p(security_module._WORKER_JOB_HANDLE),
            ctypes.byref(in_job),
        )
        assert in_job.value != 0

        kernel32.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.QueryInformationJobObject.restype = ctypes.c_int32
        info = security_module._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        returned = ctypes.c_uint32(0)
        assert kernel32.QueryInformationJobObject(
            ctypes.c_void_p(security_module._WORKER_JOB_HANDLE),
            security_module._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
        )
        assert info.ProcessMemoryLimit == PDF_WORKER_MEMORY_BYTES
        assert info.BasicLimitInformation.LimitFlags & security_module._JOB_OBJECT_LIMIT_PROCESS_MEMORY
        assert info.BasicLimitInformation.LimitFlags & security_module._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    else:
        import errno
        import mmap
        import resource

        assert resource.getrlimit(resource.RLIMIT_AS)[0] < resource.RLIM_INFINITY
        # An anonymous mapping needs no physical backing. The kernel must reject
        # a new allocation larger than the worker's entire additional allowance.
        with pytest.raises(OSError) as error:
            with mmap.mmap(-1, PDF_WORKER_MEMORY_BYTES * 2):
                pytest.fail("The worker's address-space limit was not enforced.")
        assert error.value.errno == errno.ENOMEM
    return _REAL_COMPARE_FILES(service, **kwargs)


def test_cli_comparison_uses_kernel_limited_spawn_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sample_contract_original_bytes: bytes,
) -> None:
    import multiprocessing
    import os

    path = tmp_path / "input.pdf"
    path.write_bytes(sample_contract_original_bytes)
    svc = ComparisonService()
    svc.parent_pid = os.getpid()
    monkeypatch.setattr(ComparisonService, "compare_files", _compare_files_in_limited_child)
    monkeypatch.setattr(cli_module, "ComparisonService", lambda: svc)
    assert main(["compare", str(path), str(path), "--quiet", "--ocr", "off", "--dpi", "72"]) == EXIT_OK
    assert not multiprocessing.active_children()


def test_cli_parse_errors_strip_control_and_bidi_characters(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["compare", "a.pdf", "b.pdf", "--unknown\x1b\u202e"]) == EXIT_INVALID_INPUT
    stderr = capsys.readouterr().err
    assert "unrecognized arguments: --unknown" in stderr
    assert "\x1b" not in stderr and "\u202e" not in stderr


def test_on_demand_png_has_response_byte_cap(
    monkeypatch: pytest.MonkeyPatch, sample_contract_original_bytes: bytes,
) -> None:
    monkeypatch.setattr(service_module, "MAX_VISUAL_PAGE_BASE64_BYTES", 8)
    svc = ComparisonService()
    with pytest.raises(PdfSecurityError) as error:
        svc.render_visual_page(sample_contract_original_bytes, None, 1, None, dpi=72)
    assert error.value.status_code == 413
    assert svc.render_visual_page(sample_contract_original_bytes, None, 1, None, include_images=False)


def test_named_destination_change_is_visible_when_link_action_is_identical() -> None:
    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged.")
        page.insert_link({
            "kind": pymupdf.LINK_URI, "from": pymupdf.Rect(10, 25, 110, 50), "uri": "https://example.org",
        })
        with pymupdf.open(stream=doc.tobytes()) as linked:
            page = linked[0]
            link = page.get_links()[0]["xref"]
            linked.xref_set_key(link, "A", "<< /S /GoTo /D (section) >>")
            catalog = linked.pdf_catalog()
            linked.xref_set_key(catalog, "Names", f"<< /Dests << /Names [(section) [{page.xref} 0 R /Fit]] >> >>")
            original = linked.tobytes()
            linked.xref_set_key(catalog, "Names", f"<< /Dests << /Names [(section) [{page.xref} 0 R /FitH 100]] >> >>")
            modified = linked.tobytes()
    report = ComparisonService().compare_bytes(original, modified, ocr_mode="off", visual_dpi=72)
    assert report.metadata.checks.visual_exact_match
    assert report.metadata.checks.link_inspection_complete
    assert report.metadata.checks.link_changes
    assert report.verdict is Verdict.HIGH_RISK_ALERT


def test_unicode_budget_exhaustion_reaches_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    from pdf_checker import hidden_text

    with pymupdf.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((10, 20), "This digital contract text is unchanged.")
        trace_cost = 1 + sum(1 + len(span["chars"]) for span in page.get_texttrace())
        data = doc.tobytes()

    monkeypatch.setattr(hidden_text, "HIDDEN_PAGE_WORK_LIMIT", trace_cost)
    report = ComparisonService().compare_bytes(data, data, ocr_mode="off", visual_dpi=72)
    assert report.metadata.checks.visual_exact_match
    assert report.metadata.checks.hidden_text_incomplete
    assert report.metadata.incomplete
    assert report.verdict is Verdict.REVIEW_REQUIRED


# ---------------------------------------------------------------------------
# Windows worker lifecycle, report writing, and CLI entrypoint tests
# ---------------------------------------------------------------------------


def test_init_pdf_worker_skips_setsid_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    memory_calls: list[str] = []
    monkeypatch.delattr(service_module.os, "setsid", raising=False)
    monkeypatch.setattr(service_module, "limit_pdf_worker_memory", lambda: memory_calls.append("limited"))
    monkeypatch.setattr(service_module.tempfile, "tempdir", None)

    service_module._init_pdf_worker(str(tmp_path))
    assert memory_calls == ["limited"]
    assert service_module.tempfile.tempdir == str(tmp_path)

    # Passing None leaves tempfile.tempdir untouched.
    service_module._init_pdf_worker(None)
    assert memory_calls == ["limited", "limited"]
    assert service_module.tempfile.tempdir == str(tmp_path)


@pytest.mark.parametrize("missing_attr", ["killpg", "SIGKILL"])
def test_pdf_worker_stop_uses_process_kill_when_posix_signals_unavailable(
    missing_attr: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if missing_attr == "killpg":
        monkeypatch.delattr(service_module.os, "killpg", raising=False)
    else:
        monkeypatch.delattr(service_module.signal, "SIGKILL", raising=False)

    killed: list[int] = []

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def kill(self) -> None:
            killed.append(self.pid)

    worker = object.__new__(service_module.PdfWorker)
    worker._finished = False
    worker._pool = types.SimpleNamespace(_processes={101: _FakeProcess(101), 202: _FakeProcess(202)})

    worker.stop()
    assert killed == [101, 202]
    assert worker._finished is True

    # Idempotent once stopped.
    worker.stop()
    assert killed == [101, 202]


def test_pdf_worker_stop_uses_killpg_and_falls_back_on_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killpg_calls: list[tuple[int, int]] = []
    killed: list[int] = []

    def fake_killpg(pid: int, sig: int) -> None:
        killpg_calls.append((pid, sig))
        if pid == 302:
            raise PermissionError("cannot signal group")

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def kill(self) -> None:
            killed.append(self.pid)

    monkeypatch.setattr(service_module.os, "killpg", fake_killpg, raising=False)
    monkeypatch.setattr(service_module.signal, "SIGKILL", 9, raising=False)

    worker = object.__new__(service_module.PdfWorker)
    worker._finished = False
    worker._pool = types.SimpleNamespace(_processes={301: _FakeProcess(301), 302: _FakeProcess(302)})

    worker.stop()
    assert killpg_calls == [(301, 9), (302, 9)]
    assert killed == [302]
    assert worker._finished is True


def test_write_report_file_without_fchmod_preserves_atomic_close_before_replace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delattr(cli_module.os, "fchmod", raising=False)

    events: list[str] = []
    real_fsync = cli_module.os.fsync
    real_replace = cli_module.os.replace
    real_named_temp = cli_module.NamedTemporaryFile

    def tracking_named_temp(*args: Any, **kwargs: Any) -> Any:
        fh = real_named_temp(*args, **kwargs)

        class _TrackingWrapper:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
                result = fh.__exit__(exc_type, exc, tb)
                events.append("closed")
                return result

            def __getattr__(self, name: str) -> Any:
                return getattr(fh, name)

        return _TrackingWrapper()

    def tracking_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def tracking_replace(src: Path, dst: Path) -> None:
        events.append("replace")
        assert src.parent == dst.parent
        real_replace(src, dst)

    monkeypatch.setattr(cli_module, "NamedTemporaryFile", tracking_named_temp)
    monkeypatch.setattr(cli_module.os, "fsync", tracking_fsync)
    monkeypatch.setattr(cli_module.os, "replace", tracking_replace)

    output = tmp_path / "nested" / "report.html"
    cli_module._write_report_file(output, "Báo cáo hợp đồng UTF-8")
    assert output.read_text(encoding="utf-8") == "Báo cáo hợp đồng UTF-8"
    assert events == ["fsync", "closed", "replace"]
    assert list(output.parent.iterdir()) == [output]


def test_cli_compare_output_html_pdf_security_error_returns_exit_2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sample_contract_original_bytes: bytes,
) -> None:
    orig = tmp_path / "orig.pdf"
    orig.write_bytes(sample_contract_original_bytes)
    html_out = tmp_path / "too_large.html"

    def raise_too_large(_report: ComparisonReport) -> str:
        raise PdfSecurityError(
            "Rendered HTML report exceeds maximum allowed size.",
            error_code="REPORT_TOO_LARGE",
            status_code=413,
        )

    monkeypatch.setattr(cli_module, "render_html_report", raise_too_large)
    rc = main(["compare", str(orig), str(orig), "--ocr", "off", "--dpi", "72", "--output-html", str(html_out)])
    captured = capsys.readouterr()

    assert rc == EXIT_INVALID_INPUT
    assert "REPORT_TOO_LARGE" in captured.err
    assert not html_out.exists()


def test_cli_main_calls_freeze_support_and_configures_windows_stdio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze_calls: list[str] = []
    reconfigure_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeStream:
        def __init__(self, name: str, encoding: str | None, *, fail_with: Exception | None = None) -> None:
            self._name = name
            self.encoding = encoding
            self._fail_with = fail_with
            self.written: list[str] = []

        def reconfigure(self, **kwargs: Any) -> None:
            if self._fail_with is not None:
                raise self._fail_with
            reconfigure_calls.append((self._name, kwargs))
            if "encoding" in kwargs:
                self.encoding = kwargs["encoding"]

        def write(self, data: str) -> int:
            self.written.append(data)
            return len(data)

        def flush(self) -> None:
            pass

    legacy_stdout = _FakeStream("stdout", "cp1252")
    utf8_stderr = _FakeStream("stderr", "utf-8")

    monkeypatch.setattr(cli_module.multiprocessing, "freeze_support", lambda: freeze_calls.append("called"))
    monkeypatch.setattr(cli_module.sys, "platform", "win32")
    monkeypatch.setattr(cli_module.sys, "stdout", legacy_stdout)
    monkeypatch.setattr(cli_module.sys, "stderr", utf8_stderr)

    rc = main(["--version"])
    assert rc == EXIT_OK
    assert freeze_calls == ["called"]
    assert reconfigure_calls == [("stdout", {"encoding": "utf-8", "errors": "replace"})]
    assert legacy_stdout.encoding == "utf-8"

    # Edge cases: None stream and failing reconfigure do not raise.
    failing_stderr = _FakeStream("stderr", "cp437", fail_with=OSError("not a tty"))
    monkeypatch.setattr(cli_module.sys, "stdout", None)
    monkeypatch.setattr(cli_module.sys, "stderr", failing_stderr)
    cli_module._configure_windows_stdio()
    assert failing_stderr.encoding == "cp437"


def test_cli_serve_windows_sets_exclusive_addr_use_disables_access_log_and_closes_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exclusive_opt = -5
    created_sockets: list[Any] = []
    config_calls: list[tuple[Any, dict[str, Any]]] = []
    run_calls: list[list[Any] | None] = []
    should_fail_run = False

    class _FakeSocket:
        def __init__(self, family: int, sock_type: int) -> None:
            self.family = family
            self.sock_type = sock_type
            self.options: list[tuple[int, int, int]] = []
            self.bound_addr: tuple[str, int] | None = None
            self.inheritable: bool | None = None
            self.close_count = 0
            created_sockets.append(self)

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            self.options.append((level, optname, value))

        def bind(self, addr: tuple[str, int]) -> None:
            self.bound_addr = addr

        def set_inheritable(self, inheritable: bool) -> None:
            self.inheritable = inheritable

        def close(self) -> None:
            self.close_count += 1

    class _FakeConfig:
        def __init__(self, app: Any, **kwargs: Any) -> None:
            config_calls.append((app, kwargs))
            self.app = app
            self.kwargs = kwargs

    class _FakeServer:
        def __init__(self, config: _FakeConfig) -> None:
            self.config = config

        def run(self, *, sockets: list[Any] | None = None) -> None:
            run_calls.append(sockets)
            if should_fail_run:
                raise RuntimeError("simulated server crash")

    fake_api = types.ModuleType("pdf_checker.api")
    fake_api.app = object()  # type: ignore[attr-defined]
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.Config = _FakeConfig  # type: ignore[attr-defined]
    fake_uvicorn.Server = _FakeServer  # type: ignore[attr-defined]

    monkeypatch.setattr(cli_module.sys, "platform", "win32")
    monkeypatch.setattr(cli_module.socket, "SO_EXCLUSIVEADDRUSE", fake_exclusive_opt, raising=False)
    monkeypatch.setattr(cli_module.socket, "socket", _FakeSocket)
    monkeypatch.setitem(sys.modules, "pdf_checker.api", fake_api)
    monkeypatch.setattr(cli_module.importlib, "import_module", lambda name: fake_api)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)

    rc = main(["serve", "--host", "127.0.0.1", "--port", "8765"])
    assert rc == EXIT_OK
    assert len(created_sockets) == 1
    sock = created_sockets[0]
    assert sock.family == cli_module.socket.AF_INET
    assert sock.sock_type == cli_module.socket.SOCK_STREAM
    assert sock.options == [(cli_module.socket.SOL_SOCKET, fake_exclusive_opt, 1)]
    assert all(optname != cli_module.socket.SO_REUSEADDR for _, optname, _ in sock.options)
    assert sock.bound_addr == ("127.0.0.1", 8765)
    assert sock.inheritable is True
    assert sock.close_count == 1
    assert config_calls == [
        (
            fake_api.app,
            {
                "host": "127.0.0.1",
                "port": 8765,
                "log_level": "warning",
                "access_log": False,
            },
        ),
    ]
    assert run_calls == [[sock]]

    # Socket is still closed cleanly in finally even if uvicorn.Server.run raises.
    should_fail_run = True
    with pytest.raises(RuntimeError, match="simulated server crash"):
        main(["serve", "--host", "::1", "--port", "8766"])
    assert len(created_sockets) == 2
    assert created_sockets[1].family == cli_module.socket.AF_INET6
    assert created_sockets[1].bound_addr == ("::1", 8766)
    assert created_sockets[1].close_count == 1


def test_cli_serve_busy_port_returns_exit_2_and_closes_socket(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import socket as stdlib_socket

    run_called = False

    class _FakeConfig:
        def __init__(self, app: Any, **kwargs: Any) -> None:
            self.app = app
            self.kwargs = kwargs

    class _FakeServer:
        def __init__(self, config: _FakeConfig) -> None:
            self.config = config

        def run(self, *, sockets: list[Any] | None = None) -> None:
            nonlocal run_called
            run_called = True

    fake_api = types.ModuleType("pdf_checker.api")
    fake_api.app = object()  # type: ignore[attr-defined]
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.Config = _FakeConfig  # type: ignore[attr-defined]
    fake_uvicorn.Server = _FakeServer  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "pdf_checker.api", fake_api)
    monkeypatch.setattr(cli_module.importlib, "import_module", lambda name: fake_api)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)

    # 1. Real busy TCP port: CLI must fail cleanly without scanning another port.
    with stdlib_socket.socket(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        busy_port = int(holder.getsockname()[1])

        rc = main(["serve", "--host", "127.0.0.1", "--port", str(busy_port)])
        captured = capsys.readouterr()

    assert rc == EXIT_INVALID_INPUT
    assert str(busy_port) in captured.err
    assert run_called is False

    # 2. Failed bind must close the newly created socket immediately.
    failed_sockets: list[Any] = []

    class _FailingBindSocket:
        def __init__(self, family: int, sock_type: int) -> None:
            self.closed = False
            failed_sockets.append(self)

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            pass

        def bind(self, addr: tuple[str, int]) -> None:
            raise OSError("Address already in use")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(cli_module.socket, "socket", _FailingBindSocket)
    rc_mock = main(["serve", "--host", "127.0.0.1", "--port", "8765"])
    captured_mock = capsys.readouterr()
    assert rc_mock == EXIT_INVALID_INPUT
    assert "8765" in captured_mock.err
    assert len(failed_sockets) == 1
    assert failed_sockets[0].closed is True
    assert run_called is False


# ---------------------------------------------------------------------------
# CLI Word (.docx) vs PDF — Hybrid 2-Tier, --docx-mode, Summary & Exit Codes
# ---------------------------------------------------------------------------


_CLI_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_CLI_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CLI_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CLI_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"


def _build_cli_docx(
    paragraphs: list[str],
    *,
    extra_body_xml: str = "",
    extra_parts: dict[str, str | bytes] | None = None,
) -> bytes:
    import io
    import zipfile
    from xml.sax.saxutils import escape as xml_escape

    content_types = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Types xmlns="{_CLI_CT_NS}">'
        f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/word/document.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        f"</Types>"
    )
    root_rels = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{_CLI_REL_NS}">'
        f'<Relationship Id="rId1" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        f'Target="word/document.xml"/>'
        f"</Relationships>"
    )
    body = "".join(f"<w:p><w:r><w:t>{xml_escape(p)}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{_CLI_W_NS}" xmlns:r="{_CLI_R_NS}">'
        f"<w:body>{body}{extra_body_xml}</w:body>"
        f"</w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", doc_xml)
        if extra_parts:
            for path, payload in extra_parts.items():
                zf.writestr(path, payload)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("detail", "severity", "critical_exit"),
    [
        ("The technical inspection was recorded on 25/04/2026 at the project office.", RiskLevel.HIGH, EXIT_OK),
        ("Tổng giá trị hợp đồng là 500.000.000 VNĐ cho toàn bộ hạng mục.", RiskLevel.CRITICAL, EXIT_THRESHOLD_EXCEEDED),
    ],
)
def test_cli_compare_summarizes_each_page_range_once(
    tmp_path: Path, make_digital_pdf: Any, capsys: pytest.CaptureFixture[str],
    detail: str, severity: RiskLevel, critical_exit: int,
) -> None:
    opening = "Opening conditions fix delivery and acceptance for this agreement."
    closing = "Jurisdiction remains with the appointed tribunal in case of disputes."
    docx, pdf, output = (tmp_path / name for name in ("original.docx", "modified.pdf", "report.json"))
    docx.write_bytes(_build_cli_docx([opening, closing]))
    make_digital_pdf([
        opening,
        "Independent laboratory staff verify all installed equipment before accepting delivery.",
        detail,
        closing,
        "Records must be made available to authorized personnel on request.",
    ], dest=pdf)

    assert main([
        "compare", str(docx), str(pdf), "--docx-mode", "text_only", "--ocr", "off",
        "--no-visual", "--fail-on", "critical", "--output-json", str(output),
    ]) == critical_exit
    report = ComparisonReport.model_validate_json(output.read_bytes())
    assert should_fail_report(report, "high")
    # Two page ranges; the trailing-newline change at the end of A is whitespace-only and hidden.
    assert report.risk_summary.total_changes == 2
    assert len(report.changes) == 4
    assert sum(change.whitespace_only for change in report.changes) == 1
    group, _ = report.page_groups
    assert group.risk_level is severity
    summary = capsys.readouterr().out
    assert "Thay đổi nổi bật (2 — hiển thị tối đa 2)" in summary
    assert f"[{severity.value.upper()}] {group.id} — Trang 2–3 chỉ có trong bản B" in summary
    assert "Trang 5 chỉ có trong bản B" in summary


def test_cli_compare_docx_mode_text_only_summary_and_fail_thresholds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    make_digital_pdf: Any,
) -> None:
    def _forbid_convert(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Converter must not be invoked when --docx-mode text_only is used")

    monkeypatch.setattr(service_module, "convert_docx_to_pdf", _forbid_convert)

    lines = [
        "HỢP ĐỒNG DỊCH VỤ SỐ 12/2026",
        "Tổng giá trị hợp đồng là 500.000.000 VNĐ.",
    ]
    orig_docx = tmp_path / "hop_dong_goc.docx"
    match_pdf = tmp_path / "hop_dong_khop.pdf"
    tampered_pdf = tmp_path / "hop_dong_sua_gia.pdf"
    orig_docx.write_bytes(_build_cli_docx(lines))
    make_digital_pdf(["\n".join(lines)], dest=match_pdf)
    make_digital_pdf(["\n".join([lines[0], "Tổng giá trị hợp đồng là 900.000.000 VNĐ."])], dest=tampered_pdf)

    json_out = tmp_path / "out" / "tier2.json"

    # Matching text in Tier 2 -> REVIEW_REQUIRED -> --fail-on any exits 1, --fail-on medium exits 0
    rc_any = main([
        "compare", str(orig_docx), str(match_pdf),
        "--docx-mode", "text_only",
        "--ocr", "off",
        "--dpi", "72",
        "--output-json", str(json_out),
    ])
    captured = capsys.readouterr()
    assert rc_any == EXIT_THRESHOLD_EXCEEDED
    assert "Word (.docx) vs PDF [văn bản thuần]" in captured.out
    assert "không phát hiện khác biệt hình ảnh" not in captured.out
    assert "CẦN RÀ SOÁT" in captured.out

    report = ComparisonReport.model_validate_json(json_out.read_text(encoding="utf-8"))
    assert report.metadata.comparison_mode == "docx_vs_pdf"
    assert report.metadata.docx_mode is DocxMode.TEXT_ONLY
    assert report.verdict is Verdict.REVIEW_REQUIRED

    rc_med = main([
        "compare", str(orig_docx), str(match_pdf),
        "--docx-mode", "text_only",
        "--ocr", "off",
        "--no-visual",
        "--fail-on", "medium",
        "--quiet",
    ])
    assert rc_med == EXIT_OK

    # Tampered price in Tier 2 -> HIGH_RISK_ALERT -> --fail-on critical exits 1
    rc_crit = main([
        "compare", str(orig_docx), str(tampered_pdf),
        "--docx-mode", "text_only",
        "--ocr", "off",
        "--no-visual",
        "--fail-on", "critical",
    ])
    captured_tampered = capsys.readouterr()
    assert rc_crit == EXIT_THRESHOLD_EXCEEDED
    assert "CẢNH BÁO RỦI RO CAO" in captured_tampered.out
    assert "trang PDF 1" in captured_tampered.out
    assert "(thêm)" not in captured_tampered.out


def test_cli_compare_docx_mode_auto_tier1_runs_converter_outside_rlimit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    make_digital_pdf: Any,
) -> None:
    import os

    lines = [
        "HỢP ĐỒNG CUNG CẤP DỊCH VỤ SỐ 99/2026",
        "Giá trị thanh toán: 200.000.000 VNĐ.",
    ]
    orig_docx = tmp_path / "contract.docx"
    mod_pdf = tmp_path / "contract_signed.pdf"
    pdf_bytes = make_digital_pdf(["\n".join(lines)], dest=mod_pdf)
    orig_docx.write_bytes(_build_cli_docx(lines))

    parent_pid = os.getpid()
    converter_pids: list[int] = []

    def fake_convert(data: bytes, **kwargs: Any) -> DocxConversionResult:
        converter_pids.append(os.getpid())
        return DocxConversionResult(
            success=True,
            engine="libreoffice",
            pdf_bytes=pdf_bytes,
        )

    monkeypatch.setattr(service_module, "convert_docx_to_pdf", fake_convert)

    rc = main([
        "compare", str(orig_docx), str(mod_pdf),
        "--docx-mode", "auto",
        "--ocr", "off",
        "--dpi", "72",
    ])
    captured = capsys.readouterr()
    assert rc == EXIT_OK
    # Phase-2 converter MUST run in parent process, never inside RLIMIT_AS PdfWorker.
    assert converter_pids == [parent_pid]
    assert "AN TOÀN - KHỚP 100%" in captured.out
    assert "Word (.docx) -> PDF [libreoffice]" in captured.out
    assert captured.err == ""


def test_cli_compare_docx_invalid_inputs_return_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sample_contract_original_bytes: bytes,
) -> None:
    pdf_file = tmp_path / "valid.pdf"
    pdf_file.write_bytes(sample_contract_original_bytes)

    valid_docx = tmp_path / "valid.docx"
    valid_docx.write_bytes(_build_cli_docx(["Hợp đồng hợp lệ."]))

    legacy_doc = tmp_path / "legacy.doc"
    legacy_doc.write_bytes(OLE2_MAGIC + b"\x00" * 32 + "WordDocument".encode("utf-16-le") + b"\x00" * 32)

    macro_docm = tmp_path / "macro.docm"
    macro_docm.write_bytes(_build_cli_docx(["Macro"], extra_parts={"word/vbaProject.bin": b"VBA"}))

    encrypted_docx = tmp_path / "encrypted.docx"
    encrypted_docx.write_bytes(OLE2_MAGIC + b"\x00" * 32 + "EncryptedPackage".encode("utf-16-le") + b"\x00" * 32)

    # 1. Legacy .doc
    assert main(["compare", str(legacy_doc), str(pdf_file)]) == EXIT_INVALID_INPUT
    assert "UNSUPPORTED_DOC_FORMAT" in capsys.readouterr().err

    # 2. Macro .docm
    assert main(["compare", str(macro_docm), str(pdf_file)]) == EXIT_INVALID_INPUT
    assert "MACRO_ENABLED_DOCX" in capsys.readouterr().err

    # 3. Encrypted .docx
    assert main(["compare", str(encrypted_docx), str(pdf_file)]) == EXIT_INVALID_INPUT
    assert "ENCRYPTED_DOCX" in capsys.readouterr().err

    # 4. .docx placed in modified_pdf argument
    assert main(["compare", str(pdf_file), str(valid_docx)]) == EXIT_INVALID_INPUT
    assert "MODIFIED_MUST_BE_PDF" in capsys.readouterr().err

    # 5. Invalid --docx-mode choice
    assert main(["compare", str(valid_docx), str(pdf_file), "--docx-mode", "bogus"]) == EXIT_INVALID_INPUT
    assert capsys.readouterr().err != ""


def test_should_fail_report_and_summary_for_docx_font_drift_and_anomalies(
    monkeypatch: pytest.MonkeyPatch,
    make_digital_pdf: Any,
) -> None:
    # Build a Tier-1 font-drift report (1-page converted PDF vs 2-page modified PDF with identical text)
    para_a = "Điều 1. Bên A và Bên B thỏa thuận ký kết hợp đồng cung cấp dịch vụ."
    para_b = "Điều 2. Các bên thực hiện đúng quyền và nghĩa vụ theo hợp đồng này."
    docx_bytes = _build_cli_docx([para_a, para_b])
    converted_1p = make_digital_pdf([f"{para_a}\n{para_b}"])
    modified_2p = make_digital_pdf([para_a, para_b])

    monkeypatch.setattr(
        service_module,
        "convert_docx_to_pdf",
        lambda *a, **kw: DocxConversionResult(
            success=True,
            engine="ms_word",
            pdf_bytes=converted_1p,
        ),
    )

    svc = ComparisonService()
    drift_report = svc.compare_bytes(
        docx_bytes,
        modified_2p,
        orig_name="hop_dong.docx",
        mod_name="hop_dong_ky.pdf",
        ocr_mode=OcrMode.OFF,
        visual_scope=VisualScope.CHANGED_ONLY,
        visual_dpi=72,
        docx_mode=DocxMode.AUTO,
    )
    assert drift_report.metadata.comparison_mode == "docx_via_pdf"
    assert drift_report.metadata.page_count_diff == 1
    assert drift_report.verdict is Verdict.REVIEW_REQUIRED

    # Font drift REVIEW_REQUIRED fails --fail-on any, but does NOT falsely fail medium/high/critical
    assert should_fail_report(drift_report, "any") is True
    assert should_fail_report(drift_report, "medium") is False
    assert should_fail_report(drift_report, "high") is False
    assert should_fail_report(drift_report, "critical") is False

    summary_drift = format_terminal_summary(drift_report)
    assert "Word (.docx) -> PDF [ms_word]" in summary_drift

    # Tier-2 report with a DOCX vanished-text anomaly shows 'Word .docx' location and fails --fail-on critical
    vanished_docx = _build_cli_docx(
        [para_a],
        extra_body_xml="<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Điều khoản ẩn bí mật</w:t></w:r></w:p>",
    )
    mod_1p = make_digital_pdf([para_a])
    anom_report = svc.compare_bytes(
        vanished_docx,
        mod_1p,
        orig_name="vanished.docx",
        mod_name="mod.pdf",
        ocr_mode=OcrMode.OFF,
        visual_scope=VisualScope.NONE,
        docx_mode=DocxMode.TEXT_ONLY,
    )
    assert should_fail_report(anom_report, "critical") is True
    summary_anom = format_terminal_summary(anom_report)
    assert "Word (.docx) vs PDF [văn bản thuần]" in summary_anom
    assert "Word .docx" in summary_anom
    assert "docx_vanished_text" in summary_anom


# ---------------------------------------------------------------------------
# BUG-M4: OCR-lost links separated from digital link tampering
# ---------------------------------------------------------------------------


def test_compare_page_links_separates_ocr_lost_links_from_digital_changes() -> None:
    link_a = PdfLink(fingerprint="fp-a", description="URI mailto:minh.anh@example.com")
    link_b = PdfLink(fingerprint="fp-b", description="URI https://example.org/terms")
    link_evil = PdfLink(fingerprint="fp-evil", description="URI https://phishing.example.net")

    def _page(page_num: int, method: ExtractionMethod, links: list[PdfLink]) -> ExtractedPage:
        return ExtractedPage(
            page_num=page_num,
            width=595.0,
            height=842.0,
            raw_text="Sample text",
            normalized_text="Sample text",
            extraction_method=method,
            links=links,
        )

    def _pair(slot: int, page_num: int) -> PageDiffSummary:
        return PageDiffSummary(
            slot_index=slot,
            page_original=page_num,
            page_modified=page_num,
            status="matched",
            strict_similarity=100.0,
            normalized_similarity=100.0,
            exact_match=True,
            change_count=0,
            deleted_chars=0,
            inserted_chars=0,
        )

    orig_doc = ExtractedDocument(
        filename="orig.pdf",
        page_count=4,
        pages=[
            _page(1, ExtractionMethod.DIGITAL, [link_a, link_b]),  # lost on OCR scan
            _page(2, ExtractionMethod.DIGITAL, [link_a]),          # stripped on digital PDF
            _page(3, ExtractionMethod.DIGITAL, [link_a]),          # altered link on OCR page
            _page(4, ExtractionMethod.DIGITAL, []),                # added link on OCR page
        ],
    )
    mod_doc = ExtractedDocument(
        filename="mod.pdf",
        page_count=4,
        pages=[
            _page(1, ExtractionMethod.OCR, []),
            _page(2, ExtractionMethod.DIGITAL, []),
            _page(3, ExtractionMethod.OCR, [link_evil]),
            _page(4, ExtractionMethod.OCR, [link_evil]),
        ],
    )
    pages = [_pair(i, i + 1) for i in range(4)]

    link_changes, ocr_lost_links = service_module._compare_page_links(orig_doc, mod_doc, pages)

    # Page 1: 2 links lost on OCR scan -> ocr_lost_links only (NOT link_changes)
    assert len(ocr_lost_links) == 2
    assert all("trang 1/1" in item and "scan OCR" in item for item in ocr_lost_links)
    assert any("mailto:minh.anh@example.com" in item for item in ocr_lost_links)
    assert any("https://example.org/terms" in item for item in ocr_lost_links)

    # Pages 2, 3, 4: digital removal + OCR modified/injected links -> link_changes
    assert len(link_changes) == 3
    assert any("trang 2/2" in item for item in link_changes)
    assert any("trang 3/3" in item and "https://phishing.example.net" in item for item in link_changes)
    assert any("trang 4/4" in item and "https://phishing.example.net" in item for item in link_changes)


def test_service_digital_vs_ocr_scan_lost_links_is_review_required_not_high_risk(
    monkeypatch: pytest.MonkeyPatch,
    sample_scanned_contract_bytes: bytes,
) -> None:
    clause = "Hợp đồng dịch vụ số 01/2026 — Liên hệ minh.anh@example.com."

    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=300)
        page.insert_text((20, 40), clause, fontsize=11)
        digital_no_links = doc.tobytes()
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(20, 50, 200, 70),
                "uri": "mailto:minh.anh@example.com",
            }
        )
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(20, 80, 200, 100),
                "uri": "https://example.org/terms",
            }
        )
        digital_with_links = doc.tobytes()

    # Scanned page with an injected malicious /Link annotation
    with pymupdf.open(stream=sample_scanned_contract_bytes, filetype="pdf") as scan_doc:
        scan_doc[0].insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(20, 50, 200, 70),
                "uri": "https://phishing.example.net/steal",
            }
        )
        scanned_with_injected_link = scan_doc.tobytes()

    monkeypatch.setattr(extractor_module, "_run_page_ocr", lambda page, ocr_lang, ocr_dpi: clause)

    svc = ComparisonService()

    # 1. Digital PDF with 2 links vs OCR scanned PDF with 0 links -> REVIEW_REQUIRED (not HIGH_RISK_ALERT)
    scan_report = svc.compare_bytes(
        digital_with_links,
        sample_scanned_contract_bytes,
        ocr_mode=OcrMode.AUTO,
        ocr_lang="eng",
        visual_scope=VisualScope.NONE,
    )
    assert scan_report.page_diffs[0].extraction_method_original is ExtractionMethod.DIGITAL
    assert scan_report.page_diffs[0].extraction_method_modified is ExtractionMethod.OCR
    assert scan_report.metadata.checks.link_changes == []
    assert scan_report.verdict is Verdict.REVIEW_REQUIRED
    assert "mất 2 liên kết PDF trên trang scan OCR" in scan_report.verdict_summary
    assert any("scan OCR" in warning for warning in scan_report.metadata.warnings)
    assert should_fail_report(scan_report, "any") is True
    assert should_fail_report(scan_report, "high") is False

    # 2. Digital PDF with 2 links vs digital PDF with links stripped -> HIGH_RISK_ALERT
    digital_stripped_report = svc.compare_bytes(
        digital_with_links,
        digital_no_links,
        ocr_mode=OcrMode.OFF,
        visual_scope=VisualScope.NONE,
    )
    assert len(digital_stripped_report.metadata.checks.link_changes) == 1
    assert digital_stripped_report.verdict is Verdict.HIGH_RISK_ALERT
    assert should_fail_report(digital_stripped_report, "high") is True

    # 3. Digital PDF with 2 links vs OCR scanned PDF with injected link -> HIGH_RISK_ALERT
    injected_report = svc.compare_bytes(
        digital_with_links,
        scanned_with_injected_link,
        ocr_mode=OcrMode.AUTO,
        ocr_lang="eng",
        visual_scope=VisualScope.NONE,
    )
    assert len(injected_report.metadata.checks.link_changes) == 1
    assert "https://phishing.example.net/steal" in injected_report.metadata.checks.link_changes[0]
    assert injected_report.verdict is Verdict.HIGH_RISK_ALERT
    assert should_fail_report(injected_report, "high") is True
