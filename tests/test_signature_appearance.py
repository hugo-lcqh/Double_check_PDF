"""Exercise signature text from real PDF widgets, flattened PDF pages, and anti-spoofing guards."""

import pymupdf
import pytest

from pdf_checker.diff_engine import compute_diff
from pdf_checker.models import (
    ChangeType,
    ComparisonReport,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    RiskLevel,
    Verdict,
)
from pdf_checker.reporter import render_html_report, render_json_report
from pdf_checker.risk_analyzer import analyze_changes
from pdf_checker.service import ComparisonService
from test_service_word_vs_pdf import _build_simple_docx

BODY = "Supplier tax registration MST: 0108123456"
SIGNATURE = (
    "Digitally signed by ACME COMPANY",
    "Date: 2026.12.14 13:45:00",
    "Location: your signing location",
    "Reason: I am the author of this document",
    "DN: C=VN, L=TPHCM, CN=ACME COMPANY",
    "OID.0.9.2342.19200300.100.1.1=MST:0100000001",
)


def _make_pdf(
    body: str = BODY, *, widgets: int = 0, flat_lines: tuple[str, ...] = (),
    rotate_and_crop: bool = False,
) -> bytes:
    with pymupdf.open() as document:
        page = document.new_page()
        if rotate_and_crop:
            page.set_cropbox(pymupdf.Rect(30, 30, 500, 750))
        page.insert_text((70, 60), body)
        for i, line in enumerate(flat_lines):
            page.insert_text((70, 100 + 14 * i), line)
        font = page.insert_font(fontname="helv")
        for index in range(widgets):
            top = 250 + 140 * index
            widget = pymupdf.Widget()
            widget.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
            widget.field_name = f"Signature{index}"
            widget.rect = pymupdf.Rect(60, top, 420, top + 120)
            annot = page.add_widget(widget)
            # Give MuPDF a signature value so it retains the supplied appearance.
            document.xref_set_key(annot.xref, "V", "<< /Type /Sig /ByteRange [0 0 0 0] /Contents <00> >>")
            appearance = int(document.xref_get_key(annot.xref, "AP/N")[1].split()[0])
            document.xref_set_key(appearance, "Resources", f"<< /Font << /F0 {font} 0 R >> >>")
            lines = [
                f"1 0 0 1 10 {100 - 15 * i} Tm <{line.encode('ascii').hex()}> Tj"
                for i, line in enumerate(SIGNATURE)
            ]
            document.update_stream(appearance, ("\n".join(["BT /F0 9 Tf", *lines, "ET"])).encode("ascii"))
        if rotate_and_crop:
            page.set_rotation(90)
        return document.tobytes()


def _make_custom_sig_widget_pdf(
    *,
    body: str = BODY,
    widget_rect: pymupdf.Rect,
    widget_lines: tuple[str, ...] = (),
    page_extra_lines: tuple[tuple[tuple[float, float], str], ...] = (),
) -> bytes:
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((70, 60), body)
        for pos, text in page_extra_lines:
            page.insert_text(pos, text)
        font = page.insert_font(fontname="helv")
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
        widget.field_name = "SignatureCustom"
        widget.rect = widget_rect
        annot = page.add_widget(widget)
        document.xref_set_key(annot.xref, "V", "<< /Type /Sig /ByteRange [0 0 0 0] /Contents <00> >>")
        appearance = int(document.xref_get_key(annot.xref, "AP/N")[1].split()[0])
        document.xref_set_key(appearance, "Resources", f"<< /Font << /F0 {font} 0 R >> >>")
        start_y = max(20.0, widget_rect.height - 16.0)
        stream_lines = ["BT /F0 8 Tf"]
        for i, line in enumerate(widget_lines):
            stream_lines.append(
                f"1 0 0 1 8 {start_y - 12 * i:.1f} Tm <{line.encode('ascii').hex()}> Tj"
            )
        stream_lines.append("ET")
        document.update_stream(appearance, "\n".join(stream_lines).encode("ascii"))
        return document.tobytes()


def _compare(modified: bytes, original_format: str) -> ComparisonReport:
    original = _make_pdf() if original_format == "pdf" else _build_simple_docx([BODY])
    return ComparisonService().compare_bytes(
        original, modified, orig_name=f"original.{original_format}",
        ocr_mode="off", docx_mode="text_only", visual_scope="none",
    )


