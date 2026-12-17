"""Locate and strictly validate signature appearance lines before comparing document content."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from itertools import pairwise

from pdf_checker.models import ChangeType, DiffChange, ExtractedDocument
from pdf_checker.risk_analyzer import classify_change

MAX_SIGNATURE_LINES = 40
MAX_SIGNATURE_LINE_CHARS = 140
MAX_SIGNATURE_TOTAL_CHARS = 1200

_OID_ID_VALUE = r"(?:(?:mst|cccd|cmnd|hc|passport|id)\s*:\s*)?[A-Z0-9][A-Z0-9-]{3,23}"

# Strict full-line patterns for signature metadata fields.
_SIGNER_LINE_RE = re.compile(
    r"^(?:digitally signed by|signed by|ký bởi|ký số bởi|người ký\s*:)\s*[:\-]?\s*[^\n]{2,110}$",
    re.IGNORECASE,
)
_FULL_OID_LINE_RE = re.compile(
    rf"^oid\.0\.9\.2342\.19200300\.100\.1\.1\s*=\s*{_OID_ID_VALUE}\s*,?\s*$",
    re.IGNORECASE,
)
_BARE_OID_LINE_RE = re.compile(
    r"^oid\.0\.9\.2342\.19200300\.100\.1\.1\s*=?\s*$",
    re.IGNORECASE,
)
_WRAPPED_OID_VALUE_LINE_RE = re.compile(
    rf"^=\s*{_OID_ID_VALUE}\s*,?\s*$",
    re.IGNORECASE,
)
_INLINE_OID_IN_DN_RE = re.compile(
    rf"(?:,\s*)?oid\.0\.9\.2342\.19200300\.100\.1\.1\s*=\s*{_OID_ID_VALUE}\b",
    re.IGNORECASE,
)
_OID_PREFIX_RE = re.compile(r"^oid\.0\.9\.2342\.19200300\.100\.1\.1\b", re.IGNORECASE)

_DN_LINE_STRICT_RE = re.compile(
    r"^dn\s*:\s*(?:[a-z0-9.]{1,36}\s*=\s*[^;=,]{1,100}(?:,\s*|$)){1,10}$",
    re.IGNORECASE,
)
_DATE_PREFIX_RE = re.compile(r"^(?:date|ngày ký|signing time)\s*:", re.IGNORECASE)
_DATE_LINE_STRICT_RE = re.compile(
    r"^(?:date|ngày ký|signing time)\s*:\s*([\d./:\-\s+TZ']{6,40})$",
    re.IGNORECASE,
)
_DATE_VALUE_CORE_RE = re.compile(
    r"(?:\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4})"
)
_TIME_ONLY_LINE_RE = re.compile(
    r"^\d{1,2}:\d{2}(?::\d{2})?(?:\s*[+-]\d{2}[:']?\d{2}'?|\s*Z)?$",
    re.IGNORECASE,
)
_REASON_LINE_RE = re.compile(r"^reason\s*:\s*[^\n]{1,110}$", re.IGNORECASE)
_LOCATION_LINE_RE = re.compile(r"^location\s*:\s*[^\n]{1,110}$", re.IGNORECASE)
_VERSION_LINE_RE = re.compile(
    r"^(?:foxit|adobe|acrobat)[^:\n]{0,40}version\s*:\s*[\d.\s]{0,20}$",
    re.IGNORECASE,
)
_BARE_VERSION_NUM_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")

_SIGNATURE_MARKERS = {"signer", "certificate", "dn"}

# Risk codes from risk_analyzer that MUST fail-closed if triggered inside a signature block.
_DISQUALIFYING_RISK_CODES = frozenset({
    "NEGATION_FLIP",
    "PARTY_ROLE_SWAP",
    "PARTY_OR_BANK_CHANGED",
    "FINANCIAL_OR_PERCENT_CHANGED",
    "LEGAL_CLAUSE_MODIFIED",
})

_FORBIDDEN_SIGNATURE_PHRASES: tuple[str, ...] = (
    # Financial / currency / pricing / penalty
    "vnđ",
    "vnd",
    "usd",
    "eur",
    "gbp",
    "triệu",
    "tỷ",
    "tỉ",
    "giảm giá",
    "chiết khấu",
    "phạt",
    "bồi thường",
    "miễn",
    "thanh toán",
    "chuyển khoản",
    "đặt cọc",
    "tạm ứng",
    "số tiền",
    "thành tiền",
    "tổng cộng",
    "lãi suất",
    "hóa đơn",
    "hoá đơn",
    # Banking / identity (outside validated OID=MST)
    "stk",
    "số tài khoản",
    "chủ tài khoản",
    "tài khoản",
    "số tk",
    "ngân hàng",
    "mã số thuế",
    "mst",
    "cccd",
    "cmnd",
    "iban",
    "swift",
    # Contractual / legal / negation / party role
    "hợp đồng",
    "điều khoản",
    "phụ lục",
    "vi phạm",
    "trách nhiệm",
    "không được",
    "không phải",
    "không chịu",
    "không hoàn lại",
    "vô hiệu",
    "bên a",
    "bên b",
    "bên mua",
    "bên bán",
    "bên cung cấp",
    "khách hàng",
    "payment",
    "penalty",
    "discount",
    "refund",
    "liability",
    "indemnify",
    "bank account",
    "account number",
    "routing number",
    "tax id",
    "tax code",
    "contract",
    "agreement",
    "clause",
    "waive",
    "exempt",
)


def _phrase_pattern(phrase: str) -> str:
    body = r"\s+".join(re.escape(part) for part in phrase.split())
    return rf"(?<!\w){body}(?!\w)"


_FORBIDDEN_SIGNATURE_CLAUSE_RE = re.compile(
    "|".join(
        [
            r"[%$€£¥₫]",
            *(
                _phrase_pattern(p)
                for p in sorted(set(_FORBIDDEN_SIGNATURE_PHRASES), key=len, reverse=True)
            ),
        ]
    ),
    re.IGNORECASE | re.UNICODE,
)

SignatureRange = tuple[int, int, int]


def _is_strict_date_line(line: str) -> bool:
    match = _DATE_LINE_STRICT_RE.match(line)
    return bool(match and _DATE_VALUE_CORE_RE.search(match.group(1)))


def _match_strict_marker(line: str, *, allow_wrapped_oid: bool = False) -> str | None:
    """Classify a single line strictly against anchored digital-signature metadata patterns."""
    if not line or len(line) > MAX_SIGNATURE_LINE_CHARS:
        return None
    if _SIGNER_LINE_RE.match(line):
        return "signer"
    if _FULL_OID_LINE_RE.match(line) or (allow_wrapped_oid and _BARE_OID_LINE_RE.match(line)):
        return "certificate"
    if _DN_LINE_STRICT_RE.match(line):
        return "dn"
    if _is_strict_date_line(line):
        return "date"
    if _REASON_LINE_RE.match(line):
        return "reason"
    if _LOCATION_LINE_RE.match(line):
        return "location"
    if allow_wrapped_oid and _VERSION_LINE_RE.match(line):
        return "version"
    return None


def _is_valid_signature_group(lines: list[str], *, from_widget: bool) -> bool:
    """Validate structure, genuine signature markers, and fail-closed risk screening."""
    non_empty = [unicodedata.normalize("NFC", ln.strip()) for ln in lines if ln.strip()]
    if not non_empty or len(non_empty) > MAX_SIGNATURE_LINES:
        return False

    total_chars = 0
    markers: set[str] = set()
    bare_oid_slots = 0
    has_version_header = False

    for ln in non_empty:
        if len(ln) > MAX_SIGNATURE_LINE_CHARS:
            return False
        total_chars += len(ln)
        if total_chars > MAX_SIGNATURE_TOTAL_CHARS:
            return False

        # Reject malformed Date: or OID... lines (e.g., payload appended after prefix).
        if _DATE_PREFIX_RE.match(ln) and not _is_strict_date_line(ln):
            return False
        if _OID_PREFIX_RE.match(ln):
            if _FULL_OID_LINE_RE.match(ln):
                markers.add("certificate")
                continue
            if from_widget and _BARE_OID_LINE_RE.match(ln):
                markers.add("certificate")
                bare_oid_slots += 1
                continue
            return False

        marker = _match_strict_marker(ln, allow_wrapped_oid=from_widget)
        if marker is not None:
            markers.add(marker)
            if marker == "version":
                has_version_header = True

    if len(markers) < 2 or not (markers & _SIGNATURE_MARKERS):
        return False

    # Build sanitized text by stripping ONLY strictly validated non-clause metadata fields
    # (certificate OID=MST, timestamps, reader version) before fail-closed risk screening.
    screened_lines: list[str] = []
    remaining_wrapped_oid = bare_oid_slots
    for ln in non_empty:
        if _is_strict_date_line(ln) or _FULL_OID_LINE_RE.match(ln):
            continue
        if from_widget and _BARE_OID_LINE_RE.match(ln):
            continue
        if from_widget and remaining_wrapped_oid > 0 and _WRAPPED_OID_VALUE_LINE_RE.match(ln):
            remaining_wrapped_oid -= 1
            continue
        if from_widget and _TIME_ONLY_LINE_RE.match(ln):
            continue
        if from_widget and (_VERSION_LINE_RE.match(ln) or (has_version_header and _BARE_VERSION_NUM_RE.match(ln))):
            continue
        if _DN_LINE_STRICT_RE.match(ln):
            cleaned_dn = _INLINE_OID_IN_DN_RE.sub("", ln).strip()
            if cleaned_dn:
                screened_lines.append(cleaned_dn)
            continue
        screened_lines.append(ln)

    if not screened_lines:
        return True

    screened_text = "\n".join(screened_lines)
    if _FORBIDDEN_SIGNATURE_CLAUSE_RE.search(screened_text):
        return False

    probe = DiffChange(
        id="sig-probe",
        page_original=None,
        page_modified=1,
        change_type=ChangeType.INSERT,
        original_text="",
        modified_text=screened_text,
        context_before="",
        context_after="",
        char_offset_original=0,
        char_offset_modified=0,
        deleted_chars=0,
        inserted_chars=len(screened_text),
    )
    classified = classify_change(probe)
    if _DISQUALIFYING_RISK_CODES.intersection(classified.risk_codes):
        return False

    return True


def _cluster_signature_lines(text: str) -> dict[int, int]:
    """Require adjacent strict-format signature lines with >= 2 distinct markers and fail-closed safety."""
    labels: dict[int, int] = {}
    raw_lines = text.split("\n")
    start = 0
    markers: set[str] = set()
    for index, line in enumerate([*raw_lines, ""]):
        stripped = unicodedata.normalize("NFC", line.strip())
        marker = _match_strict_marker(stripped, allow_wrapped_oid=False)
        if marker is None or marker == "signer":
            if (
                len(markers) >= 2
                and (markers & _SIGNATURE_MARKERS)
                and _is_valid_signature_group(raw_lines[start:index], from_widget=False)
            ):
                labels.update(dict.fromkeys(range(start, index), start))
            markers.clear()
            start = index if marker else index + 1
        if marker:
            markers.add(marker)
    return labels


def added_signature_lines(
    original: ExtractedDocument, modified: ExtractedDocument,
) -> list[dict[int, int]]:
    """Keep lines that have validated signature evidence and are surplus to the source text."""
    if modified.source_format != "pdf" or not modified.link_inspection_complete:
        return [{} for _ in modified.pages]

    from_widget = modified.has_signature_fields
    labels = [
        page.signature_lines if from_widget else _cluster_signature_lines(page.raw_text)
        for page in modified.pages
    ]
    if not any(labels):
        return labels

    # Keep any matching source lines that are not already represented in the
    # target body. An overlapping widget must not hide an unchanged clause.
    source_lines = Counter(
        line.strip() for page in original.pages for line in page.raw_text.split("\n")
    )
    inserted: list[dict[int, int]] = []
    page_lines = [page.raw_text.split("\n") for page in modified.pages]
    for lines, groups in zip(page_lines, labels, strict=True):
        source_lines.subtract(line.strip() for i, line in enumerate(lines) if i not in groups)
    for lines, groups in zip(page_lines, labels, strict=True):
        added: dict[int, int] = {}
        for index, group in groups.items():
            line = lines[index].strip()
            if source_lines[line] <= 0:
                added[index] = group
            source_lines[line] -= 1
        if added:
            grouped_indices: dict[int, list[int]] = {}
            for index, group in sorted(added.items()):
                grouped_indices.setdefault(group, []).append(index)
            validated: dict[int, int] = {}
            for group, indices in grouped_indices.items():
                if _is_valid_signature_group([lines[i] for i in indices], from_widget=from_widget):
                    for i in indices:
                        validated[i] = group
            added = validated
        inserted.append(added)
    return inserted


def signature_ranges(text: str, groups: dict[int, int]) -> list[SignatureRange]:
    """Convert labeled lines to ordered half-open character ranges per signature."""
    if not groups:
        return []
    offsets = [0]
    for line in text.split("\n"):
        offsets.append(offsets[-1] + len(line) + 1)
    ranges: list[SignatureRange] = []
    for index, group in sorted(groups.items()):
        start, end = offsets[index], min(offsets[index + 1], len(text))
        if ranges and ranges[-1][1] == start and ranges[-1][2] == group:
            ranges[-1] = (ranges[-1][0], end, group)
        else:
            ranges.append((start, end, group))
    # At end of page the line break before the trailing block belongs to it.
    if ranges[-1][1] == len(text):
        first = len(ranges) - 1
        while first and ranges[first - 1][1] == ranges[first][0]:
            first -= 1
        start, end, group = ranges[first]
        if start:
            ranges[first] = (start - 1, end, group)
    return ranges


def signature_body(text: str, ranges: list[SignatureRange]) -> tuple[str, list[tuple[int, int]]]:
    """Remove the ranges and keep the remaining offsets in the full text."""
    edges = [(0, 0), *((start, end) for start, end, _ in ranges), (len(text), len(text))]
    body_spans = [(end, start) for (_, end), (start, _) in pairwise(edges)]
    return "".join(text[start:end] for start, end in body_spans), body_spans
