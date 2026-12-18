"""Tests for deterministic post-diff move detection and risk classification."""

import pytest

from pdf_checker import moved_blocks
from pdf_checker.diff_engine import compute_diff
from pdf_checker.models import (
    SIGNATURE_APPEARANCE_NOTE, ChangeType, DiffChange, DiffTokenOp, ExtractedDocument, ExtractedPage,
    ExtractionMethod, RiskLevel, WorkBudget,
)
from pdf_checker.moved_blocks import merge_moved_blocks


BLOCK = "Các bên thống nhất thực hiện đúng nội dung đã ghi trong biên bản."
RUN = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"


def _pair(
    before: str, after: str, *, page_a: int | None = 2, page_b: int = 4,
    offset_a: int = 12, offset_b: int = 81,
) -> tuple[DiffChange, DiffChange]:
    delete = DiffChange(
        id="chg-delete", change_type=ChangeType.DELETE,
        page_original=page_a, page_modified=page_a,
        original_text=before, modified_text="",
        context_before="Source context. ", context_after=" After the source.",
        char_offset_original=offset_a, char_offset_modified=15,
        deleted_chars=len(before), inserted_chars=0,
        risk_level=RiskLevel.HIGH,
    )
    insert = DiffChange(
        id="chg-insert", change_type=ChangeType.INSERT,
        page_original=page_b if page_a is not None else None, page_modified=page_b,
        original_text="", modified_text=after,
        context_before="Target context. ", context_after=" After the target.",
        char_offset_original=85, char_offset_modified=offset_b,
        deleted_chars=0, inserted_chars=len(after),
        risk_level=RiskLevel.HIGH,
    )
    return delete, insert


def _assert_raw_tokens(move: DiffChange) -> None:
    assert "".join(t.text for t in move.tokens if t.op != DiffTokenOp.INSERT) == move.original_text
    assert "".join(t.text for t in move.tokens if t.op != DiffTokenOp.DELETE) == move.modified_text


@pytest.mark.parametrize(("page_a", "page_b"), [(2, 2), (2, 4), (None, 4)])
def test_exact_move_preserves_raw_ends_and_source_order(page_a: int | None, page_b: int) -> None:
    other_layout = "\n" + BLOCK.replace(" ", "\u00a0", 1).replace(" ", "\t", 1) + "\r\n"
    delete, insert = _pair(BLOCK, other_layout, page_a=page_a, page_b=page_b)
    unaffected = delete.model_copy(update={"id": "chg-unaffected", "change_type": ChangeType.REPLACE})
    originals = [insert, unaffected, delete]
    result = merge_moved_blocks(originals)
    assert result == merge_moved_blocks(originals)
    unchanged, move = result
    assert unchanged is unaffected
    assert move.id == delete.id
    assert move.change_type is ChangeType.MOVED
    assert move.risk_level is RiskLevel.LOW
    assert (move.page_original, move.char_offset_original) == (page_a, 12)
    assert (move.page_modified, move.char_offset_modified) == (page_b, 81)
    assert (move.original_text, move.modified_text) == (BLOCK, other_layout)
    assert (move.deleted_chars, move.inserted_chars) == (len(BLOCK), len(other_layout))
    assert [change.change_type for change in originals] == [ChangeType.INSERT, ChangeType.REPLACE, ChangeType.DELETE]
    _assert_raw_tokens(move)


@pytest.mark.parametrize(("before", "after", "is_move"), [
    (RUN + "1111", RUN + "2222", True),
    (RUN[:-1] + "11111", RUN[:-1] + "22222", False),
    (RUN + " \t1111", RUN + "\u00a01111", True),
    (RUN + " \t11", RUN + "\u00a011", False),
    (RUN + "1111", RUN + "1111 " + "2" * 9, False),
])
def test_similarity_and_length_thresholds(before: str, after: str, is_move: bool) -> None:
    originals = list(_pair(before, after))
    result = merge_moved_blocks(originals)
    if is_move:
        (move,) = result
        assert move.change_type is ChangeType.MOVED
        _assert_raw_tokens(move)
    else:
        assert result == originals


