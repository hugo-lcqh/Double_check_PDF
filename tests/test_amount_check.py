"""Detect internal Vietnamese amount discrepancies from extracted text."""

import unicodedata

import pytest

from pdf_checker import amount_check
from pdf_checker.amount_check import MAX_AMOUNT_ANOMALIES_DOCX, detect_amount_mismatches
from pdf_checker.amount_words import MAX_AMOUNT
from pdf_checker.extractor import extract_document
from pdf_checker.hidden_text import MAX_ANOMALIES_PER_CATEGORY_PER_PAGE
from pdf_checker.models import AnomalyType, ExtractedDocument, ExtractedPage, ExtractionMethod, OcrMode, RiskLevel, WorkBudget


def _document(*texts, source_format="pdf", method=ExtractionMethod.DIGITAL):
    return ExtractedDocument(
        filename=f"contract.{source_format}", source_format=source_format, page_count=len(texts),
        pages=[
            ExtractedPage(page_num=number, width=0, height=0, raw_text=text,
                          normalized_text="", extraction_method=method)
            for number, text in enumerate(texts, start=1)
        ],
    )


def test_identical_documents_are_checked_independently_with_ocr_text():
    doc = _document("Chi phí: 1.000 VNĐ (Bằng chữ: Hai ngàn đồng chẵn.)", method=ExtractionMethod.OCR)
    for side in ("original", "modified"):
        finding, = detect_amount_mismatches(doc, side)
        assert (finding.document_side, finding.page_num) == (side, 1)
        assert finding.anomaly_type == AnomalyType.AMOUNT_WORDS_MISMATCH
        assert finding.risk_level == RiskLevel.CRITICAL
        assert finding.amount_words.model_dump() == {
            "digits_text": "1.000 VNĐ", "digits_amount": 1_000,
            "words_text": "Hai ngàn đồng chẵn.", "words_amount": 2_000, "location_kind": "pdf",
        }
        assert "1.000 VNĐ" in finding.snippet


@pytest.mark.parametrize("digits", ["1.005 đồng", "1,005 VND", "1 005 VNĐ", "1\xa0005 Đồng", "1\u2009005 đồng"])
def test_accepts_currency_and_grouping_variants(digits):
    doc = _document(unicodedata.normalize("NFD", f"{digits} BẰNG CHỮ: Một ngàn không trăm lẻ sáu đồng!"))
    finding, = detect_amount_mismatches(doc, "original")
    assert finding.amount_words.digits_amount == 1_005
    assert finding.amount_words.words_amount == 1_006


@pytest.mark.parametrize(
    "digits", ["0đồng", "1000vnd", "999.999.999.999.999 đồng"],
)
def test_accepts_zero_ungrouped_and_maximum(digits):
    finding, = detect_amount_mismatches(_document(f"{digits} Bằng chữ: Hai đồng"), "modified")
    assert finding.amount_words.digits_amount == {
        "0đồng": 0, "1000vnd": 1_000, "999.999.999.999.999 đồng": MAX_AMOUNT,
    }[digits]


@pytest.mark.parametrize("digits", [
    "1000", "1005đ", "1.000 USD", "1.00 VND", "1.234,000 VND", "1 000.000 đồng",
    "2,50 đồng", "− 1.000 đồng", "-1.000 đồng", "+1.000 đồng", "âm 1.000 đồng",
    "1'000 đồng", "0100.000 đồng", "x1 000 đồng", "1.000.000.000.000.000 đồng", "٢000 đồng",
    "1\u200b000 đồng", "1/000 đồng", "1.000 VNĐ_extra",
])
def test_rejects_invalid_digits_without_matching_a_suffix(digits):
    assert detect_amount_mismatches(_document(f"{digits} (Bằng chữ: Ba đồng)"), "original") == []


