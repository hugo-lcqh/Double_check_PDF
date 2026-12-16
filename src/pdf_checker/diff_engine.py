"""Page alignment, two-stage exact diffing, and strict/normalized similarity metrics."""

from __future__ import annotations

import difflib
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import TypeAlias

from pydantic import BaseModel, Field

from pdf_checker.models import (
    ChangeType,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    ExtractedDocument,
    ExtractedPage,
    PageAlignment,
    PageDiffSummary,
    PageStatus,
    RiskLevel,
    SimilarityMetrics,
    WorkBudget,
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
_FALLBACK_HIGH_FREQ_PAIR_THRESHOLD: int = 2_500
_STAGE1_BLANK_LINE_GUARD: int = 50
DIFF_PAGE_WORK_LIMIT = 8_000_000
DIFF_TASK_WORK_LIMIT = 40_000_000
_WORD_TOKEN_RE = re.compile(r"\S+|\s+")

_Opcode: TypeAlias = tuple[str, int, int, int, int]


class DiffResult(BaseModel):
    """Complete diff output returned by ``compute_diff``."""

    alignments: list[PageAlignment] = Field(default_factory=list)
    page_diffs: list[PageDiffSummary] = Field(default_factory=list)
    changes: list[DiffChange] = Field(default_factory=list)
    similarity: SimilarityMetrics
    incomplete: bool = False
    warnings: list[str] = Field(default_factory=list)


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
    counter_a: Counter[str],
    counter_b: Counter[str],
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

    def count_page(page: ExtractedPage, page_budget: WorkBudget) -> Counter[str] | None:
        if not page_budget.consume(len(page.normalized_text)):
            warnings.append(f"Page {page.page_num}: page-alignment Counter budget exceeded.")
            return None
        return Counter(page.normalized_text)

    counters_b = [count_page(page, WorkBudget(DIFF_PAGE_WORK_LIMIT, budget)) for page in pages_b]
    allow_exact = (m * n) <= EXACT_ALIGNMENT_CELL_LIMIT

    # Matchable pairs receive positive integer weights for deterministic DP.
    weights: list[list[int]] = [[-1] * n for _ in range(m)]
    baseline = min(_ALIGNMENT_GAP_BASELINE, max(0.0, match_threshold - 0.05))
    candidates: list[tuple[int, int, int]] = []
    row_budgets = [WorkBudget(DIFF_PAGE_WORK_LIMIT, budget) for _ in pages_a]
    for i, (page_a, page_budget) in enumerate(zip(pages_a, row_budgets, strict=True)):
        counter_a = count_page(page_a, page_budget)
        for j, page_b in enumerate(pages_b):
            if page_budget.incomplete:
                break
            norm_a, norm_b = page_a.normalized_text, page_b.normalized_text
            sim = _quick_page_similarity(
                norm_a, norm_b, counter_a, counters_b[j], threshold=match_threshold, budget=page_budget,
            )
            if sim < match_threshold:
                continue
            weight = max(1, int(round((sim - baseline) * _ALIGNMENT_SCORE_SCALE)))
            raw_bonus = int(
                len(page_a.raw_text) == len(page_b.raw_text)
                and page_budget.consume(len(page_a.raw_text))
                and page_a.raw_text == page_b.raw_text
            )
            weights[i][j] = weight + raw_bonus
            if allow_exact and max(len(norm_a), len(norm_b)) <= EXACT_PAGE_RATIO_MAX_CHARS:
                candidates.append((i, j, raw_bonus))

    # Compute all cheap scores first so expensive refinement cannot strand later pages.
    for i, j, raw_bonus in candidates:
        page_budget = row_budgets[i]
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

    # Trim identical prefix and suffix tokens in O(N) before SequenceMatcher.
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

    mid_a_end = len_a - suffix
    mid_b_end = len_b - suffix
    mid_a = tokens_a[prefix:mid_a_end]
    mid_b = tokens_b[prefix:mid_b_end]

    if mid_a or mid_b:
        if not mid_a:
            raw_opcodes.append(
                ("insert", off_a[prefix], off_a[prefix], off_b[prefix], off_b[mid_b_end])
            )
        elif not mid_b:
            raw_opcodes.append(
                ("delete", off_a[prefix], off_a[mid_a_end], off_b[prefix], off_b[prefix])
            )
        elif len(mid_a) * len(mid_b) <= CHAR_DIFF_PAIR_LIMIT:
            # Guard against O(K^3) SequenceMatcher blowup on repeated whitespace or boilerplate
            # tokens inside the >4M fallback; isjunk still expands across adjacent matching words.
            counts_a = Counter(mid_a)
            counts_b = Counter(mid_b)
            high_freq = {
                tok
                for tok, count_b in counts_b.items()
                if not tok.isspace()
                and count_b * counts_a.get(tok, 0) >= _FALLBACK_HIGH_FREQ_PAIR_THRESHOLD
            }

            def _is_fallback_junk(tok: str) -> bool:
                return tok.isspace() or tok in high_freq

            middle = _match_opcodes(mid_a, mid_b, budget, _is_fallback_junk)
            if middle is None:
                return _linear_opcodes(chunk_a, chunk_b)
            for tag, ti1, ti2, tj1, tj2 in middle:
                ca1 = off_a[prefix + ti1]
                ca2 = off_a[prefix + ti2]
                cb1 = off_b[prefix + tj1]
                cb2 = off_b[prefix + tj2]
                if tag == "replace" and (ca2 - ca1) * (cb2 - cb1) <= WORD_REFINE_PAIR_LIMIT:
                    sub_a, sub_b = chunk_a[ca1:ca2], chunk_b[cb1:cb2]
                    refined = _match_opcodes(sub_a, sub_b, budget)
                    if refined is None:
                        return _linear_opcodes(chunk_a, chunk_b)
                    for stag, sa1, sa2, sb1, sb2 in refined:
                        raw_opcodes.append((stag, ca1 + sa1, ca1 + sa2, cb1 + sb1, cb1 + sb2))
                else:
                    raw_opcodes.append((tag, ca1, ca2, cb1, cb2))
        else:
            budget.incomplete = True
            return _linear_opcodes(chunk_a, chunk_b)

    if suffix > 0:
        raw_opcodes.append(
            ("equal", off_a[mid_a_end], off_a[len_a], off_b[mid_b_end], off_b[len_b])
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


def _extract_context_before(raw_a: str, raw_b: str, offset_a: int, offset_b: int) -> str:
    """Extract up to ``CONTEXT_CHARS`` preceding characters around a change."""
    if offset_a > 0:
        return raw_a[max(0, offset_a - CONTEXT_CHARS) : offset_a]
    if offset_b > 0:
        return raw_b[max(0, offset_b - CONTEXT_CHARS) : offset_b]
    return ""


def _extract_context_after(raw_a: str, raw_b: str, end_a: int, end_b: int) -> str:
    """Extract up to ``CONTEXT_CHARS`` following characters around a change."""
    if end_a < len(raw_a):
        return raw_a[end_a : end_a + CONTEXT_CHARS]
    if end_b < len(raw_b):
        return raw_b[end_b : end_b + CONTEXT_CHARS]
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
    page_original: int,
    page_modified: int,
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
        context_before=_extract_context_before(
            raw_a, raw_b, char_offset_original, char_offset_modified
        ),
        context_after=_extract_context_after(raw_a, raw_b, orig_end, mod_end),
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
) -> list[list[_Opcode]]:
    """Group nearby non-equal opcodes bridged by <= GROUP_GAP_MAX_CHARS equal chars (no newline)."""
    groups: list[list[_Opcode]] = []
    current: list[_Opcode] = []
    total = len(opcodes)

    for idx, op in enumerate(opcodes):
        tag, a1, a2, _, _ = op
        if tag != "equal":
            current.append(op)
            continue

        if not current:
            continue

        gap_len = a2 - a1
        has_following = idx + 1 < total
        if (
            has_following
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
) -> tuple[list[DiffChange], list[DiffToken], int, int, int]:
    """Run two-stage line+char diff on a modified page pair.

    Returns ``(changes, inline_tokens, matched_strict_chars, deleted_chars, inserted_chars)``.
    """
    raw_a = page_a.raw_text
    raw_b = page_b.raw_text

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
                    context_before=_extract_context_before(raw_a, raw_b, base_a, base_b),
                    context_after=_extract_context_after(
                        raw_a, raw_b, base_a + len(chunk_a), base_b
                    ),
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
                    context_before=_extract_context_before(raw_a, raw_b, base_a, base_b),
                    context_after=_extract_context_after(
                        raw_a, raw_b, base_a, base_b + len(chunk_b)
                    ),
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
    budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    warnings: list[str] = []
    aligned_indices = _align_page_indices(
        pages_a, pages_b, match_threshold=match_threshold, budget=budget, warnings=warnings,
    )

    alignments: list[PageAlignment] = []
    for slot_index, (idx_a, idx_b) in enumerate(aligned_indices):
        if idx_a is not None and idx_b is not None:
            page_a = pages_a[idx_a]
            page_b = pages_b[idx_b]
            page_budget = WorkBudget(DIFF_PAGE_WORK_LIMIT, budget)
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


def compute_diff(
    doc_a: ExtractedDocument,
    doc_b: ExtractedDocument,
    alignments: list[PageAlignment] | None = None,
) -> DiffResult:
    """Align pages, execute two-stage exact diffing, and calculate document similarity metrics."""
    pages_a = doc_a.pages
    pages_b = doc_b.pages

    page_pairs: list[tuple[int, ExtractedPage | None, ExtractedPage | None]] = []
    budget = WorkBudget(DIFF_TASK_WORK_LIMIT)
    warnings: list[str] = []
    if alignments is None:
        aligned_indices = _align_page_indices(pages_a, pages_b, budget=budget, warnings=warnings)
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
            page_budget = WorkBudget(DIFF_PAGE_WORK_LIMIT, budget)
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
                        page_a, page_b, start_change_seq=len(all_changes), budget=page_budget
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
                    modified_text=page_b.raw_text,
                    context_before="",
                    context_after="",
                    char_offset_original=0,
                    char_offset_modified=0,
                    deleted_chars=0,
                    inserted_chars=ins_chars,
                    tokens=tokens,
                    risk_level=RiskLevel.LOW,
                )
            )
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
                    change_count=1,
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
