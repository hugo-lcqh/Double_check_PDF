"""Unit tests for bilingual contract risk classification and verdict synthesis."""

from __future__ import annotations

import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonChecks,
    DiffChange,
    HiddenTextAnomaly,
    RiskLevel,
    SimilarityMetrics,
    Verdict,
    VisualPageResult,
)
from pdf_checker.risk_analyzer import (
    RISK_SEVERITY_ORDER,
    analyze_changes,
    analyze_risks,
    classify_change,
    compute_verdict,
    summarize_risks,
)


def test_financial_context_patterns_handle_long_nonmatches() -> None:
    code = """
from time import perf_counter

from pdf_checker.risk_analyzer import _COMPLETED_FINANCIAL_AMOUNT_RE, _mask_parentheticals

for text in ("1" * 50_000, "1." * 25_000):
    start = perf_counter()
    assert _COMPLETED_FINANCIAL_AMOUNT_RE.search(text) is None
    assert perf_counter() - start < 0.2

text = "(" * 50_000
start = perf_counter()
assert _mask_parentheticals(text) == text
assert perf_counter() - start < 0.2
assert _mask_parentheticals("a(b(c)d)e (f") == "a     d)e (f"
assert _COMPLETED_FINANCIAL_AMOUNT_RE.findall("100,000 usd and $123.45") == ["100,000 usd", "$123.45"]
"""
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1] / "src", check=True, timeout=5,
    )


def _make_change(
    original_text: str,
    modified_text: str,
    *,
    context_before: str = "",
    context_after: str = "",
    change_type: ChangeType | None = None,
    page_original: int | None = 1,
    page_modified: int | None = 1,
    change_id: str = "chg-0001",
) -> DiffChange:
    if change_type is None:
        if not original_text and modified_text:
            change_type = ChangeType.INSERT
        elif original_text and not modified_text:
            change_type = ChangeType.DELETE
        else:
            change_type = ChangeType.REPLACE

    return DiffChange(
        id=change_id,
        page_original=page_original,
        page_modified=page_modified,
        change_type=change_type,
        original_text=original_text,
        modified_text=modified_text,
        context_before=context_before,
        context_after=context_after,
        char_offset_original=len(context_before),
        char_offset_modified=len(context_before),
        deleted_chars=len(original_text),
        inserted_chars=len(modified_text),
    )


def _make_similarity(
    *,
    strict_similarity: float = 100.0,
    normalized_similarity: float = 100.0,
    strict_exact_match: bool = True,
    normalized_exact_match: bool = True,
) -> SimilarityMetrics:
    return SimilarityMetrics(
        strict_similarity=strict_similarity,
        normalized_similarity=normalized_similarity,
        strict_exact_match=strict_exact_match,
        normalized_exact_match=normalized_exact_match,
        original_char_count=1000,
        modified_char_count=1000,
        total_deleted_chars=0,
        total_inserted_chars=0,
    )


def _make_anomaly(
    risk_level: RiskLevel,
    anomaly_type: AnomalyType = AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
    anomaly_id: str = "anom-0001",
) -> HiddenTextAnomaly:
    return HiddenTextAnomaly(
        id=anomaly_id,
        document_side="modified",
        page_num=1,
        anomaly_type=anomaly_type,
        risk_level=risk_level,
        description="Test anomaly",
        snippet="hidden clause",
    )


def _make_visual_page(
    page_num: int,
    *,
    has_visual_diff: bool,
    diff_pixel_ratio: float = 0.25,
) -> VisualPageResult:
    return VisualPageResult(
        page_original=page_num,
        page_modified=page_num,
        diff_pixel_ratio=diff_pixel_ratio if has_visual_diff else 0.0,
        has_visual_diff=has_visual_diff,
        size_mismatch=False,
        width=992,
        height=1403,
    )


# ---------------------------------------------------------------------------
# CRITICAL: Page additions / removals
# ---------------------------------------------------------------------------


def test_page_added_and_removed_are_critical() -> None:
    added = _make_change(
        "",
        "Phụ lục bổ sung",
        change_type=ChangeType.PAGE_ADDED,
        page_original=None,
        page_modified=4,
    )
    res_add = classify_change(added)
    assert res_add.risk_level is RiskLevel.CRITICAL
    assert res_add.risk_codes == ["PAGE_ADDED"]
    assert "4" in res_add.risk_reasons[0]

    removed = _make_change(
        "Điều khoản bảo hành gốc",
        "",
        change_type=ChangeType.PAGE_REMOVED,
        page_original=3,
        page_modified=None,
    )
    res_rem = classify_change(removed)
    assert res_rem.risk_level is RiskLevel.CRITICAL
    assert res_rem.risk_codes == ["PAGE_REMOVED"]
    assert "3" in res_rem.risk_reasons[0]