@pytest.mark.parametrize("text", [
    "1.000 đồng (Bằng chữ: Một nghìn đồng chẵn)",
    "1.000 đồng (Hai nghìn đồng chẵn)",
    "1.000 đồng (Bằng chữ: Một nghìn triệu đồng)",
    "1.000 đồng (Bằng chữ: Hai đồng năm xu)",
    "1.000 đồng (Bằng chữ: Hai đồng rồi trả tiếp)",
    "1.000 đồng Bằng chữ: Hai\nnghìn đồng rồi trả tiếp",
    "1.000 đồng Bằng chữ: Hai đồng\nnăm xu",
    "1.000 đồng (Bằng chữ: Hai đồng",
    "1.000 đồng\nĐiều 2. Thanh toán\nBằng chữ: Hai nghìn đồng",
    "1.000 đồng\n2. Mục khác\nBằng chữ: Hai nghìn đồng",
    "1.000 đồng\n\nBằng chữ: Hai nghìn đồng",
    "1.000 đồng hoặc 2.000 đồng (Bằng chữ: Ba nghìn đồng)",
    "1.000 đồng (Bằng chữ: Ba nghìn đồng) (Bằng chữ: Hai nghìn đồng)",
    "1.000 đồng\n23,5 đồng (Bằng chữ: Hai nghìn đồng)",
    "1.000 đồng" + " " * 241 + "Bằng chữ: Hai nghìn đồng",
    "1.000" + " " * 513 + "đồng (Bằng chữ: Hai nghìn đồng)",
    "1.000 đồng (Bằng chữ: Hai" + " " * 513 + "đồng)",
    "1.000 đồng (theo quyết định: 2.000 đồng) (Bằng chữ: Hai nghìn đồng)",
])
def test_skips_matching_unreadable_missing_or_ambiguous_pairs(text):
    assert detect_amount_mismatches(_document(text), "original") == []


def test_distinct_nearby_amounts_and_repeated_values_keep_their_positions():
    doc = _document(
        "Đợt 1: 1.000 đồng (Bằng chữ: Hai nghìn đồng); Đợt 2: 3.000 đồng (Bằng chữ: Ba nghìn đồng)\n"
        "Đợt 3: 1.000 đồng (Bằng chữ: Hai nghìn đồng)",
        "Đợt 4: 4.000 đồng (Bằng chữ: Năm nghìn đồng)",
    )
    findings = detect_amount_mismatches(doc, "original")
    assert [(a.page_num, a.amount_words.digits_amount) for a in findings] == [(1, 1_000), (1, 1_000), (2, 4_000)]
    assert len({a.id for a in findings}) == len(findings)


def test_allows_an_inline_qualifier_but_preserves_the_amount_evidence():
    doc = _document("Tổng cộng: 1.000 đồng (đã bao gồm thuế GTGT)\nBằng chữ: Hai nghìn đồng")
    finding, = detect_amount_mismatches(doc, "original")
    assert finding.amount_words.digits_text == "1.000 đồng"
    assert finding.amount_words.words_text == "Hai nghìn đồng"


def test_includes_marker_at_character_limit():
    text = "1.000 đồng" + " " * 240 + "(Bằng chữ: Hai nghìn đồng)"
    finding, = detect_amount_mismatches(_document(text), "original")
    assert finding.amount_words.words_amount == 2_000


@pytest.mark.parametrize("pages", [
    ("1.000 đồng (Bằng chữ: Hai\nnghìn đồng chẵn)",),
    ("1.000 đồng\nBằng chữ:\nHai nghìn\nđồng chẵn.",),
    ("1.000 đồng", "(Bằng chữ: Hai nghìn đồng chẵn)"),
    ("1.000 đồng (Bằng chữ: Hai", "nghìn đồng chẵn)"),
    ("1.000 đồng Bằng chữ: Hai nghìn", "đồng chẵn.\nĐiều 2. Tiến độ"),
])
def test_contiguous_line_and_page_wraps_use_the_digits_page(pages):
    finding, = detect_amount_mismatches(_document(*pages), "modified")
    assert finding.page_num == 1
    assert finding.amount_words.words_amount == 2_000


def test_reads_a_split_pair_from_real_pdf_extraction(pdf_factory):
    data = pdf_factory.digital(["Điều 1. Giá trị hợp đồng: 1.000 VNĐ (Bằng chữ: Hai", "nghìn đồng chẵn)"])
    doc = extract_document(data, filename="contract.pdf", ocr_mode=OcrMode.OFF)
    finding, = detect_amount_mismatches(doc, "original")
    assert finding.page_num == 1
    assert finding.amount_words.words_amount == 2_000


