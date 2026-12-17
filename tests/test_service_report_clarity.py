"""Exercise the shared report contract through real PDF, Word and OCR comparisons."""

from pathlib import Path
from typing import Any

import pymupdf
import pytest
from fastapi.testclient import TestClient

from pdf_checker import report_items
from pdf_checker.api import create_app
from pdf_checker.cli import EXIT_THRESHOLD_EXCEEDED, main, should_fail_report
from pdf_checker.extractor import check_tesseract_availability
from pdf_checker.models import AnomalyType, ChangeType, ComparisonReport, ExtractionMethod, RiskLevel, Verdict
from pdf_checker.service import ComparisonService
from test_service_word_vs_pdf import _build_simple_docx


OPENING = "Opening conditions fix delivery and acceptance for this agreement."
CLOSING = "Jurisdiction remains with the appointed tribunal in case of disputes."
MOVED_BLOCK = "Independent laboratory staff verify all installed equipment before accepting the delivery."
BAD_AMOUNT = "1.000 VNĐ (Bằng chữ: Hai nghìn đồng chẵn)"


def _compare_api(client: TestClient, original: bytes, modified: bytes, extension: str) -> ComparisonReport:
    response = client.post(
        "/api/compare",
        files={"original_file": (f"original.{extension}", original), "modified_file": ("modified.pdf", modified)},
        data={"ocr_mode": "off", "visual_dpi": 72, "docx_mode": "text_only"},
    )
    assert response.status_code == 200, response.text
    return ComparisonReport.model_validate_json(response.content)


@pytest.mark.parametrize("extension", ["pdf", "docx"])
def test_whitespace_evidence_and_strict_threshold_match_in_api_and_cli(
    extension: str, pdf_factory: Any, tmp_path: Path,
) -> None:
    before = "Deliver the\u00a0goods in good condition."
    after = before.replace("\u00a0", " ")
    original = pdf_factory.digital([before]) if extension == "pdf" else _build_simple_docx([before])
    modified = pdf_factory.digital([after])
    if extension == "pdf":
        with pymupdf.open(stream=original, filetype="pdf") as probe:
            if " " not in probe[0].get_text():
                # Some system fonts (e.g. Windows Arial) map NBSP to the space glyph, so the fixture has no NBSP.
                pytest.skip("fixture font does not preserve NBSP in extracted PDF text")
    with TestClient(create_app()) as client:
        report = _compare_api(client, original, modified, extension)

    change, = report.changes
    assert change.whitespace_only and change.risk_level is RiskLevel.LOW
    assert (change.original_text, change.modified_text) == ("\u00a0", " ")
    assert report.page_diffs[0].change_count == 1
    assert report.risk_summary.total_changes == report.risk_summary.low == 0
    assert report.similarity.normalized_exact_match and not report.similarity.strict_exact_match
    assert report.verdict is Verdict.REVIEW_REQUIRED
    assert not should_fail_report(report, "medium")
    expected_visual_status = "completed" if extension == "pdf" else "skipped_docx_source"
    assert report.metadata.checks.visual_status == expected_visual_status

    original_path = tmp_path / f"original.{extension}"
    modified_path = tmp_path / "modified.pdf"
    output_path = tmp_path / "report.json"
    original_path.write_bytes(original)
    modified_path.write_bytes(modified)
    assert main([
        "compare", str(original_path), str(modified_path), "--docx-mode", "text_only",
        "--ocr", "off", "--dpi", "72", "--fail-on", "any", "--output-json", str(output_path), "--quiet",
    ]) == EXIT_THRESHOLD_EXCEEDED
    cli_report = ComparisonReport.model_validate_json(output_path.read_bytes())
    assert cli_report.model_dump(exclude={"metadata": {"compared_at"}}) == report.model_dump(
        exclude={"metadata": {"compared_at"}},
    )