# ---------------------------------------------------------------------------
# CRITICAL: Bilingual negation flips & boundary exclusions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("Bên A ", "không ", "", "chịu trách nhiệm về hư hại."),
        ("Bên B ", "", "không được ", "chuyển giao nghĩa vụ."),
        ("Tiền đặt cọc ", "hoàn lại", "không hoàn lại", " khi hủy đơn."),
        ("Bên A ", "phải", "không phải", " cung cấp bảo lãnh."),
        ("Bên cung cấp ", "", "miễn trừ ", "mọi nghĩa vụ liên đới."),
        ("Nghĩa vụ có hiệu lực ", "nếu", "trừ khi", " hai bên thỏa thuận khác."),
        ("Áp dụng toàn bộ ", "gồm", "ngoại trừ", " chi phí vận chuyển."),
        ("Điều khoản này ", "có hiệu lực", "vô hiệu", " sau ngày ký."),
        ("Bên mua ", "giữ nguyên", "từ bỏ", " quyền yêu cầu đối soát."),
        ("Hàng hóa ", "đã", "chưa", " được kiểm nghiệm."),
        ("Supplier shall ", "", "not ", "be liable for indirect loss."),
        ("Party A ", "retains", "waives", " all claims against Party B."),
        ("This fee is ", "refundable", "non-refundable", " after delivery."),
        ("Liability is ", "", "un", "limited under this schedule."),
        ("The license is ", "revocable", "irrevocable", " worldwide."),
        ("Valid ", "with", "without", " prior written approval."),
        ("Binding ", "if", "unless", " terminated earlier."),
        ("Covers all items ", "including", "except", " consumables."),
        ("Party B is ", "subject to", "exempt", " from service audit."),
        ("Supplier ", "can", "cannot", " assign this agreement."),
        ("Customer has ", "full", "no", " obligation to renew."),
        ("Party A ", "will", "never", " disclose trade data."),
        ("Buyer ", "does", "doesn't", " assume title upon shipment."),
    ],
)
def test_negation_flips_are_critical(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "NEGATION_FLIP" in result.risk_codes


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("Vận chuyển hàng ", "không", "biển", " tuyến quốc tế."),
        ("Thuê ", "không gian", "văn phòng", " tại tầng năm."),
        ("Hệ thống lọc ", "không khí", "nước thải", " trung tâm."),
        ("Thiết bị ", "chân không", "áp suất", " công nghiệp."),
    ],
)
def test_vietnamese_non_negation_compounds_do_not_false_trigger(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert "NEGATION_FLIP" not in result.risk_codes
    assert result.risk_level is RiskLevel.MEDIUM


def test_contract_number_abbreviation_no_dot_does_not_trigger_negation() -> None:
    chg = _make_change(
        "01",
        "02",
        context_before="Contract No. ",
        context_after="/2026 signed in Hanoi.",
    )
    result = classify_change(chg)
    assert "NEGATION_FLIP" not in result.risk_codes
    assert result.risk_level is RiskLevel.HIGH
    assert "NUMBER_OR_DATE_CHANGED" in result.risk_codes


def test_nfd_decomposed_vietnamese_negation_detected() -> None:
    orig_nfd = unicodedata.normalize("NFD", "không chịu")
    chg = _make_change(
        orig_nfd,
        "chịu",
        context_before=unicodedata.normalize("NFD", "Bên A "),
        context_after=unicodedata.normalize("NFD", " trách nhiệm."),
    )
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "NEGATION_FLIP" in result.risk_codes


# ---------------------------------------------------------------------------
# CRITICAL: Contractual party / role swaps (PARTY_ROLE_SWAP)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        # Single-character diffs right after "Bên " / "Party "
        ("Điều 4: Bên ", "A", "B", " chịu toàn bộ chi phí vận chuyển."),
        ("Bên ", "B", "A", " thực hiện giao hàng tại kho."),
        ("Bên ", "B", "C", " ký xác nhận biên bản."),
        ("Section 5: Party ", "A", "B", " bears all logistics expenses."),
        ("Party ", "B", "A", " delivers the final package."),
        ("The Less", "or", "ee", " covers building maintenance."),
        ("Bên ", "", "cho ", "thuê chịu chi phí sửa chữa lớn."),
        # Phrase-level bilingual party/role swaps
        ("", "Bên A", "Bên B", " chịu toàn bộ rủi ro lưu kho."),
        ("", "Party A", "Party B", " owns all deliverables."),
        ("", "Bên mua", "Bên bán", " chịu phí bốc xếp hàng hóa."),
        ("Bên ", "giao", "nhận", " kiểm đếm số lượng tại cảng."),
        ("", "Bên thuê", "Bên cho thuê", " chi trả phí bảo trì."),
        ("", "Bên cung cấp", "Bên sử dụng", " lưu trữ dữ liệu hệ thống."),
        ("", "Buyer", "Seller", " arranges cargo insurance."),
        ("", "Client", "Vendor", " covers travel accommodation."),
        ("", "Client", "Supplier", " provides on-site equipment."),
        ("", "Client", "Contractor", " obtains local permits."),
        ("", "Lessor", "Lessee", " pays property insurance."),
        # Joint obligation reduced to single party
        ("Nghĩa vụ thuộc về ", "Bên A và ", "", "Bên B theo phụ lục."),
        # Role replaced with another entity
        ("", "Bên A", "Công ty XYZ", " chịu chi phí lưu kho."),
    ],
)
def test_party_role_swaps_are_critical(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "PARTY_ROLE_SWAP" in result.risk_codes
    assert any("Thay đổi chủ thể/vai trò hợp đồng" in r for r in result.risk_reasons)


def test_party_role_swap_avoids_false_positives() -> None:
    # English article "a" after lowercase "party" is not "Party A"
    article_edit = _make_change(
        "a copy",
        "two copies",
        context_before="Give each party ",
        context_after=" of the memo.",
    )
    res_article = classify_change(article_edit)
    assert "PARTY_ROLE_SWAP" not in res_article.risk_codes
    assert res_article.risk_level is RiskLevel.MEDIUM

    # Same party letter casing change ("Bên A" -> "Bên a") is not a role swap
    casing_edit = _make_change(
        "A",
        "a",
        context_before="Bên ",
        context_after=" gửi văn bản thông báo.",
    )
    res_casing = classify_change(casing_edit)
    assert "PARTY_ROLE_SWAP" not in res_casing.risk_codes
    assert res_casing.risk_level is RiskLevel.MEDIUM

    # Pure whitespace edit around "Bên A" stays LOW
    ws_edit = _make_change(
        " ",
        "  ",
        context_before="Bên",
        context_after="A chịu chi phí.",
    )
    res_ws = classify_change(ws_edit)
    assert "PARTY_ROLE_SWAP" not in res_ws.risk_codes
    assert res_ws.risk_level is RiskLevel.LOW


# ---------------------------------------------------------------------------
# CRITICAL: Financial, percentage, currency, and bank/tax ID edits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("Phạt vi phạm 1", "0", "5", "% giá trị đơn hàng."),
        ("Lãi suất chậm trả 10", ".", "", "5%/năm."),
        ("Mức phạt tối đa 8", "%", "", " tổng giá trị."),
        ("Tổng giá trị: 500.000.", "000", "500", " VNĐ."),
        ("Đặt cọc ", "100 triệu đồng", "100 tỷ đồng", " ngay khi ký."),
        ("Phí dịch vụ: 500 ", "VND", "USD", " mỗi đợt."),
        ("Total contract price: $1", "0,000", "5,000", " net."),
        ("Late payment penalty of 2", " percent", "5 percent", " per month."),
        ("Thuế VAT áp dụng: ", "8%", "10%", " theo hóa đơn."),
        ("Deposit amount is EUR ", "2,500", "5,000", " upon order."),
        ("Bồi thường thiệt hại tối đa ", "50", "5", " triệu đồng."),
    ],
)
def test_financial_and_percentage_edits_are_critical(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in result.risk_codes
    # Already escalated to CRITICAL financial, so should not redundantly emit NUMBER_OR_DATE_CHANGED
    assert "NUMBER_OR_DATE_CHANGED" not in result.risk_codes


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("STK: 012345678", "9", "8", " tại chi nhánh Sở Giao dịch."),
        ("Số tài khoản: ", "19034567890123", "19034567890999", "."),
        ("Ngân hàng ", "Vietcombank", "Techcombank", " - Chi nhánh TP.HCM."),
        ("Mã số thuế: 031234567", "8", "9", "."),
        ("MST: 010999888", "1", "2", " cấp tại Hà Nội."),
        ("Số CCCD: 07909000123", "4", "5", "."),
        ("IBAN: DE893704004405320130", "00", "99", "."),
        ("SWIFT: ", "BFTVVNVX", "VCBVVNVX", " beneficiary bank."),
        ("Tax ID: 94-123456", "7", "8", " (USA)."),
        ("Bank account: 4000-8888-", "1111", "2222", "."),
    ],
)
def test_bank_and_tax_identity_changes_are_critical(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "PARTY_OR_BANK_CHANGED" in result.risk_codes


def test_tax_id_edit_does_not_falsely_flag_financial_tax() -> None:
    chg = _make_change(
        "8",
        "9",
        context_before="Mã số thuế: 031234567",
        context_after=" đăng ký tại Sở KHĐT.",
    )
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "PARTY_OR_BANK_CHANGED" in result.risk_codes
    assert "FINANCIAL_OR_PERCENT_CHANGED" not in result.risk_codes


# ---------------------------------------------------------------------------
# HIGH: Numbers/Dates/Durations, Legal Keywords, Substantial Clause Edits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("Hợp đồng có hiệu lực trong ", "12", "24", " tháng."),
        ("Hai bên đồng ý giao hàng trong ", "5", "7", " ngày."),
        ("Ngày bàn giao dự kiến: ", "01/05/2026", "15/05/2026", "."),
        ("Ký ngày 10 tháng ", "3", "6", " năm 2026."),
        ("Delivery schedule: ", "14 days", "14 months", " from receipt."),
        ("Effective date: ", "January", "February", " 15, 2026."),
        ("Số lượng bản in: ", "2", "4", " bản chính."),
    ],
)
def test_numbers_dates_and_durations_are_high(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.HIGH
    assert "NUMBER_OR_DATE_CHANGED" in result.risk_codes
    # Verify "hợp đồng" / "đồng ý" does NOT trigger FINANCIAL_OR_PERCENT_CHANGED
    assert "FINANCIAL_OR_PERCENT_CHANGED" not in result.risk_codes


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        # Penalty/Liability
        ("Bên B chịu ", "trách nhiệm", "phần việc", " theo phụ lục."),
        ("Supplier shall ", "indemnify", "assist", " Buyer for losses."),
        # Payment/Commercial
        ("Bên A xuất ", "hóa đơn", "biên bản", " sau nghiệm thu."),
        ("Áp dụng ", "hoá đơn", "chứng từ", " điện tử."),
        ("Buyer receives ", "invoice", "notice", " monthly."),
        # Termination/Renewal
        ("Bên A được ", "đơn phương", "thỏa thuận", " chấm dứt."),
        ("Cơ chế ", "tự động gia hạn", "đàm phán lại", " hàng kỳ."),
        ("Subject to ", "termination", "revision", " upon notice."),
        # IP/Exclusivity/Confidentiality
        ("Phân phối ", "", "độc quyền ", "tại khu vực miền Nam."),
        ("Bảo ", "mật", "vệ", " toàn bộ tài liệu kỹ thuật."),
        ("Includes ", "non-compete", "cooperation", " covenant."),
        # Dispute/Law
        ("Giải quyết tại ", "tòa án", "trọng tài", " kinh tế."),
        ("Giải quyết tại ", "toà án", "hội đồng", " địa phương."),
        ("Governed by ", "arbitration", "mediation", " rules."),
        ("Trường hợp ", "bất khả kháng", "đặc biệt", " được nêu rõ."),
        # Obligation Modals
        ("Vendor ", "shall", "may", " deliver replacement units."),
        ("Bên B ", "cam kết", "dự kiến", " cử nhân sự hỗ trợ."),
    ],
)
def test_bilingual_legal_keywords_are_high(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.HIGH
    assert "LEGAL_CLAUSE_MODIFIED" in result.risk_codes


def test_unrelated_word_edit_near_legal_heading_stays_medium() -> None:
    chg = _make_change(
        "Alpha",
        "Beta",
        context_before="Điều 5: Thanh toán. Tên đối tác là Công ty ",
        context_after=" có trụ sở tại Hà Nội.",
    )
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.MEDIUM
    assert result.risk_codes == ["TEXT_CONTENT_CHANGED"]


def test_substantial_clause_edits_are_high() -> None:
    long_addition = _make_change(
        "",
        "Bên nhận dịch vụ đồng ý tiếp nhận toàn bộ hồ sơ bàn giao tại kho ngoại quan.",
        context_before="Điều 4. ",
    )
    res_long = classify_change(long_addition)
    assert res_long.risk_level is RiskLevel.HIGH
    assert "SUBSTANTIAL_CLAUSE_CHANGE" in res_long.risk_codes

    short_sentence_insert = _make_change(
        "",
        "All prior oral promises apply.",
        context_before="Section 9. ",
    )
    res_sent = classify_change(short_sentence_insert)
    assert len(short_sentence_insert.modified_text) < 40
    assert res_sent.risk_level is RiskLevel.HIGH
    assert "SUBSTANTIAL_CLAUSE_CHANGE" in res_sent.risk_codes


# ---------------------------------------------------------------------------
# MEDIUM & LOW rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("Trụ sở đặt tại thành phố ", "Hà Nội", "Đà Nẵng", "."),
        ("Tên dự án: ", "Alpha", "ALPHA", "."),
        ("Cung cấp dịch ", "vuj", "vụ", " tư vấn."),
        ("Contact office in ", "London", "Dublin", " branch."),
    ],
)
def test_word_typo_and_casing_edits_are_medium(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.MEDIUM
    assert result.risk_codes == ["TEXT_CONTENT_CHANGED"]


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        ("Phạt vi phạm 10% giá trị hợp đồng", "", " ", "."),
        ("Bên A bảo", " ", "  ", "mật thông tin."),
        ("Điều khoản hợp", "\n", " ", "đồng chung."),
        ("Bên A", ",", ";", " Bên B ký kết."),
        ("STK: 0123456789", " ", "  ", "tại ngân hàng."),
        ("Empty noop", "", "", " unchanged."),
    ],
)
def test_whitespace_reflow_and_punctuation_only_are_low(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.LOW
    assert result.risk_codes == ["FORMATTING_OR_WHITESPACE"]


# ---------------------------------------------------------------------------
# Multi-rule precedence, immutability, batch analysis
# ---------------------------------------------------------------------------


def test_highest_severity_wins_and_preserves_immutability() -> None:
    raw = _make_change(
        "phạt 10% giá trị hợp đồng",
        "không phạt 2% giá trị hợp đồng",
        context_before="Điều 8: Bên B chịu ",
        context_after=" khi chậm giao.",
    )
    classified = classify_change(raw)

    # Original model untouched
    assert raw.risk_level is RiskLevel.LOW
    assert raw.risk_codes == []

    assert classified.risk_level is RiskLevel.CRITICAL
    assert "NEGATION_FLIP" in classified.risk_codes
    assert "FINANCIAL_OR_PERCENT_CHANGED" in classified.risk_codes
    assert "LEGAL_CLAUSE_MODIFIED" in classified.risk_codes
    assert len(classified.risk_codes) == len(classified.risk_reasons)
    # Critical rules appear before High rules
    assert classified.risk_codes.index("NEGATION_FLIP") < classified.risk_codes.index(
        "LEGAL_CLAUSE_MODIFIED"
    )


def test_risk_severity_order_is_strictly_monotonic() -> None:
    assert (
        RISK_SEVERITY_ORDER[RiskLevel.LOW]
        < RISK_SEVERITY_ORDER[RiskLevel.MEDIUM]
        < RISK_SEVERITY_ORDER[RiskLevel.HIGH]
        < RISK_SEVERITY_ORDER[RiskLevel.CRITICAL]
    )


# ---------------------------------------------------------------------------
# Verdict synthesis & RiskSummary aggregation
# ---------------------------------------------------------------------------


@pytest.fixture
def verified_checks() -> ComparisonChecks:
    return ComparisonChecks(
        visual_status="completed", visual_exact_match=True, page_sizes_match=True, ocr_complete=True,
        link_inspection_complete=True,
    )


def test_verdict_safe_exact_match(verified_checks: ComparisonChecks) -> None:
    verdict, label, summary = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=3,
        modified_page_count=3,
        visual_pages=[_make_visual_page(1, has_visual_diff=False)],
        ocr_used_pages=[],
        checks=verified_checks,
    )
    assert verdict is Verdict.SAFE_EXACT_MATCH
    assert label == "AN TOÀN - KHỚP 100%"
    assert "100%" in summary


