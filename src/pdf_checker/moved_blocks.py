"""Conservatively pair post-diff deletions and insertions into moved blocks."""

from __future__ import annotations

from collections.abc import Sequence, Set

from pdf_checker.diff_engine import CONTEXT_CHARS, _append_token, _group_chunk_opcodes, _match_opcodes
from pdf_checker.models import (
    SIGNATURE_APPEARANCE_NOTE, ChangeType, DiffChange, DiffToken, DiffTokenOp, RiskLevel, WorkBudget,
)
from pdf_checker.risk_analyzer import RISK_SEVERITY_ORDER, _collapse_spaces, classify_change

MIN_MOVED_CHARS = 40
MOVE_SIMILARITY_THRESHOLD = 0.90
MOVE_PAIR_LIMIT = 20_000
MOVE_WORK_LIMIT = 8_000_000


def _update_best(
    best: dict[str, tuple[float, str | None]], text: str, other: str, score: float,
) -> None:
    previous = best.get(text)
    if previous is None or score > previous[0]:
        best[text] = (score, other)
    elif score == previous[0]:
        best[text] = (score, None)


def _fuzzy_pairs(
    sources: Sequence[str], targets: Sequence[str], budget: WorkBudget,
) -> list[tuple[str, str]]:
    pair_budget = WorkBudget(MOVE_PAIR_LIMIT)
    source_best: dict[str, tuple[float, str | None]] = {}
    target_best: dict[str, tuple[float, str | None]] = {}
    for source in sources:
        for target in targets:
            if not pair_budget.consume(1) or not budget.consume(1):
                # Unchecked pairs could tie or beat any fuzzy match seen so far.
                budget.incomplete = True
                return []
            size = len(source) + len(target)
            if 2 * min(len(source), len(target)) / size < MOVE_SIMILARITY_THRESHOLD:
                continue
            score = 1.0
            if source != target:
                opcodes = _match_opcodes(source, target, budget)
                if opcodes is None:
                    return []
                matched = sum(a2 - a1 for tag, a1, a2, _, _ in opcodes if tag == "equal")
                score = 2 * matched / size
            if score >= MOVE_SIMILARITY_THRESHOLD:
                _update_best(source_best, source, target, score)
                _update_best(target_best, target, source, score)
    return [
        (source, target) for source, (_, target) in source_best.items()
        if target is not None and target_best[target][1] == source
    ]


def _position_changed(source: DiffChange, target: DiffChange) -> bool:
    origin = (source.page_original, source.char_offset_original)
    destination = (target.page_modified, target.char_offset_modified)
    if origin == destination:
        return False
    # The empty ends give corresponding anchors even when page numbering shifts.
    origin_anchor = (target.page_original, target.char_offset_original)
    destination_anchor = (source.page_modified, source.char_offset_modified)
    return origin != origin_anchor or destination != destination_anchor


def _edited_regions(
    source: DiffChange, before: str, after: str, budget: WorkBudget,
) -> list[DiffChange] | None:
    if before == after:
        return []
    opcodes = _match_opcodes(before, after, budget)
    if opcodes is None:
        return None
    risks: list[DiffChange] = []
    for group in _group_chunk_opcodes(opcodes, before):
        a1, a2 = group[0][1], group[-1][2]
        b1, b2 = group[0][3], group[-1][4]
        if not budget.consume(a2 - a1 + b2 - b1 + 2 * CONTEXT_CHARS):
            return None
        edit = source.model_copy(update={
            "change_type": ChangeType.INSERT if a1 == a2 else (
                ChangeType.DELETE if b1 == b2 else ChangeType.REPLACE
            ),
            "original_text": before[a1:a2],
            "modified_text": after[b1:b2],
            "context_before": before[max(0, a1 - CONTEXT_CHARS):a1],
            "context_after": before[a2:a2 + CONTEXT_CHARS],
            "deleted_chars": a2 - a1,
            "inserted_chars": b2 - b1,
            "risk_reasons": [],
        })
        risks.append(classify_change(edit))
    return risks