@pytest.mark.parametrize("pages", [
    ("1.000 đồng", "Điều 2. Điều khoản khác\nBằng chữ: Hai nghìn đồng"),
    ("1.000 đồng (Bằng chữ: Hai", "", "nghìn đồng chẵn)"),
    ("1.000 đồng", "", "Bằng chữ: Hai nghìn đồng"),
    ("1.000 đồng (Bằng chữ: Hai", "Điều 2\nnghìn đồng)"),
    ("Một số tiền khác", "Bằng chữ: Hai nghìn đồng"),
])
def test_does_not_join_unrelated_page_fragments(pages):
    assert detect_amount_mismatches(_document(*pages), "modified") == []


@pytest.mark.parametrize("converted_pages, expected_page, expected_kind", [
    (None, None, "word_text"),
    (("Bìa", "1,000 VND Bằng chữ: Hai nghìn đồng"), 2, "converted_pdf"),
    (("Bìa", "1.000 đồng Bằng chữ: Ba nghìn đồng"), None, "word_text"),
    (("1.000 đồng Bằng chữ: Hai nghìn đồng",) * 2, None, "word_text"),
])
def test_word_xml_is_authoritative_and_conversion_only_localizes_unique_pairs(converted_pages, expected_page, expected_kind):
    word = _document("1.000 đồng (Bằng chữ: Hai ngàn đồng chẵn)", source_format="docx")
    converted = _document(*converted_pages) if converted_pages else None
    finding, = detect_amount_mismatches(word, "original", converted_pdf=converted)
    assert finding.page_num == expected_page
    assert finding.amount_words.location_kind == expected_kind
    assert finding.amount_words.words_text == "Hai ngàn đồng chẵn"


def test_repeated_xml_pairs_cannot_share_one_converted_pdf_location():
    text = "1.000 đồng (Bằng chữ: Hai nghìn đồng)"
    word = _document(f"{text}\n{text}", source_format="docx")
    findings = detect_amount_mismatches(word, "original", converted_pdf=_document("Bìa", text))
    assert [(a.page_num, a.amount_words.location_kind) for a in findings] == [(None, "word_text")] * 2


def test_does_not_report_discrepancy_only_in_converted_pdf():
    word = _document("1.000 đồng (Bằng chữ: Một nghìn đồng)", source_format="docx")
    converted = _document("1.000 đồng (Bằng chữ: Hai nghìn đồng)")
    assert detect_amount_mismatches(word, "original", converted_pdf=converted) == []


@pytest.mark.parametrize("separator", ["\t", " ", "\n"])
def test_adjacent_amounts_separated_only_by_whitespace_are_not_alternatives(separator):
    doc = _document(
        f"172.113.984 VND{separator}182.113.984 VND "
        "(Bằng chữ: Một trăm bảy mươi hai triệu một trăm mười ba nghìn chín trăm tám mươi bốn đồng)"
    )
    finding, = detect_amount_mismatches(doc, "original")
    assert finding.amount_words.digits_text == "182.113.984 VND"
    assert finding.amount_words.digits_amount == 182_113_984
    assert finding.amount_words.words_amount == 172_113_984


@pytest.mark.parametrize("connector", ["/", " và ", " đến ", " - ", " hay "])
def test_adjacent_amounts_with_real_connector_remain_alternatives(connector):
    doc = _document(f"1.000 đồng{connector}2.000 đồng (Bằng chữ: Ba nghìn đồng)")
    assert detect_amount_mismatches(doc, "original") == []


@pytest.mark.parametrize("text", [
    "1.200.000 đồng (Bằng chữ: Một triệu hai đồng)",
    "4.500 đồng (Bằng chữ: Bốn ngàn năm đồng)",
])
def test_ambiguous_bare_unit_after_scale_is_skipped_without_false_critical(text):
    assert detect_amount_mismatches(_document(text), "original") == []


def test_explicit_zero_hundreds_or_linh_after_scale_still_reports_mismatch():
    doc = _document("1.200.000 đồng (Bằng chữ: Một triệu không trăm linh hai đồng)")
    finding, = detect_amount_mismatches(doc, "original")
    assert (finding.amount_words.digits_amount, finding.amount_words.words_amount) == (1_200_000, 1_000_002)