def test_verdict_review_required_signature_visual_only_guidance(verified_checks: ComparisonChecks) -> None:
    verdict, label, summary = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(strict_exact_match=True),
        original_page_count=4,
        modified_page_count=4,
        visual_pages=[
            _make_visual_page(1, has_visual_diff=False),
            _make_visual_page(4, has_visual_diff=True),
        ],
        ocr_used_pages=[],
        checks=verified_checks.model_copy(update={"visual_exact_match": False}),
    )
    assert verdict is Verdict.REVIEW_REQUIRED
    assert label == "CẦN RÀ SOÁT"
    assert (
        "Nội dung văn bản khớp 100%, nhưng phát hiện thay đổi hình ảnh ở trang 4 "
        "— vui lòng kiểm tra trực quan để xác nhận đây là chữ ký/con dấu hợp lệ "
        "và không phải ảnh chèn sửa điều khoản."
    ) == summary


def test_verdict_review_required_multiple_visual_diff_pages(verified_checks: ComparisonChecks) -> None:
    verdict, _, summary = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(strict_exact_match=True),
        original_page_count=5,
        modified_page_count=5,
        visual_pages=[
            _make_visual_page(5, has_visual_diff=True),
            _make_visual_page(2, has_visual_diff=True),
        ],
        checks=verified_checks.model_copy(update={"visual_exact_match": False}),
    )
    assert verdict is Verdict.REVIEW_REQUIRED
    assert "ở trang 2, 5" in summary
    assert "chữ ký/con dấu hợp lệ" in summary


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"visual_status": "disabled", "visual_exact_match": None}, "hình ảnh đã tắt"),
        ({"visual_exact_match": None}, "chưa hoàn tất xác minh hình ảnh"),
        ({"ocr_required": True, "ocr_complete": False}, "OCR"),
        ({"extraction_incomplete": True}, "trích xuất văn bản"),
        ({"diff_incomplete": True}, "ngân sách xử lý"),
        ({"page_sizes_match": False}, "khác kích thước trang"),
    ],
)
def test_incomplete_or_size_mismatch_requires_review(
    verified_checks: ComparisonChecks, overrides: dict, reason: str,
) -> None:
    verdict, _, summary = compute_verdict(
        [], [], _make_similarity(), checks=verified_checks.model_copy(update=overrides),
    )
    assert verdict == Verdict.REVIEW_REQUIRED
    assert reason in summary


