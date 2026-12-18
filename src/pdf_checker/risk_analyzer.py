"""Bilingual (Vietnamese/English) contract risk classification and verdict engine.

Evaluates every :class:`~pdf_checker.models.DiffChange` against deterministic
legal/financial/negation rules, aggregates :class:`~pdf_checker.models.RiskSummary`,
and synthesizes the executive :class:`~pdf_checker.models.Verdict` combining text
diffs, hidden-text anomalies, visual diffs, page count parity, and OCR usage.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence

from pdf_checker.models import (
    ChangeType,
    ComparisonChecks,
    ComparisonMode,
    DiffChange,
    HiddenTextAnomaly,
    PageGroup,
    RiskLevel,
    RiskSummary,
    SIGNATURE_APPEARANCE_NOTE,
    SimilarityMetrics,
    Verdict,
    VisualPageResult,
)

RISK_SEVERITY_ORDER: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}

# ---------------------------------------------------------------------------
# Compiled bilingual lexicons & boundary helpers
# ---------------------------------------------------------------------------


def _phrase_to_regex(phrase: str) -> str:
    """Convert a phrase to a Unicode word-bounded regex allowing flexible whitespace."""
    parts = [re.escape(part) for part in phrase.split()]
    body = r"\s+".join(parts)
    return rf"(?<!\w){body}(?!\w)"


def _compile_phrase_alternation(phrases: Sequence[str]) -> re.Pattern[str]:
    """Compile a longest-first alternation regex for Unicode phrases."""
    ordered = sorted(set(phrases), key=len, reverse=True)
    return re.compile("|".join(_phrase_to_regex(p) for p in ordered), re.UNICODE)


_WORD_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*")
_CURRENCY_OR_PERCENT_SYMBOL_RE = re.compile(r"[%$€£¥₫]")

# Non-negation compounds containing "không" or abbreviation "No." ("Number")
_NEGATION_EXCLUSION_PHRASES: tuple[str, ...] = (
    "hàng không",
    "không gian",
    "không khí",
    "không trung",
    "chân không",
    "khoảng không",
    "không phận",
    "không quân",
    "không lưu",
    "không ảnh",
)
_NEGATION_EXCLUSION_RE = re.compile(
    "|".join(
        [
            *(_phrase_to_regex(p) for p in sorted(_NEGATION_EXCLUSION_PHRASES, key=len, reverse=True)),
            # Abbreviation "No." / "no." used for contract/document numbers (e.g. "No. 01/2026")
            r"(?<!\w)no\.(?=\s*[\da-z/#-])",
        ]
    ),
    re.UNICODE,
)

_NEGATION_TERMS: tuple[str, ...] = (
    # Vietnamese multi-word phrases (longest first via _compile_phrase_alternation)
    "không hoàn lại",
    "không phải",
    "không chịu",
    "không được",
    "miễn trừ",
    "ngoại trừ",
    "trừ khi",
    "vô hiệu",
    "từ bỏ",
    "không",
    "chưa",
    "chẳng",
    "miễn",
    # English negation / exception / waiver terms
    "non-refundable",
    "nonrefundable",
    "irrevocable",
    "unlimited",
    "without",
    "unless",
    "except",
    "waiver",
    "waived",
    "waives",
    "waive",
    "exemption",
    "exempted",
    "exempts",
    "exempt",
    "cannot",
    "never",
    "not",
    "no",
)
_NEGATION_CONTRACTION_RE = (
    r"(?<!\w)(?:do|does|did|will|wo|ca|sha|must|is|are|was|were|"
    r"should|would|could|have|has|had)n['’]t(?!\w)"
)
_NEGATION_RE = re.compile(
    "|".join(
        [
            *(_phrase_to_regex(p) for p in sorted(_NEGATION_TERMS, key=len, reverse=True)),
            _NEGATION_CONTRACTION_RE,
        ]
    ),
    re.UNICODE,
)

# Non-currency Vietnamese compounds containing "đồng", "giá", or "thuế" (tax ID)
_FINANCIAL_EXCLUSION_PHRASES: tuple[str, ...] = (
    "hợp đồng",
    "đồng ý",
    "đồng thời",
    "đồng thuận",
    "đồng sở hữu",
    "đồng nghĩa",
    "đồng đều",
    "đồng bộ",
    "đồng nhất",
    "hội đồng",
    "cộng đồng",
    "đánh giá",
    "mã số thuế",
    "tax id",
    "tax code",
)
_FINANCIAL_EXCLUSION_RE = _compile_phrase_alternation(_FINANCIAL_EXCLUSION_PHRASES)

_FINANCIAL_UNIT_WORDS: tuple[str, ...] = (
    "phần trăm",
    "percentage",
    "percent",
    "vnđ",
    "vnd",
    "usd",
    "eur",
    "gbp",
    "triệu",
    "tỷ",
    "tỉ",
    "nghìn",
    "ngàn",
    "đồng",
    "million",
    "billion",
    "thousand",
)
_FINANCIAL_UNIT_WORD_RE = _compile_phrase_alternation(_FINANCIAL_UNIT_WORDS)

_FINANCIAL_CONTEXT_WORDS: tuple[str, ...] = (
    *_FINANCIAL_UNIT_WORDS,
    "thành tiền",
    "số tiền",
    "tổng cộng",
    "tiền",
    "giá",
    "đơn giá",
    "giá trị",
    "phạt",
    "bồi thường",
    "đặt cọc",
    "cọc",
    "tạm ứng",
    "thanh toán",
    "thuế",
    "vat",
    "gtgt",
    "lãi suất",
    "lãi",
    "chiết khấu",
    "chi phí",
    "phí",
    "trách nhiệm",
    "price",
    "fee",
    "fees",
    "amount",
    "deposit",
    "penalty",
    "penalties",
    "damages",
    "tax",
    "total",
    "cost",
    "payment",
    "interest",
    "discount",
    "liability",
)
_FINANCIAL_CONTEXT_RE = re.compile(
    "|".join(
        [
            r"[%$€£¥₫]",
            *(_phrase_to_regex(p) for p in sorted(_FINANCIAL_CONTEXT_WORDS, key=len, reverse=True)),
        ]
    ),
    re.UNICODE,
)

# Identity / Bank Account context keywords
_BANK_IDENTITY_TERMS: tuple[str, ...] = (
    "số tài khoản",
    "chủ tài khoản",
    "tài khoản",
    "số tk",
    "stk",
    "ngân hàng",
    "mã số thuế",
    "mst",
    "căn cước",
    "cccd",
    "cmnd",
    "iban",
    "swift",
    "bic",
    "bank account",
    "account number",
    "routing number",
    "tax id",
    "tax code",
)
_BANK_IDENTITY_RE = _compile_phrase_alternation(_BANK_IDENTITY_TERMS)

# Contractual party / role swap terms (Vietnamese & English)
_PARTY_ROLE_PHRASES: tuple[str, ...] = (
    # Vietnamese named contractual roles
    "bên nhận chuyển nhượng",
    "bên nhận ủy quyền",
    "bên nhận uỷ quyền",
    "bên được ủy quyền",
    "bên được uỷ quyền",
    "bên chuyển nhượng",
    "bên nhận thông tin",
    "bên ủy quyền",
    "bên uỷ quyền",
    "bên cho thuê",
    "bên cung cấp",
    "bên cung ứng",
    "bên sử dụng",
    "bên đặt hàng",
    "bên tiết lộ",
    "bên cho vay",
    "bên thứ nhất",
    "bên thứ hai",
    "bên thứ ba",
    "bên thuê",
    "bên mua",
    "bên bán",
    "bên giao",
    "bên nhận",
    "bên vay",
    "nhà cung cấp",
    "chủ đầu tư",
    "khách hàng",
    "nhà thầu",
    # English named contractual roles
    "disclosing party",
    "receiving party",
    "service provider",
    "first party",
    "second party",
    "third party",
    "subcontractor",
    "contractor",
    "purchaser",
    "supplier",
    "customer",
    "provider",
    "landlord",
    "licensor",
    "licensee",
    "borrower",
    "assignor",
    "assignee",
    "employer",
    "employee",
    "principal",
    "seller",
    "vendor",
    "client",
    "lessor",
    "lessee",
    "tenant",
    "lender",
    "buyer",
)
_PARTY_ROLE_RE = re.compile(
    "|".join(
        [
            r"(?<!\w)bên\s+[a-z](?!\w)",
            *(_phrase_to_regex(p) for p in sorted(_PARTY_ROLE_PHRASES, key=len, reverse=True)),
        ]
    ),
    re.UNICODE,
)
_ENGLISH_PARTY_UPPER_RE = re.compile(r"(?<!\w)[Pp][Aa][Rr][Tt][Yy]\s+[A-Z](?!\w)", re.UNICODE)
_ENGLISH_PARTY_LOWER_RE = re.compile(r"(?<!\w)party\s+[a-z](?!\w)", re.UNICODE)

# Date & Duration patterns
_DATE_RE = re.compile(
    r"(?<!\d)\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?!\d)"
    r"|(?<!\d)\d{4}[/-]\d{1,2}[/-]\d{1,2}(?!\d)"
    r"|(?<!\w)ngày\s+\d{1,2}\s+tháng\s+\d{1,2}(?:\s+năm\s+\d{2,4})?(?!\w)"
    r"|(?<!\w)(?:january|february|march|april|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+\d{1,2}(?:,?\s+\d{2,4})?(?!\w)"
    r"|(?<!\w)\d{1,2}\s+(?:january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?(?:\s+\d{2,4})?(?!\w)"
    r"|(?<!\w)may\s+\d{1,2}(?:,?\s+\d{2,4})?(?!\w)",
    re.UNICODE,
)

_DURATION_TERMS: tuple[str, ...] = (
    "ngày làm việc",
    "business days",
    "business day",
    "working days",
    "working day",
    "ngày",
    "tuần",
    "tháng",
    "quý",
    "năm",
    "giờ",
    "phút",
    "days",
    "day",
    "weeks",
    "week",
    "months",
    "month",
    "quarters",
    "quarter",
    "years",
    "year",
    "hours",
    "hour",
    "minutes",
    "minute",
)
_DURATION_RE = _compile_phrase_alternation(_DURATION_TERMS)

_FINANCIAL_UNIT_ALT = "|".join(
    _phrase_to_regex(p) for p in sorted(_FINANCIAL_UNIT_WORDS, key=len, reverse=True)
)
_IMMEDIATE_FINANCIAL_UNIT_AFTER_RE = re.compile(
    rf"^\s*(?:\(\s*)?(?:[%$€£¥₫]|{_FINANCIAL_UNIT_ALT})",
    re.UNICODE,
)
_IMMEDIATE_FINANCIAL_UNIT_BEFORE_RE = re.compile(
    rf"(?:(?:[%$€£¥₫]|{_FINANCIAL_UNIT_ALT})|\(\s*(?:[%$€£¥₫]|{_FINANCIAL_UNIT_ALT})\s*\))\s*:?\s*$",
    re.UNICODE,
)
_IMMEDIATE_DURATION_AFTER_RE = re.compile(
    r"^\s*(?:\([^)]{1,24}\)\s*)?(?:"
    + "|".join(_phrase_to_regex(p) for p in sorted(_DURATION_TERMS, key=len, reverse=True))
    + r")",
    re.UNICODE,
)
_IMMEDIATE_CALENDAR_BEFORE_RE = re.compile(
    r"(?<!\w)(?:ngày|tháng|năm|tuần|quý|day|month|year)\s+$",
    re.UNICODE,
)
# Only try the trailing unit at the start of a number, including grouped numbers.
_COMPLETED_FINANCIAL_AMOUNT_RE = re.compile(
    rf"(?<!\d)(?<!\d[.,])(?>{_NUMBER_TOKEN_RE.pattern})\s*+(?:[%$€£¥₫]|{_FINANCIAL_UNIT_ALT})"
    rf"|(?:[$€£¥₫]|{_FINANCIAL_UNIT_ALT})\s*{_NUMBER_TOKEN_RE.pattern}",
    re.UNICODE,
)
_CLAUSE_BOUNDARY_RE = re.compile(r"(?<!\d)[.!?](?!\d)\s+|[;!?]")
_THOUSANDS_GROUPED_NUMBER_RE = re.compile(
    r"^(?:[1-9]\d{0,2}(?:\.\d{3})+(?:,\d{1,2})?|[1-9]\d{0,2}(?:,\d{3})+(?:\.\d{1,2})?)$"
)
_NON_FINANCIAL_ID_PREFIX_RE = re.compile(
    r"(?:"
    + "|".join(
        _phrase_to_regex(p)
        for p in sorted(
            (
                *_BANK_IDENTITY_TERMS,
                "điện thoại",
                "số điện thoại",
                "sđt",
                "đt",
                "tel",
                "phone",
                "hotline",
                "fax",
                "mã số",
                "số hiệu",
                "hợp đồng số",
                "contract no",
                "ip",
            ),
            key=len,
            reverse=True,
        )
    )
    + r")[\s:.-]*$",
    re.UNICODE,
)

# Bilingual sensitive legal clause categories
_LEGAL_CATEGORY_TERMS: dict[str, tuple[str, ...]] = {
    "Phạt / Trách nhiệm": (
        "phạt",
        "bồi thường",
        "vi phạm",
        "thiệt hại",
        "trách nhiệm",
        "liên đới",
        "penalty",
        "penalties",
        "indemnify",
        "indemnification",
        "liability",
        "damages",
        "breach",
    ),
    "Thanh toán / Thương mại": (
        "thanh toán",
        "tạm ứng",
        "đặt cọc",
        "đơn giá",
        "chiết khấu",
        "lãi suất",
        "chậm trả",
        "hóa đơn",
        "hoá đơn",
        "payment",
        "deposit",
        "interest",
        "invoice",
    ),
    "Chấm dứt / Gia hạn": (
        "tự động gia hạn",
        "chấm dứt",
        "hủy bỏ",
        "huỷ bỏ",
        "đơn phương",
        "gia hạn",
        "thời hạn",
        "hiệu lực",
        "termination",
        "terminate",
        "unilateral",
        "auto-renewal",
        "auto-renew",
        "renewal",
        "expiration",
        "expire",
    ),
    "SHTT / Độc quyền / Bảo mật": (
        "sở hữu trí tuệ",
        "không cạnh tranh",
        "độc quyền",
        "bảo mật",
        "bản quyền",
        "intellectual property",
        "non-compete",
        "noncompete",
        "exclusivity",
        "exclusive",
        "confidentiality",
        "confidential",
        "nda",
    ),
    "Tranh chấp / Luật áp dụng": (
        "luật áp dụng",
        "bất khả kháng",
        "tranh chấp",
        "trọng tài",
        "tòa án",
        "toà án",
        "governing law",
        "force majeure",
        "arbitration",
        "jurisdiction",
        "dispute",
        "court",
    ),
    "Nghĩa vụ bắt buộc": (
        "bắt buộc",
        "cam kết",
        "có quyền",
        "representation",
        "represents",
        "represent",
        "warranty",
        "warrants",
        "warrant",
        "shall",
        "must",
    ),
}

_LEGAL_KEYWORD_TO_CATEGORY: dict[str, str] = {}
for _cat, _terms in _LEGAL_CATEGORY_TERMS.items():
    for _term in _terms:
        _LEGAL_KEYWORD_TO_CATEGORY[_term] = _cat

_LEGAL_KEYWORDS_RE = _compile_phrase_alternation(tuple(_LEGAL_KEYWORD_TO_CATEGORY.keys()))

_SENTENCE_END_RE = re.compile(r"[.!?;]\s*$")


# ---------------------------------------------------------------------------
# Internal normalization & feature extraction helpers
# ---------------------------------------------------------------------------


def _normalize(text: str) -> str:
    """Apply Unicode NFC normalization and lowercase for consistent bilingual matching."""
    return unicodedata.normalize("NFC", text).lower()


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _mask_matches(text: str, pattern: re.Pattern[str]) -> str:
    """Replace regex matches with equal-length spaces to neutralize false-positive compounds."""
    return pattern.sub(lambda m: " " * (m.end() - m.start()), text)


def _mask_parentheticals(text: str) -> str:
    """Mask from each opening parenthesis to the next closing one."""
    parts: list[str] = []
    offset = 0
    while (start := text.find("(", offset)) != -1:
        end = text.find(")", start + 1)
        if end == -1:
            break
        parts.extend((text[offset:start], " " * (end + 1 - start)))
        offset = end + 1
    parts.append(text[offset:])
    return "".join(parts)


def _extract_numbers(text: str) -> list[str]:
    return _NUMBER_TOKEN_RE.findall(text)


def _extract_word_tokens(text: str) -> list[str]:
    return _WORD_TOKEN_RE.findall(text)


def _extract_financial_units(text: str) -> Counter[str]:
    masked = _mask_matches(text, _FINANCIAL_EXCLUSION_RE)
    units: Counter[str] = Counter()
    for sym in _CURRENCY_OR_PERCENT_SYMBOL_RE.findall(masked):
        units[sym] += 1
    for match in _FINANCIAL_UNIT_WORD_RE.finditer(masked):
        units[_collapse_spaces(match.group(0))] += 1
    return units


def _join_window_padded(ctx_before: str, middle: str, ctx_after: str, other: str) -> str:
    """Preserve boundaries around removed text while exposing whitespace-only edits."""
    if (
        not middle
        and other.strip()
        and (other[0].isspace() or other[-1].isspace())
        and bool(ctx_before)
        and ctx_before[-1].isalnum()
        and bool(ctx_after)
        and ctx_after[0].isalnum()
    ):
        return f"{ctx_before} {ctx_after}"
    return f"{ctx_before}{middle}{ctx_after}"


def _is_formatting_only(
    orig: str,
    mod: str,
    before_window: str,
    after_window: str,
    before_numbers: list[str],
    after_numbers: list[str],
    *,
    raw_orig: str | None = None,
    raw_mod: str | None = None,
) -> bool:
    """Return True if edit only alters whitespace, line-wrap, or non-semantic punctuation."""
    if orig.strip() == "" and mod.strip() == "":
        return before_numbers == after_numbers
    cmp_orig = orig if raw_orig is None else raw_orig
    cmp_mod = mod if raw_mod is None else raw_mod
    if cmp_orig.split() == cmp_mod.split():
        if (
            before_numbers == after_numbers
            and _extract_word_tokens(before_window) == _extract_word_tokens(after_window)
        ):
            return True
    if any(ch.isalnum() for ch in orig) or any(ch.isalnum() for ch in mod):
        return False
    if _CURRENCY_OR_PERCENT_SYMBOL_RE.search(orig) or _CURRENCY_OR_PERCENT_SYMBOL_RE.search(mod):
        return False
    if before_numbers != after_numbers:
        return False
    if _extract_word_tokens(before_window) != _extract_word_tokens(after_window):
        return False
    return True


def _detect_negation_flip(
    before_window: str,
    after_window: str,
    orig: str = "",
    mod: str = "",
) -> list[str]:
    """Return sorted negation/exception terms added, removed, or replaced.

    Newly added long blocks (e.g. an appended annex >= 120 chars with no
    corresponding original text) are not labeled as negation flips; they remain
    classified by financial, legal, and substantial-clause rules.
    """
    if not orig.strip() and len(mod.strip()) >= 120:
        return []

    before_masked = _mask_matches(before_window, _NEGATION_EXCLUSION_RE)
    after_masked = _mask_matches(after_window, _NEGATION_EXCLUSION_RE)

    before_counts = Counter(_collapse_spaces(m.group(0)) for m in _NEGATION_RE.finditer(before_masked))
    after_counts = Counter(_collapse_spaces(m.group(0)) for m in _NEGATION_RE.finditer(after_masked))
    if before_counts == after_counts:
        return []

    changed = (before_counts - after_counts) | (after_counts - before_counts)
    return sorted(changed.keys())


def _detect_bank_or_identity_change(before_window: str, after_window: str) -> list[str]:
    """Return matched bank/tax/identity context terms if alphanumeric values changed."""
    matches = sorted(
        {
            _collapse_spaces(m.group(0))
            for window in (before_window, after_window)
            for m in _BANK_IDENTITY_RE.finditer(window)
        }
    )
    if not matches:
        return []

    before_tokens = _extract_word_tokens(before_window)
    after_tokens = _extract_word_tokens(after_window)
    # Ignore pure whitespace regrouping (e.g. "0123 456" vs "0123456") when digits are identical.
    if before_tokens == after_tokens or "".join(before_tokens) == "".join(after_tokens):
        return []
    return matches


def _extract_party_roles(
    raw_nfc_window: str,
    lower_window: str,
    *,
    include_lower_party_letter: bool,
) -> Counter[str]:
    roles: Counter[str] = Counter()
    for m in _PARTY_ROLE_RE.finditer(lower_window):
        roles[_collapse_spaces(m.group(0))] += 1
    if include_lower_party_letter:
        for m in _ENGLISH_PARTY_LOWER_RE.finditer(lower_window):
            roles[_collapse_spaces(m.group(0))] += 1
    else:
        for m in _ENGLISH_PARTY_UPPER_RE.finditer(raw_nfc_window):
            roles[_collapse_spaces(m.group(0)).lower()] += 1
    return roles


def _detect_party_role_swap(
    raw_before_window: str,
    raw_after_window: str,
    before_window: str,
    after_window: str,
    orig: str,
    mod: str,
) -> tuple[list[str], list[str]]:
    """Return ``(removed_roles, added_roles)`` when contractual party roles are swapped/changed."""
    both_have_lower_party = bool(_ENGLISH_PARTY_LOWER_RE.search(before_window)) and bool(
        _ENGLISH_PARTY_LOWER_RE.search(after_window)
    )
    before_roles = _extract_party_roles(
        raw_before_window, before_window, include_lower_party_letter=both_have_lower_party
    )
    after_roles = _extract_party_roles(
        raw_after_window, after_window, include_lower_party_letter=both_have_lower_party
    )
    if before_roles == after_roles:
        return [], []

    removed = sorted((before_roles - after_roles).keys())
    added = sorted((after_roles - before_roles).keys())

    is_direct_swap = bool(removed) and bool(added)
    is_joint_party_alteration = bool(before_roles) and bool(after_roles)
    is_role_replacement = bool(orig.strip()) and bool(mod.strip())
    if is_direct_swap or is_joint_party_alteration or is_role_replacement:
        return removed, added
    return [], []


def _is_calendar_number_after_label(window: str, num_start: int, num_end: int) -> bool:
    """Return True when a number immediately follows a calendar unit and matches its range."""
    prefix = window[max(0, num_start - 20) : num_start]
    match = _IMMEDIATE_CALENDAR_BEFORE_RE.search(prefix)
    if not match:
        return False
    num_text = window[num_start:num_end]
    # isdecimal + length cap: int() rejects superscripts and huge digit runs from crafted PDFs.
    if not (num_text.isdecimal() and len(num_text) <= 4):
        return False
    label = match.group(0).strip()
    val = int(num_text)
    if label in {"ngày", "day"}:
        return 1 <= val <= 31
    if label in {"tháng", "month"}:
        return 1 <= val <= 12
    if label == "quý":
        return 1 <= val <= 4
    if label == "tuần":
        return 1 <= val <= 53
    if label in {"năm", "year"}:
        return 1900 <= val <= 2199
    return False


def _is_number_span_financial(
    window: str,
    masked_window: str,
    num_start: int,
    num_end: int,
    date_spans: Sequence[tuple[int, int]],
) -> bool:
    """Return True if the specific numeric token at [num_start, num_end] is financial/percent."""
    # 1. Direct trailing currency symbol, percent sign, or scale/currency unit
    #    (takes priority over trailing rate units such as "10.5%/năm" or "500.000 đồng/ngày").
    if _IMMEDIATE_FINANCIAL_UNIT_AFTER_RE.search(masked_window[num_end : num_end + 24]):
        return True

    # 2. Exclude numbers that belong to an explicit date or duration expression.
    if any(ds < num_end and num_start < de for ds, de in date_spans):
        return False
    if _IMMEDIATE_DURATION_AFTER_RE.search(window[num_end : num_end + 36]):
        return False
    if _is_calendar_number_after_label(window, num_start, num_end):
        return False

    # 3. Direct leading currency symbol/unit (e.g. "$10,000", "EUR 2,500", "(VNĐ): 90.000.000").
    if _IMMEDIATE_FINANCIAL_UNIT_BEFORE_RE.search(masked_window[max(0, num_start - 20) : num_start]):
        return True

    # 4. Thousands-grouped monetary numbers (e.g. "172.113.984", "147.560.000", "12,749,184",
    #    "1.500.000") inside tables/cells even when the currency label is in another cell/row,
    #    excluding bank/tax/phone/ID prefixes.
    num_text = window[num_start:num_end]
    if _THOUSANDS_GROUPED_NUMBER_RE.match(num_text) and not _NON_FINANCIAL_ID_PREFIX_RE.search(
        window[max(0, num_start - 30) : num_start]
    ):
        return True

    # 5. Surrounding clause/table proximity to financial keywords (do NOT split on table
    #    newlines; only split on real sentence boundaries or completed non-parenthetical
    #    monetary/percentage amounts).
    before_local = masked_window[:num_start]
    boundary_matches = list(_CLAUSE_BOUNDARY_RE.finditer(before_local))
    if boundary_matches:
        before_local = before_local[boundary_matches[-1].end() :]
    before_parens_masked = _mask_parentheticals(before_local)
    completed_matches = list(_COMPLETED_FINANCIAL_AMOUNT_RE.finditer(before_parens_masked))
    if completed_matches:
        before_local = before_parens_masked[completed_matches[-1].end() :]
    else:
        before_local = before_parens_masked

    after_local = masked_window[num_end:]
    after_boundary = _CLAUSE_BOUNDARY_RE.search(after_local)
    if after_boundary:
        after_local = after_local[: after_boundary.start()]
    after_parens_masked = _mask_parentheticals(after_local)
    after_completed = _COMPLETED_FINANCIAL_AMOUNT_RE.search(after_parens_masked)
    if after_completed:
        after_local = after_parens_masked[: after_completed.start()]
    else:
        after_local = after_parens_masked

    return bool(
        _FINANCIAL_CONTEXT_RE.search(before_local)
        or _FINANCIAL_CONTEXT_RE.search(after_local)
    )


def _extract_edited_number_spans(
    window: str,
    edit_start: int,
    edit_end: int,
    changed_num_values: set[str],
    *,
    has_explicit_span: bool,
) -> list[tuple[int, int]]:
    """Find numeric token spans touched by the edit (filtered to changed values when possible)."""
    matches = list(_NUMBER_TOKEN_RE.finditer(window))
    if not matches:
        return []

    if has_explicit_span:
        overlapping = [
            m
            for m in matches
            if _span_overlaps(m.start(), m.end(), edit_start, edit_end)
            or (edit_start == edit_end and m.start() <= edit_start <= m.end())
        ]
    else:
        overlapping = matches

    if not overlapping:
        overlapping = [m for m in matches if m.group(0) in changed_num_values]

    if changed_num_values:
        filtered = [m for m in overlapping if m.group(0) in changed_num_values]
        if filtered:
            overlapping = filtered

    return [(m.start(), m.end()) for m in overlapping]


def _detect_financial_or_percent_change(
    before_window: str,
    after_window: str,
    before_numbers: list[str],
    after_numbers: list[str],
    orig_start: int | None = None,
    orig_end: int | None = None,
    mod_start: int | None = None,
    mod_end: int | None = None,
) -> bool:
    """Return True if numbers/percentages or currency/scale units changed in financial context."""
    before_units = _extract_financial_units(before_window)
    after_units = _extract_financial_units(after_window)
    if before_units != after_units:
        return True

    if before_numbers == after_numbers:
        return False

    before_masked = _mask_matches(before_window, _FINANCIAL_EXCLUSION_RE)
    after_masked = _mask_matches(after_window, _FINANCIAL_EXCLUSION_RE)

    before_counts = Counter(before_numbers)
    after_counts = Counter(after_numbers)
    changed_num_values = set((before_counts - after_counts).keys()) | set(
        (after_counts - before_counts).keys()
    )

    has_explicit_before = orig_start is not None and orig_end is not None
    has_explicit_after = mod_start is not None and mod_end is not None

    before_spans = _extract_edited_number_spans(
        before_window,
        orig_start or 0,
        orig_end or 0,
        changed_num_values,
        has_explicit_span=has_explicit_before,
    )
    after_spans = _extract_edited_number_spans(
        after_window,
        mod_start or 0,
        mod_end or 0,
        changed_num_values,
        has_explicit_span=has_explicit_after,
    )

    before_dates = [(m.start(), m.end()) for m in _DATE_RE.finditer(before_window)]
    for num_start, num_end in before_spans:
        if _is_number_span_financial(before_window, before_masked, num_start, num_end, before_dates):
            return True

    after_dates = [(m.start(), m.end()) for m in _DATE_RE.finditer(after_window)]
    for num_start, num_end in after_spans:
        if _is_number_span_financial(after_window, after_masked, num_start, num_end, after_dates):
            return True

    return False


def _detect_number_or_date_change(
    before_window: str,
    after_window: str,
    before_numbers: list[str],
    after_numbers: list[str],
) -> bool:
    """Return True if digits, dates, or duration units were added, removed, or modified."""
    if before_numbers != after_numbers:
        return True

    before_dates = [_collapse_spaces(m.group(0)) for m in _DATE_RE.finditer(before_window)]
    after_dates = [_collapse_spaces(m.group(0)) for m in _DATE_RE.finditer(after_window)]
    if before_dates != after_dates:
        return True

    before_durations = Counter(_collapse_spaces(m.group(0)) for m in _DURATION_RE.finditer(before_window))
    after_durations = Counter(_collapse_spaces(m.group(0)) for m in _DURATION_RE.finditer(after_window))
    return before_durations != after_durations


def _span_overlaps(match_start: int, match_end: int, edit_start: int, edit_end: int) -> bool:
    """Check whether a regex match overlaps an edit span (including zero-width insertion point)."""
    if edit_start == edit_end:
        return match_start < edit_start < match_end
    return match_start < edit_end and edit_start < match_end


def _detect_legal_clause_change(
    before_window: str,
    after_window: str,
    orig_start: int,
    orig_end: int,
    mod_start: int,
    mod_end: int,
) -> list[tuple[str, str]]:
    """Return (category, keyword) pairs for legal keywords touched, added, or removed."""
    before_matches = list(_LEGAL_KEYWORDS_RE.finditer(before_window))
    after_matches = list(_LEGAL_KEYWORDS_RE.finditer(after_window))

    touched: dict[str, str] = {}

    for m in before_matches:
        if _span_overlaps(m.start(), m.end(), orig_start, orig_end):
            kw = _collapse_spaces(m.group(0))
            touched[kw] = _LEGAL_KEYWORD_TO_CATEGORY.get(kw, "Điều khoản pháp lý")

    for m in after_matches:
        if _span_overlaps(m.start(), m.end(), mod_start, mod_end):
            kw = _collapse_spaces(m.group(0))
            touched[kw] = _LEGAL_KEYWORD_TO_CATEGORY.get(kw, "Điều khoản pháp lý")

    before_counts = Counter(_collapse_spaces(m.group(0)) for m in before_matches)
    after_counts = Counter(_collapse_spaces(m.group(0)) for m in after_matches)
    for kw in (before_counts - after_counts) | (after_counts - before_counts):
        touched[kw] = _LEGAL_KEYWORD_TO_CATEGORY.get(kw, "Điều khoản pháp lý")

    return [(cat, kw) for kw, cat in sorted(touched.items())]


def _is_substantial_clause_change(change: DiffChange) -> bool:
    """Return True for >=40-char edits or multi-word sentences added/removed."""
    orig_stripped = change.original_text.strip()
    mod_stripped = change.modified_text.strip()
    if not orig_stripped and not mod_stripped:
        return False

    if max(len(orig_stripped), len(mod_stripped)) >= 40:
        return True

    if (
        (change.deleted_chars > len(change.original_text) and change.deleted_chars >= 40)
        or (change.inserted_chars > len(change.modified_text) and change.inserted_chars >= 40)
    ):
        return True

    is_pure_add_or_remove = change.change_type in {ChangeType.INSERT, ChangeType.DELETE} or (
        bool(orig_stripped) != bool(mod_stripped)
    )
    if not is_pure_add_or_remove:
        return False

    clause_text = mod_stripped or orig_stripped
    words = _extract_word_tokens(clause_text)
    if len(words) >= 6:
        return True
    if len(words) >= 4 and _SENTENCE_END_RE.search(clause_text):
        return True
    return False


# ---------------------------------------------------------------------------
# Public classification & verdict API
# ---------------------------------------------------------------------------


def classify_change(change: DiffChange) -> DiffChange:
    """Evaluate a single DiffChange deterministically and return an annotated copy.

    The highest triggered severity rule determines ``risk_level``, while all
    triggered rule codes and Vietnamese rationales are recorded in descending
    severity order.
    """
    classified = _classify_change(change)
    if (
        SIGNATURE_APPEARANCE_NOTE in change.risk_reasons
        and SIGNATURE_APPEARANCE_NOTE not in classified.risk_reasons
    ):
        return classified.model_copy(update={
            "risk_reasons": [*classified.risk_reasons, SIGNATURE_APPEARANCE_NOTE],
        })
    return classified


def _classify_change(change: DiffChange) -> DiffChange:
    if change.change_type is ChangeType.MOVED:
        # Move detection has already classified the actual edits within the block.
        return change.model_copy()

    if change.change_type is ChangeType.PAGE_ADDED:
        page_desc = f" trang {change.page_modified}" if change.page_modified is not None else ""
        return change.model_copy(
            update={
                "risk_level": RiskLevel.CRITICAL,
                "risk_codes": ["PAGE_ADDED"],
                "risk_reasons": [f"Thêm mới toàn bộ{page_desc} trong tài liệu đối chiếu."],
            }
        )

    if change.change_type is ChangeType.PAGE_REMOVED:
        page_desc = f" trang {change.page_original}" if change.page_original is not None else ""
        return change.model_copy(
            update={
                "risk_level": RiskLevel.CRITICAL,
                "risk_codes": ["PAGE_REMOVED"],
                "risk_reasons": [f"Xóa toàn bộ{page_desc} so với tài liệu gốc."],
            }
        )

    raw_ctx_before = unicodedata.normalize("NFC", change.context_before)
    raw_orig = unicodedata.normalize("NFC", change.original_text)
    raw_mod = unicodedata.normalize("NFC", change.modified_text)
    raw_ctx_after = unicodedata.normalize("NFC", change.context_after)

    raw_before_window = _join_window_padded(raw_ctx_before, raw_orig, raw_ctx_after, raw_mod)
    raw_after_window = _join_window_padded(raw_ctx_before, raw_mod, raw_ctx_after, raw_orig)

    ctx_before = raw_ctx_before.lower()
    orig = raw_orig.lower()
    mod = raw_mod.lower()
    ctx_after = raw_ctx_after.lower()

    before_window = _join_window_padded(ctx_before, orig, ctx_after, mod)
    after_window = _join_window_padded(ctx_before, mod, ctx_after, orig)

    orig_start = len(ctx_before)
    orig_end = orig_start + len(orig)
    mod_start = len(ctx_before)
    mod_end = mod_start + len(mod)

    before_numbers = _extract_numbers(before_window)
    after_numbers = _extract_numbers(after_window)

    if _is_formatting_only(
        orig,
        mod,
        before_window,
        after_window,
        before_numbers,
        after_numbers,
        raw_orig=raw_orig,
        raw_mod=raw_mod,
    ):
        return change.model_copy(
            update={
                "risk_level": RiskLevel.LOW,
                "risk_codes": ["FORMATTING_OR_WHITESPACE"],
                "risk_reasons": ["Thay đổi định dạng khoảng trắng, xuống dòng hoặc dấu câu không làm đổi nội dung."],
            }
        )

    findings: list[tuple[RiskLevel, str, str]] = []

    # --- CRITICAL rules ---
    removed_roles, added_roles = _detect_party_role_swap(
        raw_before_window, raw_after_window, before_window, after_window, orig, mod
    )
    if removed_roles or added_roles:
        if removed_roles and added_roles:
            before_preview = ", ".join(f'"{r}"' for r in removed_roles[:3])
            after_preview = ", ".join(f'"{a}"' for a in added_roles[:3])
            role_reason = (
                f"Thay đổi chủ thể/vai trò hợp đồng ({before_preview} → {after_preview}), "
                "có thể đảo ngược bên chịu nghĩa vụ hoặc hưởng quyền."
            )
        else:
            changed_preview = ", ".join(f'"{r}"' for r in (removed_roles or added_roles)[:3])
            role_reason = (
                f"Thay đổi chủ thể/vai trò hợp đồng ({changed_preview}), "
                "có thể làm thay đổi phạm vi bên chịu nghĩa vụ hoặc hưởng quyền."
            )
        findings.append((RiskLevel.CRITICAL, "PARTY_ROLE_SWAP", role_reason))

    negation_terms = _detect_negation_flip(before_window, after_window, orig=orig, mod=mod)
    if negation_terms:
        terms_preview = ", ".join(f'"{t}"' for t in negation_terms[:4])
        findings.append(
            (
                RiskLevel.CRITICAL,
                "NEGATION_FLIP",
                f"Đảo nghĩa phủ định/miễn trừ ({terms_preview}) có thể làm thay đổi hoàn toàn nghĩa vụ hợp đồng.",
            )
        )

    bank_terms = _detect_bank_or_identity_change(before_window, after_window)
    if bank_terms:
        ctx_preview = ", ".join(f'"{t}"' for t in bank_terms[:3])
        findings.append(
            (
                RiskLevel.CRITICAL,
                "PARTY_OR_BANK_CHANGED",
                f"Thay đổi thông tin định danh/ngân hàng/mã số thuế trong ngữ cảnh {ctx_preview}.",
            )
        )

    financial_changed = _detect_financial_or_percent_change(
        before_window,
        after_window,
        before_numbers,
        after_numbers,
        orig_start=orig_start,
        orig_end=orig_end,
        mod_start=mod_start,
        mod_end=mod_end,
    )
    if financial_changed:
        findings.append(
            (
                RiskLevel.CRITICAL,
                "FINANCIAL_OR_PERCENT_CHANGED",
                "Thay đổi số tiền, tỷ lệ phần trăm, đơn vị tiền tệ hoặc con số trong điều khoản tài chính/phạt.",
            )
        )

    # --- HIGH rules ---
    if not financial_changed and not bank_terms:
        if _detect_number_or_date_change(before_window, after_window, before_numbers, after_numbers):
            findings.append(
                (
                    RiskLevel.HIGH,
                    "NUMBER_OR_DATE_CHANGED",
                    "Thay đổi chữ số, ngày tháng hoặc thời hạn thực hiện hợp đồng.",
                )
            )

    legal_hits = _detect_legal_clause_change(
        before_window, after_window, orig_start, orig_end, mod_start, mod_end
    )
    if legal_hits:
        kw_preview = ", ".join(f'"{kw}"' for _, kw in legal_hits[:4])
        cat_preview = ", ".join(dict.fromkeys(cat for cat, _ in legal_hits[:3]))
        findings.append(
            (
                RiskLevel.HIGH,
                "LEGAL_CLAUSE_MODIFIED",
                f"Chỉnh sửa chạm tới từ khóa pháp lý nhạy cảm ({kw_preview} — {cat_preview}).",
            )
        )

    if _is_substantial_clause_change(change):
        findings.append(
            (
                RiskLevel.HIGH,
                "SUBSTANTIAL_CLAUSE_CHANGE",
                "Thêm, xóa hoặc sửa đổi đoạn điều khoản lớn (>= 40 ký tự hoặc nguyên câu).",
            )
        )

    # --- MEDIUM fallback ---
    if not findings:
        findings.append(
            (
                RiskLevel.MEDIUM,
                "TEXT_CONTENT_CHANGED",
                "Thay đổi từ ngữ, chữ cái hoặc viết hoa/thường trong nội dung văn bản.",
            )
        )

    findings.sort(key=lambda item: RISK_SEVERITY_ORDER[item[0]], reverse=True)
    highest_level = findings[0][0]
    risk_codes = [code for _, code, _ in findings]
    risk_reasons = [reason for _, _, reason in findings]

    return change.model_copy(
        update={
            "risk_level": highest_level,
            "risk_codes": risk_codes,
            "risk_reasons": risk_reasons,
        }
    )


def analyze_changes(changes: Sequence[DiffChange]) -> list[DiffChange]:
    """Classify all DiffChange entries and return a new list of annotated changes."""
    return [classify_change(change) for change in changes]


def summarize_risks(
    changes: Sequence[DiffChange | PageGroup],
    anomalies: Sequence[HiddenTextAnomaly] = (),
) -> RiskSummary:
    """Aggregate the severity of each supplied item and count anomalies separately."""
    counts = Counter(change.risk_level for change in changes)
    return RiskSummary(
        critical=counts[RiskLevel.CRITICAL],
        high=counts[RiskLevel.HIGH],
        medium=counts[RiskLevel.MEDIUM],
        low=counts[RiskLevel.LOW],
        anomaly_count=len(anomalies),
        total_changes=len(changes),
    )


def _extract_visual_diff_pages(visual_pages: Sequence[VisualPageResult]) -> list[int]:
    pages: set[int] = set()
    for vp in visual_pages:
        if vp.has_visual_diff or vp.pixel_exact_match is False:
            page_num = vp.page_modified if vp.page_modified is not None else vp.page_original
            if page_num is not None:
                pages.add(page_num)
    return sorted(pages)


def compute_verdict(
    changes: Sequence[DiffChange | PageGroup],
    anomalies: Sequence[HiddenTextAnomaly],
    similarity: SimilarityMetrics,
    original_page_count: int = 1,
    modified_page_count: int = 1,
    visual_pages: Sequence[VisualPageResult] = (),
    ocr_used_pages: Sequence[str] = (),
    *,
    checks: ComparisonChecks | None = None,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
    font_drift_paginated: bool = False,
    ocr_lost_links: Sequence[str] | None = None,
    has_whitespace_changes: bool = False,
) -> tuple[Verdict, str, str]:
    """Compute the verdict, accounting for any whitespace excluded from the supplied items."""
    counts = summarize_risks(changes, anomalies)
    critical_changes, high_changes = counts.critical, counts.high
    medium_changes, low_changes = counts.medium, counts.low
    strict_exact_match = similarity.strict_exact_match and not has_whitespace_changes

    critical_anomalies = sum(1 for a in anomalies if a.risk_level is RiskLevel.CRITICAL)
    high_anomalies = sum(1 for a in anomalies if a.risk_level is RiskLevel.HIGH)

    checks = checks or ComparisonChecks()
    is_docx_text_only = comparison_mode == "docx_vs_pdf"
    is_font_drift = comparison_mode == "docx_via_pdf" and font_drift_paginated
    visual_applicable = (not is_docx_text_only) and checks.visual_diff_applicable

    page_count_mismatch = (
        (not is_docx_text_only)
        and (not is_font_drift)
        and (original_page_count != modified_page_count)
    )
    visual_diff_pages = _extract_visual_diff_pages(visual_pages) if visual_applicable else []
    has_visual_diff = visual_applicable and (
        bool(visual_diff_pages) or checks.visual_exact_match is False
    )
    size_mismatch = visual_applicable and (
        checks.page_sizes_match is False or any(vp.size_mismatch for vp in visual_pages)
    )
    has_ocr = bool(ocr_used_pages) or checks.ocr_required
    ocr_lost_link_items = list(ocr_lost_links) if ocr_lost_links else []
    ocr_lost_link_set = set(ocr_lost_link_items)
    digital_link_changes = [item for item in checks.link_changes if item not in ocr_lost_link_set]

    verification_notes: list[str] = []
    if visual_applicable:
        if checks.visual_status == "disabled":
            verification_notes.append("so sánh hình ảnh đã tắt")
        elif not is_font_drift and (
            checks.visual_status != "completed" or checks.visual_exact_match is None
        ):
            verification_notes.append("chưa hoàn tất xác minh hình ảnh")
    if checks.extraction_incomplete:
        verification_notes.append("chưa hoàn tất kiểm tra trích xuất văn bản")
    if checks.diff_incomplete:
        verification_notes.append("đối chiếu văn bản bị giới hạn bởi ngân sách xử lý")
    if checks.hidden_text_incomplete:
        verification_notes.append("chưa hoàn tất kiểm tra văn bản ẩn")
    if visual_applicable and checks.png_budget_exhausted:
        verification_notes.append("ảnh PNG vượt ngân sách của báo cáo")
    if not checks.link_inspection_complete:
        verification_notes.append("chưa hoàn tất kiểm tra liên kết PDF")
    if ocr_lost_link_items:
        verification_notes.append(
            f"mất {len(ocr_lost_link_items)} liên kết PDF trên trang scan OCR "
            "(có thể do in ra ký rồi scan lại — vui lòng kiểm tra thủ công)"
        )
    if checks.unverified_interactive_content:
        verification_notes.append(
            "có nội dung tương tác chưa xác minh"
            if comparison_mode != "pdf_vs_pdf"
            else "có nội dung tương tác PDF chưa xác minh"
        )
    if not checks.ocr_complete:
        verification_notes.append("chưa xác nhận hoàn tất OCR trên các trang cần nhận dạng")
    if visual_applicable:
        if size_mismatch:
            verification_notes.append("khác kích thước trang")
        elif not is_font_drift and checks.page_sizes_match is None:
            verification_notes.append("chưa xác minh kích thước của mọi cặp trang")

    # 1. HIGH_RISK_ALERT
    if (
        critical_changes > 0
        or high_changes > 0
        or critical_anomalies > 0
        or high_anomalies > 0
        or page_count_mismatch
        or digital_link_changes
    ):
        verdict = Verdict.HIGH_RISK_ALERT
        parts: list[str] = []
        if critical_changes:
            parts.append(f"{critical_changes} thay đổi mức Nghiêm trọng")
        if high_changes:
            parts.append(f"{high_changes} thay đổi mức Cao")
        if critical_anomalies or high_anomalies:
            parts.append(f"{critical_anomalies + high_anomalies} dấu hiệu văn bản ẩn/đánh lừa rủi ro cao")
        if page_count_mismatch:
            parts.append(f"lệch số trang ({original_page_count} → {modified_page_count} trang)")
        if digital_link_changes:
            parts.append(
                f"thay đổi đích, vị trí hoặc hành động liên kết PDF ({len(digital_link_changes)} cặp trang)"
            )
        detail = ", ".join(parts)
        summary = f"Phát hiện {detail} — cần kiểm tra kỹ pháp lý trước khi ký kết hoặc chấp nhận."
        if is_font_drift:
            summary += (
                f" Số trang khác nhau khi dựng Word→PDF ({original_page_count} → {modified_page_count} trang, "
                "có thể do khác bộ font giữa hai máy), văn bản đã được đối chiếu toàn luồng."
            )
        if verification_notes:
            summary += f" Lưu ý kiểm tra: {', '.join(verification_notes)}."
        return verdict, verdict.label, summary

    # 2a. REVIEW_REQUIRED — Tier 2 (docx_vs_pdf): never grant SAFE_EXACT_MATCH
    if is_docx_text_only:
        verdict = Verdict.REVIEW_REQUIRED
        if (
            similarity.normalized_exact_match
            and medium_changes == 0
            and not anomalies
            and not verification_notes
        ):
            if strict_exact_match and not changes:
                summary = (
                    "Nội dung văn bản khớp 100%, nhưng bản gốc là Word (.docx) ở chế độ đối chiếu văn bản "
                    "nên chưa có đối chiếu pixel hình ảnh/chữ ký — vui lòng xem nhanh ảnh PDF trả về "
                    "để kiểm tra trực quan chữ ký, con dấu và bố cục."
                )
            else:
                summary = (
                    "Nội dung văn bản chuẩn hóa khớp 100% (chỉ khác xuống dòng/khoảng trắng khi xuất PDF), "
                    "nhưng bản gốc là Word (.docx) nên chưa có đối chiếu pixel hình ảnh/chữ ký — "
                    "vui lòng xem nhanh ảnh PDF trả về để kiểm tra trực quan chữ ký, con dấu và bố cục."
                )
            if has_ocr:
                summary += " Cần đối chiếu thủ công các trang sử dụng OCR."
            return verdict, verdict.label, summary

        reasons = [
            "bản gốc là Word (.docx) chưa có đối chiếu pixel hình ảnh/chữ ký",
            *verification_notes,
        ]
        if medium_changes or low_changes:
            change_parts: list[str] = []
            if medium_changes:
                change_parts.append(f"{medium_changes} mức Trung bình")
            if low_changes:
                change_parts.append(f"{low_changes} mức Thấp")
            reasons.append(f"{len(changes)} thay đổi văn bản ({', '.join(change_parts)})")
        if len(anomalies) > 0:
            reasons.append(f"{len(anomalies)} dấu hiệu văn bản ẩn/bất thường mức Trung bình/Thấp")
        if not similarity.normalized_exact_match and len(changes) == 0:
            reasons.append(
                f"độ tương đồng chuẩn hóa đạt {similarity.normalized_similarity:.2f}% (chưa khớp 100%)"
            )
        if has_ocr and checks.ocr_complete:
            reasons.append("có trang cần nhận dạng OCR nên cần đối chiếu thủ công")

        summary = f"Không phát hiện rủi ro nghiêm trọng, nhưng cần rà soát: {'; '.join(reasons)}."
        return verdict, verdict.label, summary

    # 2b. REVIEW_REQUIRED — Tier 1 (docx_via_pdf) Font Drift Guard
    if is_font_drift:
        verdict = Verdict.REVIEW_REQUIRED
        page_note = (
            f" ({original_page_count} → {modified_page_count} trang)"
            if original_page_count != modified_page_count
            else ""
        )
        base_summary = (
            f"Số trang khác nhau khi dựng Word→PDF{page_note} (có thể do khác bộ font giữa hai máy), "
            "nhưng nội dung văn bản đã được đối chiếu toàn luồng; vui lòng kiểm tra trực quan."
        )
        extra_reasons = list(verification_notes)
        if medium_changes or low_changes:
            change_parts = []
            if medium_changes:
                change_parts.append(f"{medium_changes} mức Trung bình")
            if low_changes:
                change_parts.append(f"{low_changes} mức Thấp")
            extra_reasons.append(f"{len(changes)} thay đổi văn bản ({', '.join(change_parts)})")
        if len(anomalies) > 0:
            extra_reasons.append(f"{len(anomalies)} dấu hiệu văn bản ẩn mức Trung bình/Thấp")
        if not similarity.normalized_exact_match and len(changes) == 0:
            extra_reasons.append(
                f"độ tương đồng chuẩn hóa đạt {similarity.normalized_similarity:.2f}%"
            )
        if has_ocr and checks.ocr_complete:
            extra_reasons.append("có trang cần nhận dạng OCR nên cần đối chiếu thủ công")
        if extra_reasons:
            base_summary += f" Lưu ý thêm: {'; '.join(extra_reasons)}."
        return verdict, verdict.label, base_summary

    # 2c. REVIEW_REQUIRED (pdf_vs_pdf and standard docx_via_pdf)
    if (
        len(changes) > 0
        or len(anomalies) > 0
        or not strict_exact_match
        or not similarity.normalized_exact_match
        or has_visual_diff
        or has_ocr
        or verification_notes
    ):
        verdict = Verdict.REVIEW_REQUIRED

        # Exact text match + visual diff: always prioritize signature/stamp guidance
        if (
            (strict_exact_match or similarity.strict_similarity == 100.0)
            and not has_whitespace_changes
            and not changes
            and visual_diff_pages
        ):
            pages_label = ", ".join(str(p) for p in visual_diff_pages)
            summary = (
                f"Nội dung văn bản khớp 100%, nhưng phát hiện thay đổi hình ảnh ở trang {pages_label} "
                "— vui lòng kiểm tra trực quan để xác nhận đây là chữ ký/con dấu hợp lệ "
                "và không phải ảnh chèn sửa điều khoản."
            )
            if has_ocr:
                summary += " Cần đối chiếu thủ công các trang sử dụng OCR."
            extra_notes = list(verification_notes)
            if not similarity.normalized_exact_match:
                extra_notes.append("kết quả đối chiếu văn bản chuẩn hóa chưa khớp")
            if len(anomalies) > 0:
                extra_notes.append(f"{len(anomalies)} dấu hiệu văn bản ẩn mức Trung bình/Thấp")
            if extra_notes:
                summary += f" Lưu ý kiểm tra thêm: {'; '.join(extra_notes)}."
            return verdict, verdict.label, summary

        reasons = verification_notes
        if medium_changes or low_changes:
            change_parts = []
            if medium_changes:
                change_parts.append(f"{medium_changes} mức Trung bình")
            if low_changes:
                change_parts.append(f"{low_changes} mức Thấp")
            reasons.append(f"{len(changes)} thay đổi văn bản ({', '.join(change_parts)})")
        if len(anomalies) > 0:
            reasons.append(f"{len(anomalies)} dấu hiệu văn bản ẩn mức Trung bình/Thấp")
        if has_whitespace_changes and not changes:
            reasons.append("có khác biệt khoảng trắng trong đối chiếu chặt chẽ")
        elif not strict_exact_match and not changes:
            reasons.append(
                f"độ tương đồng chặt chẽ đạt {similarity.strict_similarity:.2f}% (chưa khớp tuyệt đối 100%)"
            )
        if strict_exact_match and not similarity.normalized_exact_match:
            reasons.append("kết quả đối chiếu văn bản chuẩn hóa chưa khớp")
        if has_visual_diff:
            pages_label = ", ".join(str(p) for p in visual_diff_pages) if visual_diff_pages else "không xác định"
            reasons.append(f"khác biệt hình ảnh tại trang {pages_label}")
        if has_ocr and checks.ocr_complete:
            reasons.append("có trang cần nhận dạng OCR nên cần đối chiếu thủ công")

        summary = f"Không phát hiện rủi ro nghiêm trọng, nhưng cần rà soát: {'; '.join(reasons)}."
        return verdict, verdict.label, summary

    # 3. SAFE_EXACT_MATCH
    verdict = Verdict.SAFE_EXACT_MATCH
    summary = (
        "Văn bản, kích thước trang và từng pixel của ảnh trang tại độ phân giải kiểm tra khớp 100%. "
        "Không phát hiện thay đổi hay văn bản ẩn."
    )
    return verdict, verdict.label, summary


def analyze_risks(
    changes: Sequence[DiffChange],
    anomalies: Sequence[HiddenTextAnomaly],
    similarity: SimilarityMetrics,
    original_page_count: int = 1,
    modified_page_count: int = 1,
    visual_pages: Sequence[VisualPageResult] = (),
    ocr_used_pages: Sequence[str] = (),
    *,
    checks: ComparisonChecks | None = None,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
    font_drift_paginated: bool = False,
    ocr_lost_links: Sequence[str] | None = None,
) -> tuple[list[DiffChange], RiskSummary, Verdict, str, str]:
    """Run full risk classification, risk summary aggregation, and verdict synthesis."""
    classified_changes = analyze_changes(changes)
    risk_summary = summarize_risks(classified_changes, anomalies)
    verdict, verdict_label, verdict_summary = compute_verdict(
        changes=classified_changes,
        anomalies=anomalies,
        similarity=similarity,
        original_page_count=original_page_count,
        modified_page_count=modified_page_count,
        visual_pages=visual_pages,
        ocr_used_pages=ocr_used_pages,
        checks=checks,
        comparison_mode=comparison_mode,
        font_drift_paginated=font_drift_paginated,
        ocr_lost_links=ocr_lost_links,
    )
    return classified_changes, risk_summary, verdict, verdict_label, verdict_summary


__all__ = [
    "RISK_SEVERITY_ORDER",
    "analyze_changes",
    "analyze_risks",
    "classify_change",
    "compute_verdict",
    "summarize_risks",
]
