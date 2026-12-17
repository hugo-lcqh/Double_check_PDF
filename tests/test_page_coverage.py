import pytest

from pdf_checker import diff_engine
from pdf_checker.models import (
    ChangeType, DocumentFormat, ExtractedDocument, ExtractedPage, ExtractionMethod, RiskLevel,
)
from pdf_checker.page_coverage import build_page_groups

START = "Opening conditions fix delivery and acceptance for this agreement."
MIDDLE = "Insurance premiums cover maritime shipments during transit."
END = "Jurisdiction remains with the appointed tribunal in case of disputes."
SIGNATURE = "Digitally\u00a0signed by\nIndependent Verification Authority on December fifth."
APPENDIX = "PHU\u0323 LU\u0323C II\nHướng dẫn kiểm định chất lượng sản phẩm."
TABLE = "STT\nHẠNG  MỤC\nĐƠN VỊ\nSỐ LƯỢNG\n01    Mẫu    kg    200"


def document(*texts: str, source_format: DocumentFormat = "pdf") -> ExtractedDocument:
    return ExtractedDocument(
        filename=f"test.{source_format}", page_count=len(texts), source_format=source_format,
        pages=[
            ExtractedPage(
                page_num=index, width=595, height=842, raw_text=value,
                normalized_text=" ".join(value.split()), extraction_method=ExtractionMethod.DIGITAL,
            )
            for index, value in enumerate(texts, 1)
        ],
    )


def member_pages(result: diff_engine.DiffResult) -> list[tuple[str, list[int | None]]]:
    return [
        (run.document_side, [member.page_num for member in run.members])
        for run in result.page_coverage
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_aligned_middle_and_final_ranges_include_confirmed_blank_pages(reverse: bool) -> None:
    short = document(START, MIDDLE, END)
    long = document(START, SIGNATURE, "", MIDDLE, END, APPENDIX)
    original, modified = (long, short) if reverse else (short, long)
    result = diff_engine.compute_diff(original, modified)
    side = "original" if reverse else "modified"
    change_type = ChangeType.PAGE_REMOVED if reverse else ChangeType.PAGE_ADDED
    assert member_pages(result) == [(side, [2, 3]), (side, [6])]
    assert [slot.status for slot in result.alignments] == [
        "matched", "removed" if reverse else "added", "removed" if reverse else "added",
        "matched", "matched", "removed" if reverse else "added",
    ]
    assert [change.change_type for change in result.changes] == [change_type] * 3
    members = result.page_coverage[0].members
    assert [member.page_kind for member in members] == ["digital_signature", None]
    assert result.page_coverage[1].members[0].page_kind == "appendix"
    assert [member.slot_index for member in members] == [1, 2]
    assert all(not member.partial for member in members)
    classified = [
        change.model_copy(update={"risk_level": risk})
        for change, risk in zip(result.changes, [RiskLevel.HIGH, RiskLevel.CRITICAL, RiskLevel.HIGH], strict=True)
    ]
    groups = build_page_groups(result.page_coverage, classified)
    assert groups[0].risk_level == RiskLevel.CRITICAL
    assert groups[1].risk_level == RiskLevel.HIGH
    assert groups[0].id.endswith(result.changes[0].id)
    assert groups[0].members == members


def test_aligned_ranges_split_on_side_and_nonconsecutive_page_numbers() -> None:
    original = document()
    modified = document(SIGNATURE, APPENDIX)
    modified.pages[1].page_num = 3
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("modified", [1]), ("modified", [3])]

    result = diff_engine.compute_diff(
        document(START, "xxxxxxxxxxxxxxxxxx", MIDDLE),
        document(START, "zzzzzzzzzzzzzzzzzz", MIDDLE),
    )
    assert member_pages(result) == [("original", [2]), ("modified", [2])]


def test_stream_partial_signature_keeps_shared_text_and_layout_changes_outside_group() -> None:
    original = document(f"{START}\n{MIDDLE}", source_format="docx")
    modified = document(f"{START}" + " " * 110 + f"\n{MIDDLE}\n{SIGNATURE}", TABLE, END)
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("modified", [1, 2, 3])]
    members = result.page_coverage[0].members
    assert [member.partial for member in members] == [True, False, False]
    assert [member.page_kind for member in members] == ["digital_signature", "appendix", None]
    changes = {change.id: change for change in result.changes}
    signature = changes[members[0].change_ids[0]]
    assert signature.change_type == ChangeType.INSERT
    assert signature.modified_text.strip() == SIGNATURE
    assert any(change.modified_text and not change.modified_text.strip() for change in result.changes)
    assert [pd.status for pd in result.page_diffs] == ["modified"] * 3
    assert "".join(
        token.text for page in result.page_diffs for token in page.inline_tokens if token.op != "insert"
    ) == original.pages[0].raw_text


def test_stream_middle_range_stops_at_anchors_and_later_range_is_separate() -> None:
    original = document(f"{START}\n{MIDDLE}\n{END}", source_format="docx")
    modified = document(START, SIGNATURE, TABLE, MIDDLE, END, APPENDIX)
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("modified", [2, 3]), ("modified", [6])]
    assert all(not member.partial for item in result.page_coverage for member in item.members)


def test_stream_boundary_prefers_the_same_opcode_when_between_two_ranges() -> None:
    original = document(f"{START}\n{MIDDLE}\n{END}", source_format="docx")
    modified = document(START, TABLE, f"{SIGNATURE}\n{MIDDLE}", APPENDIX, END)
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("modified", [2, 3]), ("modified", [4])]
    assert result.page_coverage[0].members[-1].partial