def test_threshold_only_visual_evidence_does_not_allow_safe_match() -> None:
    verdict, _, summary = compute_verdict(
        [], [], _make_similarity(), visual_pages=[_make_visual_page(1, has_visual_diff=False)]
    )
    assert verdict == Verdict.REVIEW_REQUIRED
    assert "chưa hoàn tất xác minh hình ảnh" in summary


def test_verdict_review_required_on_ocr_or_medium_low_signals() -> None:
    # OCR page prevents SAFE_EXACT_MATCH even with 100% text match
    verdict_ocr, label_ocr, summary_ocr = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=2,
        modified_page_count=2,
        ocr_used_pages=["modified:2"],
    )
    assert verdict_ocr is Verdict.REVIEW_REQUIRED
    assert label_ocr == "CẦN RÀ SOÁT"
    assert "OCR" in summary_ocr

    # Medium/Low changes only
    med_chg = classify_change(_make_change("Hà Nội", "Đà Nẵng", context_before="Tại "))
    low_chg = classify_change(_make_change(",", ";", context_before="Bên A", context_after=" Bên B"))
    verdict_chg, _, _ = compute_verdict(
        changes=[med_chg, low_chg],
        anomalies=[],
        similarity=_make_similarity(strict_similarity=99.5, strict_exact_match=False),
        original_page_count=1,
        modified_page_count=1,
    )
    assert verdict_chg is Verdict.REVIEW_REQUIRED

    # Medium anomaly only
    verdict_anom, _, _ = compute_verdict(
        changes=[],
        anomalies=[_make_anomaly(RiskLevel.MEDIUM, AnomalyType.TINY_FONT_TEXT)],
        similarity=_make_similarity(),
        original_page_count=1,
        modified_page_count=1,
    )
    assert verdict_anom is Verdict.REVIEW_REQUIRED

    # strict_exact_match False even with empty changes
    verdict_sim, _, _ = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(strict_similarity=99.99, strict_exact_match=False),
        original_page_count=1,
        modified_page_count=1,
    )
    assert verdict_sim is Verdict.REVIEW_REQUIRED


@pytest.mark.parametrize(
    "scenario",
    [
        "critical_change",
        "high_change",
        "critical_anomaly",
        "high_anomaly",
        "page_count_mismatch",
    ],
)
def test_verdict_high_risk_alert_triggers(scenario: str) -> None:
    changes: list[DiffChange] = []
    anomalies: list[HiddenTextAnomaly] = []
    orig_pages = 2
    mod_pages = 2

    if scenario == "critical_change":
        changes = [classify_change(_make_change("10%", "2%", context_before="Phạt "))]
    elif scenario == "high_change":
        changes = [classify_change(_make_change("shall", "may", context_before="Vendor "))]
    elif scenario == "critical_anomaly":
        anomalies = [_make_anomaly(RiskLevel.CRITICAL, AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT)]
    elif scenario == "high_anomaly":
        anomalies = [_make_anomaly(RiskLevel.HIGH, AnomalyType.INVISIBLE_UNICODE)]
    elif scenario == "page_count_mismatch":
        mod_pages = 3

    verdict, label, summary = compute_verdict(
        changes=changes,
        anomalies=anomalies,
        similarity=_make_similarity(),
        original_page_count=orig_pages,
        modified_page_count=mod_pages,
    )
    assert verdict is Verdict.HIGH_RISK_ALERT
    assert label == "CẢNH BÁO RỦI RO CAO"
    assert summary


def test_analyze_risks_and_summarize_risks_pipeline() -> None:
    raw_changes = [
        _make_change("không ", "", context_before="Bên A ", context_after="chịu phí", change_id="chg-0001"),
        _make_change("30", "45", context_before="Giao trong ", context_after=" ngày", change_id="chg-0002"),
        _make_change("Hà Nội", "Đà Nẵng", context_before="Tại ", change_id="chg-0003"),
        _make_change(" ", "  ", context_before="Điều 1", context_after="Chung", change_id="chg-0004"),
    ]
    anomalies = [_make_anomaly(RiskLevel.HIGH, AnomalyType.HOMOGLYPH_CHAR)]
    similarity = _make_similarity(strict_similarity=97.2, strict_exact_match=False)

    classified = analyze_changes(raw_changes)
    summary = summarize_risks(classified, anomalies)
    assert summary.critical == 1
    assert summary.high == 1
    assert summary.medium == 1
    assert summary.low == 1
    assert summary.total_changes == 4
    assert summary.anomaly_count == 1

    all_classified, all_summary, verdict, label, text_summary = analyze_risks(
        changes=raw_changes,
        anomalies=anomalies,
        similarity=similarity,
        original_page_count=2,
        modified_page_count=2,
    )
    assert all_classified == classified
    assert all_summary == summary
    assert verdict is Verdict.HIGH_RISK_ALERT
    assert label == "CẢNH BÁO RỦI RO CAO"
    assert "1 thay đổi mức Nghiêm trọng" in text_summary
    assert "1 thay đổi mức Cao" in text_summary


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ({"link_changes": ["URI changed on page 1"]}, Verdict.HIGH_RISK_ALERT),
        ({"unverified_interactive_content": ["Form widgets"]}, Verdict.REVIEW_REQUIRED),
        ({"link_inspection_complete": False}, Verdict.REVIEW_REQUIRED),
        ({"hidden_text_incomplete": True}, Verdict.REVIEW_REQUIRED),
        ({"png_budget_exhausted": True}, Verdict.REVIEW_REQUIRED),
    ],
)
def test_exact_match_is_overridden_by_interaction_or_budget_findings(
    verified_checks: ComparisonChecks, update: dict[str, object], expected: Verdict,
) -> None:
    verdict, _, _ = compute_verdict(
        [], [], _make_similarity(), checks=verified_checks.model_copy(update=update),
    )
    assert verdict is expected


# ---------------------------------------------------------------------------
# Hybrid Word (.docx) vs PDF verdicts: Tier 1 (docx_via_pdf) & Tier 2 (docx_vs_pdf)
# ---------------------------------------------------------------------------


@pytest.fixture
def docx_text_only_checks() -> ComparisonChecks:
    return ComparisonChecks(
        visual_status="skipped_docx_source",
        visual_diff_applicable=False,
        visual_exact_match=None,
        page_sizes_match=None,
        ocr_complete=True,
        link_inspection_complete=True,
    )