@pytest.mark.parametrize("original_format", ["pdf", "docx"])
@pytest.mark.parametrize("with_widget", [True, False])
def test_signature_only_is_one_informational_change(original_format: str, with_widget: bool) -> None:
    modified = _make_pdf(widgets=1) if with_widget else _make_pdf(flat_lines=SIGNATURE)
    report = _compare(modified, original_format)

    signature, = report.changes
    assert signature.change_type is ChangeType.SIGNATURE_ADDED
    assert signature.risk_level is RiskLevel.LOW
    assert signature.risk_codes == ["DIGITAL_SIGNATURE_ADDED"]
    assert signature.page_modified == 1
    assert all(line in signature.modified_text for line in SIGNATURE)
    assert report.risk_summary.low == report.page_diffs[0].change_count == 1
    assert report.risk_summary.critical == report.risk_summary.high == 0
    assert report.verdict is Verdict.REVIEW_REQUIRED

    tokens = report.page_diffs[0].inline_tokens
    assert "".join(t.text for t in tokens if t.op != "insert") == BODY
    assert "".join(t.text for t in tokens if t.op != "delete") == BODY + "\n" + "\n".join(SIGNATURE)
    assert "Có chữ ký số được thêm vào (Trang 1)" in render_json_report(report)
    assert "Có chữ ký số được thêm vào" in render_html_report(report)


@pytest.mark.parametrize("original_format", ["pdf", "docx"])
def test_body_tax_id_change_stays_critical_with_a_real_signature(original_format: str) -> None:
    modified = _make_pdf(BODY.replace("0108123456", "0108123457"), widgets=1)
    report = _compare(modified, original_format)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical == 1
    body_change, signature = report.changes
    assert "PARTY_OR_BANK_CHANGED" in body_change.risk_codes
    assert signature.change_type is ChangeType.SIGNATURE_ADDED


@pytest.mark.parametrize("with_widget", [True, False])
def test_body_markers_do_not_exempt_unrelated_tax_text(with_widget: bool) -> None:
    # A genuine widget prevents fallback even for a complete marker cluster elsewhere.
    body_lines = SIGNATURE if with_widget else ("Digitally signed by MST: 0100000001",)
    report = _compare(_make_pdf(widgets=int(with_widget), flat_lines=body_lines), "pdf")
    signatures = [c for c in report.changes if c.change_type is ChangeType.SIGNATURE_ADDED]
    assert len(signatures) == int(with_widget)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert any("PARTY_OR_BANK_CHANGED" in change.risk_codes for change in report.changes)


def test_two_widgets_on_one_page_are_two_items_and_existing_ones_are_unchanged() -> None:
    modified = _make_pdf(widgets=2)
    report = _compare(modified, "pdf")
    assert [change.change_type for change in report.changes] == [ChangeType.SIGNATURE_ADDED] * 2
    same = ComparisonService().compare_bytes(modified, modified, ocr_mode="off", visual_scope="none")
    assert same.changes == []


def test_widget_bounds_follow_rotated_and_cropped_page_coordinates() -> None:
    modified = _make_pdf(widgets=1, rotate_and_crop=True)
    report = _compare(modified, "pdf")
    signature, = report.changes
    assert signature.change_type is ChangeType.SIGNATURE_ADDED
    assert SIGNATURE[-1] in signature.modified_text


def _make_tight_foxit_widget_pdf(
    *, trailing_overflow_lines: tuple[str, ...], extend_far_outside: str | None = None,
) -> bytes:
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((72, 265), BODY)
        font = page.insert_font(fontname="helv")
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
        widget.field_name = "Signature_0"
        # Match Foxit signature appearance dimensions (119.388 x 81.767 pt).
        widget.rect = pymupdf.Rect(129.901, 275.309, 249.289, 357.076)
        annot = page.add_widget(widget)
        document.xref_set_key(annot.xref, "V", "<< /Type /Sig /ByteRange [0 0 0 0] /Contents <00> >>")
        appearance = int(document.xref_get_key(annot.xref, "AP/N")[1].split()[0])
        document.xref_set_key(appearance, "Resources", f"<< /Font << /F0 {font} 0 R >> >>")

        fontsize = 4.2
        box_width = widget.rect.width
        placed: list[tuple[float, str]] = []
        for line in trailing_overflow_lines:
            visible_w = pymupdf.get_text_length(line.rstrip(), fontname="helv", fontsize=fontsize)
            # All visible characters end inside rect.x1 (-0.4pt); trailing space crosses rect.x1 by ~0.7pt.
            placed.append((box_width - 0.4 - visible_w, line))
        placed.extend(
            [
                (10.0, "DN: C=VN, L=TPHCM, CN=ACME"),
                (10.0, "OID.0.9.2342.19200300.100.1.1=MST:0100000001"),
                (10.0, "Reason: I am the author of this document"),
                (10.0, "Date: 2026.12.14 15:56:14+07'00'"),
            ]
        )
        if extend_far_outside is not None:
            placed.append((60.0, extend_far_outside))

        stream_lines = [f"BT /F0 {fontsize} Tf"]
        for idx, (x_local, txt) in enumerate(placed):
            stream_lines.append(
                f"1 0 0 1 {x_local:.2f} {72 - 9 * idx} Tm <{txt.encode('ascii').hex()}> Tj"
            )
        stream_lines.append("ET")
        document.update_stream(appearance, "\n".join(stream_lines).encode("ascii"))
        return document.tobytes()


