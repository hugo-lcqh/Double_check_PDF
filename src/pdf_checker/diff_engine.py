"""Page alignment, two-stage exact diffing, and strict/normalized similarity metrics."""

from __future__ import annotations

import difflib
import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from itertools import pairwise
from typing import TypeVar

from pydantic import BaseModel, Field

from pdf_checker.models import (
    ChangeType,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    DocumentSide,
    ExtractedDocument,
    ExtractedPage,
    PageAlignment,
    PageDiffSummary,
    PageGroupMember,
    PageStatus,
    RiskLevel,
    SimilarityMetrics,
    WorkBudget,
)
from pdf_checker.page_coverage import (
    Opcode as _Opcode,
    PageCoverage,
    StreamMember,
    aligned_page_coverage,
    stream_page_coverage,
)

from pdf_checker.signature_appearance import (
    SignatureRange, added_signature_lines, signature_body, signature_ranges,
)

PAGE_MATCH_THRESHOLD: float = 0.35
CHAR_DIFF_PAIR_LIMIT: int = 4_000_000
WORD_REFINE_PAIR_LIMIT: int = 10_000
EXACT_PAGE_RATIO_MAX_CHARS: int = 10_000
EXACT_ALIGNMENT_CELL_LIMIT: int = 400
CONTEXT_CHARS: int = 60
GROUP_GAP_MAX_CHARS: int = 3

_ALIGNMENT_GAP_BASELINE: float = 0.30
_ALIGNMENT_SCORE_SCALE: int = 1_000_000
_ALIGNMENT_MIN_WORDS_FOR_TOKEN_MATCH: int = 8
_ALIGNMENT_MAX_AVG_WORD_CHARS: float = 15.0
_FALLBACK_HIGH_FREQ_PAIR_THRESHOLD: int = 2_500
_STAGE1_BLANK_LINE_GUARD: int = 50
DIFF_PAGE_WORK_LIMIT = 8_000_000
DIFF_TASK_WORK_LIMIT = 40_000_000
_WORD_TOKEN_RE = re.compile(r"\S+|\s+")
_INVISIBLE_FORMAT_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\u00ad]"
)
_NBSP_RE = re.compile(r"[\u00a0\u2007\u202f]")
_WHITESPACE_RE = re.compile(r"\s+")
_HEADER_FOOTER_ZONE_LINES: int = 3
_PAGE_NUM_ZONE_LINES: int = 2
_STREAM_DIRECT_MATCH_MAX_TOKENS: int = 4_000
_STREAM_TRIGRAM_GAP_MIN: int = 64
_PAGE_NUMBER_LINE_RE = re.compile(
    r"^(?:"
    r"(?:[-–—|•·]\s*)?(?P<bare>\d{1,4})(?:\s*[-–—|•·])?"
    r"|(?:trang|page|p\.)\s*(?P<labeled>\d{1,4})(?:\s*(?:/|of|trên)\s*(?P<labeled_total>\d{1,4}))?"
    r"|(?P<frac>\d{1,4})\s*(?:/|of|trên)\s*(?P<frac_total>\d{1,4})"
    r")$",
    re.IGNORECASE | re.UNICODE,
)
_WORD_PAGE_FIELD_RE = re.compile(
    r"(?:"
    r"(?:trang|page|p\.)\s*(?:/|of|trên)?(?=\s|$|[-–—|•·])"
    r"|\b(?:__PAGE__|__NUMPAGES__|PAGE|NUMPAGES)\b"
    r")",
    re.IGNORECASE | re.UNICODE,
)
_SKELETON_EDGE_PUNCT_RE = re.compile(r"^[\s\-–—|/:·•.,]+|[\s\-–—|/:·•.,]+$")

_T = TypeVar("_T")


class DiffResult(BaseModel):
    """Complete diff output returned by ``compute_diff``."""

    alignments: list[PageAlignment] = Field(default_factory=list)
    page_diffs: list[PageDiffSummary] = Field(default_factory=list)
    changes: list[DiffChange] = Field(default_factory=list)
    similarity: SimilarityMetrics
    incomplete: bool = False
    warnings: list[str] = Field(default_factory=list)
    page_coverage: list[PageCoverage] = Field(default_factory=list)


class _DiffBudgetExceeded(Exception):
    pass


class _BudgetedMatcher(difflib.SequenceMatcher):
    def __init__(
        self, a: Sequence[str], b: Sequence[str], budget: WorkBudget,
        isjunk: Callable[[str], bool] | None,
    ) -> None:
        self.budget = budget
        if not budget.consume(len(a) + len(b)):
            raise _DiffBudgetExceeded
        super().__init__(isjunk, a, b, autojunk=False)

    def find_longest_match(
        self, alo: int = 0, ahi: int | None = None,
        blo: int = 0, bhi: int | None = None,
    ) -> difflib.Match:
        ahi = len(self.a) if ahi is None else ahi
        bhi = len(self.b) if bhi is None else bhi
        # SequenceMatcher re-scans subranges. Charge each search, including all
        # occurrences it may inspect before rejecting them as outside the range.
        if not self.budget.consume((ahi - alo) + (bhi - blo)):
            raise _DiffBudgetExceeded
        visits = sum(len(self.b2j.get(self.a[i], ())) for i in range(alo, ahi))
        if not self.budget.consume(visits):
            raise _DiffBudgetExceeded
        return super().find_longest_match(alo, ahi, blo, bhi)


def _match_opcodes(
    a: Sequence[str], b: Sequence[str], budget: WorkBudget,
    isjunk: Callable[[str], bool] | None = None,
) -> list[_Opcode] | None:
    try:
        return _BudgetedMatcher(a, b, budget, isjunk).get_opcodes()
    except _DiffBudgetExceeded:
        return None


def _linear_opcodes(a: Sequence[str], b: Sequence[str]) -> list[_Opcode]:
    """Preserve the common prefix and suffix and report the middle as one edit."""
    prefix = suffix = 0
    common = min(len(a), len(b))
    while prefix < common and a[prefix] == b[prefix]:
        prefix += 1
    while suffix < common - prefix and a[-1 - suffix] == b[-1 - suffix]:
        suffix += 1
    end_a, end_b = len(a) - suffix, len(b) - suffix
    opcodes: list[_Opcode] = []
    if prefix:
        opcodes.append(("equal", 0, prefix, 0, prefix))
    if end_a != prefix or end_b != prefix:
        tag = "insert" if end_a == prefix else "delete" if end_b == prefix else "replace"
        opcodes.append((tag, prefix, end_a, prefix, end_b))
    if suffix:
        opcodes.append(("equal", end_a, len(a), end_b, len(b)))
    return opcodes


def compute_similarity_pct(text_a: str, text_b: str, matched_chars: int) -> float:
    """Compute similarity percentage in ``[0.0, 100.0]`` without rounding unequal text to 100.0%.

    Uses the standard Dice/SequenceMatcher formula ``2 * matched / (len(a) + len(b)) * 100``
    rounded to 2 decimal places, strictly capping unequal strings at ``99.99``.
    """
    if text_a == text_b:
        return 100.0

    total_len = len(text_a) + len(text_b)
    if total_len == 0:
        return 100.0

    clamped_matched = max(0, min(int(matched_chars), min(len(text_a), len(text_b))))
    raw = (2.0 * clamped_matched / total_len) * 100.0
    rounded = round(raw, 2)
    if rounded >= 100.0:
        return 99.99
    if rounded <= 0.0:
        return 0.0
    return rounded


def _compute_total_similarity_pct(
    total_len_a: int,
    total_len_b: int,
    matched_chars: int,
    exact_match: bool,
    *,
    has_empty_side: bool = False,
) -> float:
    """Compute aggregate document-wide similarity percentage with the never-100% guard."""
    if exact_match:
        return 100.0

    total_len = total_len_a + total_len_b
    if total_len == 0:
        # Both sides have 0 characters yet are not an exact match (e.g., added/removed blank page).
        return 0.0 if has_empty_side else 99.99

    clamped_matched = max(0, min(int(matched_chars), min(total_len_a, total_len_b)))
    raw = (2.0 * clamped_matched / total_len) * 100.0
    rounded = round(raw, 2)
    if rounded >= 100.0:
        return 99.99
    if rounded <= 0.0:
        return 0.0
    return rounded


def _fast_quick_ratio(
    len_a: int,
    len_b: int,
    counter_a: Counter[_T],
    counter_b: Counter[_T],
) -> float:
    """Compute the exact ``SequenceMatcher.quick_ratio`` upper bound using precomputed Counters."""
    total = len_a + len_b
    if total == 0:
        return 1.0
    if len_a == 0 or len_b == 0:
        return 0.0

    # Iterate over the smaller Counter for speed.
    if len(counter_a) <= len(counter_b):
        smaller, larger = counter_a, counter_b
    else:
        smaller, larger = counter_b, counter_a

    matches = 0
    for ch, count_a in smaller.items():
        count_b = larger.get(ch)
        if count_b:
            matches += count_a if count_a < count_b else count_b
    return (2.0 * matches) / total


def _quick_page_similarity(
    norm_a: str,
    norm_b: str,
    counter_a: Counter[str] | None,
    counter_b: Counter[str] | None,
    *,
    threshold: float,
    budget: WorkBudget,
) -> float:
    if not budget.consume(1):
        return 0.0

    len_a = len(norm_a)
    len_b = len(norm_b)
    if len_a == len_b == 0:
        return 1.0
    real_quick = 2.0 * min(len_a, len_b) / (len_a + len_b)
    if real_quick < threshold:
        return 0.0

    if counter_a is None or counter_b is None:
        return real_quick
    if not budget.consume(min(len(counter_a), len(counter_b))):
        return real_quick
    return _fast_quick_ratio(len_a, len_b, counter_a, counter_b)


