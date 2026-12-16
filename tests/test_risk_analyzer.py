"""Unit tests for bilingual contract risk classification and verdict synthesis."""

from __future__ import annotations

import unicodedata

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
