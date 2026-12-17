"""Find discrepancies between numeric and written amounts in extracted documents."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from .amount_words import parse_amount_words
from .hidden_text import (
    HIDDEN_PAGE_WORK_LIMIT,
    HIDDEN_TASK_WORK_LIMIT,
    MAX_ANOMALIES_PER_CATEGORY_PER_PAGE,
    sanitize_snippet,
)
from .models import (
    AmountLocationKind, AmountWordsMismatch, AnomalyType, DocumentSide,
    ExtractedDocument, ExtractedPage, HiddenTextAnomaly, RiskLevel, WorkBudget,
)

AMOUNT_PAGE_WORK_LIMIT = HIDDEN_PAGE_WORK_LIMIT
AMOUNT_TASK_WORK_LIMIT = HIDDEN_TASK_WORK_LIMIT
MAX_AMOUNT_ANOMALIES_DOCX = MAX_ANOMALIES_PER_CATEGORY_PER_PAGE

_MARKER_DISTANCE = 240
_MARKER_WIDTH = 64
_DIGITS_LIMIT = 64
_WORDS_LIMIT = 512
_HSPACE = r"[^\S\r\n\v\f\x1c-\x1e\x85\u2028\u2029]"
_MONEY = re.compile(
    rf"(?P<sign>(?:[+−–—-]|\bâm){_HSPACE}*)?"
    rf"(?P<digits>\d+(?:(?:[.,/'’]{_HSPACE}*|{_HSPACE}+(?:[.,/'’]{_HSPACE}*)?)\d+)*)"
    rf"(?P<unit>{_HSPACE}*(?:đồng|vnđ|vnd)(?!\w))?",
    re.IGNORECASE,
)
_INTEGER = re.compile(
    rf"[0-9]{{1,15}}|[0-9]{{1,3}}(?:(?:\.[0-9]{{3}}){{1,4}}|"
    rf"(?:,[0-9]{{3}}){{1,4}}|(?:{_HSPACE}+[0-9]{{3}}){{1,4}})"
)
_MARKER = re.compile(rf"(?:(?P<paren>\(){_HSPACE}*)?\bBằng{_HSPACE}+chữ{_HSPACE}*:", re.IGNORECASE)
_GAP = re.compile(r"[\s:;.,–—-]*")
_QUALIFIED_GAP = re.compile(
    rf"{_GAP.pattern}\((?:(?:đã|chưa|không){_HSPACE}+)?bao{_HSPACE}+gồm\b[^()\n]*\){_GAP.pattern}",
    re.IGNORECASE,
)
_BLANK_LINE = re.compile(rf"\n{_HSPACE}*\n")
_ALTERNATIVE = re.compile(r"\s*(?:[/+~&–—-]|\b(?:hoặc|hay|và|đến)\b)\s*", re.IGNORECASE)
_PUNCTUATION = ".,;:!?…"
_CURRENCY_END = re.compile(r"\bđồng(?:\s+chẵn)?$", re.IGNORECASE)
_CURRENCY_WRAP = re.compile(r"(?:chẵn|(?:\w+\s+)+xu)", re.IGNORECASE)
_NUMBER_LINE = re.compile(
    r"(?:(?:không|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười|mươi|mốt|tư|lăm|"
    r"trăm|linh|lẻ|nghìn|ngàn|triệu|tỷ|tỉ|đồng|chẵn|phẩy|xu)(?:\s+|$))+",
    re.IGNORECASE,
)
_CONTINUATION_START = re.compile(r"(?:trăm|mươi|linh|lẻ|nghìn|ngàn|triệu|tỷ|tỉ|đồng|chẵn|phẩy|xu)\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Pair:
    page_num: int
    offset: int
    digits_text: str
    words_text: str
    values: tuple[int, int]


def _written_amount(tail: str, *, parenthesized: bool) -> tuple[str, int, int] | None:
    """Read a complete phrase and return the offset after its closing delimiter."""
    if parenthesized:
        phrase, closing, _ = tail.partition(")")
        if not closing or _BLANK_LINE.search(phrase):
            return None
        end = len(phrase) + 1
    else:
        phrase = ""
        end = 0
        for line in tail.splitlines(keepends=True):
            following = line.strip()
            current = phrase.strip()
            if current:
                if not following or current[-1] in _PUNCTUATION:
                    break
                continuation = _CURRENCY_WRAP if _CURRENCY_END.search(current) else _NUMBER_LINE
                if not continuation.fullmatch(following.rstrip(_PUNCTUATION)):
                    if continuation is _NUMBER_LINE and _CONTINUATION_START.match(following):
                        return None
                    break
            elif not following and end:
                return None
            phrase += line
            end += len(line)
        phrase = phrase.rstrip("\n")
        end = len(phrase)
    amount = parse_amount_words(phrase)
    return (phrase.strip(), amount, end) if amount is not None else None


def _nearby_marker(text: str, start: int) -> re.Match[str] | None:
    marker = _MARKER.search(text, start, start + _MARKER_DISTANCE + _MARKER_WIDTH)
    if marker is None or marker.start() - start > _MARKER_DISTANCE:
        return None
    gap = text[start:marker.start()]
    if gap.count("\n") > 3 or _BLANK_LINE.search(gap):
        return None
    if _GAP.fullmatch(gap) or (
        _QUALIFIED_GAP.fullmatch(gap) and not any(m["unit"] for m in _MONEY.finditer(gap))
    ):
        return marker
    return None


def _normalize_page_text(raw_text: str) -> str:
    return unicodedata.normalize("NFC", raw_text.replace("\r\n", "\n").replace("\r", "\n"))


def _budget_warning(document: ExtractedDocument, page_num: int) -> str:
    if document.source_format == "docx":
        return "DOCX amount-words inspection incomplete (work budget exceeded)."
    return f"Page {page_num}: amount-words inspection incomplete (work budget exceeded)."


def _record_incomplete(
    document: ExtractedDocument,
    page: ExtractedPage | None,
    message: str,
) -> None:
    document.hidden_text_incomplete = True
    target = document.warnings if (document.source_format == "docx" or page is None) else page.warnings
    if message not in target:
        target.append(message)


def _charge_page_budget(
    budget: WorkBudget,
    work: int,
    document: ExtractedDocument,
    page: ExtractedPage,
) -> bool:
    if budget.consume(work):
        return True
    _record_incomplete(document, page, _budget_warning(document, page.page_num))
    return False


def _scan_mismatches(
    document: ExtractedDocument,
    *,
    task_budget: WorkBudget,
    cap_total: int | None = None,
) -> tuple[list[_Pair], bool]:
    page_counts: Counter[int] = Counter()
    findings: list[_Pair] = []
    incomplete = False
    next_window = _MARKER_DISTANCE + _MARKER_WIDTH + _WORDS_LIMIT + 1
    pages = document.pages

    for idx, page in enumerate(pages):
        if task_budget.incomplete:
            _record_incomplete(document, page, _budget_warning(document, page.page_num))
            incomplete = True
            break

        page_budget = WorkBudget(AMOUNT_PAGE_WORK_LIMIT, task_budget)
        if not _charge_page_budget(page_budget, 1 + len(page.raw_text), document, page):
            incomplete = True
            if task_budget.incomplete:
                break
            continue

        text = _normalize_page_text(page.raw_text)
        extended = text
        if document.source_format == "pdf" and idx + 1 < len(pages):
            next_page = pages[idx + 1]
            if next_page.page_num == page.page_num + 1:
                raw_tail = next_page.raw_text[: next_window * 4]
                if not _charge_page_budget(page_budget, len(raw_tail), document, page):
                    incomplete = True
                    if task_budget.incomplete:
                        break
                    continue
                next_text = _normalize_page_text(raw_tail)[:next_window]
                if next_text.strip():
                    separator = "" if text.endswith("\n") else "\n"
                    extended += separator + next_text

        previous_end = None
        stop_document = False
        for money in _MONEY.finditer(text):
            start, end = money.span()
            if not _charge_page_budget(page_budget, 1 + (end - start), document, page):
                incomplete = True
                stop_document = task_budget.incomplete
                break
            if money["unit"] is None:
                continue
            alternative = (
                previous_end is not None and start - previous_end <= _MARKER_DISTANCE
                and _ALTERNATIVE.fullmatch(text, previous_end, start)
                and not _BLANK_LINE.search(text, previous_end, start)
            )
            # Malformed and unpaired amounts still separate adjacent candidates.
            previous_end = end
            if alternative or money["sign"] or end - start > _DIGITS_LIMIT or not _INTEGER.fullmatch(money["digits"]):
                continue
            prev = start - 1
            while prev >= 0 and unicodedata.category(text[prev]) == "Cf":
                prev -= 1
            if prev >= 0:
                before = text[prev]
                if before.isalnum() or before == "_" or unicodedata.category(before) in {"Mn", "Mc", "Me"}:
                    continue

            marker_cost = 1 + min(_MARKER_DISTANCE + _MARKER_WIDTH, max(0, len(extended) - end))
            if not _charge_page_budget(page_budget, marker_cost, document, page):
                incomplete = True
                stop_document = task_budget.incomplete
                break
            marker = _nearby_marker(extended, end)
            if marker is None:
                continue
            words_start = marker.end()
            tail = extended[words_start:words_start + _WORDS_LIMIT + 1]
            if not _charge_page_budget(page_budget, 1 + len(tail), document, page):
                incomplete = True
                stop_document = task_budget.incomplete
                break
            written = _written_amount(tail, parenthesized=bool(marker["paren"]))
            if written is None:
                continue
            words_text, words_amount, words_end = written
            after_cost = 1 + min(_MARKER_DISTANCE + _MARKER_WIDTH, max(0, len(extended) - (words_start + words_end)))
            if not _charge_page_budget(page_budget, after_cost, document, page):
                incomplete = True
                stop_document = task_budget.incomplete
                break
            if _nearby_marker(extended, words_start + words_end) is not None:
                continue

            digits_amount = int(re.sub(r"[^0-9]", "", money["digits"]))
            if digits_amount != words_amount:
                if cap_total is not None and len(findings) >= cap_total:
                    _record_incomplete(
                        document,
                        None,
                        f"Đã đạt ngưỡng hiển thị tối đa {cap_total} mục cho Số tiền bằng số và bằng chữ không khớp.",
                    )
                    incomplete = True
                    stop_document = True
                    break
                if page_counts[page.page_num] >= MAX_ANOMALIES_PER_CATEGORY_PER_PAGE:
                    _record_incomplete(
                        document,
                        page,
                        f"Page {page.page_num}: amount-words inspection truncated at "
                        f"{MAX_ANOMALIES_PER_CATEGORY_PER_PAGE} anomalies.",
                    )
                    incomplete = True
                    break
                page_counts[page.page_num] += 1
                findings.append(_Pair(page.page_num, start, money[0], words_text, (digits_amount, words_amount)))

        if stop_document:
            break

    return findings, incomplete


def detect_amount_mismatches(
    document: ExtractedDocument,
    document_side: DocumentSide,
    *,
    converted_pdf: ExtractedDocument | None = None,
    _task_budget: WorkBudget | None = None,
) -> list[HiddenTextAnomaly]:
    """Check one document. For Word, use its rendered PDF only to locate XML findings."""
    task_budget = _task_budget or WorkBudget(AMOUNT_TASK_WORK_LIMIT)
    cap_total = MAX_AMOUNT_ANOMALIES_DOCX if document.source_format == "docx" else None
    raw_pairs, _ = _scan_mismatches(document, task_budget=task_budget, cap_total=cap_total)
    pairs = list({
        (pair.page_num, pair.offset, pair.values): pair for pair in raw_pairs
    }.values())
    pdf_locations: dict[tuple[int, int], int | None] = {}
    xml_counts = Counter()
    if pairs and document.source_format == "docx" and converted_pdf is not None:
        xml_counts.update(pair.values for pair in pairs)
        converted_pairs, converted_incomplete = _scan_mismatches(
            converted_pdf, task_budget=task_budget, cap_total=None,
        )
        if converted_incomplete:
            _record_incomplete(
                document,
                None,
                "DOCX converted-PDF amount-words localization incomplete; using document-level Word locations.",
            )
        else:
            for pair in converted_pairs:
                pdf_locations[pair.values] = None if pair.values in pdf_locations else pair.page_num

    results = []
    for pair in pairs:
        page_num: int | None = pair.page_num
        location: AmountLocationKind = "pdf"
        if document.source_format == "docx":
            rendered_page = pdf_locations.get(pair.values) if xml_counts[pair.values] == 1 else None
            page_num = rendered_page
            location = "converted_pdf" if rendered_page is not None else "word_text"
        digits_amount, words_amount = pair.values
        results.append(HiddenTextAnomaly(
            id=f"amount-{document_side}-{pair.page_num}-{pair.offset}",
            document_side=document_side,
            page_num=page_num,
            anomaly_type=AnomalyType.AMOUNT_WORDS_MISMATCH,
            risk_level=RiskLevel.CRITICAL,
            description="Số tiền bằng số và bằng chữ không khớp",
            snippet=sanitize_snippet(f"{pair.digits_text} (Bằng chữ: {pair.words_text})"),
            amount_words=AmountWordsMismatch(
                digits_text=pair.digits_text, digits_amount=digits_amount,
                words_text=pair.words_text, words_amount=words_amount, location_kind=location,
            ),
        ))
    return results