def _align_page_indices(
    pages_a: list[ExtractedPage],
    pages_b: list[ExtractedPage],
    *,
    match_threshold: float = PAGE_MATCH_THRESHOLD,
    budget: WorkBudget,
    warnings: list[str],
) -> list[tuple[int | None, int | None]]:
    """Deterministically align 0-based page indices between ``pages_a`` and ``pages_b``."""
    m = len(pages_a)
    n = len(pages_b)

    if m == 0 and n == 0:
        return []
    if m == 0:
        return [(None, j) for j in range(n)]
    if n == 0:
        return [(i, None) for i in range(m)]

    # Spec enhancement: single-page documents always compare page 1 vs page 1 directly.
    if m == 1 and n == 1:
        return [(0, 0)]

    # Fast path: identical page count and every diagonal pair matches strictly or normalized.
    if m == n and all(
        pages_a[i].raw_text == pages_b[i].raw_text
        or pages_a[i].normalized_text == pages_b[i].normalized_text
        for i in range(m)
    ):
        return [(i, i) for i in range(m)]

    def prepare_page(
        page: ExtractedPage, page_budget: WorkBudget
    ) -> tuple[
        Counter[str] | None,
        int,
        Counter[str] | None,
        Counter[tuple[str, str]] | None,
    ]:
        text = page.normalized_text
        if not page_budget.consume(len(text)):
            warnings.append(f"Page {page.page_num}: page-alignment Counter budget exceeded.")
            return None, 0, None, None
        words = text.split()
        word_count = len(words)
        if (
            word_count >= _ALIGNMENT_MIN_WORDS_FOR_TOKEN_MATCH
            and (len(text) / word_count) <= _ALIGNMENT_MAX_AVG_WORD_CHARS
        ):
            word_counter = Counter(words)
            bigram_counter = Counter(zip(words, words[1:]))
            return Counter(text), word_count, word_counter, bigram_counter
        return Counter(text), word_count, None, None

    prepared_b = [prepare_page(page, WorkBudget(DIFF_PAGE_WORK_LIMIT, budget)) for page in pages_b]
    allow_exact = (m * n) <= EXACT_ALIGNMENT_CELL_LIMIT

    # Matchable pairs receive positive integer weights for deterministic DP.
    weights: list[list[int]] = [[-1] * n for _ in range(m)]
    baseline = min(_ALIGNMENT_GAP_BASELINE, max(0.0, match_threshold - 0.05))
    candidates: list[tuple[int, int, int]] = []
    row_budgets = [WorkBudget(DIFF_PAGE_WORK_LIMIT, budget) for _ in pages_a]
    for i, (page_a, page_budget) in enumerate(zip(pages_a, row_budgets, strict=True)):
        counter_a, word_count_a, word_counter_a, bigram_counter_a = prepare_page(
            page_a, page_budget
        )
        for j, page_b in enumerate(pages_b):
            if page_budget.incomplete:
                break
            norm_a, norm_b = page_a.normalized_text, page_b.normalized_text
            counter_b, word_count_b, word_counter_b, bigram_counter_b = prepared_b[j]
            sim = _quick_page_similarity(
                norm_a, norm_b, counter_a, counter_b, threshold=match_threshold, budget=page_budget,
            )
            if sim < match_threshold:
                continue

            use_words = (
                word_counter_a is not None
                and word_counter_b is not None
                and bigram_counter_a is not None
                and bigram_counter_b is not None
            )
            if use_words:
                work_cost = min(len(word_counter_a), len(word_counter_b)) + min(
                    len(bigram_counter_a), len(bigram_counter_b)
                )
                if not page_budget.consume(work_cost):
                    break
                word_sim = _fast_quick_ratio(
                    word_count_a, word_count_b, word_counter_a, word_counter_b
                )
                if word_sim < match_threshold:
                    continue
                bigram_sim = _fast_quick_ratio(
                    word_count_a - 1, word_count_b - 1, bigram_counter_a, bigram_counter_b
                )
                sim = 0.3 * word_sim + 0.7 * bigram_sim
                if sim < match_threshold:
                    continue

            weight = max(1, int(round((sim - baseline) * _ALIGNMENT_SCORE_SCALE)))
            raw_bonus = int(
                len(page_a.raw_text) == len(page_b.raw_text)
                and page_budget.consume(len(page_a.raw_text))
                and page_a.raw_text == page_b.raw_text
            )
            weights[i][j] = weight + raw_bonus
            # Only short or unspaced pages need char-level SequenceMatcher refinement;
            # normal spaced pages are scored directly via O(U) word+bigram signatures.
            if (
                not use_words
                and allow_exact
                and max(len(norm_a), len(norm_b)) <= EXACT_PAGE_RATIO_MAX_CHARS
            ):
                candidates.append((i, j, raw_bonus))

    # Compute all cheap scores first so expensive refinement cannot strand later pages.
    for i, j, raw_bonus in candidates:
        page_budget = row_budgets[i]
        if page_budget.incomplete:
            continue
        a, b = pages_a[i].normalized_text, pages_b[j].normalized_text
        if not page_budget.consume(len(a) if len(a) == len(b) else 1) or a == b:
            continue
        opcodes = _match_opcodes(a, b, page_budget)
        if opcodes is not None:
            matches = sum(a2 - a1 for tag, a1, a2, _, _ in opcodes if tag == "equal")
            sim = 2.0 * matches / (len(a) + len(b))
            weight = max(1, int(round((sim - baseline) * _ALIGNMENT_SCORE_SCALE)))
            weights[i][j] = weight + raw_bonus if sim >= match_threshold else -1

    for page_a, page_budget in zip(pages_a, row_budgets, strict=True):
        if page_budget.incomplete:
            warnings.append(
                f"Page alignment for original page {page_a.page_num}: diff work budget exceeded, "
                "used limited page similarity."
            )

    # Backward DP: dp[i][j] = maximum alignment weight for pages_a[i:] vs pages_b[j:].
    # Tie-breaking on reconstruction prefers Match > Remove > Add for deterministic ordering.
    dp: list[list[int]] = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        row_w = weights[i]
        dp_i = dp[i]
        dp_next = dp[i + 1]
        for j in range(n - 1, -1, -1):
            best = dp_next[j]  # Remove pages_a[i]
            add_score = dp_i[j + 1]  # Add pages_b[j]
            if add_score > best:
                best = add_score
            w = row_w[j]
            if w > 0:
                match_score = w + dp_next[j + 1]
                if match_score >= best:
                    best = match_score
            dp_i[j] = best

    aligned: list[tuple[int | None, int | None]] = []
    i = 0
    j = 0
    while i < m and j < n:
        w = weights[i][j]
        best = dp[i][j]
        if w > 0 and (w + dp[i + 1][j + 1]) == best:
            aligned.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] == best:
            aligned.append((i, None))
            i += 1
        else:
            aligned.append((None, j))
            j += 1

    while i < m:
        aligned.append((i, None))
        i += 1
    while j < n:
        aligned.append((None, j))
        j += 1

    return aligned


def _merge_opcodes(opcodes: list[_Opcode]) -> list[_Opcode]:
    """Filter empty opcodes and merge adjacent equal opcodes."""
    merged: list[_Opcode] = []
    for tag, a1, a2, b1, b2 in opcodes:
        if a1 == a2 and b1 == b2:
            continue
        if (
            tag == "equal"
            and merged
            and merged[-1][0] == "equal"
            and merged[-1][2] == a1
            and merged[-1][4] == b1
        ):
            prev_tag, prev_a1, _, prev_b1, _ = merged[-1]
            merged[-1] = (prev_tag, prev_a1, a2, prev_b1, b2)
        else:
            merged.append((tag, a1, a2, b1, b2))
    return merged


def _emit_char_gap_opcodes(
    text_a: str,
    text_b: str,
    ca1: int,
    ca2: int,
    cb1: int,
    cb2: int,
    budget: WorkBudget,
    out: list[_Opcode],
) -> None:
    """Emit character-index opcodes for an unmatched gap, refining small edits at char level."""
    if ca1 == ca2 and cb1 == cb2:
        return
    if ca1 == ca2:
        out.append(("insert", ca1, ca1, cb1, cb2))
        return
    if cb1 == cb2:
        out.append(("delete", ca1, ca2, cb1, cb1))
        return

    min_len = min(ca2 - ca1, cb2 - cb1)
    prefix = 0
    while prefix < min_len and text_a[ca1 + prefix] == text_b[cb1 + prefix]:
        prefix += 1
    if prefix > 0:
        out.append(("equal", ca1, ca1 + prefix, cb1, cb1 + prefix))

    ma1 = ca1 + prefix
    mb1 = cb1 + prefix
    rem_min = min(ca2 - ma1, cb2 - mb1)

    suffix = 0
    while suffix < rem_min and text_a[ca2 - 1 - suffix] == text_b[cb2 - 1 - suffix]:
        suffix += 1

    ma2 = ca2 - suffix
    mb2 = cb2 - suffix

    if ma1 == ma2 and mb1 < mb2:
        out.append(("insert", ma1, ma1, mb1, mb2))
    elif mb1 == mb2 and ma1 < ma2:
        out.append(("delete", ma1, ma2, mb1, mb1))
    elif ma1 < ma2 and mb1 < mb2:
        if not budget.incomplete and (ma2 - ma1) * (mb2 - mb1) <= WORD_REFINE_PAIR_LIMIT:
            refined = _match_opcodes(text_a[ma1:ma2], text_b[mb1:mb2], budget)
            if refined is None:
                out.append(("replace", ma1, ma2, mb1, mb2))
            else:
                for stag, sa1, sa2, sb1, sb2 in refined:
                    out.append((stag, ma1 + sa1, ma1 + sa2, mb1 + sb1, mb1 + sb2))
        else:
            out.append(("replace", ma1, ma2, mb1, mb2))

    if suffix > 0:
        out.append(("equal", ma2, ca2, mb2, cb2))


def _diff_word_tokens_to_char_opcodes(
    chunk_a: str, chunk_b: str, budget: WorkBudget,
) -> list[_Opcode]:
    """Fallback diff by word/whitespace tokens when char-pair count exceeds the 4M guard."""
    tokens_a = _WORD_TOKEN_RE.findall(chunk_a)
    tokens_b = _WORD_TOKEN_RE.findall(chunk_b)

    off_a = [0]
    for tok in tokens_a:
        off_a.append(off_a[-1] + len(tok))

    off_b = [0]
    for tok in tokens_b:
        off_b.append(off_b[-1] + len(tok))

    raw_opcodes: list[_Opcode] = []
    _diff_token_subrange(
        chunk_a,
        chunk_b,
        tokens_a,
        tokens_b,
        off_a,
        off_b,
        0,
        len(tokens_a),
        0,
        len(tokens_b),
        budget,
        raw_opcodes,
    )
    return _merge_opcodes(raw_opcodes)


def _diff_chunk_opcodes(chunk_a: str, chunk_b: str, budget: WorkBudget) -> list[_Opcode]:
    """Compute character-index opcodes for a modified chunk, honoring the 4M-pair guard."""
    if chunk_a == chunk_b:
        return [("equal", 0, len(chunk_a), 0, len(chunk_b))] if chunk_a else []
    if not chunk_a:
        return [("insert", 0, 0, 0, len(chunk_b))]
    if not chunk_b:
        return [("delete", 0, len(chunk_a), 0, 0)]

    if budget.incomplete:
        return _linear_opcodes(chunk_a, chunk_b)
    if len(chunk_a) * len(chunk_b) <= CHAR_DIFF_PAIR_LIMIT:
        opcodes = _match_opcodes(chunk_a, chunk_b, budget)
        return _linear_opcodes(chunk_a, chunk_b) if opcodes is None else _merge_opcodes(opcodes)

    return _diff_word_tokens_to_char_opcodes(chunk_a, chunk_b, budget)


def _append_token(tokens: list[DiffToken], op: DiffTokenOp, text: str) -> None:
    """Append a diff token, coalescing with the previous token if operations match."""
    if not text:
        return
    if tokens and tokens[-1].op == op:
        tokens[-1] = DiffToken(op=op, text=tokens[-1].text + text)
    else:
        tokens.append(DiffToken(op=op, text=text))


def _count_matched_chars_text(text_a: str, text_b: str, budget: WorkBudget) -> int:
    """Count exact matched characters between two strings using line+char/word diffing."""
    if text_a == text_b:
        return len(text_a)
    if not text_a or not text_b:
        return 0

    opcodes = _diff_chunk_opcodes(text_a, text_b, budget)
    return sum(a2 - a1 for tag, a1, a2, _, _ in opcodes if tag == "equal")


def _extract_context_before(raw_a: str, offset_a: int) -> str:
    """Extract up to ``CONTEXT_CHARS`` preceding characters from the original text."""
    if offset_a > 0:
        return raw_a[max(0, offset_a - CONTEXT_CHARS) : offset_a]
    return ""


def _extract_context_after(raw_a: str, end_a: int) -> str:
    """Extract up to ``CONTEXT_CHARS`` following characters from the original text."""
    if end_a < len(raw_a):
        return raw_a[end_a : end_a + CONTEXT_CHARS]
    return ""


def _build_group_change(
    group: list[_Opcode],
    *,
    chunk_a: str,
    chunk_b: str,
    raw_a: str,
    raw_b: str,
    base_a: int,
    base_b: int,
    page_original: int | None,
    page_modified: int | None,
    change_id: str,
) -> DiffChange:
    """Convert a grouped sequence of character opcodes into a crisp ``DiffChange``."""
    group_a1 = group[0][1]
    group_a2 = group[-1][2]
    group_b1 = group[0][3]
    group_b2 = group[-1][4]

    tokens: list[DiffToken] = []
    deleted_chars = 0
    inserted_chars = 0

    for tag, a1, a2, b1, b2 in group:
        if tag == "equal":
            _append_token(tokens, DiffTokenOp.EQUAL, chunk_a[a1:a2])
        elif tag == "delete":
            seg = chunk_a[a1:a2]
            deleted_chars += len(seg)
            _append_token(tokens, DiffTokenOp.DELETE, seg)
        elif tag == "insert":
            seg = chunk_b[b1:b2]
            inserted_chars += len(seg)
            _append_token(tokens, DiffTokenOp.INSERT, seg)
        else:  # replace
            seg_a = chunk_a[a1:a2]
            seg_b = chunk_b[b1:b2]
            deleted_chars += len(seg_a)
            inserted_chars += len(seg_b)
            _append_token(tokens, DiffTokenOp.DELETE, seg_a)
            _append_token(tokens, DiffTokenOp.INSERT, seg_b)

    if deleted_chars > 0 and inserted_chars > 0:
        change_type = ChangeType.REPLACE
    elif deleted_chars > 0:
        change_type = ChangeType.DELETE
    else:
        change_type = ChangeType.INSERT

    char_offset_original = base_a + group_a1
    char_offset_modified = base_b + group_b1
    orig_end = base_a + group_a2
    mod_end = base_b + group_b2

    return DiffChange(
        id=change_id,
        page_original=page_original,
        page_modified=page_modified,
        change_type=change_type,
        original_text=chunk_a[group_a1:group_a2],
        modified_text=chunk_b[group_b1:group_b2],
        context_before=_extract_context_before(raw_a, char_offset_original),
        context_after=_extract_context_after(raw_a, orig_end),
        char_offset_original=char_offset_original,
        char_offset_modified=char_offset_modified,
        deleted_chars=deleted_chars,
        inserted_chars=inserted_chars,
        tokens=tokens,
        risk_level=RiskLevel.LOW,
    )


