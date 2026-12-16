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
    main,
    should_fail_report,
)
from pdf_checker.models import (
    ComparisonReport,
    ExtractionMethod,
    OcrMode,
    RiskLevel,
    Verdict,
    VisualScope,
)
from pdf_checker.security import PdfSecurityError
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
    make_digital_pdf: Any,
    sample_hidden_text_pdf_bytes: bytes,
) -> None:
    # 1. LOW-only formatting/whitespace change
    low_a = tmp_path / "low_a.pdf"
    low_b = tmp_path / "low_b.pdf"
    make_digital_pdf(["Điều 1. Nội dung hợp đồng chuẩn mực."], dest=low_a)
    make_digital_pdf(["Điều 1. Nội dung  hợp đồng chuẩn mực."], dest=low_b)

    assert main(["compare", str(low_a), str(low_b), "--quiet", "--fail-on", "any"]) == EXIT_THRESHOLD_EXCEEDED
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
    output.chmod(0o644)
    real_replace = cli_module.os.replace

    def fail_replace(source: Path, destination: Path) -> None:
        assert source.parent == destination.parent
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

    # When pdf_checker.api & uvicorn are available, serve launches uvicorn.run with exact host/port.
    fake_api = types.ModuleType("pdf_checker.api")
    fake_api.app = object()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pdf_checker.api", fake_api)
    monkeypatch.setattr("pdf_checker.cli.importlib.import_module", lambda name: fake_api)

    launched: dict[str, Any] = {}

    def fake_uvicorn_run(app_ref: str, host: str, port: int) -> None:
        launched["app_ref"] = app_ref
        launched["host"] = host
        launched["port"] = port

    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = fake_uvicorn_run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)

    rc = main(["serve", "--host", "127.0.0.1", "--port", "8765"])
    assert rc == EXIT_OK
    assert launched == {"app_ref": "pdf_checker.api:app", "host": "127.0.0.1", "port": 8765}
    assert main(["serve", "--host", "0.0.0.0"]) == EXIT_INVALID_INPUT
    assert main(["serve", "--host", "example.com"]) == EXIT_INVALID_INPUT
    assert launched["host"] == "127.0.0.1"
    assert main(["serve", "--host", "::1"]) == EXIT_OK
    assert launched["host"] == "::1"
    assert main(["serve", "--host", "0.0.0.0", "--allow-non-loopback"]) == EXIT_OK
    assert launched["host"] == "0.0.0.0"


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
        check=False,
    )
    assert ver_proc.returncode == EXIT_OK
    assert __version__ in ver_proc.stdout

    # 2. python -m pdf_checker compare identical -> exit 0
    ok_proc = subprocess.run(
        [sys.executable, "-m", "pdf_checker", "compare", str(orig), str(orig)],
        capture_output=True,
        text=True,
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
        check=False,
    )
    assert diff_proc.returncode == EXIT_THRESHOLD_EXCEEDED
    assert diff_proc.stdout == ""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["verdict"] == "HIGH_RISK_ALERT"

    # 4. Console script `pdfcheck` installed in .venv
    pdfcheck_bin = Path(sys.executable).parent / "pdfcheck"
    if pdfcheck_bin.is_file():
        err_proc = subprocess.run(
            [str(pdfcheck_bin), "compare", str(tmp_path / "does_not_exist.pdf"), str(orig)],
            capture_output=True,
            text=True,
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
    import errno
    import mmap
    import multiprocessing
    import os
    import resource

    from pdf_checker.security import PDF_WORKER_MEMORY_BYTES

    assert os.getppid() == service.parent_pid
    assert multiprocessing.get_start_method() == "spawn"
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