def test_groups_and_amount_findings_survive_api_json_and_html_validation(pdf_factory: Any) -> None:
    original = pdf_factory.digital([BAD_AMOUNT])
    modified = pdf_factory.digital([
        BAD_AMOUNT,
        "Digitally signed by\nIndependent Verification Authority.",
        "PHỤ LỤC II\nHướng dẫn kiểm định chất lượng sản phẩm.",
    ])
    with TestClient(create_app()) as client:
        report = _compare_api(client, original, modified, "pdf")
        group, = report.page_groups
        assert group.document_side == "modified"
        assert [member.page_num for member in group.members] == [2, 3]
        assert [member.page_kind for member in group.members] == ["digital_signature", "appendix"]
        assert [member.change_ids for member in group.members] == [[change.id] for change in report.changes]
        assert [slot.status for slot in report.page_diffs] == ["matched", "added", "added"]
        assert report.risk_summary.total_changes == report.risk_summary.critical == 1
        assert report.risk_summary.anomaly_count == 2
        assert [anomaly.document_side for anomaly in report.anomalies] == ["original", "modified"]
        assert len({anomaly.id for anomaly in report.anomalies}) == 2
        for anomaly in report.anomalies:
            assert anomaly.anomaly_type is AnomalyType.AMOUNT_WORDS_MISMATCH
            assert anomaly.risk_level is RiskLevel.CRITICAL
            assert anomaly.amount_words is not None
            assert (anomaly.page_num, anomaly.amount_words.location_kind) == (1, "pdf")
            assert (anomaly.amount_words.digits_amount, anomaly.amount_words.words_amount) == (1000, 2000)

        payload = report.model_dump(mode="json")
        assert client.post("/api/report/html", json=payload).status_code == 200
        payload["page_groups"][0]["members"][0]["change_ids"] = ["absent"]
        assert client.post("/api/report/html", json=payload).status_code == 422
        payload = report.model_dump(mode="json")
        del payload["anomalies"][0]["amount_words"]
        assert client.post("/api/report/html", json=payload).status_code == 422


def test_word_text_only_keeps_original_offsets_and_checks_amounts_on_both_sides(pdf_factory: Any) -> None:
    original = _build_simple_docx([OPENING, MOVED_BLOCK, CLOSING, BAD_AMOUNT])
    modified = pdf_factory.digital([f"{OPENING}\n{CLOSING}\n{BAD_AMOUNT}"])
    with TestClient(create_app()) as client:
        report = _compare_api(client, original, modified, "docx")
    group, = report.page_groups
    member, = group.members
    change, = report.changes
    assert group.document_side == "original" and member.page_num is None
    assert member.change_ids == [change.id]
    assert change.page_original is None and change.char_offset_original == len(OPENING) + 1
    assert change.original_text.strip() == MOVED_BLOCK
    assert report.risk_summary.total_changes == 1
    assert [(a.document_side, a.page_num, a.amount_words.location_kind) for a in report.anomalies] == [
        ("original", None, "word_text"), ("modified", 1, "pdf"),
    ]
    assert len({anomaly.id for anomaly in report.anomalies}) == 2
    assert report.verdict is Verdict.HIGH_RISK_ALERT


def test_converted_word_uses_xml_for_findings_and_rendered_pdf_for_location(pdf_factory: Any) -> None:
    service = ComparisonService()
    original = service.inspect_docx_bytes(_build_simple_docx([
        OPENING, BAD_AMOUNT, "5.000 VNĐ (Bằng chữ: Sáu nghìn đồng)",
    ]))
    rendered = pdf_factory.digital([OPENING, BAD_AMOUNT, "7.000 VNĐ (Bằng chữ: Tám nghìn đồng)"])
    report = service.compare_hybrid_with_converted_pdf(original, rendered, rendered, ocr_mode="off", visual_dpi=72)
    report = ComparisonReport.model_validate_json(report.model_dump_json())
    assert report.metadata.comparison_mode == "docx_via_pdf"
    assert report.similarity.strict_exact_match and report.metadata.checks.visual_exact_match is True
    assert [(a.document_side, a.page_num, a.amount_words.location_kind, a.amount_words.digits_amount)
            for a in report.anomalies] == [
        ("original", 2, "converted_pdf", 1000), ("original", None, "word_text", 5000),
        ("modified", 2, "pdf", 1000), ("modified", 3, "pdf", 7000),
    ]
    assert report.risk_summary.total_changes == 0 and report.risk_summary.anomaly_count == 4
    assert len({anomaly.id for anomaly in report.anomalies}) == 4
    assert report.verdict is Verdict.HIGH_RISK_ALERT and should_fail_report(report, "critical")


