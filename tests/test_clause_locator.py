import json
import unicodedata

import pytest

from pdf_checker import clause_locator
from pdf_checker.clause_locator import ClauseLocator
from pdf_checker.diff_engine import compute_diff
from pdf_checker.models import ChangeType, ComparisonReport, ExtractedDocument, ExtractedPage
from pdf_checker.service import ComparisonService


@pytest.mark.parametrize(
    ("text", "heading"),
    [
        ("  Điều 3.1.2 — Đơn giá", "Điều 3.1.2 Đơn giá"),
        ("Article 2 Payment", "Article 2 Payment"),
        ("ARTICLE 3.\nPayment", "ARTICLE 3. Payment"),
        ("3.1.2.\nUnless otherwise agreed", "3.1.2. Unless otherwise agreed"),
        ("3.1.2 Unit price", "3.1.2 Unit price"),
        ("Phụ lục B1.\nBảng KPI", "Phụ lục B1. Bảng KPI"),
        ("APPENDIX B2. Supplier policies", "APPENDIX B2. Supplier policies"),
        ("Annex IV: Service levels", "Annex IV Service levels"),
        ("Schedule 2 – Service levels", "Schedule 2 Service levels"),
    ],
)
def test_heading_formats(text: str, heading: str) -> None:
    text = unicodedata.normalize("NFD", text)
    assert ClauseLocator([(1, text)]).heading_at(1, len(text)) == heading


@pytest.mark.parametrize(
    "line",
    [
        "Ngày 17.10.2026",
        "17.10.2026 Invoiced",
        "17.10.26. Invoiced",
        "50.000.000 (Năm mươi triệu đồng)",
        "50.000.000. Phí dịch vụ",
        "12.50 USD",
        "12.50. USD",
        "Trang 18 / 24",
        "18",
        "1. Please acknowledge receipt",
        "The payment described in Article 3",
        "Article 2 governs the late fee.",
        "Article 2 governs the late fee",
        "ARTICLE 2 GOVERNS THE LATE FEE.",
        "Điều 2 quy định phí trả chậm.",
        "Phụ lục của Hợp Đồng này.",
        "Appendix B governs the late fee.",
        "Schedule a review after receiving the report.",
        "3.1.2. Unit price ............... 8",
        "Article 2. Delivery" + "…" * 450 + " 15",
        "Article 2. Delivery" + "." * 600 + " 15",
    ],
)
def test_non_headings_do_not_replace_active_clause(line: str) -> None:
    text = f"3.1.2. Unit price\n{line}\nThe rate applies."
    assert ClauseLocator([(1, text)]).heading_at(1, len(text)) == "3.1.2. Unit price"


def test_deepest_recent_heading_carries_over_pages_and_resets_at_next_article() -> None:
    original = "Preamble\nArticle 3: Fees\n3.1. Payment\n3.1.2. " + "Fixed unit price " * 10
    continued = "The unit price covers labour.\nĐiều 4. Thuế\nNội dung mới"
    locator = ClauseLocator([(1, original), (2, ""), (3, continued)])
    assert locator.heading_at(1, 0) is None
    assert locator.heading_at(1, original.index("3.1. Payment")) == "3.1. Payment"
    deeper = locator.heading_at(1, len(original))
    assert deeper.startswith("3.1.2. Fixed unit price")
    assert len(deeper) <= 90 and deeper.endswith("…")
    assert locator.heading_at(2, 0) == locator.heading_at(3, 0) == deeper
    assert locator.heading_at(3, continued.index("Điều 4")) == "Điều 4. Thuế"
    assert locator.heading_at(3, len(continued) + 1) is None
    assert locator.heading_at(4, 0) is None