@pytest.mark.parametrize("original_format", ["pdf", "docx"])
def test_tight_widget_trailing_whitespace_overhang_keeps_one_low_signature(
    original_format: str,
) -> None:
    modified = _make_tight_foxit_widget_pdf(
        trailing_overflow_lines=(
            "Digitally signed by CONG TY CO ",
            "TU THUONG MAI DICH VU DU ",
        )
    )
    report = _compare(modified, original_format)

    signature, = report.changes
    assert signature.change_type is ChangeType.SIGNATURE_ADDED
    assert signature.risk_level is RiskLevel.LOW
    assert signature.risk_codes == ["DIGITAL_SIGNATURE_ADDED"]
    assert "Digitally signed by CONG TY CO" in signature.modified_text
    assert "TU THUONG MAI DICH VU DU" in signature.modified_text
    assert report.risk_summary.critical == 0
    assert report.risk_summary.high == 0
    assert report.verdict is Verdict.REVIEW_REQUIRED


def test_line_extending_far_beyond_widget_rect_is_not_exempted() -> None:
    modified = _make_tight_foxit_widget_pdf(
        trailing_overflow_lines=("Digitally signed by CONG TY CO ",),
        extend_far_outside="Supplier account changed MST: 0109999999",
    )
    report = _compare(modified, "pdf")
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 1
    assert any("PARTY_OR_BANK_CHANGED" in c.risk_codes for c in report.changes)


def test_page_added_with_signature_splits_body_and_signature_item() -> None:
    original = _make_pdf("Page 1 body")
    with (
        pymupdf.open(stream=_make_pdf("Page 1 body")) as base_doc,
        pymupdf.open(stream=_make_pdf("Page 2 body", widgets=1)) as added_doc,
    ):
        base_doc.insert_pdf(added_doc)
        modified = base_doc.tobytes()

    report = ComparisonService().compare_bytes(original, modified, ocr_mode="off", visual_scope="none")
    page2_changes = [c for c in report.changes if c.page_modified == 2]
    assert [c.change_type for c in page2_changes] == [
        ChangeType.PAGE_ADDED,
        ChangeType.SIGNATURE_ADDED,
    ]
    assert page2_changes[0].modified_text == "Page 2 body"
    assert page2_changes[1].risk_level is RiskLevel.LOW
    assert report.page_diffs[1].change_count == 2


def test_oversized_full_page_sig_widget_is_rejected_and_stays_critical() -> None:
    """A blanket /Sig widget covering the page must never exempt altered contract clauses."""
    modified = _make_custom_sig_widget_pdf(
        body=BODY.replace("0108123456", "0109999999"),
        widget_rect=pymupdf.Rect(10, 10, 585, 830),
        widget_lines=SIGNATURE,
        page_extra_lines=[((70, 140), "Total payment discount 500,000,000 VND")],
    )
    report = _compare(modified, "pdf")
    assert all(c.change_type is not ChangeType.SIGNATURE_ADDED for c in report.changes)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 1
    assert any(
        "PARTY_OR_BANK_CHANGED" in c.risk_codes or "FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes
        for c in report.changes
    )


def test_sig_widget_without_signature_markers_is_rejected_and_stays_critical() -> None:
    """A normal-sized /Sig widget containing only contract text (no signature markers) must fail closed."""
    modified = _make_custom_sig_widget_pdf(
        widget_rect=pymupdf.Rect(60, 250, 380, 350),
        widget_lines=(
            "Payment penalty waived 100% of total price",
            "Transfer bank account STK: 010987654321",
        ),
    )
    report = _compare(modified, "pdf")
    assert all(c.change_type is not ChangeType.SIGNATURE_ADDED for c in report.changes)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 1
    assert any(
        "FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes or "PARTY_OR_BANK_CHANGED" in c.risk_codes
        for c in report.changes
    )