def _group_chunk_opcodes(
    opcodes: list[_Opcode],
    chunk_a: str,
    isolated: Collection[_Opcode] = (),
) -> list[list[_Opcode]]:
    """Group nearby non-equal opcodes bridged by <= GROUP_GAP_MAX_CHARS equal chars (no newline)."""
    groups: list[list[_Opcode]] = []
    current: list[_Opcode] = []
    total = len(opcodes)

    for idx, op in enumerate(opcodes):
        tag, a1, a2, _, _ = op
        if op in isolated:
            if current:
                groups.append(current)
                current = []
            groups.append([op])
            continue
        if tag != "equal":
            current.append(op)
            continue

        if not current:
            continue

        gap_len = a2 - a1
        has_following = idx + 1 < total
        if (
            has_following
            and opcodes[idx + 1] not in isolated
            and gap_len <= GROUP_GAP_MAX_CHARS
            and "\n" not in chunk_a[a1:a2]
        ):
            current.append(op)
        else:
            groups.append(current)
            current = []

    if current:
        groups.append(current)

    return groups


def _diff_modified_page(
    page_a: ExtractedPage,
    page_b: ExtractedPage,
    *,
    start_change_seq: int,
    budget: WorkBudget,
    signatures: list[SignatureRange] | None = None,
) -> tuple[list[DiffChange], list[DiffToken], int, int, int]:
    """Run two-stage line+char diff on a modified page pair.

    Returns ``(changes, inline_tokens, matched_strict_chars, deleted_chars, inserted_chars)``.
    """
    raw_a = page_a.raw_text
    raw_b = page_b.raw_text
    if signatures:
        opcodes, signature_ops = _diff_signature_opcodes(raw_a, raw_b, signatures, budget)
        groups = _group_chunk_opcodes(opcodes, raw_a, signature_ops)
        changes = [
            _build_group_change(
                group, chunk_a=raw_a, chunk_b=raw_b, raw_a=raw_a, raw_b=raw_b,
                base_a=0, base_b=0, page_original=page_a.page_num, page_modified=page_b.page_num,
                change_id=f"chg-{start_change_seq + index:04d}",
            )
            for index, group in enumerate(groups, start=1)
        ]
        changes = _group_signature_changes(changes, [signature_ops.get(group[0]) for group in groups])
        for index, change in enumerate(changes, start=start_change_seq + 1):
            change.id = f"chg-{index:04d}"
        tokens, _, matched, deleted, inserted = _page_opcode_evidence(opcodes, raw_a, raw_b)
        return changes, tokens, matched, deleted, inserted

    lines_a = raw_a.splitlines(keepends=True)
    lines_b = raw_b.splitlines(keepends=True)

    line_offsets_a = [0]
    for line in lines_a:
        line_offsets_a.append(line_offsets_a[-1] + len(line))

    line_offsets_b = [0]
    for line in lines_b:
        line_offsets_b.append(line_offsets_b[-1] + len(line))

    blank_a = sum(1 for line in lines_a if not line.strip())
    blank_b = sum(1 for line in lines_b if not line.strip())
    line_isjunk = (
        (lambda line: not line.strip())
        if blank_a >= _STAGE1_BLANK_LINE_GUARD and blank_b >= _STAGE1_BLANK_LINE_GUARD
        else None
    )
    line_opcodes = _match_opcodes(lines_a, lines_b, budget, line_isjunk)
    if line_opcodes is None:
        line_opcodes = _linear_opcodes(lines_a, lines_b)

    changes: list[DiffChange] = []
    inline_tokens: list[DiffToken] = []
    matched_strict = 0
    total_deleted = 0
    total_inserted = 0
    seq = start_change_seq

    for tag, i1, i2, j1, j2 in line_opcodes:
        base_a = line_offsets_a[i1]
        base_b = line_offsets_b[j1]

        if tag == "equal":
            eq_text = "".join(lines_a[i1:i2])
            matched_strict += len(eq_text)
            _append_token(inline_tokens, DiffTokenOp.EQUAL, eq_text)
            continue

        chunk_a = "".join(lines_a[i1:i2])
        chunk_b = "".join(lines_b[j1:j2])

        if tag == "delete":
            if not chunk_a:
                continue
            total_deleted += len(chunk_a)
            _append_token(inline_tokens, DiffTokenOp.DELETE, chunk_a)
            seq += 1
            changes.append(
                DiffChange(
                    id=f"chg-{seq:04d}",
                    page_original=page_a.page_num,
                    page_modified=page_b.page_num,
                    change_type=ChangeType.DELETE,
                    original_text=chunk_a,
                    modified_text="",
                    context_before=_extract_context_before(raw_a, base_a),
                    context_after=_extract_context_after(raw_a, base_a + len(chunk_a)),
                    char_offset_original=base_a,
                    char_offset_modified=base_b,
                    deleted_chars=len(chunk_a),
                    inserted_chars=0,
                    tokens=[DiffToken(op=DiffTokenOp.DELETE, text=chunk_a)],
                    risk_level=RiskLevel.LOW,
                )
            )
            continue

        if tag == "insert":
            if not chunk_b:
                continue
            total_inserted += len(chunk_b)
            _append_token(inline_tokens, DiffTokenOp.INSERT, chunk_b)
            seq += 1
            changes.append(
                DiffChange(
                    id=f"chg-{seq:04d}",
                    page_original=page_a.page_num,
                    page_modified=page_b.page_num,
                    change_type=ChangeType.INSERT,
                    original_text="",
                    modified_text=chunk_b,
                    context_before=_extract_context_before(raw_a, base_a),
                    context_after=_extract_context_after(raw_a, base_a),
                    char_offset_original=base_a,
                    char_offset_modified=base_b,
                    deleted_chars=0,
                    inserted_chars=len(chunk_b),
                    tokens=[DiffToken(op=DiffTokenOp.INSERT, text=chunk_b)],
                    risk_level=RiskLevel.LOW,
                )
            )
            continue

        # tag == "replace": Stage 2 exact char-level diff (with 4M-pair word-token fallback).
        char_opcodes = _diff_chunk_opcodes(chunk_a, chunk_b, budget)

        for ctag, a1, a2, b1, b2 in char_opcodes:
            if ctag == "equal":
                eq_seg = chunk_a[a1:a2]
                matched_strict += len(eq_seg)
                _append_token(inline_tokens, DiffTokenOp.EQUAL, eq_seg)
            elif ctag == "delete":
                del_seg = chunk_a[a1:a2]
                total_deleted += len(del_seg)
                _append_token(inline_tokens, DiffTokenOp.DELETE, del_seg)
            elif ctag == "insert":
                ins_seg = chunk_b[b1:b2]
                total_inserted += len(ins_seg)
                _append_token(inline_tokens, DiffTokenOp.INSERT, ins_seg)
            else:  # replace
                del_seg = chunk_a[a1:a2]
                ins_seg = chunk_b[b1:b2]
                total_deleted += len(del_seg)
                total_inserted += len(ins_seg)
                _append_token(inline_tokens, DiffTokenOp.DELETE, del_seg)
                _append_token(inline_tokens, DiffTokenOp.INSERT, ins_seg)

        for group in _group_chunk_opcodes(char_opcodes, chunk_a):
            seq += 1
            changes.append(
                _build_group_change(
                    group,
                    chunk_a=chunk_a,
                    chunk_b=chunk_b,
                    raw_a=raw_a,
                    raw_b=raw_b,
                    base_a=base_a,
                    base_b=base_b,
                    page_original=page_a.page_num,
                    page_modified=page_b.page_num,
                    change_id=f"chg-{seq:04d}",
                )
            )

    return changes, inline_tokens, matched_strict, total_deleted, total_inserted


def _compute_pair_similarities(
    page_a: ExtractedPage,
    page_b: ExtractedPage,
    budget: WorkBudget,
) -> tuple[PageStatus, float, float, bool]:
    """Compute exact strict and normalized similarities for a paired page slot."""
    if page_a.raw_text == page_b.raw_text:
        strict_sim = 100.0
        norm_sim = (
            100.0
            if page_a.normalized_text == page_b.normalized_text
            else compute_similarity_pct(
                page_a.normalized_text,
                page_b.normalized_text,
                _count_matched_chars_text(page_a.normalized_text, page_b.normalized_text, budget),
            )
        )
        return "matched", strict_sim, norm_sim, True

    _, _, matched_strict, _, _ = _diff_modified_page(
        page_a, page_b, start_change_seq=0, budget=budget
    )
    strict_sim = compute_similarity_pct(page_a.raw_text, page_b.raw_text, matched_strict)
    if page_a.normalized_text == page_b.normalized_text:
        norm_sim = 100.0
    elif (
        page_a.normalized_text == page_a.raw_text
        and page_b.normalized_text == page_b.raw_text
    ):
        norm_sim = strict_sim
    else:
        matched_norm = _count_matched_chars_text(page_a.normalized_text, page_b.normalized_text, budget)
        norm_sim = compute_similarity_pct(
            page_a.normalized_text, page_b.normalized_text, matched_norm
        )
    return "modified", strict_sim, norm_sim, False


def align_pages(
    doc_a: ExtractedDocument,
    doc_b: ExtractedDocument,
    match_threshold: float = PAGE_MATCH_THRESHOLD,
) -> list[PageAlignment]:
    """Deterministically align pages between ``doc_a`` and ``doc_b`` including additions/removals."""
    pages_a = doc_a.pages
    pages_b = doc_b.pages
    align_budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    diff_budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    warnings: list[str] = []
    aligned_indices = _align_page_indices(
        pages_a, pages_b, match_threshold=match_threshold, budget=align_budget, warnings=warnings,
    )

    alignments: list[PageAlignment] = []
    for slot_index, (idx_a, idx_b) in enumerate(aligned_indices):
        if idx_a is not None and idx_b is not None:
            page_a = pages_a[idx_a]
            page_b = pages_b[idx_b]
            page_budget = WorkBudget(DIFF_PAGE_WORK_LIMIT, diff_budget)
            status, strict_sim, norm_sim, exact_match = _compute_pair_similarities(
                page_a, page_b, page_budget
            )
            alignments.append(
                PageAlignment(
                    slot_index=slot_index,
                    page_original=page_a.page_num,
                    page_modified=page_b.page_num,
                    status=status,
                    strict_similarity=strict_sim,
                    normalized_similarity=norm_sim,
                    exact_match=exact_match,
                    incomplete=bool(warnings) or page_budget.incomplete,
                )
            )
        elif idx_a is not None:
            page_a = pages_a[idx_a]
            alignments.append(
                PageAlignment(
                    slot_index=slot_index,
                    page_original=page_a.page_num,
                    page_modified=None,
                    status="removed",
                    strict_similarity=0.0,
                    normalized_similarity=0.0,
                    exact_match=False,
                    incomplete=bool(warnings),
                )
            )
        else:
            assert idx_b is not None
            page_b = pages_b[idx_b]
            alignments.append(
                PageAlignment(
                    slot_index=slot_index,
                    page_original=None,
                    page_modified=page_b.page_num,
                    status="added",
                    strict_similarity=0.0,
                    normalized_similarity=0.0,
                    exact_match=False,
                    incomplete=bool(warnings),
                )
            )

    return alignments