@pytest.mark.parametrize("scope", ["source", "target", "fallback", "same position", "shifted page numbering"])
def test_ineligible_candidates_remain_atomic(scope: str) -> None:
    same_position = scope == "same position"
    delete, insert = _pair(BLOCK, BLOCK, page_b=2 if same_position else 4,
                           offset_b=12 if same_position else 81)
    if scope == "shifted page numbering":
        delete = delete.model_copy(update={"page_modified": 4, "char_offset_modified": 81})
        insert = insert.model_copy(update={"page_original": 2, "char_offset_original": 12})
    originals = [delete, insert]
    excluded = {delete.id} if scope == "source" else {insert.id} if scope == "target" else set()
    assert merge_moved_blocks(originals, excluded_change_ids=excluded,
                              diff_incomplete=scope == "fallback") == originals


@pytest.mark.parametrize("duplicate_source", [True, False])
@pytest.mark.parametrize("exact", [True, False])
def test_duplicate_blocks_are_ambiguous(duplicate_source: bool, exact: bool) -> None:
    delete, insert = _pair(BLOCK, BLOCK if exact else BLOCK.replace("đúng", "theo"))
    dupe = delete if duplicate_source else insert
    originals = [delete, insert, dupe.model_copy(update={"id": "duplicate"})]
    if exact:
        other_delete, other_insert = _pair(BLOCK + " ZZ", BLOCK + " X")
        originals += [other_delete.model_copy(update={"id": "other-delete"}),
                      other_insert.model_copy(update={"id": "other-insert"})]
    assert merge_moved_blocks(originals) == originals


@pytest.mark.parametrize("tie_on_source", [True, False])
def test_distinct_candidates_with_equal_scores_remain_atomic(tie_on_source: bool) -> None:
    delete, insert = _pair(BLOCK + " X", BLOCK + " Y")
    dupe = (insert.model_copy(update={"modified_text": BLOCK + " Z"}) if tie_on_source
            else delete.model_copy(update={"original_text": BLOCK + " Z"}))
    originals = [delete, insert, dupe.model_copy(update={"id": "alternate"})]
    assert merge_moved_blocks(originals) == originals


@pytest.mark.parametrize("exact", [True, False])
def test_prefers_exact_or_strictly_better_fuzzy_candidate(exact: bool) -> None:
    delete, better = _pair(BLOCK, BLOCK if exact else BLOCK + " Y")
    worse = better.model_copy(update={"id": "worse", "modified_text": BLOCK + " ZZZ",
                                     "inserted_chars": len(BLOCK) + 4})
    unchanged, move = merge_moved_blocks([worse, delete, better])
    assert unchanged is worse
    assert move.change_type is ChangeType.MOVED
    assert move.modified_text == better.modified_text


@pytest.mark.parametrize(("before", "after", "code", "removed", "added"), [
    ("Các bên đồng ý thanh toán số tiền 100.000 đồng đúng theo thời hạn đã thỏa thuận.",
     "Các bên đồng ý thanh toán số tiền 900.000 đồng đúng theo thời hạn đã thỏa thuận.",
     "FINANCIAL_OR_PERCENT_CHANGED", "1", "9"),
    ("Bên A không phải thanh toán toàn bộ chi phí phát sinh trong thời gian thi công.",
     "Bên A phải thanh toán toàn bộ chi phí phát sinh trong thời gian thi công.",
     "NEGATION_FLIP", "không", ""),
])
def test_runs_risk_classification_on_edits(before: str, after: str, code: str, removed: str, added: str) -> None:
    (move,) = merge_moved_blocks(_pair(before, after))
    assert move.risk_level is RiskLevel.CRITICAL
    assert code in move.risk_codes
    assert "SUBSTANTIAL_CLAUSE_CHANGE" not in move.risk_codes
    assert move.risk_reasons[move.risk_codes.index(code)]
    assert "".join(t.text for t in move.tokens if t.op == DiffTokenOp.DELETE).strip() == removed
    assert "".join(t.text for t in move.tokens if t.op == DiffTokenOp.INSERT) == added
    _assert_raw_tokens(move)