def test_stream_partial_page_cannot_cross_a_content_edit() -> None:
    original = document(f"{START}\n{MIDDLE}", source_format="docx")
    modified = document(f"{START}\n{SIGNATURE}\n{MIDDLE.replace('maritime', 'domestic')}", TABLE)
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("modified", [2])]
    assert any(change.change_type == ChangeType.REPLACE for change in result.changes)


@pytest.mark.parametrize("length", [39, 40])
def test_stream_partial_block_threshold_ignores_layout_spacing(length: int) -> None:
    block = "Z" * length
    original = document(f"{START}\n{MIDDLE}", source_format="docx")
    modified = document(f"{START}\n{MIDDLE}\n{block}   ", TABLE)
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("modified", [2] if length == 39 else [1, 2])]


def test_stream_partial_block_with_matched_text_between_block_and_boundary_is_not_grouped() -> None:
    original = document(f"{START}\n{MIDDLE}\n{END}", source_format="docx")
    # Middle of page 1 has matched text before AND after SIGNATURE -> does not touch page 2.
    mid_page1 = document(f"{START}\n{SIGNATURE}\n{MIDDLE}", TABLE, f"{END}\n{APPENDIX}")
    assert member_pages(diff_engine.compute_diff(original, mid_page1)) == [("modified", [2])]

    # Block at bottom of page 3 after matched END does not touch preceding page 2 (TABLE).
    bottom_page3 = document(f"{START}\n{MIDDLE}", TABLE, f"{END}\n{SIGNATURE}")
    assert member_pages(diff_engine.compute_diff(original, bottom_page3)) == [("modified", [2])]

    # Symmetric original-side deleted block in the middle of page 1 does not merge with page 2.
    orig_pages = document(f"{START}\n{SIGNATURE}\n{MIDDLE}", TABLE, END)
    mod_stream = document(f"{START}\n{MIDDLE}", END)
    assert member_pages(diff_engine.compute_diff(orig_pages, mod_stream, stream_vs_pages=True)) == [
        ("original", [2]),
    ]


def test_page_labels_require_a_heading_or_nearby_headers_and_prefer_signature() -> None:
    prose = "Theo phụ lục của hợp đồng. STT HẠNG MỤC " + "chi tiết " * 25 + "ĐƠN VỊ SỐ LƯỢNG"
    result = diff_engine.compute_diff(document(), document(prose, f"{APPENDIX}\nKý\u00a0bởi Trung tâm"))
    assert [member.page_kind for member in result.page_coverage[0].members] == [
        None, "digital_signature",
    ]


def test_stream_removed_pdf_pages_share_target_anchor_but_have_distinct_ids() -> None:
    original = document(START, SIGNATURE, TABLE, MIDDLE, END, APPENDIX)
    modified = document(START, MIDDLE, END)
    result = diff_engine.compute_diff(original, modified, stream_vs_pages=True)
    assert member_pages(result) == [("original", [2, 3]), ("original", [6])]
    ids = {
        change_id for run in result.page_coverage for member in run.members
        for change_id in member.change_ids
    }
    covered = [change for change in result.changes if change.id in ids]
    assert [(change.page_original, change.char_offset_original) for change in covered] == [
        (2, 0), (3, 0), (6, 0),
    ]
    assert all(change.change_type == ChangeType.DELETE for change in covered)
    assert all(not change.original_text.strip() for change in result.changes if change.id not in ids)
    assert covered[0].page_modified == covered[1].page_modified
    assert sum(page.change_count for page in result.page_diffs) == len(result.changes)


@pytest.mark.parametrize("has_pdf_page", [False, True])
def test_word_only_paragraph_has_offset_and_an_optional_target_anchor(has_pdf_page: bool) -> None:
    body = f"{START}\n{SIGNATURE}\n{END}" if has_pdf_page else SIGNATURE
    original = document(body, source_format="docx")
    modified = document(f"{START}\n{END}") if has_pdf_page else document()
    result = diff_engine.compute_diff(original, modified)
    assert member_pages(result) == [("original", [None])]
    member = result.page_coverage[0].members[0]
    assert member.slot_index == (0 if has_pdf_page else None)
    change = next(change for change in result.changes if change.id in member.change_ids)
    assert change.page_original is None
    assert change.original_text.strip() == SIGNATURE
    assert change.char_offset_original == (len(START) + 1 if has_pdf_page else 0)


def test_stream_blank_pages_and_long_inline_edits_have_no_page_or_paragraph_evidence() -> None:
    original = document(f"{START} {SIGNATURE} {END}", source_format="docx")
    modified = document(f"{START} {END}", "", "\n\t")
    result = diff_engine.compute_diff(original, modified)
    assert result.changes
    assert result.page_coverage == []


def test_stream_budget_fallback_disables_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    original = document(START, source_format="docx")
    modified = document(START, SIGNATURE, APPENDIX)
    assert member_pages(diff_engine.compute_diff(original, modified)) == [("modified", [2, 3])]
    monkeypatch.setattr(diff_engine, "DIFF_TASK_WORK_LIMIT", 10)
    result = diff_engine.compute_diff(original, modified)
    assert result.incomplete and result.warnings
    assert result.page_coverage == []
    assert all(slot.incomplete for slot in result.alignments)
    assert "".join(
        token.text for page in result.page_diffs for token in page.inline_tokens if token.op != "delete"
    ) == "\n".join((START, SIGNATURE, APPENDIX))