def _build_move(
    source: DiffChange, target: DiffChange, before: str, after: str, budget: WorkBudget,
) -> DiffChange | None:
    raw_before, raw_after = source.original_text, target.modified_text
    tokens: list[DiffToken] = []
    if raw_before == raw_after:
        _append_token(tokens, DiffTokenOp.EQUAL, raw_before)
    else:
        opcodes = _match_opcodes(raw_before, raw_after, budget)
        if opcodes is None:
            return None
        for tag, a1, a2, b1, b2 in opcodes:
            if tag == "equal":
                _append_token(tokens, DiffTokenOp.EQUAL, raw_before[a1:a2])
            else:
                _append_token(tokens, DiffTokenOp.DELETE, raw_before[a1:a2])
                _append_token(tokens, DiffTokenOp.INSERT, raw_after[b1:b2])

    risks = _edited_regions(source, before, after, budget)
    if risks is None:
        return None
    risks.sort(key=lambda change: RISK_SEVERITY_ORDER[change.risk_level], reverse=True)
    reasons: dict[str, str] = {}
    for change in risks:
        for code, reason in zip(change.risk_codes, change.risk_reasons, strict=True):
            reasons.setdefault(code, reason)

    risk_reasons = list(reasons.values())
    if SIGNATURE_APPEARANCE_NOTE in source.risk_reasons or SIGNATURE_APPEARANCE_NOTE in target.risk_reasons:
        risk_reasons.append(SIGNATURE_APPEARANCE_NOTE)

    return source.model_copy(update={
        "change_type": ChangeType.MOVED,
        "modified_text": raw_after,
        "page_modified": target.page_modified,
        "char_offset_modified": target.char_offset_modified,
        "inserted_chars": target.inserted_chars,
        "tokens": tokens,
        "risk_level": risks[0].risk_level if risks else RiskLevel.LOW,
        "risk_codes": list(reasons),
        "risk_reasons": risk_reasons,
    })


def merge_moved_blocks(
    changes: Sequence[DiffChange],
    *,
    excluded_change_ids: Set[str] = frozenset(),
    diff_incomplete: bool = False,
    budget: WorkBudget | None = None,
) -> list[DiffChange]:
    """Project atomic changes into moves, leaving page evidence to the caller.

    Pass the one-sided change IDs and the diff's incomplete flag here. A supplied
    budget is marked incomplete when move verification reaches either work limit.
    """
    if diff_incomplete:
        return list(changes)
    work_budget = budget if budget is not None else WorkBudget(MOVE_WORK_LIMIT)
    sources: dict[str, list[int]] = {}
    targets: dict[str, list[int]] = {}
    for index, change in enumerate(changes):
        if change.id in excluded_change_ids or change.whitespace_only:
            continue
        if change.change_type is ChangeType.DELETE and not change.modified_text:
            raw, blocks = change.original_text, sources
        elif change.change_type is ChangeType.INSERT and not change.original_text:
            raw, blocks = change.modified_text, targets
        else:
            continue
        if len(raw) < MIN_MOVED_CHARS:
            continue
        if not work_budget.consume(len(raw)):
            return list(changes)
        text = _collapse_spaces(raw)
        if len(text) >= MIN_MOVED_CHARS:
            blocks.setdefault(text, []).append(index)

    replacements: dict[int, DiffChange | None] = {}

    def apply_pairs(pairs: Sequence[tuple[str, str]]) -> None:
        for before, after in pairs:
            if len(sources[before]) != 1 or len(targets[after]) != 1:
                continue
            i, j = sources[before][0], targets[after][0]
            source, target = changes[i], changes[j]
            if not _position_changed(source, target):
                continue
            move = _build_move(source, target, before, after, work_budget)
            if move is None:
                break
            replacements[i], replacements[j] = move, None

    apply_pairs([(text, text) for text in sources if text in targets])
    if not work_budget.incomplete:
        paired = {text for text, indices in sources.items() if indices[0] in replacements}
        apply_pairs(_fuzzy_pairs(
            [text for text in sources if text not in paired],
            [text for text in targets if text not in paired],
            work_budget,
        ))
    return [change for i, original in enumerate(changes) if (change := replacements.get(i, original)) is not None]