@pytest.mark.parametrize("after", ["100,000", "900,000"])
def test_move_preserves_signature_note_alongside_edit_risk(after: str) -> None:
    prefix = "Digitally signed by ACME. The parties agree to pay "
    delete, insert = _pair(f"{prefix}100,000 USD on the due date.", f"{prefix}{after} USD on the due date.")
    baseline, = merge_moved_blocks([delete, insert])
    insert.risk_reasons.append(SIGNATURE_APPEARANCE_NOTE)
    move, = merge_moved_blocks([delete, insert])
    assert move.change_type is ChangeType.MOVED
    assert move.risk_reasons == [*baseline.risk_reasons, SIGNATURE_APPEARANCE_NOTE]
    assert move.model_dump(exclude={"risk_reasons"}) == baseline.model_dump(exclude={"risk_reasons"})


@pytest.mark.parametrize("invisible", ["\u200b", "\u202e", "\u00ad"])
def test_invisible_characters_survive_matching_and_inline_diff(invisible: str) -> None:
    (move,) = merge_moved_blocks(_pair(BLOCK, BLOCK.replace("biên", f"bi{invisible}ên")))
    assert move.risk_level is RiskLevel.MEDIUM
    assert any(t.op == DiffTokenOp.INSERT and t.text == invisible for t in move.tokens)
    _assert_raw_tokens(move)


def test_matching_cost_exhaustion_preserves_original_risks() -> None:
    originals = list(_pair(BLOCK, BLOCK + " sửa"))
    budget = WorkBudget(1 + sum(len(c.original_text) + len(c.modified_text) for c in originals))
    assert merge_moved_blocks(originals, budget=budget) == originals
    assert budget.incomplete


def test_pair_limit_keeps_verified_exact_move_and_unverified_fuzzy_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(moved_blocks, "MOVE_PAIR_LIMIT", 1)
    exact = _pair(BLOCK, BLOCK)
    delete, insert = _pair(RUN + "1111", RUN + "1112")
    fuzzy = [delete.model_copy(update={"id": "fuzzy-delete"}),
             insert.model_copy(update={"id": "fuzzy-insert"}),
             insert.model_copy(update={"id": "fuzzy-other", "modified_text": RUN + "1113"})]
    budget = WorkBudget(1_000_000)
    move, *unchanged = merge_moved_blocks([*exact, *fuzzy], budget=budget)
    assert budget.incomplete
    assert move.change_type is ChangeType.MOVED
    assert move.id == exact[0].id
    assert unchanged == fuzzy


def test_real_diff_preserves_atomic_page_evidence() -> None:
    head = "ĐIỀU KHOẢN CHUNG\n"
    middle = ("Văn bản có hiệu lực kể từ ngày các bên trao đổi hồ sơ.\n"
              "Mỗi bên lưu một bản có giá trị tương đương để đối chiếu sau.\n")
    tail = "CHỮ KÝ CỦA ĐẠI DIỆN\n"
    block = BLOCK + "\n"

    def document(text: str) -> ExtractedDocument:
        page = ExtractedPage(page_num=1, width=595, height=842, raw_text=text,
                             normalized_text=" ".join(text.split()), extraction_method=ExtractionMethod.DIGITAL)
        return ExtractedDocument(filename="contract.pdf", page_count=1, pages=[page])

    diff = compute_diff(document(head + block + middle + tail), document(head + middle + block + tail))
    before = diff.model_dump()
    (move,) = merge_moved_blocks(diff.changes, diff_incomplete=diff.incomplete)
    assert move.change_type is ChangeType.MOVED
    assert (move.char_offset_original, move.char_offset_modified) == (len(head), len(head + middle))
    assert diff.model_dump() == before
    assert [change.change_type for change in diff.changes] == [ChangeType.DELETE, ChangeType.INSERT]