def test_verdict_docx_via_pdf_allows_safe_exact_match(verified_checks: ComparisonChecks) -> None:
    verdict, label, summary = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=3,
        modified_page_count=3,
        visual_pages=[_make_visual_page(1, has_visual_diff=False)],
        checks=verified_checks,
        comparison_mode="docx_via_pdf",
    )
    assert verdict is Verdict.SAFE_EXACT_MATCH
    assert label == "AN TOÀN - KHỚP 100%"
    assert "100%" in summary


@pytest.mark.parametrize(
    ("anomaly_type", "risk_level", "expected_verdict"),
    [
        (AnomalyType.DOCX_VANISHED_TEXT, RiskLevel.CRITICAL, Verdict.HIGH_RISK_ALERT),
        (AnomalyType.DOCX_TRACK_CHANGES, RiskLevel.HIGH, Verdict.HIGH_RISK_ALERT),
        (AnomalyType.DOCX_HIDDEN_COMMENT, RiskLevel.MEDIUM, Verdict.REVIEW_REQUIRED),
    ],
)
def test_verdict_docx_via_pdf_blocks_safe_match_on_docx_xml_anomalies(
    verified_checks: ComparisonChecks,
    anomaly_type: AnomalyType,
    risk_level: RiskLevel,
    expected_verdict: Verdict,
) -> None:
    anomaly = _make_anomaly(risk_level, anomaly_type=anomaly_type)
    verdict, _, _ = compute_verdict(
        changes=[],
        anomalies=[anomaly],
        similarity=_make_similarity(),
        original_page_count=2,
        modified_page_count=2,
        checks=verified_checks,
        comparison_mode="docx_via_pdf",
    )
    assert verdict is expected_verdict


def test_verdict_docx_via_pdf_page_count_mismatch_vs_font_drift_guard(
    verified_checks: ComparisonChecks,
) -> None:
    # Real page count mismatch (without font_drift_paginated) -> HIGH_RISK_ALERT
    verdict_real, _, summary_real = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=2,
        modified_page_count=3,
        checks=verified_checks,
        comparison_mode="docx_via_pdf",
        font_drift_paginated=False,
    )
    assert verdict_real is Verdict.HIGH_RISK_ALERT
    assert "lệch số trang (2 → 3 trang)" in summary_real

    # Font Drift Guard (same text stream, pagination drifted due to font) -> REVIEW_REQUIRED
    drift_checks = verified_checks.model_copy(
        update={"visual_exact_match": False, "page_sizes_match": None}
    )
    verdict_drift, label_drift, summary_drift = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=2,
        modified_page_count=3,
        checks=drift_checks,
        comparison_mode="docx_via_pdf",
        font_drift_paginated=True,
    )
    assert verdict_drift is Verdict.REVIEW_REQUIRED
    assert label_drift == "CẦN RÀ SOÁT"
    assert "font" in summary_drift.lower()
    assert "2 → 3" in summary_drift
    assert "toàn luồng" in summary_drift

    # Font Drift Guard + real CRITICAL change -> MUST STILL BE HIGH_RISK_ALERT!
    fin_change = classify_change(_make_change("5%", "8%", context_before="Phạt vi phạm "))
    verdict_drift_risk, _, summary_drift_risk = compute_verdict(
        changes=[fin_change],
        anomalies=[],
        similarity=_make_similarity(strict_similarity=99.99, strict_exact_match=False),
        original_page_count=2,
        modified_page_count=3,
        checks=drift_checks,
        comparison_mode="docx_via_pdf",
        font_drift_paginated=True,
    )
    assert verdict_drift_risk is Verdict.HIGH_RISK_ALERT
    assert "1 thay đổi mức Nghiêm trọng" in summary_drift_risk
    assert "font" in summary_drift_risk.lower()


def test_verdict_docx_vs_pdf_never_grants_safe_exact_match_and_ignores_page_count(
    docx_text_only_checks: ComparisonChecks,
) -> None:
    verdict, label, summary = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(strict_exact_match=True, normalized_exact_match=True),
        original_page_count=0,
        modified_page_count=6,
        checks=docx_text_only_checks,
        comparison_mode="docx_vs_pdf",
    )
    assert verdict is Verdict.REVIEW_REQUIRED
    assert label == "CẦN RÀ SOÁT"
    assert "100%" in summary
    assert "Word" in summary
    assert "pixel" in summary
    assert "lệch số trang" not in summary
    assert "chưa hoàn tất xác minh hình ảnh" not in summary
    assert "hình ảnh đã tắt" not in summary

    # Line-wrap only (normalized_exact_match=True, LOW formatting changes) -> clear REVIEW_REQUIRED
    low_wrap = classify_change(_make_change(" ", "\n", context_before="Điều 1", context_after="Chung"))
    verdict_wrap, _, summary_wrap = compute_verdict(
        changes=[low_wrap],
        anomalies=[],
        similarity=_make_similarity(
            strict_similarity=99.5,
            strict_exact_match=False,
            normalized_similarity=100.0,
            normalized_exact_match=True,
        ),
        original_page_count=0,
        modified_page_count=4,
        checks=docx_text_only_checks,
        comparison_mode="docx_vs_pdf",
    )
    assert verdict_wrap is Verdict.REVIEW_REQUIRED
    assert "chuẩn hóa khớp 100%" in summary_wrap
    assert "Word" in summary_wrap


@pytest.mark.parametrize(
    "scenario",
    [
        "financial",
        "negation",
        "party_role_swap",
        "docx_vanished",
        "docx_track_changes",
        "link_changes",
    ],
)
def test_verdict_docx_vs_pdf_preserves_high_risk_alerts(
    docx_text_only_checks: ComparisonChecks,
    scenario: str,
) -> None:
    changes: list[DiffChange] = []
    anomalies: list[HiddenTextAnomaly] = []
    checks = docx_text_only_checks

    if scenario == "financial":
        changes = [classify_change(_make_change("500", "800", context_before="Giá trị: ", context_after=" triệu đồng"))]
    elif scenario == "negation":
        changes = [classify_change(_make_change("không ", "", context_before="Bên A ", context_after="chịu trách nhiệm."))]
    elif scenario == "party_role_swap":
        changes = [classify_change(_make_change("A", "B", context_before="Bên ", context_after=" chịu chi phí."))]
    elif scenario == "docx_vanished":
        anomalies = [_make_anomaly(RiskLevel.CRITICAL, AnomalyType.DOCX_VANISHED_TEXT)]
    elif scenario == "docx_track_changes":
        anomalies = [_make_anomaly(RiskLevel.HIGH, AnomalyType.DOCX_TRACK_CHANGES)]
    elif scenario == "link_changes":
        checks = docx_text_only_checks.model_copy(update={"link_changes": ["URI changed"]})

    verdict, label, summary = compute_verdict(
        changes=changes,
        anomalies=anomalies,
        similarity=_make_similarity(strict_similarity=99.0, strict_exact_match=False),
        original_page_count=0,
        modified_page_count=5,
        checks=checks,
        comparison_mode="docx_vs_pdf",
    )
    assert verdict is Verdict.HIGH_RISK_ALERT
    assert label == "CẢNH BÁO RỦI RO CAO"
    assert "lệch số trang" not in summary