def test_scan_limits_do_not_label_unscanned_text(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Article 1. Fees\nArticle 2. Delivery"
    second = text.index("Article 2")
    monkeypatch.setattr(clause_locator, "MAX_TOTAL_CHARS", 2 * second + 4)
    locator = ClauseLocator([(1, text), (2, "Continued")])
    assert locator.heading_at(1, 0) == "Article 1. Fees"
    assert locator.heading_at(1, second) is None
    assert locator.heading_at(2, 0) is None

    monkeypatch.setattr(clause_locator, "MAX_TOTAL_CHARS", 2 * len(text) + 20)
    monkeypatch.setattr(clause_locator, "_MAX_HEADINGS", 1)
    locator = ClauseLocator([(1, text)])
    assert locator.heading_at(1, second - 1) == "Article 1. Fees"
    assert locator.heading_at(1, second) is None


def test_heading_scan_charges_parsing_to_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Article 2. Delivery " + "." * 440 + " 15"
    next_page = "Article 3. Fees"
    monkeypatch.setattr(clause_locator, "MAX_TOTAL_CHARS", len(text) + 2 * len(next_page))
    locator = ClauseLocator([(1, text), (2, next_page)])
    assert locator.heading_at(2, 0) is None


def test_reference_does_not_become_a_wrapped_title() -> None:
    text = "Article 1.\nArticle 2 governs the late fee.\nA different fee applies."
    assert ClauseLocator([(1, text)]).heading_at(1, len(text)) == "Article 1."


def test_report_json_labels_changes_on_the_continuation_page(pdf_factory) -> None:
    heading = "APPENDIX B1. KPI sheet"
    common = "Monthly assessments are conducted by the representative for each service."
    baseline = pdf_factory.digital([[heading, "Monthly performance criteria"], [common, "Penalty is 20%."]])
    revised = pdf_factory.digital([[heading, "Monthly performance criteria"], [common, "Penalty is 30%."]])
    report = ComparisonService().compare_bytes(baseline, revised, ocr_mode="off", visual_scope="none")
    data = json.loads(report.model_dump_json())
    change, = data["changes"]
    assert change["page_original"] == change["page_modified"] == 2
    assert change["clause_heading"] == heading
    assert change["clause_anchor"] == "original:1:0"
    change.pop("clause_heading")
    change.pop("clause_anchor")
    legacy_change = ComparisonReport.model_validate(data).changes[0]
    assert legacy_change.clause_heading is legacy_change.clause_anchor is None


def test_added_page_uses_revised_heading(pdf_factory) -> None:
    common = "Article 1. Main terms"
    baseline = pdf_factory.digital([common])
    revised = pdf_factory.digital([common, ["Annex B. Service levels", "The target is 99%."]])
    report = ComparisonService().compare_bytes(baseline, revised, ocr_mode="off", visual_scope="none")
    change, = report.changes
    assert change.change_type == ChangeType.PAGE_ADDED
    assert change.clause_heading == "Annex B. Service levels"
    assert change.clause_anchor == "modified:2:0"


def _document(texts: list[str], *, word: bool = False) -> ExtractedDocument:
    pages = [
        ExtractedPage(page_num=i, width=100, height=100, raw_text=text,
                      normalized_text=text, extraction_method="digital")
        for i, text in enumerate(texts, 1)
    ]
    return ExtractedDocument(
        filename="contract.docx" if word else "contract.pdf",
        source_format="docx" if word else "pdf", docx_headers_footers=["Contract header"] if word else [],
        page_count=len(pages), pages=pages,
    )


@pytest.mark.parametrize("word", [False, True])
@pytest.mark.parametrize(("number_a", "number_b"), [("2", "9"), ("2", "20"), ("20", "2"), ("3.1", "3.1.2")])
def test_renumbered_heading_uses_location(number_a: str, number_b: str, word: bool) -> None:
    common = "Article 1. Fees\nThe fee is due on the last working day.\n"
    original = _document([common + f"Article {number_a}. Payment\nWritten notice is required."], word=word)
    revised = _document([common + f"Article {number_b}. Payment\nWritten notice is required."])
    change, = compute_diff(original, revised).changes
    assert change.clause_heading is change.clause_anchor is None


def test_renumbering_can_insert_at_the_start_of_a_numbered_heading() -> None:
    original = _document(["3.1. Payment\nWritten notice is required."])
    revised = _document(["13.1. Payment\nWritten notice is required."])
    change, = compute_diff(original, revised).changes
    assert change.clause_heading is change.clause_anchor is None


def test_equal_headings_at_different_offsets_have_distinct_anchors() -> None:
    first = "Article 2. Payment\nThe rate is 20%.\nThe fee is 40 USD.\n"
    second = "Article 2. Payment\nThe fixed fee is 100 USD."
    original = _document([first + second])
    revised = _document([first.replace("20%", "30%").replace("40 USD", "50 USD") + second.replace("100", "900")])
    first_rate, first_fee, second_fee = compute_diff(original, revised).changes
    assert {change.clause_heading for change in (first_rate, first_fee, second_fee)} == {"Article 2. Payment"}
    assert first_rate.clause_anchor == first_fee.clause_anchor == "original:1:0"
    assert second_fee.clause_anchor == f"original:1:{len(first)}"


def test_stream_uses_offsets_before_header_removal_and_page_mapping() -> None:
    terms = "The monthly fee is due on the last working day."
    after = "Article 2. Service levels\nStandard delivery applies.\nArticle 3. Renewal\nWritten notice is required."
    original = _document([f"Article 1. Fees\n{terms}\n{after}"], word=True)
    revised = _document([
        f"Contract header\nArticle 1. Fees\n{terms}",
        "Contract header\n" + after.replace(
            "Standard delivery applies.", "Standard delivery applies.\nPremium service is available.",
        ).replace("Written notice is required.", "Written notice is mandatory."),
    ])
    changes = compute_diff(original, revised).changes
    insert = next(change for change in changes if "Premium service" in change.modified_text)
    replace = next(change for change in changes if change.change_type == ChangeType.REPLACE)
    assert insert.change_type == ChangeType.INSERT
    assert insert.clause_heading == "Article 2. Service levels"
    assert insert.clause_anchor == "modified:2:0"
    assert replace.page_original is None and replace.clause_heading == "Article 3. Renewal"
    assert replace.clause_anchor == f"original:stream:{original.pages[0].raw_text.index('Article 3')}"
