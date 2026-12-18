"""Index clause headings in the same text coordinates as the diff."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass

from pdf_checker.models import ChangeType, DiffChange, WorkBudget
from pdf_checker.security import MAX_TOTAL_CHARS

_MAX_HEADINGS = 50_000
_MAX_HEADING_LINE_CHARS = 512
_ARTICLE = re.compile(
    r"((?:điều|article) [0-9]{1,3}(?:\.[0-9]{1,3}){0,6}\.?)(?=$|[ :–—-])",
    re.IGNORECASE,
)
_NUMBERED = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,3}){1,6})(\.?)(?=$|[ :–—-])")
_APPENDIX = re.compile(r"(phụ lục|appendix|annex|schedule)(?=$|[ :–—-])", re.IGNORECASE)
_APPENDIX_ID = re.compile(r"[A-Z][0-9]{0,3}|[IVXLCDM]{2,8}|[0-9]{1,3}[A-Za-z]?")
_CURRENCY = re.compile(r"^(?:VND|VNĐ|USD|EUR|GBP|đồng)\b|^[$%€£₫]", re.IGNORECASE)
_PAGE_LABEL = re.compile(r"^(?:page|trang)\s+[0-9]", re.IGNORECASE)


def _has_leader(line: str) -> bool:
    before_number = line.rstrip("0123456789")
    return len(before_number) < len(line) and before_number.rstrip().endswith(("...", "…"))


def _title_parts(mark: str, rest: str) -> tuple[str, str] | None:
    rest = rest.lstrip()
    title = rest.lstrip(":–—- ")
    if title and (
        title.endswith((".", "?", "!", ";"))
        or (not mark.endswith(".") and rest == title
            and (len(title) > 90 or not title[0].isupper()))
    ):
        return None
    return mark, title


def _heading_parts(line: str) -> tuple[str, str] | None:
    if _has_leader(line):
        return None
    if match := _ARTICLE.match(line):
        return _title_parts(match[1], line[match.end():])
    if match := _APPENDIX.match(line):
        rest = line[match.end():].lstrip()
        identifier = re.match(r"[^ .:–—-]+", rest)
        if identifier and _APPENDIX_ID.fullmatch(identifier[0]):
            end = len(line) - len(rest) + identifier.end()
            if line[end:end + 1] == ".":
                end += 1
            return _title_parts(line[:end], line[end:])
        return _title_parts(match[1], rest)
    if match := _NUMBERED.match(line):
        parts = match[1].split(".")
        title = line[match.end():].lstrip(" :–—-")
        # Grouped thousands, short numeric dates, and decimal amounts can resemble clause numbers.
        if (
            all(len(part) == 3 for part in parts[1:])
            or (len(parts) == 3 and all(len(part) == 2 for part in parts)
                and 1 <= int(parts[0]) <= 31 and 1 <= int(parts[1]) <= 12)
            or (len(parts) == 2 and not match[2])
            or _CURRENCY.match(title)
        ):
            return None
        return _title_parts(match[0], line[match.end():])
    return None


def _format_heading(mark: str, title: str) -> str:
    heading = f"{mark} {title}" if title else mark
    if len(heading) <= 90:
        return heading
    prefix = heading[:89].rpartition(" ")[0] or heading[:89]
    return prefix + "…"


@dataclass(slots=True)
class _Heading:
    page: int | None
    offset: int
    end: int
    mark: str
    label: str


class ClauseLocator:
    """Find the closest preceding heading, carrying it across page boundaries."""

    def __init__(
        self, pages: Iterable[tuple[int | None, str]], *, page_starts: Iterable[tuple[int, int]] = (),
    ) -> None:
        self._pages: dict[int | None, tuple[int, _Heading | None, list[_Heading]]] = {}
        self._page_starts = list(page_starts)
        budget = WorkBudget(MAX_TOTAL_CHARS)
        headings_left = _MAX_HEADINGS
        previous = None
        for page_num, text in pages:
            headings: list[_Heading] = []
            inherited = previous
            offset = 0
            pending_mark = None
            while offset < len(text) and headings_left:
                limit = min(len(text), offset + budget.remaining)
                newline = text.find("\n", offset, limit)
                end = limit if newline == -1 else newline
                if newline == -1 and limit < len(text):
                    break
                next_offset = end if newline == -1 else end + 1
                line_size = end - offset
                parse_size = line_size if line_size <= _MAX_HEADING_LINE_CHARS else 0
                # Count the line search and the separate normalization and heading checks.
                if not budget.consume(next_offset - offset + parse_size):
                    break
                line = " ".join(unicodedata.normalize("NFC", text[offset:end]).split()) if parse_size else ""
                parts = _heading_parts(line)
                if parts is not None:
                    mark, title = parts
                    previous = _Heading(
                        page_num, offset, end, mark.rstrip(".").casefold(), _format_heading(mark, title),
                    )
                    headings.append(previous)
                    headings_left -= 1
                    pending_mark = None if title else mark
                else:
                    if (
                        pending_mark and line.lstrip('“"‘\'(')[:1].isalpha()
                        and not _PAGE_LABEL.match(line) and not _ARTICLE.match(line)
                        and _title_parts(pending_mark, line)
                    ):
                        headings[-1].label = _format_heading(pending_mark, line)
                    pending_mark = None
                offset = next_offset
            last_scanned = offset - 1 if offset < len(text) else offset
            self._pages[page_num] = (last_scanned, inherited, headings)
            if offset < len(text) or not headings_left:
                break

    def heading_at(self, page_num: int | None, char_offset: int) -> str | None:
        heading = self._at(page_num, char_offset)
        return heading.label if heading is not None else None

    def _at(self, page_num: int | None, char_offset: int) -> _Heading | None:
        page = self._pages.get(page_num)
        if page is None:
            return None
        scanned, inherited, headings = page
        if not 0 <= char_offset <= scanned:
            return None
        index = bisect_right(headings, char_offset, key=lambda heading: heading.offset)
        return headings[index - 1] if index else inherited

    def _anchor(self, side: str, heading: _Heading) -> str:
        page, offset = heading.page, heading.offset
        if self._page_starts:
            index = bisect_right(self._page_starts, offset, key=lambda entry: entry[0]) - 1
            start, page = self._page_starts[index]
            offset -= start
        return f"{side}:{page if page is not None else 'stream'}:{offset}"


def _on_heading_line(heading: _Heading, page: int | None, offset: int) -> bool:
    return heading.page == page and heading.offset <= offset <= heading.end


def set_change_heading(
    change: DiffChange, original: ClauseLocator, modified: ClauseLocator, *, stream: bool = False,
) -> None:
    """Use the revised source for insertions and the original for other changes."""
    page_a = None if stream else change.page_original
    page_b = None if stream else change.page_modified
    offset_a, offset_b = change.char_offset_original, change.char_offset_modified
    before = original._at(page_a, offset_a)
    after = modified._at(page_b, offset_b)
    change.clause_heading = change.clause_anchor = None
    if (
        before and after and before.mark != after.mark
        and _on_heading_line(before, page_a, offset_a)
        and _on_heading_line(after, page_b, offset_b)
        # A one-sided edit spanning a line break can add or remove an entire heading.
        and (change.original_text or offset_b + len(change.modified_text) <= after.end)
        and (change.modified_text or offset_a + len(change.original_text) <= before.end)
    ):
        return
    if change.change_type in (ChangeType.INSERT, ChangeType.PAGE_ADDED):
        locator, side, heading = modified, "modified", after
    else:
        locator, side, heading = original, "original", before
    if heading is not None:
        change.clause_heading = heading.label
        change.clause_anchor = locator._anchor(side, heading)