def test_sig_widget_with_smuggled_clause_fails_closed_to_critical() -> None:
    """Even with genuine signature markers inside a valid /Sig rect, smuggled financial terms fail closed."""
    modified = _make_custom_sig_widget_pdf(
        widget_rect=pymupdf.Rect(60, 250, 380, 370),
        widget_lines=(
            *SIGNATURE,
            "Penalty fee reduced by 50% USD 10,000",
        ),
    )
    report = _compare(modified, "pdf")
    assert all(c.change_type is not ChangeType.SIGNATURE_ADDED for c in report.changes)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 1
    assert any("FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes for c in report.changes)


@pytest.mark.parametrize(
    "spoofed_lines",
    [
        (
            "Digitally signed by ACME discount 1,000,000 VND",
            "Date: 2026.12.14 transfer STK 010987654321",
        ),
        (
            "Digitally signed by ACME discount 1,000,000 VND",
            "Date: 2026.12.14 13:45:00",
        ),
        (
            "Digitally signed by ACME COMPANY",
            "OID.0.9.2342.19200300.100.1.1=MST:0100000001 penalty waived 50%",
        ),
    ],
)
def test_flattened_prefix_spoofing_fails_closed_to_critical(spoofed_lines: tuple[str, ...]) -> None:
    """In flattened PDFs without /Sig fields, prefix-spoofed financial/bank lines must fail closed."""
    modified = _make_pdf(widgets=0, flat_lines=spoofed_lines)
    report = _compare(modified, "pdf")
    assert all(c.change_type is not ChangeType.SIGNATURE_ADDED for c in report.changes)
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 1
    assert any(
        "FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes
        or "PARTY_OR_BANK_CHANGED" in c.risk_codes
        or "NEGATION_FLIP" in c.risk_codes
        for c in report.changes
    )


def test_vietnamese_flattened_prefix_spoofing_fails_closed_to_critical() -> None:
    """Vietnamese financial/bank spoofing behind signature prefixes must fail closed."""
    base = "Điều khoản thanh toán chuẩn."
    spoofed = (
        f"{base}\n"
        "Digitally signed by ACME giảm giá 1.000.000 VNĐ\n"
        "Date: 2026.12.14 chuyển khoản STK 010987654321"
    )
    doc_a = ExtractedDocument(
        filename="a.pdf",
        page_count=1,
        pages=[
            ExtractedPage(
                page_num=1,
                width=595.0,
                height=842.0,
                raw_text=base,
                normalized_text=base,
                extraction_method=ExtractionMethod.DIGITAL,
            )
        ],
    )
    doc_b = ExtractedDocument(
        filename="b.pdf",
        page_count=1,
        has_signature_fields=False,
        pages=[
            ExtractedPage(
                page_num=1,
                width=595.0,
                height=842.0,
                raw_text=spoofed,
                normalized_text=spoofed,
                extraction_method=ExtractionMethod.DIGITAL,
            )
        ],
    )
    changes = analyze_changes(compute_diff(doc_a, doc_b).changes)
    assert changes
    assert all(c.change_type is not ChangeType.SIGNATURE_ADDED for c in changes)
    assert any(c.risk_level is RiskLevel.CRITICAL for c in changes)
    assert any(
        "FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes or "PARTY_OR_BANK_CHANGED" in c.risk_codes
        for c in changes
    )


def test_valid_signature_coexists_with_separate_body_financial_change() -> None:
    """A valid /Sig widget stays LOW while an unrelated body MST/amount edit stays CRITICAL."""
    modified = _make_pdf(
        body=BODY.replace("0108123456", "0109999999") + " - Total fee: 250,000,000 VND",
        widgets=1,
    )
    report = _compare(modified, "pdf")
    sig_changes = [c for c in report.changes if c.change_type is ChangeType.SIGNATURE_ADDED]
    critical_changes = [c for c in report.changes if c.risk_level is RiskLevel.CRITICAL]
    assert len(sig_changes) == 1
    assert sig_changes[0].risk_level is RiskLevel.LOW
    assert len(critical_changes) >= 1
    assert report.verdict is Verdict.HIGH_RISK_ALERT
