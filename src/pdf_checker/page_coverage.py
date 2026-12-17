"""Evidence for pages and text blocks present on only one side of a diff."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeAlias

from pydantic import BaseModel, Field

from pdf_checker.models import (
    ChangeType, DiffChange, DocumentSide, ExtractedPage, PageAlignment, PageGroup,
    PageGroupMember, PageKind,
)
from pdf_checker.risk_analyzer import RISK_SEVERITY_ORDER

Opcode: TypeAlias = tuple[str, int, int, int, int]
_MIN_BLOCK_CHARS = 40
_SIGNATURE = re.compile(r"\b(?:digitally signed by|ký bởi)\b")
_APPENDIX_TITLE = re.compile(r"^phụ lục(?:$|\s*[:.\-–—]|\s+(?:\d+|[ivxlcdm]+|[a-z])\b)")
_TABLE_HEADER = re.compile(r"\b(?:stt|hạng mục|đơn vị|số lượng)\b")


class PageCoverage(BaseModel):
    """Ordered member IDs and locations, available before risk classification."""

    document_side: DocumentSide
    members: list[PageGroupMember] = Field(min_length=1)


def build_page_groups(
    coverage: Sequence[PageCoverage], changes: Sequence[DiffChange],
) -> list[PageGroup]:
    """Project coverage after its original changes have been classified."""
    severity = {change.id: change.risk_level for change in changes}
    return [
        PageGroup(
            id=f"page-group-{item.document_side}-{item.members[0].change_ids[0]}",
            document_side=item.document_side,
            risk_level=max(
                (severity[change_id] for member in item.members for change_id in member.change_ids),
                key=RISK_SEVERITY_ORDER.__getitem__,
            ),
            members=item.members,
        )
        for item in coverage
    ]


def _page_kind(text: str) -> PageKind | None:
    lines = [
        " ".join(line.split())
        for line in unicodedata.normalize("NFC", text).casefold().splitlines()
    ]
    normalized = " ".join(filter(None, lines))
    if _SIGNATURE.search(normalized):
        return "digital_signature"
    if any(_APPENDIX_TITLE.match(line) for line in lines):
        return "appendix"
    headers: dict[str, int] = {}
    for match in _TABLE_HEADER.finditer(normalized):
        headers[match[0]] = match.start()
        if len(headers) == 4 and match.end() - min(headers.values()) <= 160:
            return "appendix"
    return None


def aligned_page_coverage(
    alignments: Sequence[PageAlignment], changes: Sequence[DiffChange],
) -> list[PageCoverage]:
    pages = {
        ("original", change.page_original): change
        for change in changes if change.change_type == ChangeType.PAGE_REMOVED
    }
    pages.update({
        ("modified", change.page_modified): change
        for change in changes if change.change_type == ChangeType.PAGE_ADDED
    })
    runs: list[PageCoverage] = []
    for slot in alignments:
        if slot.incomplete or slot.status not in ("removed", "added"):
            continue
        original = slot.status == "removed"
        side: DocumentSide = "original" if original else "modified"
        page_num = slot.page_original if original else slot.page_modified
        change = pages.get((side, page_num))
        if change is None or page_num is None:
            continue
        raw = change.original_text if original else change.modified_text
        member = PageGroupMember(
            page_num=page_num, slot_index=slot.slot_index, page_kind=_page_kind(raw),
            change_ids=[change.id],
        )
        previous = runs[-1].members[-1] if runs else None
        if (
            previous is None or runs[-1].document_side != side
            or previous.slot_index != slot.slot_index - 1 or previous.page_num != page_num - 1
        ):
            runs.append(PageCoverage(document_side=side, members=[member]))
        else:
            runs[-1].members.append(member)
    return runs


@dataclass(frozen=True)
class StreamMember:
    # Each piece retains its parent opcode so source-page splits can keep the PDF anchor.
    pieces: tuple[tuple[Opcode, Opcode], ...]
    page_num: int | None = None
    slot_index: int | None = None
    partial: bool = False
    page_kind: PageKind | None = None


@dataclass(frozen=True)
class _StreamCandidate:
    first_index: int
    last_index: int
    touches_left: bool
    touches_right: bool
    member: StreamMember


def _whole_word_block(text: str, start: int, end: int) -> bool:
    raw = text[start:end]
    leading = len(raw) - len(raw.lstrip())
    trailing = len(raw.rstrip())
    return (
        len(" ".join(raw.split())) >= _MIN_BLOCK_CHARS
        and (start == 0 or text[start - 1] == "\n" or "\n" in raw[:leading])
        and (end == len(text) or text[end] == "\n" or "\n" in raw[trailing:])
    )


def stream_page_coverage(
    opcodes: Sequence[Opcode], original: str, modified: str,
    pages: Sequence[ExtractedPage], spans: Sequence[tuple[int, int]],
    *, side: DocumentSide, word_text: bool = False,
) -> list[list[StreamMember]]:
    """Use exact opcode spans while opposite edits can still be distinguished."""
    from_original = side == "original"
    start_index, tag, text = (1, "delete", original) if from_original else (3, "insert", modified)
    if word_text:
        return [
            [StreamMember(((op, op),), page_kind=_page_kind(text[op[1]:op[2]]))]
            for op in opcodes if op[0] == tag and _whole_word_block(text, op[1], op[2])
        ]

    edits = [
        op for op in opcodes if op[0] != "equal"
        and original[op[1]:op[2]].split() != modified[op[3]:op[4]].split()
    ]
    ends = [op[start_index + 1] for op in edits]
    candidates: dict[int, _StreamCandidate] = {}
    for i, (page, (page_start, page_end)) in enumerate(zip(pages, spans, strict=True)):
        raw = text[page_start:page_end]
        if not raw.strip():
            continue
        pieces: list[tuple[Opcode, Opcode]] = []
        first_index = 0
        last_index = 0
        cursor = page_start
        partial = False
        for index in range(bisect_right(ends, page_start), len(edits)):
            op = edits[index]
            if op[start_index] >= page_end:
                break
            start = max(op[start_index], page_start)
            end = min(op[start_index + 1], page_end)
            # A multi-page insertion can start with only layout whitespace on this page.
            if op[0] == tag and not text[start:end].strip():
                continue
            if op[0] != tag:
                pieces.clear()
                break
            partial = partial or bool(text[cursor:start].strip())
            if not pieces:
                first_index = index
            piece: Opcode = (
                (tag, start, end, op[3], op[4]) if from_original else (tag, op[1], op[2], start, end)
            )
            pieces.append((op, piece))
            last_index, cursor = index, end
        if not pieces:
            continue
        has_before = bool(text[page_start:pieces[0][1][start_index]].strip())
        has_after = bool(text[cursor:page_end].strip())
        partial = partial or has_after
        block = text[pieces[0][1][start_index]:cursor]
        if partial and (len(pieces) != 1 or len(" ".join(block.split())) < _MIN_BLOCK_CHARS):
            continue
        candidates[i] = _StreamCandidate(
            first_index=first_index,
            last_index=last_index,
            touches_left=not has_before,
            touches_right=not has_after,
            member=StreamMember(
                tuple(pieces), page.page_num, None if from_original else i, partial,
                _page_kind(block if partial else page.raw_text),
            ),
        )

    def edit_gap(left: int, right: int) -> int:
        if (
            left in candidates and right in candidates
            and pages[left].page_num + 1 == pages[right].page_num
        ):
            return candidates[right].first_index - candidates[left].last_index
        return 2

    def full(index: int) -> bool:
        return index in candidates and not candidates[index].member.partial

    def touches(near: int, inside: int) -> bool:
        cand = candidates.get(near)
        if cand is None or not cand.member.partial:
            return False
        # Partial page blocks may merge into an adjacent run only when touching that boundary.
        return cand.touches_right if near < inside else cand.touches_left

    def boundary(near: int, inside: int) -> bool:
        if not touches(near, inside):
            return False
        other = 2 * near - inside
        gap = edit_gap(*sorted((near, inside)))
        other_gap = edit_gap(*sorted((near, other))) if full(other) and touches(near, other) else 2
        return gap <= 1 and gap < other_gap

    # Give a shared boundary to the nearer edit. Ties leave it outside both runs.
    runs: list[list[StreamMember]] = []
    for i, cand in candidates.items():
        if cand.member.partial:
            continue
        if full(i - 1) and edit_gap(i - 1, i) <= 1:
            runs[-1].append(cand.member)
        else:
            runs.append([])
            if boundary(i - 1, i):
                runs[-1].append(candidates[i - 1].member)
            runs[-1].append(cand.member)
        if boundary(i + 1, i):
            runs[-1].append(candidates[i + 1].member)
    return runs