def test_verdict_docx_vs_pdf_medium_changes_and_docx_comment_require_review(
    docx_text_only_checks: ComparisonChecks,
) -> None:
    med_chg = classify_change(_make_change("Hà Nội", "Đà Nẵng", context_before="Tại "))
    comment_anom = _make_anomaly(RiskLevel.MEDIUM, AnomalyType.DOCX_HIDDEN_COMMENT)
    verdict, _, summary = compute_verdict(
        changes=[med_chg],
        anomalies=[comment_anom],
        similarity=_make_similarity(strict_similarity=99.0, strict_exact_match=False, normalized_exact_match=False),
        original_page_count=0,
        modified_page_count=3,
        checks=docx_text_only_checks,
        comparison_mode="docx_vs_pdf",
    )
    assert verdict is Verdict.REVIEW_REQUIRED
    assert "Word" in summary
    assert "1 thay đổi văn bản" in summary
    assert "1 dấu hiệu văn bản ẩn" in summary


def test_analyze_risks_forwards_comparison_mode_and_font_drift(
    docx_text_only_checks: ComparisonChecks,
    verified_checks: ComparisonChecks,
) -> None:
    # Tier 2 docx_vs_pdf with exact text + party swap -> HIGH_RISK_ALERT
    swap = _make_change("A", "B", context_before="Bên ", context_after=" chịu chi phí.", page_original=None, page_modified=2)
    classified, summary, verdict, _, _ = analyze_risks(
        changes=[swap],
        anomalies=[],
        similarity=_make_similarity(strict_similarity=99.8, strict_exact_match=False, normalized_exact_match=False),
        original_page_count=0,
        modified_page_count=4,
        checks=docx_text_only_checks,
        comparison_mode="docx_vs_pdf",
    )
    assert classified[0].risk_level is RiskLevel.CRITICAL
    assert "PARTY_ROLE_SWAP" in classified[0].risk_codes
    assert summary.critical == 1
    assert verdict is Verdict.HIGH_RISK_ALERT

    # Tier 1 docx_via_pdf with font_drift_paginated=True -> REVIEW_REQUIRED
    _, _, drift_verdict, _, drift_text = analyze_risks(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=2,
        modified_page_count=3,
        checks=verified_checks.model_copy(update={"page_sizes_match": None, "visual_exact_match": False}),
        comparison_mode="docx_via_pdf",
        font_drift_paginated=True,
    )
    assert drift_verdict is Verdict.REVIEW_REQUIRED
    assert "font" in drift_text.lower()


def test_end_to_end_docx_vs_pdf_diff_and_risk_pipeline(
    docx_text_only_checks: ComparisonChecks,
) -> None:
    from pdf_checker.diff_engine import compute_diff
    from pdf_checker.models import ExtractedDocument, ExtractedPage, ExtractionMethod

    def _page(num: int, text: str) -> ExtractedPage:
        return ExtractedPage(
            page_num=num,
            width=595.0,
            height=842.0,
            raw_text=text,
            normalized_text=" ".join(text.split()),
            extraction_method=ExtractionMethod.DIGITAL,
        )

    word_doc = ExtractedDocument(
        filename="contract.docx",
        page_count=1,
        pages=[
            _page(
                1,
                "Điều 1. Bên A chịu toàn bộ chi phí vận chuyển.\n"
                "Điều 2. Phạt chậm thanh toán là 5% giá trị hợp đồng.\n"
                "Điều 3. Bên B không chịu trách nhiệm thiệt hại gián tiếp.",
            )
        ],
        source_format="docx",
    )
    pdf_tampered = ExtractedDocument(
        filename="returned.pdf",
        page_count=3,
        pages=[
            _page(1, "Điều 1. Bên B chịu toàn bộ chi phí vận chuyển."),
            _page(2, "Điều 2. Phạt chậm thanh toán là 10% giá trị hợp đồng."),
            _page(3, "Điều 3. Bên B chịu trách nhiệm thiệt hại gián tiếp."),
        ],
        source_format="pdf",
    )

    diff_res = compute_diff(word_doc, pdf_tampered)
    classified, summary, verdict, _, _ = analyze_risks(
        changes=diff_res.changes,
        anomalies=[],
        similarity=diff_res.similarity,
        original_page_count=0,
        modified_page_count=3,
        checks=docx_text_only_checks,
        comparison_mode="docx_vs_pdf",
    )
    assert verdict is Verdict.HIGH_RISK_ALERT
    assert summary.critical == 3
    assert [c.page_modified for c in classified] == [1, 2, 3]
    assert "PARTY_ROLE_SWAP" in classified[0].risk_codes
    assert "FINANCIAL_OR_PERCENT_CHANGED" in classified[1].risk_codes
    assert "NEGATION_FLIP" in classified[2].risk_codes

    # Clean line-wrap-only PDF -> REVIEW_REQUIRED (not HIGH_RISK_ALERT, not SAFE_EXACT_MATCH)
    pdf_clean_reflow = ExtractedDocument(
        filename="clean.pdf",
        page_count=2,
        pages=[
            _page(
                1,
                "Điều 1. Bên A chịu toàn bộ\nchi phí vận chuyển.\n"
                "Điều 2. Phạt chậm thanh toán là 5% giá trị hợp đồng.",
            ),
            _page(2, "Điều 3. Bên B không chịu trách nhiệm\nthiệt hại gián tiếp."),
        ],
        source_format="pdf",
    )
    clean_diff = compute_diff(word_doc, pdf_clean_reflow)
    clean_classified, clean_summary, clean_verdict, _, clean_msg = analyze_risks(
        changes=clean_diff.changes,
        anomalies=[],
        similarity=clean_diff.similarity,
        original_page_count=0,
        modified_page_count=2,
        checks=docx_text_only_checks,
        comparison_mode="docx_vs_pdf",
    )
    assert clean_diff.similarity.normalized_exact_match is True
    assert all(c.risk_level is RiskLevel.LOW for c in clean_classified)
    assert clean_summary.critical == 0
    assert clean_summary.high == 0
    assert clean_verdict is Verdict.REVIEW_REQUIRED
    assert "chuẩn hóa khớp 100%" in clean_msg


# ---------------------------------------------------------------------------
# Regression tests for BUG-H3, BUG-M2, BUG-H2, BUG-M4
# ---------------------------------------------------------------------------


