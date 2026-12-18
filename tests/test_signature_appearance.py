"""Tests for informational signature notes from ordinary PDF text changes."""

import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest

from pdf_checker import diff_engine
from pdf_checker.extractor import extract_document
from pdf_checker.models import RiskLevel, SIGNATURE_APPEARANCE_NOTE
from pdf_checker.reporter import render_html_report, render_json_report
from pdf_checker.service import ComparisonService
from pdf_checker.signature_appearance import _is_strict_dn_line
from test_service_word_vs_pdf import _build_simple_docx

BODY = "The parties agree to the terms set out in this agreement."
SIGNER = "Digitally signed by ACME"


def _make_pdf(*lines: str) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((70, 60 + 14 * i), line)
        return doc.tobytes()


@pytest.mark.parametrize("original_format", ["pdf", "docx"])
@pytest.mark.parametrize(("signature_line", "risk_code"), [
    ("OID.0.9.2342.19200300.100.1.1=MST:0100000001", "PARTY_OR_BANK_CHANGED"),
    ("Transfer bank account STK: 010987654321", "PARTY_OR_BANK_CHANGED"),
    ("Payment discount 1,000,000 VND", "FINANCIAL_OR_PERCENT_CHANGED"),
], ids=["mst", "bank-account", "amount"])
def test_signature_detection_preserves_risk_for_same_bytes(
    original_format: str, signature_line: str, risk_code: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _make_pdf(BODY) if original_format == "pdf" else _build_simple_docx([BODY])
    modified = _make_pdf(BODY, SIGNER, signature_line)
    service = ComparisonService()
    options = dict(orig_name=f"original.{original_format}", ocr_mode="off", docx_mode="text_only", visual_scope="none")
    report = service.compare_bytes(original, modified, **options)
    monkeypatch.setattr(diff_engine, "note_signature_changes", lambda changes: None)
    baseline = service.compare_bytes(original, modified, **options)

    change, = report.changes
    baseline_change, = baseline.changes
    assert change.risk_level is RiskLevel.CRITICAL
    assert risk_code in change.risk_codes
    assert change.risk_reasons == [*baseline_change.risk_reasons, SIGNATURE_APPEARANCE_NOTE]
    assert change.model_dump(exclude={"risk_reasons"}) == baseline_change.model_dump(exclude={"risk_reasons"})
    assert report.risk_summary == baseline.risk_summary
    assert report.verdict == baseline.verdict
    assert report.page_diffs == baseline.page_diffs
    assert report.page_groups == baseline.page_groups
    assert report.anomalies == baseline.anomalies
    assert SIGNATURE_APPEARANCE_NOTE in render_json_report(report)
    assert "Có thể có chữ ký số</span>" in render_html_report(report)


def test_widget_text_keeps_normal_page_reading_order() -> None:
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 60), BODY)
        page.insert_text((70, 400), "End of the agreement")
        font = page.insert_font(fontname="helv")
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
        widget.field_name = "Signature"
        widget.rect = pymupdf.Rect(60, 250, 420, 370)
        annot = page.add_widget(widget)
        doc.xref_set_key(annot.xref, "F", "4")
        doc.xref_set_key(annot.xref, "V", "<< /Type /Sig /ByteRange [0 0 0 0] /Contents <00> >>")
        appearance = int(doc.xref_get_key(annot.xref, "AP/N")[1].split()[0])
        doc.xref_set_key(appearance, "Resources", f"<< /Font << /F0 {font} 0 R >> >>")
        doc.update_stream(appearance, f"BT /F0 9 Tf 1 0 0 1 10 100 Tm ({SIGNER}) Tj ET".encode())
        data = doc.tobytes()

    page, = extract_document(data, ocr_mode="off").pages
    assert page.raw_text.splitlines() == [BODY, SIGNER, "End of the agreement"]


def test_unchanged_signature_text_does_not_annotate_other_changes() -> None:
    original = _make_pdf(BODY, SIGNER, "MST: 0108123456")
    modified = _make_pdf(BODY, SIGNER, "MST: 0109999999")
    report = ComparisonService().compare_bytes(original, modified, ocr_mode="off", visual_scope="none")
    change, = report.changes
    assert change.risk_level is RiskLevel.CRITICAL
    assert "PARTY_OR_BANK_CHANGED" in change.risk_codes
    assert SIGNATURE_APPEARANCE_NOTE not in change.risk_reasons


def test_dn_validation_rejects_adversarial_whitespace_in_bounded_time() -> None:
    valid = "DN: C=VN, L=TPHCM, CN=ACME, OID.0.9.2342.19200300.100.1.1=MST:0100000001"
    assert _is_strict_dn_line(valid)
    assert not _is_strict_dn_line("DN: C=VN, CN=ACME=OTHER")
    assert not _is_strict_dn_line("DN: CN=" + " " * 50_000 + "=")


@pytest.mark.parametrize(("pattern", "prefix", "suffix"), [
    ("_SIGNER_LINE_RE", "Digitally signed by", "X" * 111),
    ("_OID_LINE_RE", "OID.0.9.2342.19200300.100.1.1=", "!"),
    ("_DN_PREFIX_RE", "DN", ";"),
    ("_DN_KEY_RE", "CN", "="),
    ("_DN_VALUE_RE", "CN", "="),
])
def test_signature_regex_rejects_long_adversarial_line_quickly(pattern: str, prefix: str, suffix: str) -> None:
    code = """
import sys
from time import perf_counter
from pdf_checker import signature_appearance as signature

pattern, prefix, suffix = sys.argv[1:]
line = prefix + " " * (50_000 - len(prefix) - len(suffix)) + suffix
start = perf_counter()
assert not signature._has_signature_marker(line)
assert not getattr(signature, pattern).fullmatch(line)
assert perf_counter() - start < 0.2
"""
    subprocess.run(
        [sys.executable, "-c", code, pattern, prefix, suffix],
        cwd=Path(__file__).resolve().parents[1] / "src", check=True, timeout=5,
    )