@pytest.mark.parametrize("move_budget_exhausted", [False, True])
def test_move_projection_preserves_both_pages_and_reports_incomplete_budget(
    pdf_factory: Any, monkeypatch: pytest.MonkeyPatch, move_budget_exhausted: bool,
) -> None:
    if move_budget_exhausted:
        monkeypatch.setattr(report_items, "MOVE_WORK_LIMIT", 1)
    tail = "A written notice shall inform the recipient of the audit result."
    original = pdf_factory.digital([f"{OPENING}\n{MOVED_BLOCK}\n{tail}", f"{CLOSING}\n{OPENING}"])
    modified = pdf_factory.digital([f"{OPENING}\n{tail}", f"{CLOSING}\n{MOVED_BLOCK}\n{OPENING}"])
    report = ComparisonService().compare_bytes(original, modified, ocr_mode="off", visual_dpi=72)
    assert [(p.page_original, p.page_modified, p.change_count) for p in report.page_diffs] == [(1, 1, 1), (2, 2, 1)]
    assert report.verdict is not Verdict.SAFE_EXACT_MATCH
    assert report.metadata.checks.diff_incomplete is report.metadata.incomplete is move_budget_exhausted
    if move_budget_exhausted:
        assert [change.change_type for change in report.changes] == [ChangeType.DELETE, ChangeType.INSERT]
        assert any("đoạn di chuyển" in warning for warning in report.metadata.warnings)
    else:
        move, = report.changes
        assert (move.change_type, move.page_original, move.page_modified) == (ChangeType.MOVED, 1, 2)
        assert move.original_text.strip() == move.modified_text.strip() == MOVED_BLOCK
        assert report.risk_summary.total_changes == report.risk_summary.low == 1


@pytest.mark.parametrize("ocr_mode", ["off", "auto"])
def test_scanned_amounts_follow_ocr_verification(pdf_factory: Any, ocr_mode: str) -> None:
    if ocr_mode == "auto":
        available, languages = check_tesseract_availability()
        if not available or "vie" not in languages:
            pytest.skip("Tesseract with Vietnamese language data is required for this OCR case")
    scanned = pdf_factory.scanned(["Giá trị: 1000 VND\nBằng chữ: Hai nghìn đồng"])
    report = ComparisonService().compare_bytes(scanned, scanned, ocr_mode=ocr_mode, ocr_lang="vie", visual_dpi=72)
    assert report.metadata.checks.visual_exact_match is True
    assert report.metadata.checks.ocr_required
    if ocr_mode == "off":
        assert report.metadata.incomplete and not report.metadata.checks.ocr_complete
        assert not report.anomalies
        assert report.verdict is Verdict.REVIEW_REQUIRED
    else:
        assert report.metadata.checks.ocr_complete
        assert report.metadata.ocr_used_pages == ["original:1", "modified:1"]
        assert report.page_diffs[0].extraction_method_original is ExtractionMethod.OCR
        assert [a.document_side for a in report.anomalies] == ["original", "modified"]
        assert all(a.anomaly_type is AnomalyType.AMOUNT_WORDS_MISMATCH for a in report.anomalies)
        assert report.verdict is Verdict.HIGH_RISK_ALERT