def _normalize_content(text: str) -> str:
    """Normalize text for content comparison (NFKC, strip invisible marks, collapse spaces)."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _INVISIBLE_FORMAT_RE.sub("", normalized)
    normalized = _NBSP_RE.sub(" ", normalized)
    normalized = _WHITESPACE_RE.sub(" ", normalized)
    return normalized.strip()


def _parse_page_number_line(norm_line: str) -> tuple[int, int | None] | None:
    """Parse a standalone page-number line and return ``(page_num, total_pages)``."""
    match = _PAGE_NUMBER_LINE_RE.match(norm_line)
    if match is None:
        return None
    if match.group("bare") is not None:
        return int(match.group("bare")), None
    if match.group("labeled") is not None:
        total = int(match.group("labeled_total")) if match.group("labeled_total") else None
        return int(match.group("labeled")), total
    if match.group("frac") is not None:
        return int(match.group("frac")), int(match.group("frac_total"))
    return None


def _matches_page_number_line(norm_line: str, expected_page: int, total_pages: int) -> bool:
    parsed = _parse_page_number_line(norm_line)
    if parsed is None:
        return False
    num, total = parsed
    if num != expected_page:
        return False
    return total is None or total == total_pages


def _header_footer_skeleton(
    norm_line: str,
    page_num: int | None = None,
    total_pages: int | None = None,
) -> tuple[str, bool]:
    """Reduce a header/footer line by stripping only matching page-number fragments.

    Returns ``(skeleton, stripped_page_num)`` without stripping unrelated numbers or dates
    such as contract numbers like ``01/2026``.
    """
    stripped = norm_line
    changed = False
    if page_num is not None:
        if total_pages is not None:
            labeled_re = re.compile(
                rf"(?:trang|page|p\.)\s*{page_num}(?:\s*(?:/|of|trên)\s*{total_pages})?(?=\s|$|[-–—|•·.,)])",
                re.IGNORECASE | re.UNICODE,
            )
            frac_re = re.compile(
                rf"(?<![\d/.-]){page_num}\s*(?:/|of|trên)\s*{total_pages}(?![\d/.-])",
                re.IGNORECASE | re.UNICODE,
            )
            new_s, n1 = labeled_re.subn(" ", stripped)
            new_s, n2 = frac_re.subn(" ", new_s)
            if n1 or n2:
                stripped = new_s
                changed = True
        else:
            labeled_re = re.compile(
                rf"(?:trang|page|p\.)\s*{page_num}(?=\s|$|[-–—|•·.,)])",
                re.IGNORECASE | re.UNICODE,
            )
            new_s, n1 = labeled_re.subn(" ", stripped)
            if n1:
                stripped = new_s
                changed = True
        if not changed:
            bare_re = re.compile(
                rf"(?:^|(?<=[\s\-–—|:·•])){page_num}(?=$|[\s\-–—|:·•])",
                re.UNICODE,
            )
            new_s, n3 = bare_re.subn(" ", stripped)
            if n3:
                stripped = new_s
                changed = True
    else:
        new_s, n_w = _WORD_PAGE_FIELD_RE.subn(" ", stripped)
        if n_w:
            stripped = new_s
            changed = True

    stripped = _WHITESPACE_RE.sub(" ", stripped)
    stripped = _SKELETON_EDGE_PUNCT_RE.sub("", stripped)
    return stripped.casefold(), changed


def _zone_nonempty_indices(lines: list[str], limit: int, *, from_end: bool) -> list[int]:
    """Return indices of up to ``limit`` non-empty lines from top or bottom of ``lines``."""
    indices: list[int] = []
    iterator = range(len(lines) - 1, -1, -1) if from_end else range(len(lines))
    for idx in iterator:
        if lines[idx].strip():
            indices.append(idx)
            if len(indices) >= limit:
                break
    if from_end:
        indices.reverse()
    return indices


def _deduplicate_pdf_headers_footers(
    doc_a: ExtractedDocument,
    doc_b: ExtractedDocument,
    *,
    signatures: list[dict[int, int]] | None = None,
) -> tuple[list[str], list[str]]:
    """Strip repeated PDF header/footer lines matching Word headers/footers or sequential page numbers.

    Returns ``(orig_page_texts, mod_page_texts)`` with matched repeated headers/footers removed
    so stream-vs-pages diffing does not emit false ``INSERT`` diffs on every PDF page.
    """
    orig_texts = [p.raw_text for p in doc_a.pages]
    mod_texts = [p.raw_text for p in doc_b.pages]

    pages_a = doc_a.pages
    pages_b = doc_b.pages
    if not pages_b:
        return orig_texts, mod_texts

    num_pages_b = len(pages_b)
    lines_b = [text.split("\n") for text in mod_texts]
    norm_lines_b = [[_normalize_content(line) for line in page_lines] for page_lines in lines_b]

    # Collect normalized Word header/footer references.
    word_hf_exact: set[str] = set()
    word_hf_skeletons: set[str] = set()
    for entry in doc_a.docx_headers_footers:
        norm_entry = _normalize_content(entry)
        if norm_entry:
            word_hf_exact.add(norm_entry)
            skel, _ = _header_footer_skeleton(norm_entry)
            if len(skel) >= 3:
                word_hf_skeletons.add(skel)
        for sub_line in entry.splitlines():
            norm_sub = _normalize_content(sub_line)
            if norm_sub:
                word_hf_exact.add(norm_sub)
                skel_sub, _ = _header_footer_skeleton(norm_sub)
                if len(skel_sub) >= 3:
                    word_hf_skeletons.add(skel_sub)

    is_docx_source = doc_a.source_format == "docx"

    if is_docx_source:
        orig_body_lines_norm = {
            _normalize_content(line)
            for text in orig_texts
            for line in text.split("\n")
            if line.strip()
        }
        remove_b: list[set[int]] = [set() for _ in range(num_pages_b)]

        for from_end in (False, True):
            line_occ: Counter[str] = Counter()
            pair_occ: Counter[str] = Counter()
            skel_occ: Counter[str] = Counter()
            page_num_hits: list[tuple[int, int, str]] = []
            page_zone_indices: list[list[int]] = []

            for p_idx, page_lines in enumerate(lines_b):
                z_indices = _zone_nonempty_indices(
                    page_lines, _HEADER_FOOTER_ZONE_LINES, from_end=from_end
                )
                page_zone_indices.append(z_indices)
                seen_norm: set[str] = set()
                seen_pair: set[str] = set()
                seen_skel: set[str] = set()
                page_num_zone = set(
                    z_indices[-_PAGE_NUM_ZONE_LINES:] if from_end else z_indices[:_PAGE_NUM_ZONE_LINES]
                )

                for li in z_indices:
                    nl = norm_lines_b[p_idx][li]
                    if not nl:
                        continue
                    if nl not in seen_norm:
                        line_occ[nl] += 1
                        seen_norm.add(nl)
                    skel, _ = _header_footer_skeleton(nl, pages_b[p_idx].page_num, num_pages_b)
                    if len(skel) >= 3 and skel not in seen_skel:
                        skel_occ[skel] += 1
                        seen_skel.add(skel)
                    if li in page_num_zone and _matches_page_number_line(
                        nl, pages_b[p_idx].page_num, num_pages_b
                    ):
                        page_num_hits.append((p_idx, li, nl))

                for pos in range(len(z_indices) - 1):
                    i1, i2 = z_indices[pos], z_indices[pos + 1]
                    joined = _normalize_content(f"{norm_lines_b[p_idx][i1]} {norm_lines_b[p_idx][i2]}")
                    if joined and joined not in seen_pair:
                        pair_occ[joined] += 1
                        seen_pair.add(joined)

            min_pages = 2 if num_pages_b >= 2 else 1

            for p_idx, z_indices in enumerate(page_zone_indices):
                for li in z_indices:
                    nl = norm_lines_b[p_idx][li]
                    if not nl:
                        continue
                    if num_pages_b == 1 and nl in orig_body_lines_norm:
                        continue
                    if nl in word_hf_exact and line_occ[nl] >= min_pages:
                        remove_b[p_idx].add(li)
                        continue
                    skel, has_pnum = _header_footer_skeleton(nl, pages_b[p_idx].page_num, num_pages_b)
                    if (
                        has_pnum
                        and len(skel) >= 3
                        and skel in word_hf_skeletons
                        and skel_occ[skel] >= min_pages
                    ):
                        remove_b[p_idx].add(li)

                for pos in range(len(z_indices) - 1):
                    i1, i2 = z_indices[pos], z_indices[pos + 1]
                    joined = _normalize_content(f"{norm_lines_b[p_idx][i1]} {norm_lines_b[p_idx][i2]}")
                    if (
                        joined in word_hf_exact
                        and pair_occ[joined] >= min_pages
                        and not (num_pages_b == 1 and joined in orig_body_lines_norm)
                    ):
                        remove_b[p_idx].add(i1)
                        remove_b[p_idx].add(i2)

            # Sequential standalone page numbers across >= 2 PDF pages not present in Word body.
            if num_pages_b >= 2:
                distinct_hit_pages = {p_idx for p_idx, _, _ in page_num_hits}
                if len(distinct_hit_pages) >= 2 and all(
                    nl not in orig_body_lines_norm for _, _, nl in page_num_hits
                ):
                    for p_idx, li, _ in page_num_hits:
                        remove_b[p_idx].add(li)

        return orig_texts, _clean_modified_lines(lines_b, remove_b, signatures)

    # Font Drift Guard (doc_a is a converted PDF and doc_b is a PDF with drifted pagination).
    num_pages_a = len(pages_a)
    if num_pages_a == 0 or max(num_pages_a, num_pages_b) < 2:
        return orig_texts, mod_texts
    min_a = 2 if num_pages_a >= 2 else 1
    min_b = 2 if num_pages_b >= 2 else 1

    lines_a = [text.split("\n") for text in orig_texts]
    norm_lines_a = [[_normalize_content(line) for line in page_lines] for page_lines in lines_a]
    remove_a: list[set[int]] = [set() for _ in range(num_pages_a)]
    remove_b = [set() for _ in range(num_pages_b)]

    for from_end in (False, True):
        occ_a: Counter[str] = Counter()
        occ_b: Counter[str] = Counter()
        skel_a: Counter[str] = Counter()
        skel_b: Counter[str] = Counter()
        pnum_hits_a: list[tuple[int, int]] = []
        pnum_hits_b: list[tuple[int, int]] = []
        zones_a: list[list[int]] = []
        zones_b: list[list[int]] = []

        for p_idx, page_lines in enumerate(lines_a):
            z = _zone_nonempty_indices(page_lines, _HEADER_FOOTER_ZONE_LINES, from_end=from_end)
            zones_a.append(z)
            pn_z = set(z[-_PAGE_NUM_ZONE_LINES:] if from_end else z[:_PAGE_NUM_ZONE_LINES])
            seen_n: set[str] = set()
            seen_s: set[str] = set()
            for li in z:
                nl = norm_lines_a[p_idx][li]
                if not nl:
                    continue
                if nl not in seen_n:
                    occ_a[nl] += 1
                    seen_n.add(nl)
                sk, has_pnum = _header_footer_skeleton(nl, pages_a[p_idx].page_num, num_pages_a)
                if has_pnum and len(sk) >= 3 and sk not in seen_s:
                    skel_a[sk] += 1
                    seen_s.add(sk)
                if li in pn_z and _matches_page_number_line(nl, pages_a[p_idx].page_num, num_pages_a):
                    pnum_hits_a.append((p_idx, li))

        for p_idx, page_lines in enumerate(lines_b):
            z = _zone_nonempty_indices(page_lines, _HEADER_FOOTER_ZONE_LINES, from_end=from_end)
            zones_b.append(z)
            pn_z = set(z[-_PAGE_NUM_ZONE_LINES:] if from_end else z[:_PAGE_NUM_ZONE_LINES])
            seen_n = set()
            seen_s = set()
            for li in z:
                nl = norm_lines_b[p_idx][li]
                if not nl:
                    continue
                if nl not in seen_n:
                    occ_b[nl] += 1
                    seen_n.add(nl)
                sk, has_pnum = _header_footer_skeleton(nl, pages_b[p_idx].page_num, num_pages_b)
                if has_pnum and len(sk) >= 3 and sk not in seen_s:
                    skel_b[sk] += 1
                    seen_s.add(sk)
                if li in pn_z and _matches_page_number_line(nl, pages_b[p_idx].page_num, num_pages_b):
                    pnum_hits_b.append((p_idx, li))

        shared_exact = {
            nl for nl, cnt in occ_a.items() if cnt >= min_a and occ_b.get(nl, 0) >= min_b
        }
        shared_skel = {
            sk for sk, cnt in skel_a.items() if cnt >= min_a and skel_b.get(sk, 0) >= min_b
        }

        for p_idx, z in enumerate(zones_a):
            for li in z:
                nl = norm_lines_a[p_idx][li]
                if nl in shared_exact:
                    remove_a[p_idx].add(li)
                else:
                    sk, has_pnum = _header_footer_skeleton(nl, pages_a[p_idx].page_num, num_pages_a)
                    if has_pnum and len(sk) >= 3 and sk in shared_skel:
                        remove_a[p_idx].add(li)

        for p_idx, z in enumerate(zones_b):
            for li in z:
                nl = norm_lines_b[p_idx][li]
                if nl in shared_exact:
                    remove_b[p_idx].add(li)
                else:
                    sk, has_pnum = _header_footer_skeleton(nl, pages_b[p_idx].page_num, num_pages_b)
                    if has_pnum and len(sk) >= 3 and sk in shared_skel:
                        remove_b[p_idx].add(li)

        if len({p for p, _ in pnum_hits_a}) >= min_a and len({p for p, _ in pnum_hits_b}) >= min_b:
            for p_idx, li in pnum_hits_a:
                remove_a[p_idx].add(li)
            for p_idx, li in pnum_hits_b:
                remove_b[p_idx].add(li)

    cleaned_a = [
        "\n".join(line for li, line in enumerate(page_lines) if li not in remove_a[p_idx])
        for p_idx, page_lines in enumerate(lines_a)
    ]
    cleaned_b = _clean_modified_lines(lines_b, remove_b, signatures)
    return cleaned_a, cleaned_b


def _clean_modified_lines(
    pages: list[list[str]], removals: list[set[int]], signatures: list[dict[int, int]] | None,
) -> list[str]:
    cleaned = []
    for page_index, (lines, removed) in enumerate(zip(pages, removals, strict=True)):
        groups = signatures[page_index] if signatures is not None else {}
        kept = [i for i in range(len(lines)) if i not in removed or i in groups]
        if signatures is not None and groups:
            signatures[page_index] = {
                new: groups[old] for new, old in enumerate(kept) if old in groups
            }
        cleaned.append("\n".join(lines[i] for i in kept))
    return cleaned


def _join_page_stream(page_texts: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """Join page texts into one stream and return contiguous half-open ``[start, end)`` spans."""
    if not page_texts:
        return "", []
    parts: list[str] = []
    spans: list[tuple[int, int]] = []
    cursor = 0
    last_nonempty_idx = -1
    for idx, text in enumerate(page_texts):
        if text:
            last_nonempty_idx = idx

    for idx, text in enumerate(page_texts):
        start = cursor
        piece = text
        if (
            idx < len(page_texts) - 1
            and idx < last_nonempty_idx
            and piece
            and not piece.endswith("\n")
        ):
            next_text = next((t for t in page_texts[idx + 1 :] if t), "")
            if next_text and not next_text.startswith("\n"):
                piece = piece + "\n"
        parts.append(piece)
        cursor += len(piece)
        spans.append((start, cursor))
    return "".join(parts), spans


def _map_offset_to_page_index(offset: int, spans: list[tuple[int, int]]) -> int:
    """Map a stream character offset to the owning 0-based page index in ``spans``."""
    lo, hi = 0, len(spans) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if offset < spans[mid][1]:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _lis_anchors(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return the longest strictly increasing subsequence by second coordinate."""
    if not pairs:
        return []
    tails: list[int] = []
    tail_indices: list[int] = []
    prev_index: list[int] = [-1] * len(pairs)

    for idx, (_, b_val) in enumerate(pairs):
        pos = bisect_left(tails, b_val)
        if pos == len(tails):
            tails.append(b_val)
            tail_indices.append(idx)
        else:
            tails[pos] = b_val
            tail_indices[pos] = idx
        if pos > 0:
            prev_index[idx] = tail_indices[pos - 1]

    result: list[tuple[int, int]] = []
    cur = tail_indices[-1]
    while cur != -1:
        result.append(pairs[cur])
        cur = prev_index[cur]
    result.reverse()
    return result