def test_bug_h3_long_whitespace_edit_between_words_stays_low_formatting_only() -> None:
    # Exact reproduction of chg-0321: >=40 chars of whitespace inserted between "KHOA" and "Công Ty:"
    long_ws = " \n       \n \n        \n       \n       \n       \n"
    assert len(long_ws) >= 40

    ws_insert = _make_change(
        "",
        long_ws,
        context_before="KHOA",
        context_after="Công Ty:",
    )
    res_insert = classify_change(ws_insert)
    assert res_insert.risk_level is RiskLevel.LOW
    assert res_insert.risk_codes == ["FORMATTING_OR_WHITESPACE"]
    assert "SUBSTANTIAL_CLAUSE_CHANGE" not in res_insert.risk_codes

    # Symmetric >=40-char whitespace deletion also stays LOW
    ws_delete = _make_change(
        long_ws,
        "",
        context_before="KHOA",
        context_after="Công Ty:",
    )
    res_delete = classify_change(ws_delete)
    assert res_delete.risk_level is RiskLevel.LOW
    assert res_delete.risk_codes == ["FORMATTING_OR_WHITESPACE"]

    # Punctuation + space between adjacent words does not glue "KHOA" + "Công" -> "KHOACông"
    punct_insert = _make_change(
        "",
        ", ",
        context_before="KHOA",
        context_after="Công Ty:",
    )
    res_punct = classify_change(punct_insert)
    assert res_punct.risk_level is RiskLevel.LOW
    assert res_punct.risk_codes == ["FORMATTING_OR_WHITESPACE"]


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        # CASE-06: payment deadline near "90.000.000 VND"
        (
            "Bên A thanh toán số tiền 90.000.000 VND (Chín mươi triệu đồng) trong vòng ",
            "07",
            "45",
            " ngày kể từ ngày ký hợp đồng.",
        ),
        (
            "Thanh toán 90.000.000 VND chậm nhất trong ",
            "07",
            "30",
            " ngày làm việc.",
        ),
        (
            "Giá trị hợp đồng 90.000.000 VND, thời hạn bảo hành ",
            "03",
            "06",
            " tháng kể từ ngày nghiệm thu.",
        ),
        (
            "Giá trị hợp đồng 90.000.000 VND, hiệu lực trong ",
            "01",
            "02",
            " năm.",
        ),
        (
            "Thanh toán 90.000.000 VND, thời gian chuẩn bị ",
            "02",
            "04",
            " tuần.",
        ),
        (
            "Phạt hủy 50% nếu thông báo trước dưới ",
            "24",
            "48",
            " giờ.",
        ),
        (
            "Payment of $50,000 is due within ",
            "14",
            "45",
            " days of invoice date.",
        ),
        (
            "Total price 90,000,000 VND with warranty of ",
            "12",
            "24",
            " months.",
        ),
        (
            "Đặt cọc 90.000.000 VND chậm nhất trước ngày ",
            "16/01/2027",
            "16/02/2027",
            ".",
        ),
        (
            "Thanh toán 90.000.000 VND vào ngày ",
            "15",
            "25",
            " hàng tháng.",
        ),
        (
            "90.000.000 VND (Chín mươi triệu đồng chẵn) trong vòng ",
            "07",
            "45",
            " ngày làm việc kể từ ngày ký.",
        ),
        (
            "90.000.000 VND (Chín mươi triệu đồng chẵn) giao tại ",
            "15",
            "20",
            " địa điểm trên toàn quốc.",
        ),
    ],
)
def test_bug_m2_duration_or_date_change_near_currency_stays_high_not_financial(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.HIGH
    assert "NUMBER_OR_DATE_CHANGED" in result.risk_codes
    assert "FINANCIAL_OR_PERCENT_CHANGED" not in result.risk_codes


@pytest.mark.parametrize(
    ("ctx_before", "orig", "mod", "ctx_after"),
    [
        (
            "Bên A thanh toán số tiền 9",
            "0",
            "5",
            ".000.000 VND trong vòng 07 ngày kể từ ngày ký.",
        ),
        (
            "Thành tiền: ",
            "90.000.000",
            "95.000.000",
            " trong vòng 07 ngày.",
        ),
        (
            "Đơn giá (VNĐ): ",
            "1.500.000",
            "1.800.000",
            " áp dụng 07 ngày.",
        ),
        (
            "(VNĐ): ",
            "90.000.000",
            "99.000.000",
            "",
        ),
        (
            "Phạt chậm thanh toán ",
            "8",
            "18",
            "%/tháng nếu chậm quá 07 ngày.",
        ),
        (
            "Đơn giá lưu kho: ",
            "500.000",
            "800.000",
            " đồng/ngày.",
        ),
    ],
)
def test_bug_m2_actual_financial_edits_near_durations_remain_critical(
    ctx_before: str, orig: str, mod: str, ctx_after: str
) -> None:
    chg = _make_change(orig, mod, context_before=ctx_before, context_after=ctx_after)
    result = classify_change(chg)
    assert result.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in result.risk_codes


def test_bug_m2_long_newly_added_appendix_does_not_trigger_negation_flip() -> None:
    # Pure legal/descriptive long appendix >= 120 chars containing "không liệt kê" & "chưa được thực hiện"
    appendix_legal = (
        "PHỤ LỤC 02 - QUY ĐỊNH CHUNG VỀ TỔ CHỨC SỰ KIỆN: "
        "Các hạng mục không liệt kê trong bảng hạng mục này và các yêu cầu bổ sung "
        "chưa được thực hiện theo lịch trình sẽ được hai bên xác nhận bằng biên bản riêng."
    )
    assert len(appendix_legal) >= 120

    chg_legal = _make_change("", appendix_legal, context_before="Hết phần hợp đồng chính.\n")
    res_legal = classify_change(chg_legal)
    assert "NEGATION_FLIP" not in res_legal.risk_codes
    assert res_legal.risk_level is RiskLevel.HIGH
    assert "SUBSTANTIAL_CLAUSE_CHANGE" in res_legal.risk_codes

    # Financial long appendix >= 120 chars still triggers CRITICAL via financial content, NOT NEGATION_FLIP
    appendix_fin = (
        "PHỤ LỤC 03 - BẢNG BÁO GIÁ DỊCH VỤ CHI TIẾT (tổng cộng 172.113.984 VND, VAT 8%): "
        "Mọi chi phí phát sinh không liệt kê trong bảng giá này hoặc dịch vụ chưa được thực hiện "
        "sẽ được đối soát trước khi xuất hóa đơn."
    )
    assert len(appendix_fin) >= 120

    chg_fin = _make_change("", appendix_fin, context_before="Phụ lục đính kèm:\n")
    res_fin = classify_change(chg_fin)
    assert "NEGATION_FLIP" not in res_fin.risk_codes
    assert res_fin.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in res_fin.risk_codes

    # Contrast: modifying an existing long clause to add negation MUST still trigger NEGATION_FLIP
    existing_clause = (
        "Các hạng mục liệt kê trong phụ lục này đã được thực hiện đầy đủ theo đúng lịch trình "
        "thỏa thuận giữa hai bên và được nghiệm thu tại địa điểm tổ chức sự kiện."
    )
    flipped_clause = (
        "Các hạng mục không liệt kê trong phụ lục này chưa được thực hiện đầy đủ theo đúng lịch trình "
        "thỏa thuận giữa hai bên và được nghiệm thu tại địa điểm tổ chức sự kiện."
    )
    chg_flipped = _make_change(existing_clause, flipped_clause)
    res_flipped = classify_change(chg_flipped)
    assert res_flipped.risk_level is RiskLevel.CRITICAL
    assert "NEGATION_FLIP" in res_flipped.risk_codes


def test_bug_h2_signature_guidance_preserved_with_metadata_notes(
    verified_checks: ComparisonChecks,
) -> None:
    checks_with_interactive = verified_checks.model_copy(
        update={
            "visual_exact_match": False,
            "unverified_interactive_content": ["Outlines", "Form widgets"],
        }
    )
    verdict, label, summary = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(strict_similarity=100.0, strict_exact_match=True),
        original_page_count=12,
        modified_page_count=12,
        visual_pages=[_make_visual_page(12, has_visual_diff=True)],
        checks=checks_with_interactive,
    )
    assert verdict is Verdict.REVIEW_REQUIRED
    assert label == "CẦN RÀ SOÁT"
    assert "Nội dung văn bản khớp 100%, nhưng phát hiện thay đổi hình ảnh ở trang 12" in summary
    assert "chữ ký/con dấu hợp lệ" in summary
    assert "có nội dung tương tác PDF chưa xác minh" in summary