@pytest.mark.parametrize("text", [
    "\u200b1.000 đồng (Bằng chữ: Hai nghìn đồng)",
    "\ufeff1.000 đồng (Bằng chữ: Hai nghìn đồng)",
    "Giá trị: \u200b\u202e1.000 đồng (Bằng chữ: Hai nghìn đồng)",
])
def test_preceding_unicode_cf_characters_do_not_hide_amount_mismatch(text):
    finding, = detect_amount_mismatches(_document(text), "modified")
    assert finding.amount_words.digits_text == "1.000 đồng"
    assert finding.amount_words.digits_amount == 1_000
    assert finding.amount_words.words_amount == 2_000


def test_alnum_followed_by_cf_before_amount_is_still_rejected():
    assert detect_amount_mismatches(_document("x\u200b1.000 đồng (Bằng chữ: Hai nghìn đồng)"), "original") == []


def test_pdf_caps_anomalies_at_max_per_page_and_flags_truncation():
    line = "1.000 đồng (Bằng chữ: Hai nghìn đồng)"
    exact_doc = _document("\n".join([line] * MAX_ANOMALIES_PER_CATEGORY_PER_PAGE))
    exact_findings = detect_amount_mismatches(exact_doc, "original")
    assert len(exact_findings) == MAX_ANOMALIES_PER_CATEGORY_PER_PAGE
    assert exact_doc.hidden_text_incomplete is False
    assert exact_doc.pages[0].warnings == []

    over_doc = _document("\n".join([line] * (MAX_ANOMALIES_PER_CATEGORY_PER_PAGE + 5)), line)
    over_findings = detect_amount_mismatches(over_doc, "original")
    assert len(over_findings) == MAX_ANOMALIES_PER_CATEGORY_PER_PAGE + 1
    assert over_doc.hidden_text_incomplete is True
    assert any(str(MAX_ANOMALIES_PER_CATEGORY_PER_PAGE) in w for w in over_doc.pages[0].warnings)
    assert over_doc.pages[1].warnings == []


def test_docx_caps_total_anomalies_across_pages_and_handles_incomplete_converted_pdf():
    line = "1.000 đồng (Bằng chữ: Hai nghìn đồng)"
    docx_doc = _document("\n".join([line] * 150), "\n".join([line] * 80), source_format="docx")
    findings = detect_amount_mismatches(docx_doc, "original")
    assert len(findings) == MAX_AMOUNT_ANOMALIES_DOCX
    assert docx_doc.hidden_text_incomplete is True
    assert any(str(MAX_AMOUNT_ANOMALIES_DOCX) in w for w in docx_doc.warnings)

    word = _document("1.000 đồng (Bằng chữ: Hai nghìn đồng)", source_format="docx")
    converted = _document("\n".join([line] * (MAX_ANOMALIES_PER_CATEGORY_PER_PAGE + 5)))
    loc_findings = detect_amount_mismatches(word, "original", converted_pdf=converted)
    assert len(loc_findings) == 1
    assert loc_findings[0].amount_words.location_kind == "word_text"
    assert loc_findings[0].page_num is None
    assert word.hidden_text_incomplete is True
    assert converted.hidden_text_incomplete is True


@pytest.mark.parametrize("shared_limit", [False, True])
def test_amount_check_honors_page_and_task_work_budgets(monkeypatch, shared_limit):
    line = "1.000 đồng (Bằng chữ: Hai nghìn đồng)"
    doc = _document("\n".join([line] * 5), line)
    task = WorkBudget(200 if shared_limit else 10_000)
    if not shared_limit:
        monkeypatch.setattr(amount_check, "AMOUNT_PAGE_WORK_LIMIT", 200)
    findings = detect_amount_mismatches(doc, "original", _task_budget=task)
    assert doc.hidden_text_incomplete is True
    assert task.incomplete is shared_limit
    assert any("work budget exceeded" in w for w in doc.pages[0].warnings)
    if shared_limit:
        assert len(findings) < 5
    else:
        # Page 1 stopped early, page 2 still had its own page budget.
        assert findings[-1].page_num == 2