def _find_trigram_anchors(
    tokens_a: list[str],
    tokens_b: list[str],
    a_lo: int,
    a_hi: int,
    b_lo: int,
    b_hi: int,
    budget: WorkBudget,
) -> list[tuple[int, int]]:
    """Find non-overlapping unique 3-word shingle anchors inside a subrange."""
    nw_a = [i for i in range(a_lo, a_hi) if not tokens_a[i].isspace()]
    nw_b = [j for j in range(b_lo, b_hi) if not tokens_b[j].isspace()]
    if len(nw_a) < 3 or len(nw_b) < 3:
        return []
    if not budget.consume(len(nw_a) + len(nw_b)):
        return []

    grams_a: dict[tuple[str, str, str], int] = {}
    dup_a: set[tuple[str, str, str]] = set()
    for pos in range(len(nw_a) - 2):
        gram = (tokens_a[nw_a[pos]], tokens_a[nw_a[pos + 1]], tokens_a[nw_a[pos + 2]])
        if gram in grams_a:
            dup_a.add(gram)
        else:
            grams_a[gram] = pos

    grams_b: dict[tuple[str, str, str], int] = {}
    dup_b: set[tuple[str, str, str]] = set()
    for pos in range(len(nw_b) - 2):
        gram = (tokens_b[nw_b[pos]], tokens_b[nw_b[pos + 1]], tokens_b[nw_b[pos + 2]])
        if gram in grams_b:
            dup_b.add(gram)
        else:
            grams_b[gram] = pos

    candidates: list[tuple[int, int]] = []
    for pos_a in range(len(nw_a) - 2):
        gram = (tokens_a[nw_a[pos_a]], tokens_a[nw_a[pos_a + 1]], tokens_a[nw_a[pos_a + 2]])
        if gram in dup_a or gram in dup_b:
            continue
        pos_b = grams_b.get(gram)
        if pos_b is not None:
            candidates.append((pos_a, pos_b))

    lis = _lis_anchors(candidates)
    anchors: list[tuple[int, int]] = []
    last_a = -1
    last_b = -1
    for pos_a, pos_b in lis:
        for k in range(3):
            ta = nw_a[pos_a + k]
            tb = nw_b[pos_b + k]
            if ta > last_a and tb > last_b:
                anchors.append((ta, tb))
                last_a = ta
                last_b = tb
    return anchors