def test_bug_m4_ocr_lost_links_vs_digital_link_changes(
    verified_checks: ComparisonChecks,
) -> None:
    ocr_link_note = "Trang 8: mất 2 liên kết mailto do trang trả về là bản scan OCR"

    # 1. OCR-lost links separated from digital checks.link_changes -> REVIEW_REQUIRED
    verdict_sep, label_sep, summary_sep = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=12,
        modified_page_count=12,
        checks=verified_checks,
        ocr_lost_links=[ocr_link_note],
    )
    assert verdict_sep is Verdict.REVIEW_REQUIRED
    assert label_sep == "CẦN RÀ SOÁT"
    assert "liên kết" in summary_sep.lower()
    assert "ocr" in summary_sep.lower()

    # 2. OCR-lost links also present in checks.link_changes -> still REVIEW_REQUIRED (not HIGH_RISK_ALERT)
    verdict_overlap, _, summary_overlap = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=12,
        modified_page_count=12,
        checks=verified_checks.model_copy(update={"link_changes": [ocr_link_note]}),
        ocr_lost_links=[ocr_link_note],
    )
    assert verdict_overlap is Verdict.REVIEW_REQUIRED
    assert "ocr" in summary_overlap.lower()

    # 3. Digital link change (ocr_lost_links=None) -> HIGH_RISK_ALERT as before
    verdict_digital, label_digital, summary_digital = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=12,
        modified_page_count=12,
        checks=verified_checks.model_copy(
            update={"link_changes": ["Trang 2: URI đổi đích https://evil.example"]}
        ),
    )
    assert verdict_digital is Verdict.HIGH_RISK_ALERT
    assert label_digital == "CẢNH BÁO RỦI RO CAO"
    assert "1 cặp trang" in summary_digital

    # 4. Mixed digital link change + OCR-lost link -> HIGH_RISK_ALERT (for digital) + OCR note
    digital_change = "Trang 2: URI đổi đích https://evil.example"
    verdict_mixed, _, summary_mixed = compute_verdict(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=12,
        modified_page_count=12,
        checks=verified_checks.model_copy(
            update={"link_changes": [digital_change, ocr_link_note]}
        ),
        ocr_lost_links=[ocr_link_note],
    )
    assert verdict_mixed is Verdict.HIGH_RISK_ALERT
    assert "1 cặp trang" in summary_mixed
    assert "ocr" in summary_mixed.lower()

    # 5. analyze_risks forwards ocr_lost_links to compute_verdict
    _, _, verdict_fwd, _, summary_fwd = analyze_risks(
        changes=[],
        anomalies=[],
        similarity=_make_similarity(),
        original_page_count=12,
        modified_page_count=12,
        checks=verified_checks,
        ocr_lost_links=[ocr_link_note],
    )
    assert verdict_fwd is Verdict.REVIEW_REQUIRED
    assert "ocr" in summary_fwd.lower()


def test_retest_table_price_on_separate_line_is_critical_financial() -> None:
    # CASE-04 exact reproduction: single-digit edit 172.113.984 -> 192.113.984 in table cell on its own line
    # with table header separated by newlines and no "VND" on the same line
    chg_single_digit = _make_change(
        "7",
        "9",
        context_before="Đơn giá\nThành Tiền\n(VND)\n1\n1",
        context_after="2.113.984\nVAT 8%\n12.749.184",
    )
    res_single = classify_change(chg_single_digit)
    assert res_single.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in res_single.risk_codes
    assert "NUMBER_OR_DATE_CHANGED" not in res_single.risk_codes

    # Bare table cell with NO financial keyword anywhere in the 60-char window:
    # thousands-grouped monetary format (172.113.984 -> 192.113.984) must STILL be CRITICAL
    chg_bare_table = _make_change(
        "172.113.984",
        "192.113.984",
        context_before="01\nTổ chức sự kiện YEP Miền Bắc\n1\n",
        context_after="\n02\nGala Dinner",
    )
    res_bare = classify_change(chg_bare_table)
    assert res_bare.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in res_bare.risk_codes

    # Comma-grouped monetary amount on its own line (12,749,184 -> 19,749,184) -> CRITICAL
    chg_comma_table = _make_change(
        "12,749,184",
        "19,749,184",
        context_before="Line Item 1\n",
        context_after="\nLine Item 2",
    )
    res_comma = classify_change(chg_comma_table)
    assert res_comma.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in res_comma.risk_codes

    # Non-thousands table cell (500 -> 800) with table header across '\n' -> STILL CRITICAL
    chg_small_table_cell = _make_change(
        "500",
        "800",
        context_before="Đơn giá\nThành tiền\n(VND)\n",
        context_after="\nTổng cộng",
    )
    res_small = classify_change(chg_small_table_cell)
    assert res_small.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in res_small.risk_codes

    # Contrast: duration near "90.000.000 VND" (~40 chars before) MUST remain HIGH NUMBER_OR_DATE_CHANGED
    chg_case06 = _make_change(
        "07",
        "45",
        context_before="Bên A thanh toán 90.000.000 VND cho đợt 1 trong vòng ",
        context_after=" ngày kể từ ngày ký.",
    )
    res_case06 = classify_change(chg_case06)
    assert res_case06.risk_level is RiskLevel.HIGH
    assert "NUMBER_OR_DATE_CHANGED" in res_case06.risk_codes
    assert "FINANCIAL_OR_PERCENT_CHANGED" not in res_case06.risk_codes

    # Contrast: tax ID with dots must NOT falsely flag FINANCIAL_OR_PERCENT_CHANGED
    chg_mst = _make_change(
        "123.456.789",
        "123.456.799",
        context_before="MST: ",
        context_after=" cấp tại Hà Nội.",
    )
    res_mst = classify_change(chg_mst)
    assert res_mst.risk_level is RiskLevel.CRITICAL
    assert "PARTY_OR_BANK_CHANGED" in res_mst.risk_codes
    assert "FINANCIAL_OR_PERCENT_CHANGED" not in res_mst.risk_codes


def test_retest_whitespace_wrapped_identical_token_is_low_but_split_tokens_are_not() -> None:
    # chg-0073 exact reproduction: identical non-whitespace token wrapped in different whitespace/newlines
    chg_wrapped = _make_change(
        "\t1\t",
        " \n \n1 \n \n",
        context_before="Đơn vị",
        context_after="Gói",
    )
    res_wrapped = classify_change(chg_wrapped)
    assert res_wrapped.risk_level is RiskLevel.LOW
    assert res_wrapped.risk_codes == ["FORMATTING_OR_WHITESPACE"]

    # Contrast: splitting/merging digits ("1 000" vs "1000") MUST NOT be formatting-only
    chg_split_num = _make_change(
        "1 000",
        "1000",
        context_before="Số lượng: ",
        context_after=" bản.",
    )
    res_split_num = classify_change(chg_split_num)
    assert res_split_num.risk_level is not RiskLevel.LOW
    assert "FORMATTING_OR_WHITESPACE" not in res_split_num.risk_codes

    # Contrast: merging Vietnamese words ("không có" vs "khôngcó") MUST NOT be formatting-only
    chg_merge_words = _make_change(
        "không có",
        "khôngcó",
        context_before="Bên A ",
        context_after=" quyền hủy.",
    )
    res_merge_words = classify_change(chg_merge_words)
    assert res_merge_words.risk_level is not RiskLevel.LOW
    assert "FORMATTING_OR_WHITESPACE" not in res_merge_words.risk_codes

    # Contrast: casing change ("Alpha" vs "ALPHA") MUST remain MEDIUM, not LOW
    chg_case = _make_change(
        "Alpha",
        "ALPHA",
        context_before="Dự án ",
        context_after=" năm nay.",
    )
    res_case = classify_change(chg_case)
    assert res_case.risk_level is RiskLevel.MEDIUM
    assert res_case.risk_codes == ["TEXT_CONTENT_CHANGED"]


def test_calendar_label_ignores_huge_or_non_decimal_digit_runs():
    from pdf_checker.risk_analyzer import _is_calendar_number_after_label

    for num in ("9" * 5000, "\u00b2"):
        window = "ngày " + num
        assert _is_calendar_number_after_label(window, 5, len(window)) is False
    assert _is_calendar_number_after_label("ngày 15", 5, 7) is True