def _find_stream_anchors(
    tokens_a: list[str],
    tokens_b: list[str],
    a_lo: int,
    a_hi: int,
    b_lo: int,
    b_hi: int,
    budget: WorkBudget,
) -> list[tuple[int, int]]:
    """Compute strictly increasing non-whitespace token anchors via unique 1-grams + 3-grams."""
    if not budget.consume((a_hi - a_lo) + (b_hi - b_lo)):
        return []

    nw_a = [i for i in range(a_lo, a_hi) if not tokens_a[i].isspace()]
    nw_b = [j for j in range(b_lo, b_hi) if not tokens_b[j].isspace()]
    if not nw_a or not nw_b:
        return []

    pos_a_map: dict[str, int] = {}
    dup_a: set[str] = set()
    for idx in nw_a:
        tok = tokens_a[idx]
        if tok in pos_a_map:
            dup_a.add(tok)
        else:
            pos_a_map[tok] = idx

    pos_b_map: dict[str, int] = {}
    dup_b: set[str] = set()
    for idx in nw_b:
        tok = tokens_b[idx]
        if tok in pos_b_map:
            dup_b.add(tok)
        else:
            pos_b_map[tok] = idx

    unique_pairs: list[tuple[int, int]] = []
    for idx in nw_a:
        tok = tokens_a[idx]
        if tok in dup_a or tok in dup_b:
            continue
        tb = pos_b_map.get(tok)
        if tb is not None:
            unique_pairs.append((idx, tb))

    base_anchors = _lis_anchors(unique_pairs)

    # Refine any large gaps with unique 3-word shingle anchors.
    refined: list[tuple[int, int]] = []
    prev_a = a_lo
    prev_b = b_lo
    for anc_a, anc_b in (*base_anchors, (a_hi, b_hi)):
        gap_a = anc_a - prev_a
        gap_b = anc_b - prev_b
        if (
            not budget.incomplete
            and min(gap_a, gap_b) >= _STREAM_TRIGRAM_GAP_MIN
            and (gap_a * gap_b > CHAR_DIFF_PAIR_LIMIT or max(gap_a, gap_b) >= _STREAM_DIRECT_MATCH_MAX_TOKENS // 2)
        ):
            refined.extend(
                _find_trigram_anchors(tokens_a, tokens_b, prev_a, anc_a, prev_b, anc_b, budget)
            )
        if anc_a < a_hi and anc_b < b_hi:
            refined.append((anc_a, anc_b))
        prev_a = anc_a + 1
        prev_b = anc_b + 1

    return refined


def _diff_token_subrange(
    orig_stream: str,
    mod_stream: str,
    tokens_a: list[str],
    tokens_b: list[str],
    off_a: list[int],
    off_b: list[int],
    a_lo: int,
    a_hi: int,
    b_lo: int,
    b_hi: int,
    budget: WorkBudget,
    out: list[_Opcode],
) -> None:
    """Diff a bounded token subrange and append character-index opcodes to ``out``."""
    # Trim common prefix/suffix tokens in O(segment).
    prefix = 0
    min_len = min(a_hi - a_lo, b_hi - b_lo)
    while prefix < min_len and tokens_a[a_lo + prefix] == tokens_b[b_lo + prefix]:
        prefix += 1

    if prefix > 0:
        out.append(("equal", off_a[a_lo], off_a[a_lo + prefix], off_b[b_lo], off_b[b_lo + prefix]))
        a_lo += prefix
        b_lo += prefix

    suffix = 0
    rem_min = min(a_hi - a_lo, b_hi - b_lo)
    while suffix < rem_min and tokens_a[a_hi - 1 - suffix] == tokens_b[b_hi - 1 - suffix]:
        suffix += 1

    mid_a_hi = a_hi - suffix
    mid_b_hi = b_hi - suffix

    if a_lo < mid_a_hi or b_lo < mid_b_hi:
        if a_lo == mid_a_hi:
            out.append(("insert", off_a[a_lo], off_a[a_lo], off_b[b_lo], off_b[mid_b_hi]))
        elif b_lo == mid_b_hi:
            out.append(("delete", off_a[a_lo], off_a[mid_a_hi], off_b[b_lo], off_b[b_lo]))
        else:
            # Match on non-whitespace tokens only so spaces never reset SequenceMatcher's
            # contiguous run tracking or cause O(K^3) blowup on rewritten prose.
            nw_idx_a = [idx for idx in range(a_lo, mid_a_hi) if not tokens_a[idx].isspace()]
            nw_idx_b = [idx for idx in range(b_lo, mid_b_hi) if not tokens_b[idx].isspace()]

            if not nw_idx_a or not nw_idx_b:
                _emit_char_gap_opcodes(
                    orig_stream,
                    mod_stream,
                    off_a[a_lo],
                    off_a[mid_a_hi],
                    off_b[b_lo],
                    off_b[mid_b_hi],
                    budget,
                    out,
                )
            else:
                if not budget.incomplete and len(nw_idx_a) * len(nw_idx_b) <= CHAR_DIFF_PAIR_LIMIT:
                    nw_a = [tokens_a[idx] for idx in nw_idx_a]
                    nw_b = [tokens_b[idx] for idx in nw_idx_b]
                    counts_a = Counter(nw_a)
                    counts_b = Counter(nw_b)
                    high_freq = {
                        tok
                        for tok, count_b in counts_b.items()
                        if count_b * counts_a.get(tok, 0) >= _FALLBACK_HIGH_FREQ_PAIR_THRESHOLD
                    }
                    is_junk = high_freq.__contains__ if high_freq else None
                    nw_opcodes = _match_opcodes(nw_a, nw_b, budget, is_junk)
                else:
                    budget.incomplete = True
                    nw_opcodes = None

                if nw_opcodes is None:
                    ca1, ca2 = off_a[a_lo], off_a[mid_a_hi]
                    cb1, cb2 = off_b[b_lo], off_b[mid_b_hi]
                    for tag, sa1, sa2, sb1, sb2 in _linear_opcodes(
                        orig_stream[ca1:ca2], mod_stream[cb1:cb2]
                    ):
                        out.append((tag, ca1 + sa1, ca1 + sa2, cb1 + sb1, cb1 + sb2))
                else:
                    cur_a = a_lo
                    cur_b = b_lo
                    for tag, wa1, wa2, wb1, wb2 in nw_opcodes:
                        if tag != "equal":
                            continue
                        first_ia = nw_idx_a[wa1]
                        first_ib = nw_idx_b[wb1]
                        if cur_a < first_ia or cur_b < first_ib:
                            _emit_char_gap_opcodes(
                                orig_stream,
                                mod_stream,
                                off_a[cur_a],
                                off_a[first_ia],
                                off_b[cur_b],
                                off_b[first_ib],
                                budget,
                                out,
                            )

                        run_ca1 = off_a[first_ia]
                        run_cb1 = off_b[first_ib]
                        span = wa2 - wa1
                        for k in range(span - 1):
                            ia = nw_idx_a[wa1 + k]
                            ib = nw_idx_b[wb1 + k]
                            next_ia = nw_idx_a[wa1 + k + 1]
                            next_ib = nw_idx_b[wb1 + k + 1]
                            ws_ca1, ws_ca2 = off_a[ia + 1], off_a[next_ia]
                            ws_cb1, ws_cb2 = off_b[ib + 1], off_b[next_ib]
                            if orig_stream[ws_ca1:ws_ca2] != mod_stream[ws_cb1:ws_cb2]:
                                out.append(("equal", run_ca1, ws_ca1, run_cb1, ws_cb1))
                                _emit_char_gap_opcodes(
                                    orig_stream,
                                    mod_stream,
                                    ws_ca1,
                                    ws_ca2,
                                    ws_cb1,
                                    ws_cb2,
                                    budget,
                                    out,
                                )
                                run_ca1 = ws_ca2
                                run_cb1 = ws_cb2

                        last_ia = nw_idx_a[wa2 - 1]
                        last_ib = nw_idx_b[wb2 - 1]
                        out.append(
                            ("equal", run_ca1, off_a[last_ia + 1], run_cb1, off_b[last_ib + 1])
                        )
                        cur_a = last_ia + 1
                        cur_b = last_ib + 1

                    if cur_a < mid_a_hi or cur_b < mid_b_hi:
                        _emit_char_gap_opcodes(
                            orig_stream,
                            mod_stream,
                            off_a[cur_a],
                            off_a[mid_a_hi],
                            off_b[cur_b],
                            off_b[mid_b_hi],
                            budget,
                            out,
                        )

    if suffix > 0:
        out.append(("equal", off_a[mid_a_hi], off_a[a_hi], off_b[mid_b_hi], off_b[b_hi]))


def _diff_stream_opcodes(
    orig_stream: str,
    mod_stream: str,
    budget: WorkBudget,
) -> list[_Opcode]:
    """Token-anchored two-stage diff on full text streams within ``WorkBudget``."""
    if orig_stream == mod_stream:
        return [("equal", 0, len(orig_stream), 0, len(mod_stream))] if orig_stream else []
    if not orig_stream:
        return [("insert", 0, 0, 0, len(mod_stream))]
    if not mod_stream:
        return [("delete", 0, len(orig_stream), 0, 0)]
    if budget.incomplete or not budget.consume(len(orig_stream) + len(mod_stream)):
        budget.incomplete = True
        return _linear_opcodes(orig_stream, mod_stream)

    tokens_a = _WORD_TOKEN_RE.findall(orig_stream)
    tokens_b = _WORD_TOKEN_RE.findall(mod_stream)

    off_a = [0]
    for tok in tokens_a:
        off_a.append(off_a[-1] + len(tok))
    off_b = [0]
    for tok in tokens_b:
        off_b.append(off_b[-1] + len(tok))

    len_a = len(tokens_a)
    len_b = len(tokens_b)
    prefix = 0
    min_len = min(len_a, len_b)
    while prefix < min_len and tokens_a[prefix] == tokens_b[prefix]:
        prefix += 1

    suffix = 0
    rem_min = min(len_a - prefix, len_b - prefix)
    while suffix < rem_min and tokens_a[len_a - 1 - suffix] == tokens_b[len_b - 1 - suffix]:
        suffix += 1

    raw_opcodes: list[_Opcode] = []
    if prefix > 0:
        raw_opcodes.append(("equal", 0, off_a[prefix], 0, off_b[prefix]))

    a_lo, a_hi = prefix, len_a - suffix
    b_lo, b_hi = prefix, len_b - suffix

    if a_lo < a_hi or b_lo < b_hi:
        if a_lo == a_hi:
            raw_opcodes.append(("insert", off_a[a_lo], off_a[a_lo], off_b[b_lo], off_b[b_hi]))
        elif b_lo == b_hi:
            raw_opcodes.append(("delete", off_a[a_lo], off_a[a_hi], off_b[b_lo], off_b[b_lo]))
        elif (
            (a_hi - a_lo) + (b_hi - b_lo) <= _STREAM_DIRECT_MATCH_MAX_TOKENS
            and (a_hi - a_lo) * (b_hi - b_lo) <= CHAR_DIFF_PAIR_LIMIT
        ):
            _diff_token_subrange(
                orig_stream,
                mod_stream,
                tokens_a,
                tokens_b,
                off_a,
                off_b,
                a_lo,
                a_hi,
                b_lo,
                b_hi,
                budget,
                raw_opcodes,
            )
        else:
            anchors = _find_stream_anchors(tokens_a, tokens_b, a_lo, a_hi, b_lo, b_hi, budget)
            prev_a, prev_b = a_lo, b_lo
            for anc_a, anc_b in anchors:
                _diff_token_subrange(
                    orig_stream,
                    mod_stream,
                    tokens_a,
                    tokens_b,
                    off_a,
                    off_b,
                    prev_a,
                    anc_a,
                    prev_b,
                    anc_b,
                    budget,
                    raw_opcodes,
                )
                raw_opcodes.append(
                    ("equal", off_a[anc_a], off_a[anc_a + 1], off_b[anc_b], off_b[anc_b + 1])
                )
                prev_a = anc_a + 1
                prev_b = anc_b + 1
            _diff_token_subrange(
                orig_stream,
                mod_stream,
                tokens_a,
                tokens_b,
                off_a,
                off_b,
                prev_a,
                a_hi,
                prev_b,
                b_hi,
                budget,
                raw_opcodes,
            )

    if suffix > 0:
        raw_opcodes.append(("equal", off_a[a_hi], off_a[len_a], off_b[b_hi], off_b[len_b]))

    return _merge_opcodes(raw_opcodes)


def _slice_opcodes_to_pdf_pages(
    char_opcodes: list[_Opcode],
    mod_page_spans: list[tuple[int, int]],
) -> list[list[_Opcode]]:
    """Partition stream character opcodes into per-PDF-page slices with 100% text reconstruction."""
    num_pages = len(mod_page_spans)
    page_opcodes: list[list[_Opcode]] = [[] for _ in range(num_pages)]
    if num_pages == 0:
        return page_opcodes

    page_idx = 0
    for tag, a1, a2, b1, b2 in char_opcodes:
        if tag == "delete":
            while page_idx + 1 < num_pages and b1 > mod_page_spans[page_idx][1]:
                page_idx += 1
            page_opcodes[page_idx].append(("delete", a1, a2, b1, b2))
            continue

        if tag == "equal":
            while b1 < b2:
                while page_idx + 1 < num_pages and b1 >= mod_page_spans[page_idx][1]:
                    page_idx += 1
                pb_end = mod_page_spans[page_idx][1]
                take = min(b2 - b1, pb_end - b1)
                page_opcodes[page_idx].append(("equal", a1, a1 + take, b1, b1 + take))
                a1 += take
                b1 += take
            continue

        if tag == "insert":
            while b1 < b2:
                while page_idx + 1 < num_pages and b1 >= mod_page_spans[page_idx][1]:
                    page_idx += 1
                pb_end = mod_page_spans[page_idx][1]
                take = min(b2 - b1, pb_end - b1)
                page_opcodes[page_idx].append(("insert", a1, a1, b1, b1 + take))
                b1 += take
            continue

        # tag == "replace"
        while b1 < b2:
            while page_idx + 1 < num_pages and b1 >= mod_page_spans[page_idx][1]:
                page_idx += 1
            pb_end = mod_page_spans[page_idx][1]
            if b2 <= pb_end:
                if a1 < a2:
                    page_opcodes[page_idx].append(("replace", a1, a2, b1, b2))
                else:
                    page_opcodes[page_idx].append(("insert", a1, a1, b1, b2))
                a1 = a2
                b1 = b2
            else:
                take_b = pb_end - b1
                rem_a = a2 - a1
                take_a = max(0, min(rem_a, round(rem_a * take_b / (b2 - b1))))
                if take_a > 0:
                    page_opcodes[page_idx].append(("replace", a1, a1 + take_a, b1, pb_end))
                else:
                    page_opcodes[page_idx].append(("insert", a1, a1, b1, pb_end))
                a1 += take_a
                b1 = pb_end

    return page_opcodes


def _diff_signature_opcodes(
    original: str, modified: str, signatures: list[SignatureRange], budget: WorkBudget,
) -> tuple[list[_Opcode], dict[_Opcode, int]]:
    """Compare body text first, then restore the appearance as isolated insertions."""
    if not signatures:
        return _diff_stream_opcodes(original, modified, budget), {}

    body, spans = signature_body(modified, signatures)
    body_offsets = [0]
    for start, end in spans:
        body_offsets.append(body_offsets[-1] + end - start)
    slices = _slice_opcodes_to_pdf_pages(
        _diff_stream_opcodes(original, body, budget), list(pairwise(body_offsets)),
    )
    opcodes: list[_Opcode] = []
    signature_ops: dict[_Opcode, int] = {}
    original_offset = 0
    for index, ((start, _), ops) in enumerate(zip(spans, slices, strict=True)):
        shift = start - body_offsets[index]
        opcodes.extend((tag, a1, a2, b1 + shift, b2 + shift) for tag, a1, a2, b1, b2 in ops)
        if ops:
            original_offset = ops[-1][2]
        if index < len(signatures):
            sig_start, sig_end, group = signatures[index]
            op = ("insert", original_offset, original_offset, sig_start, sig_end)
            opcodes.append(op)
            signature_ops[op] = group
    return opcodes, signature_ops


def _group_signature_changes(
    changes: list[DiffChange], groups: list[int | None],
) -> list[DiffChange]:
    result: list[DiffChange] = []
    positions: dict[tuple[int | None, int], int] = {}
    for change, group in zip(changes, groups, strict=True):
        if group is None:
            result.append(change)
            continue
        key = (change.page_modified, group)
        if key in positions:
            first = result[positions[key]]
            first.modified_text += change.modified_text
            first.inserted_chars += change.inserted_chars
            first.tokens.extend(change.tokens)
        else:
            change.change_type = ChangeType.SIGNATURE_ADDED
            change.context_before = change.context_after = ""
            positions[key] = len(result)
            result.append(change)
    return result


def _added_page_signature_changes(
    page: ExtractedPage, ranges: list[SignatureRange], *, sequence: int,
) -> list[DiffChange]:
    changes = []
    for start, end, _ in ranges:
        changes.append(_build_group_change(
            [("insert", 0, 0, start, end)],
            chunk_a="", chunk_b=page.raw_text, raw_a="", raw_b=page.raw_text,
            base_a=0, base_b=0, page_original=None, page_modified=page.page_num,
            change_id=f"chg-{sequence + len(changes) + 1:04d}",
        ))
    changes = _group_signature_changes(changes, [group for _, _, group in ranges])
    for index, change in enumerate(changes, start=sequence + 1):
        change.id = f"chg-{index:04d}"
    return changes


def _page_opcode_evidence(
    ops: list[_Opcode], original: str, modified: str,
) -> tuple[list[DiffToken], str, int, int, int]:
    tokens: list[DiffToken] = []
    orig_parts: list[str] = []
    matched = deleted = inserted = 0
    for tag, a1, a2, b1, b2 in ops:
        old, new = original[a1:a2], modified[b1:b2]
        if tag == "equal":
            matched += len(old)
            orig_parts.append(old)
            _append_token(tokens, DiffTokenOp.EQUAL, old)
        else:
            if old:
                deleted += len(old)
                orig_parts.append(old)
                _append_token(tokens, DiffTokenOp.DELETE, old)
            if new:
                inserted += len(new)
                _append_token(tokens, DiffTokenOp.INSERT, new)
    return tokens, "".join(orig_parts), matched, deleted, inserted


def _split_covered_deletions(
    opcodes: list[_Opcode], runs: list[list[StreamMember]],
) -> list[_Opcode]:
    """Give removed PDF pages their own detail IDs while retaining the target anchor."""
    by_opcode: dict[_Opcode, list[_Opcode]] = {}
    for run in runs:
        for member in run:
            for opcode, piece in member.pieces:
                if piece != opcode:
                    by_opcode.setdefault(opcode, []).append(piece)
    if not by_opcode:
        return opcodes

    result: list[_Opcode] = []
    for op in opcodes:
        if op not in by_opcode:
            result.append(op)
            continue
        tag, cursor, end, b1, b2 = op
        for piece in by_opcode[op]:
            if cursor < piece[1]:
                result.append((tag, cursor, piece[1], b1, b2))
            result.append(piece)
            cursor = piece[2]
        if cursor < end:
            result.append((tag, cursor, end, b1, b2))
    return result


def _stream_change_details(
    char_opcodes: list[_Opcode], page_opcodes: list[list[_Opcode]],
    original: str, modified: str,
    orig_spans: list[tuple[int, int]], mod_spans: list[tuple[int, int]],
    doc_a: ExtractedDocument, doc_b: ExtractedDocument, page_diffs: list[PageDiffSummary],
    *, incomplete: bool, signature_ops: dict[_Opcode, int] | None = None,
) -> tuple[list[DiffChange], list[PageCoverage]]:
    word_text = doc_a.source_format == "docx"
    signature_ops = signature_ops or {}
    source_runs: list[list[StreamMember]] = []
    target_runs: list[list[StreamMember]] = []
    if not incomplete:
        source_runs = stream_page_coverage(
            char_opcodes, original, modified, doc_a.pages, orig_spans,
            side="original", word_text=word_text,
        )
        target_runs = stream_page_coverage(
            [op for op in char_opcodes if op not in signature_ops] if signature_ops else char_opcodes,
            original, modified, doc_b.pages, mod_spans, side="modified",
        )
    split_ops = _split_covered_deletions(char_opcodes, source_runs)
    if split_ops is not char_opcodes:
        page_opcodes = _slice_opcodes_to_pdf_pages(split_ops, mod_spans) if mod_spans else [split_ops]

    isolated = {
        piece for runs in (source_runs, target_runs) for run in runs
        for member in run for _, piece in member.pieces
    }
    isolated.update(signature_ops)
    referenced: dict[_Opcode, tuple[int, int | None]] = {}
    changes: list[DiffChange] = []
    signature_groups: list[int | None] = []
    for slot_index, ops in enumerate(page_opcodes):
        page_diff = page_diffs[slot_index] if page_diffs else None
        groups = _group_chunk_opcodes(ops, original, isolated)
        if page_diff is not None:
            page_diff.change_count = len(groups)
        for group in groups:
            start = group[0][1]
            orig_page = None
            orig_base = 0
            if not word_text and doc_a.pages:
                lookup = start - 1 if start > 0 and start == len(original) else start
                orig_index = (
                    _map_offset_to_page_index(lookup, orig_spans)
                    if page_diff is not None or group[0] in isolated else 0
                )
                orig_page = doc_a.pages[orig_index].page_num
                orig_base = orig_spans[orig_index][0]

            if group[0] in isolated:
                referenced[group[0]] = (len(changes), slot_index if page_diff is not None else None)
            change = _build_group_change(
                group, chunk_a=original, chunk_b=modified, raw_a=original, raw_b=modified,
                base_a=0, base_b=0, page_original=orig_page,
                page_modified=page_diff.page_modified if page_diff is not None else None,
                change_id=f"chg-{len(changes) + 1:04d}",
            )
            change.char_offset_original = max(0, change.char_offset_original - orig_base)
            if page_diff is not None:
                change.char_offset_modified = max(0, change.char_offset_modified - mod_spans[slot_index][0])
            changes.append(change)
            if signature_ops:
                signature_groups.append(signature_ops.get(group[0]))

    coverage: list[tuple[int, PageCoverage]] = []
    sides: tuple[DocumentSide, ...] = ("original", "modified")
    for side, runs in zip(sides, (source_runs, target_runs), strict=True):
        for run in runs:
            members = []
            for member in run:
                positions = [referenced[piece] for _, piece in member.pieces]
                anchor = positions[0][1]
                members.append(PageGroupMember(
                    page_num=member.page_num, page_kind=member.page_kind, partial=member.partial,
                    slot_index=anchor if word_text and side == "original" else member.slot_index,
                    change_ids=[changes[index].id for index, _ in positions],
                ))
            coverage.append((
                referenced[run[0].pieces[0][1]][0], PageCoverage(document_side=side, members=members),
            ))
    coverage.sort(key=lambda entry: entry[0])
    if signature_ops:
        changes = _group_signature_changes(changes, signature_groups)
        page_counts = Counter(change.page_modified for change in changes)
        for page in page_diffs:
            page.change_count = page_counts[page.page_modified]
    return changes, [item for _, item in coverage]


def _compute_stream_vs_pdf_diff(
    doc_a: ExtractedDocument,
    doc_b: ExtractedDocument,
    signatures: list[dict[int, int]],
) -> DiffResult:
    """Compare a continuous original stream (Word .docx or Font-Drift PDF) against PDF pages."""
    pages_a = doc_a.pages
    pages_b = doc_b.pages
    is_docx_source = doc_a.source_format == "docx"

    orig_texts, mod_texts = _deduplicate_pdf_headers_footers(doc_a, doc_b, signatures=signatures)
    orig_stream, orig_page_spans = _join_page_stream(orig_texts)
    mod_stream, mod_page_spans = _join_page_stream(mod_texts)

    budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    warnings: list[str] = []

    ranges = [
        (base + start, base + end, group)
        for text, groups, (base, _) in zip(mod_texts, signatures, mod_page_spans, strict=True)
        for start, end, group in signature_ranges(text, groups)
    ]
    char_opcodes, signature_ops = _diff_signature_opcodes(orig_stream, mod_stream, ranges, budget)
    if budget.incomplete:
        warnings.append(
            "Stream-to-pages diff work budget exceeded; used a limited linear comparison."
        )

    # Edge case: PDF has 0 pages.
    if not pages_b:
        changes, coverage = _stream_change_details(
            char_opcodes, [char_opcodes], orig_stream, mod_stream, orig_page_spans,
            mod_page_spans, doc_a, doc_b, [], incomplete=bool(warnings),
        )
        total_deleted = len(orig_stream)
        norm_orig = _normalize_content(orig_stream)
        exact = orig_stream == ""
        norm_exact = norm_orig == ""
        similarity = SimilarityMetrics(
            strict_similarity=100.0 if exact else 0.0,
            normalized_similarity=100.0 if norm_exact else 0.0,
            strict_exact_match=exact,
            normalized_exact_match=norm_exact,
            original_char_count=len(orig_stream),
            modified_char_count=0,
            total_deleted_chars=total_deleted,
            total_inserted_chars=0,
        )
        return DiffResult(
            alignments=[],
            page_diffs=[],
            changes=changes,
            similarity=similarity,
            incomplete=bool(warnings),
            warnings=warnings,
            page_coverage=coverage,
        )

    page_opcodes = _slice_opcodes_to_pdf_pages(char_opcodes, mod_page_spans)

    resolved_alignments: list[PageAlignment] = []
    page_diffs: list[PageDiffSummary] = []
    total_matched_strict = 0
    total_deleted = 0
    total_inserted = 0

    for slot_index, (page_b, ops) in enumerate(zip(pages_b, page_opcodes, strict=True)):
        pb_start, pb_end = mod_page_spans[slot_index]
        page_mod_slice = mod_stream[pb_start:pb_end]

        first_orig_offset = next((a1 for _, a1, a2, _, _ in ops if a2 > a1), None)
        inline_tokens, page_orig_slice, matched_strict_k, del_k, ins_k = _page_opcode_evidence(
            ops, orig_stream, mod_stream
        )
        total_matched_strict += matched_strict_k
        total_deleted += del_k
        total_inserted += ins_k

        strict_sim_k = compute_similarity_pct(page_orig_slice, page_mod_slice, matched_strict_k)
        norm_a_k = _normalize_content(page_orig_slice)
        norm_b_k = _normalize_content(page_mod_slice)
        page_norm_budget = WorkBudget(DIFF_PAGE_WORK_LIMIT, budget)
        if norm_a_k == norm_b_k:
            norm_sim_k = 100.0
        else:
            norm_ops_k = _diff_stream_opcodes(norm_a_k, norm_b_k, page_norm_budget)
            matched_norm_k = sum(a2 - a1 for t, a1, a2, _, _ in norm_ops_k if t == "equal")
            norm_sim_k = compute_similarity_pct(norm_a_k, norm_b_k, matched_norm_k)
            if page_norm_budget.incomplete and not warnings:
                warnings.append(
                    f"Modified page {page_b.page_num}: stream normalized diff work budget exceeded; "
                    "used a limited linear comparison."
                )

        exact_k = page_orig_slice == page_mod_slice
        status_k: PageStatus = "matched" if exact_k else "modified"

        if is_docx_source or not pages_a:
            slot_page_orig: int | None = None
            ext_method_orig = pages_a[0].extraction_method if pages_a else None
        else:
            if first_orig_offset is not None:
                orig_idx = _map_offset_to_page_index(first_orig_offset, orig_page_spans)
            else:
                orig_idx = min(slot_index, len(pages_a) - 1)
            slot_page_orig = pages_a[orig_idx].page_num
            ext_method_orig = pages_a[orig_idx].extraction_method

        resolved_alignments.append(
            PageAlignment(
                slot_index=slot_index,
                page_original=slot_page_orig,
                page_modified=page_b.page_num,
                status=status_k,
                strict_similarity=strict_sim_k,
                normalized_similarity=norm_sim_k,
                exact_match=exact_k,
                incomplete=budget.incomplete or page_norm_budget.incomplete,
            )
        )
        page_diffs.append(
            PageDiffSummary(
                slot_index=slot_index,
                page_original=slot_page_orig,
                page_modified=page_b.page_num,
                status=status_k,
                strict_similarity=strict_sim_k,
                normalized_similarity=norm_sim_k,
                exact_match=exact_k,
                change_count=0,
                deleted_chars=del_k,
                inserted_chars=ins_k,
                extraction_method_original=ext_method_orig,
                extraction_method_modified=page_b.extraction_method,
                inline_tokens=inline_tokens,
            )
        )

    strict_exact = orig_stream == mod_stream
    strict_similarity = compute_similarity_pct(orig_stream, mod_stream, total_matched_strict)

    norm_orig_stream = _normalize_content(orig_stream)
    norm_mod_stream = _normalize_content(mod_stream)
    norm_exact = norm_orig_stream == norm_mod_stream
    if norm_exact:
        normalized_similarity = 100.0
    else:
        norm_budget = WorkBudget(DIFF_TASK_WORK_LIMIT, budget)
        norm_opcodes = _diff_stream_opcodes(norm_orig_stream, norm_mod_stream, norm_budget)
        matched_norm_total = sum(a2 - a1 for t, a1, a2, _, _ in norm_opcodes if t == "equal")
        normalized_similarity = compute_similarity_pct(
            norm_orig_stream, norm_mod_stream, matched_norm_total
        )
        if norm_budget.incomplete and not warnings:
            warnings.append(
                "Stream-to-pages normalized diff work budget exceeded; used a limited linear comparison."
            )

    if warnings:
        for alignment in resolved_alignments:
            alignment.incomplete = True

    similarity = SimilarityMetrics(
        strict_similarity=strict_similarity,
        normalized_similarity=normalized_similarity,
        strict_exact_match=strict_exact,
        normalized_exact_match=norm_exact,
        original_char_count=len(orig_stream),
        modified_char_count=len(mod_stream),
        total_deleted_chars=total_deleted,
        total_inserted_chars=total_inserted,
    )

    all_changes, coverage = _stream_change_details(
        char_opcodes, page_opcodes, orig_stream, mod_stream, orig_page_spans,
        mod_page_spans, doc_a, doc_b, page_diffs, incomplete=bool(warnings), signature_ops=signature_ops,
    )
    return DiffResult(
        alignments=resolved_alignments,
        page_diffs=page_diffs,
        changes=all_changes,
        similarity=similarity,
        incomplete=bool(warnings),
        warnings=warnings,
        page_coverage=coverage,
    )


def compute_diff(
    doc_a: ExtractedDocument,
    doc_b: ExtractedDocument,
    alignments: list[PageAlignment] | None = None,
    *,
    stream_vs_pages: bool = False,
) -> DiffResult:
    """Align pages, execute two-stage exact diffing, and calculate document similarity metrics."""
    signatures = added_signature_lines(doc_a, doc_b)
    if stream_vs_pages or (
        alignments is None and doc_a.source_format == "docx" and doc_b.source_format == "pdf"
    ):
        return _compute_stream_vs_pdf_diff(doc_a, doc_b, signatures)

    pages_a = doc_a.pages
    pages_b = doc_b.pages
    ranges_by_page = {
        page.page_num: signature_ranges(page.raw_text, groups)
        for page, groups in zip(pages_b, signatures, strict=True) if groups
    }

    page_pairs: list[tuple[int, ExtractedPage | None, ExtractedPage | None]] = []
    align_budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    diff_budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    warnings: list[str] = []
    if alignments is None:
        alignment_targets = []
        for page in pages_b:
            if ranges := ranges_by_page.get(page.page_num):
                raw_body, _ = signature_body(page.raw_text, ranges)
                page = page.model_copy(update={"raw_text": raw_body, "normalized_text": _normalize_content(raw_body)})
            alignment_targets.append(page)
        aligned_indices = _align_page_indices(
            pages_a, alignment_targets, budget=align_budget, warnings=warnings
        )
        for slot_index, (idx_a, idx_b) in enumerate(aligned_indices):
            page_a = pages_a[idx_a] if idx_a is not None else None
            page_b = pages_b[idx_b] if idx_b is not None else None
            page_pairs.append((slot_index, page_a, page_b))
    else:
        if any(alignment.incomplete for alignment in alignments):
            warnings.append("Precomputed page alignment used a limited diff because of the work budget.")
        pages_a_by_num = {page.page_num: page for page in pages_a}
        pages_b_by_num = {page.page_num: page for page in pages_b}
        for alignment in alignments:
            page_a = (
                pages_a_by_num.get(alignment.page_original)
                if alignment.page_original is not None
                else None
            )
            page_b = (
                pages_b_by_num.get(alignment.page_modified)
                if alignment.page_modified is not None
                else None
            )
            page_pairs.append((alignment.slot_index, page_a, page_b))

    alignment_incomplete = bool(warnings)
    resolved_alignments: list[PageAlignment] = []
    page_diffs: list[PageDiffSummary] = []
    all_changes: list[DiffChange] = []

    total_orig_strict_chars = sum(len(page.raw_text) for page in pages_a)
    total_mod_strict_chars = sum(len(page.raw_text) for page in pages_b)
    total_orig_norm_chars = sum(len(page.normalized_text) for page in pages_a)
    total_mod_norm_chars = sum(len(page.normalized_text) for page in pages_b)

    total_matched_strict_chars = 0
    total_matched_norm_chars = 0
    total_deleted_chars = 0
    total_inserted_chars = 0

    all_strict_matched = (
        len(pages_a) == len(pages_b) and doc_a.page_count == doc_b.page_count
    )
    all_norm_matched = (
        len(pages_a) == len(pages_b) and doc_a.page_count == doc_b.page_count
    )

    for slot_index, page_a, page_b in page_pairs:
        if page_a is not None and page_b is not None:
            page_budget = WorkBudget(DIFF_PAGE_WORK_LIMIT, diff_budget)
            if page_a.raw_text == page_b.raw_text:
                strict_sim = 100.0
                matched_strict = len(page_a.raw_text)
                total_matched_strict_chars += matched_strict

                if page_a.normalized_text == page_b.normalized_text:
                    matched_norm = len(page_a.normalized_text)
                    norm_sim = 100.0
                else:
                    matched_norm = _count_matched_chars_text(
                        page_a.normalized_text, page_b.normalized_text, page_budget
                    )
                    norm_sim = compute_similarity_pct(
                        page_a.normalized_text, page_b.normalized_text, matched_norm
                    )
                    all_norm_matched = False
                total_matched_norm_chars += matched_norm

                inline_tokens = (
                    [DiffToken(op=DiffTokenOp.EQUAL, text=page_a.raw_text)]
                    if page_a.raw_text
                    else []
                )
                resolved_alignments.append(
                    PageAlignment(
                        slot_index=slot_index,
                        page_original=page_a.page_num,
                        page_modified=page_b.page_num,
                        status="matched",
                        strict_similarity=strict_sim,
                        normalized_similarity=norm_sim,
                        exact_match=True,
                    )
                )
                page_diffs.append(
                    PageDiffSummary(
                        slot_index=slot_index,
                        page_original=page_a.page_num,
                        page_modified=page_b.page_num,
                        status="matched",
                        strict_similarity=strict_sim,
                        normalized_similarity=norm_sim,
                        exact_match=True,
                        change_count=0,
                        deleted_chars=0,
                        inserted_chars=0,
                        extraction_method_original=page_a.extraction_method,
                        extraction_method_modified=page_b.extraction_method,
                        inline_tokens=inline_tokens,
                    )
                )
            else:
                all_strict_matched = False
                page_changes, inline_tokens, matched_strict, del_chars, ins_chars = (
                    _diff_modified_page(
                        page_a, page_b, start_change_seq=len(all_changes), budget=page_budget,
                        signatures=ranges_by_page.get(page_b.page_num),
                    )
                )
                all_changes.extend(page_changes)
                total_matched_strict_chars += matched_strict
                total_deleted_chars += del_chars
                total_inserted_chars += ins_chars

                strict_sim = compute_similarity_pct(
                    page_a.raw_text, page_b.raw_text, matched_strict
                )

                if page_a.normalized_text == page_b.normalized_text:
                    matched_norm = len(page_a.normalized_text)
                    norm_sim = 100.0
                elif (
                    page_a.normalized_text == page_a.raw_text
                    and page_b.normalized_text == page_b.raw_text
                ):
                    matched_norm = matched_strict
                    norm_sim = strict_sim
                    all_norm_matched = False
                else:
                    matched_norm = _count_matched_chars_text(
                        page_a.normalized_text, page_b.normalized_text, page_budget
                    )
                    norm_sim = compute_similarity_pct(
                        page_a.normalized_text, page_b.normalized_text, matched_norm
                    )
                    all_norm_matched = False
                total_matched_norm_chars += matched_norm

                resolved_alignments.append(
                    PageAlignment(
                        slot_index=slot_index,
                        page_original=page_a.page_num,
                        page_modified=page_b.page_num,
                        status="modified",
                        strict_similarity=strict_sim,
                        normalized_similarity=norm_sim,
                        exact_match=False,
                    )
                )
                page_diffs.append(
                    PageDiffSummary(
                        slot_index=slot_index,
                        page_original=page_a.page_num,
                        page_modified=page_b.page_num,
                        status="modified",
                        strict_similarity=strict_sim,
                        normalized_similarity=norm_sim,
                        exact_match=False,
                        change_count=len(page_changes),
                        deleted_chars=del_chars,
                        inserted_chars=ins_chars,
                        extraction_method_original=page_a.extraction_method,
                        extraction_method_modified=page_b.extraction_method,
                        inline_tokens=inline_tokens,
                    )
                )
            if page_budget.incomplete:
                warnings.append(
                    f"Original page {page_a.page_num} / modified page {page_b.page_num}: "
                    "diff work budget exceeded, used a limited linear comparison."
                )
                resolved_alignments[-1].incomplete = True
        elif page_a is not None:
            all_strict_matched = False
            all_norm_matched = False
            del_chars = len(page_a.raw_text)
            total_deleted_chars += del_chars
            tokens = (
                [DiffToken(op=DiffTokenOp.DELETE, text=page_a.raw_text)]
                if page_a.raw_text
                else []
            )
            seq = len(all_changes) + 1
            all_changes.append(
                DiffChange(
                    id=f"chg-{seq:04d}",
                    page_original=page_a.page_num,
                    page_modified=None,
                    change_type=ChangeType.PAGE_REMOVED,
                    original_text=page_a.raw_text,
                    modified_text="",
                    context_before="",
                    context_after="",
                    char_offset_original=0,
                    char_offset_modified=0,
                    deleted_chars=del_chars,
                    inserted_chars=0,
                    tokens=tokens,
                    risk_level=RiskLevel.LOW,
                )
            )
            resolved_alignments.append(
                PageAlignment(
                    slot_index=slot_index,
                    page_original=page_a.page_num,
                    page_modified=None,
                    status="removed",
                    strict_similarity=0.0,
                    normalized_similarity=0.0,
                    exact_match=False,
                )
            )
            page_diffs.append(
                PageDiffSummary(
                    slot_index=slot_index,
                    page_original=page_a.page_num,
                    page_modified=None,
                    status="removed",
                    strict_similarity=0.0,
                    normalized_similarity=0.0,
                    exact_match=False,
                    change_count=1,
                    deleted_chars=del_chars,
                    inserted_chars=0,
                    extraction_method_original=page_a.extraction_method,
                    extraction_method_modified=None,
                    inline_tokens=tokens,
                )
            )
        elif page_b is not None:
            all_strict_matched = False
            all_norm_matched = False
            ins_chars = len(page_b.raw_text)
            total_inserted_chars += ins_chars
            signatures_on_page = ranges_by_page.get(page_b.page_num, [])
            page_body, _ = signature_body(page_b.raw_text, signatures_on_page)
            tokens = (
                [DiffToken(op=DiffTokenOp.INSERT, text=page_b.raw_text)]
                if page_b.raw_text
                else []
            )
            seq = len(all_changes) + 1
            all_changes.append(
                DiffChange(
                    id=f"chg-{seq:04d}",
                    page_original=None,
                    page_modified=page_b.page_num,
                    change_type=ChangeType.PAGE_ADDED,
                    original_text="",
                    modified_text=page_body,
                    context_before="",
                    context_after="",
                    char_offset_original=0,
                    char_offset_modified=0,
                    deleted_chars=0,
                    inserted_chars=len(page_body),
                    tokens=[DiffToken(op=DiffTokenOp.INSERT, text=page_body)] if page_body else [],
                    risk_level=RiskLevel.LOW,
                )
            )
            signature_changes = _added_page_signature_changes(page_b, signatures_on_page, sequence=seq)
            all_changes.extend(signature_changes)
            resolved_alignments.append(
                PageAlignment(
                    slot_index=slot_index,
                    page_original=None,
                    page_modified=page_b.page_num,
                    status="added",
                    strict_similarity=0.0,
                    normalized_similarity=0.0,
                    exact_match=False,
                )
            )
            page_diffs.append(
                PageDiffSummary(
                    slot_index=slot_index,
                    page_original=None,
                    page_modified=page_b.page_num,
                    status="added",
                    strict_similarity=0.0,
                    normalized_similarity=0.0,
                    exact_match=False,
                    change_count=1 + len(signature_changes),
                    deleted_chars=0,
                    inserted_chars=ins_chars,
                    extraction_method_original=None,
                    extraction_method_modified=page_b.extraction_method,
                    inline_tokens=tokens,
                )
            )

    has_empty_side = (len(pages_a) == 0) != (len(pages_b) == 0)
    strict_similarity = _compute_total_similarity_pct(
        total_orig_strict_chars,
        total_mod_strict_chars,
        total_matched_strict_chars,
        exact_match=all_strict_matched,
        has_empty_side=has_empty_side,
    )
    normalized_similarity = _compute_total_similarity_pct(
        total_orig_norm_chars,
        total_mod_norm_chars,
        total_matched_norm_chars,
        exact_match=all_norm_matched,
        has_empty_side=has_empty_side,
    )

    similarity = SimilarityMetrics(
        strict_similarity=strict_similarity,
        normalized_similarity=normalized_similarity,
        strict_exact_match=all_strict_matched,
        normalized_exact_match=all_norm_matched,
        original_char_count=total_orig_strict_chars,
        modified_char_count=total_mod_strict_chars,
        total_deleted_chars=total_deleted_chars,
        total_inserted_chars=total_inserted_chars,
    )

    if alignment_incomplete:
        for alignment in resolved_alignments:
            alignment.incomplete = True

    return DiffResult(
        alignments=resolved_alignments,
        page_diffs=page_diffs,
        changes=all_changes,
        similarity=similarity,
        incomplete=bool(warnings),
        warnings=warnings,
        page_coverage=aligned_page_coverage(resolved_alignments, all_changes),
    )


__all__ = [
    "CHAR_DIFF_PAIR_LIMIT",
    "CONTEXT_CHARS",
    "DiffResult",
    "EXACT_PAGE_RATIO_MAX_CHARS",
    "GROUP_GAP_MAX_CHARS",
    "PAGE_MATCH_THRESHOLD",
    "align_pages",
    "compute_diff",
    "compute_similarity_pct",
]
