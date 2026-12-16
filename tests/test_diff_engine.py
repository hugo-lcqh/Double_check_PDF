"""Unit tests for page alignment, two-stage exact diffing, and similarity metrics."""

from __future__ import annotations

import re
import time
import unicodedata

import pytest

import pdf_checker.diff_engine as diff_engine
from pdf_checker.diff_engine import (
    CHAR_DIFF_PAIR_LIMIT,
    CONTEXT_CHARS,
    DiffResult,
    align_pages,
    compute_diff,
    compute_similarity_pct,
)
from pdf_checker.models import (
    ChangeType,
    DiffTokenOp,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
)

_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\u00ad]")
_WS_RE = re.compile(r"\s+")


def _normalize_content(text: str) -> str:
    """Mirror extractor normalized_text rules for test fixture construction."""
    nfkc = unicodedata.normalize("NFKC", text)
    cleaned = _INVISIBLE_RE.sub("", nfkc).replace("\u00a0", " ")
    return _WS_RE.sub(" ", cleaned).strip()


def _make_page(
    page_num: int,
    raw_text: str,
    *,
    normalized_text: str | None = None,
    method: ExtractionMethod = ExtractionMethod.DIGITAL,
) -> ExtractedPage:
    return ExtractedPage(
        page_num=page_num,
        width=595.0,
        height=842.0,
        raw_text=raw_text,
        normalized_text=(
            normalized_text if normalized_text is not None else _normalize_content(raw_text)
        ),
        extraction_method=method,
    )


def _make_doc(pages_text: list[str], filename: str = "contract.pdf") -> ExtractedDocument:
    pages = [_make_page(idx + 1, text) for idx, text in enumerate(pages_text)]
    return ExtractedDocument(filename=filename, page_count=len(pages), pages=pages)


def _assert_token_reconstruction(
    result: DiffResult, doc_a: ExtractedDocument, doc_b: ExtractedDocument
) -> None:
    """Verify inline_tokens reconstruct exact original/modified page text and char accounting."""
    pages_a = {p.page_num: p.raw_text for p in doc_a.pages}
    pages_b = {p.page_num: p.raw_text for p in doc_b.pages}

    for pd in result.page_diffs:
        reconstructed_a = "".join(t.text for t in pd.inline_tokens if t.op != DiffTokenOp.INSERT)
        reconstructed_b = "".join(t.text for t in pd.inline_tokens if t.op != DiffTokenOp.DELETE)
        expected_a = pages_a[pd.page_original] if pd.page_original is not None else ""
        expected_b = pages_b[pd.page_modified] if pd.page_modified is not None else ""
        assert reconstructed_a == expected_a
        assert reconstructed_b == expected_b

        # Verify adjacent inline tokens are coalesced (no consecutive identical ops).
        for prev, curr in zip(pd.inline_tokens, pd.inline_tokens[1:]):
            assert prev.op != curr.op

    sim = result.similarity
    assert (
        sim.original_char_count - sim.total_deleted_chars
        == sim.modified_char_count - sim.total_inserted_chars
    )


def test_repeated_lines_exhaust_page_work_and_keep_text_reconstructible() -> None:
    common = "Repeated contract clause.\n" * 5_000
    original = _make_doc(["Start before\n" + common + "End before\n"])
    modified = _make_doc(["Start after\n" + common + "End after\n"])

    result = compute_diff(original, modified)
    assert result.incomplete and result.alignments[0].incomplete
    assert "limited linear comparison" in result.warnings[0]
    assert result.similarity.strict_similarity < 100
    _assert_token_reconstruction(result, original, modified)


def test_diff_total_work_budget_is_shared_between_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diff_engine, "DIFF_TASK_WORK_LIMIT", 1_200)
    common = "Repeated contract clause.\n" * 14
    original = _make_doc(["Heading\n" + common + "Closing\n"] * 8)
    modified = _make_doc([" Heading\n" + common + "Closing \n"] * 8)

    result = compute_diff(original, modified)
    assert result.incomplete
    assert not result.alignments[0].incomplete
    assert result.alignments[-1].incomplete
    assert any("modified page 8" in warning for warning in result.warnings)
    _assert_token_reconstruction(result, original, modified)


def test_precomputed_limited_alignment_keeps_incomplete_status() -> None:
    original = _make_doc(["Identical contract"])
    precomputed = align_pages(original, original)
    precomputed[0].incomplete = True

    result = compute_diff(original, original, alignments=precomputed)
    assert result.incomplete and result.alignments[0].incomplete
    assert result.similarity.strict_exact_match
    assert compute_diff(original, original, alignments=result.alignments).incomplete


class TestComputeSimilarityPct:
    def test_identical_strings_return_100(self) -> None:
        assert compute_similarity_pct("Hợp đồng kinh tế", "Hợp đồng kinh tế", 16) == 100.0
        assert compute_similarity_pct("", "", 0) == 100.0

    def test_disjoint_strings_return_zero(self) -> None:
        assert compute_similarity_pct("abcdef", "xyz123", 0) == 0.0

    def test_never_rounds_unequal_strings_to_100(self) -> None:
        base = "A" * 50_000
        edited = "A" * 49_999 + "B"
        # Raw ratio is 99.998%, which rounds to 100.0 at 2 decimals, but MUST return 99.99.
        assert compute_similarity_pct(base, edited, 49_999) == 99.99

    def test_never_rounds_unequal_strings_to_100_even_with_overcount(self) -> None:
        assert compute_similarity_pct("abc", "acb", 3) == 99.99
        assert compute_similarity_pct("abc", "abc ", 3) == 85.71

    def test_clamps_negative_matched_chars(self) -> None:
        assert compute_similarity_pct("abc", "xyz", -10) == 0.0


class TestIdenticalContracts:
    def test_identical_multipage_contract(self) -> None:
        pages = [
            "HỢP ĐỒNG CUNG CẤP DỊCH VỤ\nĐiều 1. Phạm vi công việc.\nBên B cung cấp phần mềm.",
            "Điều 2. Giá trị hợp đồng: 500.000.000 VNĐ.\nĐiều 3. Thanh toán trong 30 ngày.",
            "Điều 4. Bảo mật và giải quyết tranh chấp.\nĐại diện Bên A    Đại diện Bên B",
        ]
        doc_a = _make_doc(pages, "original.pdf")
        doc_b = _make_doc(list(pages), "signed.pdf")

        result = compute_diff(doc_a, doc_b)

        assert result.changes == []
        assert len(result.alignments) == 3
        assert len(result.page_diffs) == 3
        for idx, pd in enumerate(result.page_diffs):
            assert pd.slot_index == idx
            assert pd.page_original == idx + 1
            assert pd.page_modified == idx + 1
            assert pd.status == "matched"
            assert pd.strict_similarity == 100.0
            assert pd.normalized_similarity == 100.0
            assert pd.exact_match is True
            assert pd.change_count == 0
            assert pd.deleted_chars == 0
            assert pd.inserted_chars == 0

        assert result.similarity.strict_similarity == 100.0
        assert result.similarity.normalized_similarity == 100.0
        assert result.similarity.strict_exact_match is True
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.total_deleted_chars == 0
        assert result.similarity.total_inserted_chars == 0
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_empty_documents(self) -> None:
        doc_a = _make_doc([])
        doc_b = _make_doc([])
        result = compute_diff(doc_a, doc_b)
        assert result.alignments == []
        assert result.page_diffs == []
        assert result.changes == []
        assert result.similarity.strict_similarity == 100.0
        assert result.similarity.normalized_similarity == 100.0
        assert result.similarity.strict_exact_match is True
        assert result.similarity.normalized_exact_match is True

    def test_equal_raw_text_with_differing_normalized_text_no_unbound_error(self) -> None:
        # Defensive check for synthesized pages where raw_text matches but normalized_text diverges.
        page_a = _make_page(1, "Điều 1. Giá trị hợp đồng.", normalized_text="Điều 1. Giá trị hợp đồng.")
        page_b = _make_page(1, "Điều 1. Giá trị hợp đồng.", normalized_text="Điều 1. Giá trị khác.")
        doc_a = ExtractedDocument(filename="a.pdf", page_count=1, pages=[page_a])
        doc_b = ExtractedDocument(filename="b.pdf", page_count=1, pages=[page_b])

        alignments = align_pages(doc_a, doc_b)
        assert len(alignments) == 1
        assert alignments[0].strict_similarity == 100.0
        assert alignments[0].normalized_similarity < 100.0

        result = compute_diff(doc_a, doc_b)
        assert result.changes == []
        assert result.page_diffs[0].status == "matched"
        assert result.page_diffs[0].strict_similarity == 100.0
        assert result.page_diffs[0].normalized_similarity < 100.0
        assert result.similarity.strict_similarity == 100.0
        assert result.similarity.strict_exact_match is True
        assert result.similarity.normalized_similarity < 100.0
        assert result.similarity.normalized_exact_match is False
        _assert_token_reconstruction(result, doc_a, doc_b)


class TestOneCharEditsAndExactDiff:
    def test_single_char_edit_in_large_contract_never_rounds_to_100(self) -> None:
        # Build a ~60,000-char contract across 5 pages where only 1 digit changes on page 3.
        boilerplate_line = (
            "Điều khoản tiêu chuẩn về thực hiện hợp đồng, nghiệm thu và bàn giao sản phẩm theo tiến độ.\n"
        )
        page_text = boilerplate_line * 130  # ~11,700 chars per page
        target_orig = "Điều 12. Phí phạt chậm thanh toán là 5% trên tổng giá trị hợp đồng chưa thanh toán.\n"
        target_mod = "Điều 12. Phí phạt chậm thanh toán là 8% trên tổng giá trị hợp đồng chưa thanh toán.\n"

        pages_a = [
            f"Trang 1\n{page_text}",
            f"Trang 2\n{page_text}",
            f"Trang 3\n{boilerplate_line * 60}{target_orig}{boilerplate_line * 60}",
            f"Trang 4\n{page_text}",
            f"Trang 5\n{page_text}",
        ]
        pages_b = list(pages_a)
        pages_b[2] = f"Trang 3\n{boilerplate_line * 60}{target_mod}{boilerplate_line * 60}"

        doc_a = _make_doc(pages_a)
        doc_b = _make_doc(pages_b)

        result = compute_diff(doc_a, doc_b)

        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.id == "chg-0001"
        assert chg.page_original == 3
        assert chg.page_modified == 3
        assert chg.change_type == ChangeType.REPLACE
        assert chg.original_text == "5"
        assert chg.modified_text == "8"
        assert chg.deleted_chars == 1
        assert chg.inserted_chars == 1
        assert chg.context_before.endswith("Phí phạt chậm thanh toán là ")
        assert chg.context_after.startswith("% trên tổng giá trị hợp đồng")
        assert len(chg.context_before) <= CONTEXT_CHARS
        assert len(chg.context_after) <= CONTEXT_CHARS
        assert [t.op for t in chg.tokens] == [DiffTokenOp.DELETE, DiffTokenOp.INSERT]

        # Page 3 similarity and document-wide similarity must NEVER round to 100.0%.
        assert result.page_diffs[2].status == "modified"
        assert result.page_diffs[2].strict_similarity == 99.99
        assert result.page_diffs[2].normalized_similarity == 99.99
        assert result.page_diffs[2].exact_match is False

        assert result.similarity.strict_exact_match is False
        assert result.similarity.normalized_exact_match is False
        assert result.similarity.strict_similarity == 99.99
        assert result.similarity.normalized_similarity == 99.99
        assert result.similarity.total_deleted_chars == 1
        assert result.similarity.total_inserted_chars == 1
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_autojunk_false_preserves_accuracy_on_repetitive_long_line(self) -> None:
        # >200 chars with high-frequency characters that autojunk=True would wrongly discard.
        prefix = "a " * 150
        suffix = " b" * 150
        doc_a = _make_doc([f"{prefix}10%{suffix}"])
        doc_b = _make_doc([f"{prefix}20%{suffix}"])

        result = compute_diff(doc_a, doc_b)
        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.original_text == "1"
        assert chg.modified_text == "2"
        assert chg.deleted_chars == 1
        assert chg.inserted_chars == 1
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_nearby_edits_within_3_equal_chars_are_grouped(self) -> None:
        doc_a = _make_doc(["Tổng giá trị thanh toán là 10.000.000 VNĐ ngày 01/01/2026."])
        doc_b = _make_doc(["Tổng giá trị thanh toán là 15.500.000 VNĐ ngày 15/06/2026."])

        result = compute_diff(doc_a, doc_b)
        assert len(result.changes) == 2

        money_chg = result.changes[0]
        assert money_chg.change_type == ChangeType.REPLACE
        assert money_chg.original_text == "0.0"
        assert money_chg.modified_text == "5.5"
        assert money_chg.deleted_chars == 2
        assert money_chg.inserted_chars == 2
        assert any(t.op == DiffTokenOp.EQUAL and t.text == "." for t in money_chg.tokens)

        date_chg = result.changes[1]
        assert date_chg.change_type == ChangeType.REPLACE
        assert date_chg.original_text == "01/01"
        assert date_chg.modified_text == "15/06"
        assert date_chg.deleted_chars == 2
        assert date_chg.inserted_chars == 2
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_insert_and_delete_line_and_word_opcodes(self) -> None:
        # Stage 1 line-level DELETE and INSERT.
        doc_a = _make_doc(
            ["Điều 1. Nội dung giữ nguyên.\nĐiều 2. Điều khoản bị xóa.\nĐiều 3. Hết.\n"]
        )
        doc_b = _make_doc(
            ["Điều 1. Nội dung giữ nguyên.\nĐiều 3. Hết.\nĐiều 4. Điều khoản mới chèn.\n"]
        )

        result = compute_diff(doc_a, doc_b)
        assert [c.change_type for c in result.changes] == [ChangeType.DELETE, ChangeType.INSERT]
        assert result.changes[0].original_text == "Điều 2. Điều khoản bị xóa.\n"
        assert result.changes[0].modified_text == ""
        assert result.changes[1].original_text == ""
        assert result.changes[1].modified_text == "Điều 4. Điều khoản mới chèn.\n"
        _assert_token_reconstruction(result, doc_a, doc_b)

        # Stage 2 char-level INSERT ("không ") and DELETE ("miễn phí ").
        doc_c = _make_doc(["Bên B chịu trách nhiệm bảo hành miễn phí trong 12 tháng."])
        doc_d = _make_doc(["Bên B không chịu trách nhiệm bảo hành trong 12 tháng."])
        res_word = compute_diff(doc_c, doc_d)
        assert [c.change_type for c in res_word.changes] == [ChangeType.INSERT, ChangeType.DELETE]
        assert res_word.changes[0].modified_text.strip() == "không"
        assert res_word.changes[0].inserted_chars == len(" không")
        assert res_word.changes[1].original_text.strip() == "miễn phí"
        assert res_word.changes[1].deleted_chars == len(" miễn phí")
        _assert_token_reconstruction(res_word, doc_c, doc_d)


class TestWhitespaceReflowAndNormalization:
    def test_whitespace_reflow_has_normalized_100_and_strict_below_100(self) -> None:
        raw_a = (
            "Điều 1. Giá trị hợp đồng là 100.000.000 VNĐ.\n"
            "Bên B có trách nhiệm thanh toán trong vòng 30 ngày kể từ ngày ký."
        )
        raw_b = (
            "Điều 1. Giá trị hợp đồng là\n"
            "100.000.000 VNĐ.   Bên B có trách nhiệm\n"
            "thanh toán trong vòng 30 ngày kể từ ngày ký."
        )
        doc_a = _make_doc([raw_a])
        doc_b = _make_doc([raw_b])

        result = compute_diff(doc_a, doc_b)

        assert result.similarity.strict_exact_match is False
        assert result.similarity.strict_similarity < 100.0
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.normalized_similarity == 100.0

        assert len(result.page_diffs) == 1
        pd = result.page_diffs[0]
        assert pd.status == "modified"
        assert pd.exact_match is False
        assert pd.strict_similarity < 100.0
        assert pd.normalized_similarity == 100.0
        assert len(result.changes) >= 1
        for chg in result.changes:
            assert chg.original_text.strip() == ""
            assert chg.modified_text.strip() == ""
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_zero_width_unicode_detected_in_strict_mode(self) -> None:
        raw_a = "Điều 5. Bên B chịu trách nhiệm bồi thường 100% thiệt hại."
        raw_b = "Điều 5. Bên B chịu trách nhiệm bồi thường 100\u200b% thiệt hại."
        doc_a = _make_doc([raw_a])
        doc_b = _make_doc([raw_b])

        result = compute_diff(doc_a, doc_b)
        assert result.similarity.strict_exact_match is False
        assert result.similarity.strict_similarity < 100.0
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.normalized_similarity == 100.0
        assert len(result.changes) == 1
        assert result.changes[0].change_type == ChangeType.INSERT
        assert result.changes[0].modified_text == "\u200b"
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_synthetic_same_raw_text_different_normalized_text(self) -> None:
        """Synthetic ExtractedPages with identical raw_text but differing normalized_text must not fail."""
        shared_raw = "Điều 1. Nội dung hợp đồng bản gốc."
        doc_a = ExtractedDocument(
            filename="orig.pdf",
            page_count=1,
            pages=[_make_page(1, shared_raw, normalized_text="normalized alpha version")],
        )
        doc_b = ExtractedDocument(
            filename="mod.pdf",
            page_count=1,
            pages=[_make_page(1, shared_raw, normalized_text="normalized omega version")],
        )

        alignments = align_pages(doc_a, doc_b)
        result = compute_diff(doc_a, doc_b)

        assert len(alignments) == 1
        assert alignments[0].status == "matched"
        assert alignments[0].strict_similarity == 100.0
        assert alignments[0].normalized_similarity < 100.0
        assert alignments[0].exact_match is True

        assert result.alignments == alignments
        assert result.changes == []
        assert result.page_diffs[0].strict_similarity == 100.0
        assert result.page_diffs[0].normalized_similarity < 100.0
        assert result.similarity.strict_exact_match is True
        assert result.similarity.strict_similarity == 100.0
        assert result.similarity.normalized_exact_match is False
        assert result.similarity.normalized_similarity < 100.0
        _assert_token_reconstruction(result, doc_a, doc_b)


class TestPageAlignment:
    def test_inserted_middle_page_aligned_deterministically(self) -> None:
        p1 = "Trang 1: Thông tin các bên ký kết hợp đồng cung cấp dịch vụ kỹ thuật số."
        p2 = "Trang 2: Điều khoản thanh toán, nghiệm thu và bảo hành thiết bị trong 24 tháng."
        p3 = "Trang 3: Hiệu lực hợp đồng, giải quyết tranh chấp và chữ ký đại diện."
        p_inserted = "PHỤ LỤC BỔ SUNG ĐỘC LẬP: Bên A từ bỏ mọi quyền khiếu nại về chất lượng hàng hóa."

        doc_a = _make_doc([p1, p2, p3])
        doc_b = _make_doc([p1, p_inserted, p2, p3])

        alignments_1 = align_pages(doc_a, doc_b)
        alignments_2 = align_pages(doc_a, doc_b)
        assert alignments_1 == alignments_2

        assert [(a.page_original, a.page_modified, a.status) for a in alignments_1] == [
            (1, 1, "matched"),
            (None, 2, "added"),
            (2, 3, "matched"),
            (3, 4, "matched"),
        ]

        result = compute_diff(doc_a, doc_b)
        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.change_type == ChangeType.PAGE_ADDED
        assert chg.page_original is None
        assert chg.page_modified == 2
        assert chg.modified_text == p_inserted
        assert chg.inserted_chars == len(p_inserted)
        assert chg.deleted_chars == 0
        assert len(chg.tokens) == 1
        assert chg.tokens[0].op == DiffTokenOp.INSERT
        assert chg.tokens[0].text == p_inserted

        assert result.similarity.strict_exact_match is False
        assert result.similarity.normalized_exact_match is False
        assert result.similarity.strict_similarity < 100.0
        assert result.similarity.normalized_similarity < 100.0
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_removed_middle_page_and_modified_following_page(self) -> None:
        p1 = "Trang 1: Điều khoản chung và định nghĩa thuật ngữ hợp đồng."
        p2 = "Trang 2: Cam kết bảo hành miễn phí 36 tháng cho toàn bộ hệ thống."
        p3_orig = "Trang 3: Phí phạt vi phạm hợp đồng là 8% giá trị phần bị vi phạm."
        p3_mod = "Trang 3: Phí phạt vi phạm hợp đồng là 2% giá trị phần bị vi phạm."

        doc_a = _make_doc([p1, p2, p3_orig])
        doc_b = _make_doc([p1, p3_mod])

        result = compute_diff(doc_a, doc_b)
        assert [(pd.page_original, pd.page_modified, pd.status) for pd in result.page_diffs] == [
            (1, 1, "matched"),
            (2, None, "removed"),
            (3, 2, "modified"),
        ]

        assert len(result.changes) == 2
        assert result.changes[0].change_type == ChangeType.PAGE_REMOVED
        assert result.changes[0].page_original == 2
        assert result.changes[0].page_modified is None
        assert result.changes[0].deleted_chars == len(p2)

        assert result.changes[1].change_type == ChangeType.REPLACE
        assert result.changes[1].page_original == 3
        assert result.changes[1].page_modified == 2
        assert result.changes[1].original_text == "8"
        assert result.changes[1].modified_text == "2"
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_single_page_completely_rewritten_pairs_directly(self) -> None:
        doc_a = _make_doc(["Hợp đồng thuê văn phòng tại Quận 1 TP.HCM."])
        doc_b = _make_doc(["Totally unrelated English addendum about software licensing."])

        result = compute_diff(doc_a, doc_b)
        assert len(result.page_diffs) == 1
        assert result.page_diffs[0].page_original == 1
        assert result.page_diffs[0].page_modified == 1
        assert result.page_diffs[0].status == "modified"
        assert result.page_diffs[0].exact_match is False
        assert all(
            c.change_type not in (ChangeType.PAGE_ADDED, ChangeType.PAGE_REMOVED)
            for c in result.changes
        )
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_multipage_completely_rewritten_page_splits_removed_and_added(self) -> None:
        p1 = "Trang 1: Điều khoản chung giống hệt nhau giữa hai phiên bản."
        p2_a = "Trang 2 gốc: Quy định về bảo hành thiết bị phần cứng tại kho Hà Nội."
        p2_b = "XYZ 99999 Completely different English compliance schedule without overlap."

        doc_a = _make_doc([p1, p2_a])
        doc_b = _make_doc([p1, p2_b])

        alignments = align_pages(doc_a, doc_b)
        assert [(a.page_original, a.page_modified, a.status) for a in alignments] == [
            (1, 1, "matched"),
            (2, None, "removed"),
            (None, 2, "added"),
        ]

    def test_duplicate_page_inserted_is_deterministic(self) -> None:
        p1 = "Trang 1: Điều khoản cơ bản hợp đồng thương mại."
        p2 = "Trang 2: Phụ lục giao nhận hàng hóa và nghiệm thu."
        doc_a = _make_doc([p1, p2])
        doc_b = _make_doc([p1, p1, p2])

        alignments = align_pages(doc_a, doc_b)
        assert [(a.page_original, a.page_modified, a.status) for a in alignments] == [
            (1, 1, "matched"),
            (None, 2, "added"),
            (2, 3, "matched"),
        ]

    def test_added_blank_page_never_reports_100_percent(self) -> None:
        doc_a = _make_doc(["Trang 1 có nội dung đầy đủ."])
        doc_b = _make_doc(["Trang 1 có nội dung đầy đủ.", ""])

        result = compute_diff(doc_a, doc_b)
        assert result.similarity.strict_exact_match is False
        assert result.similarity.normalized_exact_match is False
        assert result.similarity.strict_similarity == 99.99
        assert result.similarity.normalized_similarity == 99.99
        assert len(result.changes) == 1
        assert result.changes[0].change_type == ChangeType.PAGE_ADDED
        assert result.changes[0].page_modified == 2
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_compute_diff_accepts_precomputed_alignments(self) -> None:
        doc_a = _make_doc(["Trang 1 nội dung A", "Trang 2 nội dung B"])
        doc_b = _make_doc(["Trang 1 nội dung A", "Trang mới chèn", "Trang 2 nội dung B"])

        alignments = align_pages(doc_a, doc_b)
        res_auto = compute_diff(doc_a, doc_b)
        res_explicit = compute_diff(doc_a, doc_b, alignments=alignments)

        assert res_auto == res_explicit


class TestFourMillionPairFallbackGuard:
    def test_single_line_over_4m_pairs_with_small_edit_fast_and_exact(self) -> None:
        # Single line with ~2,600 chars on each side -> > 6.7M char pairs (> CHAR_DIFF_PAIR_LIMIT).
        words = [f"dieu{i:04d}" for i in range(300)]
        words_mod = list(words)
        words_mod[150] = "dieu9999"

        line_a = " ".join(words)
        line_b = " ".join(words_mod)
        assert len(line_a) * len(line_b) > CHAR_DIFF_PAIR_LIMIT

        doc_a = _make_doc([line_a])
        doc_b = _make_doc([line_b])

        start = time.monotonic()
        result = compute_diff(doc_a, doc_b)
        elapsed = time.monotonic() - start

        assert elapsed < 1.0
        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.original_text == "0150"
        assert chg.modified_text == "9999"
        assert result.similarity.strict_exact_match is False
        assert result.similarity.strict_similarity < 100.0
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_single_line_over_4m_pairs_fully_rewritten_fast(self) -> None:
        line_a = " ".join(f"alpha{i:04d}" for i in range(260))
        line_b = " ".join(f"zzzzz{9999 - i:04d}" for i in range(260))
        assert len(line_a) * len(line_b) > CHAR_DIFF_PAIR_LIMIT

        doc_a = _make_doc([line_a])
        doc_b = _make_doc([line_b])

        start = time.monotonic()
        result = compute_diff(doc_a, doc_b)
        elapsed = time.monotonic() - start

        assert elapsed < 0.3
        assert result.similarity.strict_exact_match is False
        assert result.similarity.strict_similarity < 25.0
        assert len(result.changes) >= 1
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_single_line_over_4m_pairs_repetitive_boilerplate_fast_and_exact(self) -> None:
        # Fully rewritten with 260 repeated boilerplate "VNĐ" tokens must stay sub-300ms.
        rewritten_a = " ".join(f"alpha{i:04d} VNĐ" for i in range(260))
        rewritten_b = " ".join(f"zzzzz{9999 - i:04d} VNĐ" for i in range(260))
        assert len(rewritten_a) * len(rewritten_b) > CHAR_DIFF_PAIR_LIMIT

        doc_ra = _make_doc([rewritten_a])
        doc_rb = _make_doc([rewritten_b])
        t0 = time.monotonic()
        res_rewritten = compute_diff(doc_ra, doc_rb)
        assert (time.monotonic() - t0) < 0.3
        assert res_rewritten.similarity.strict_exact_match is False
        _assert_token_reconstruction(res_rewritten, doc_ra, doc_rb)

        # Two localized edits separated by 220 matching words + repeated "VNĐ" tokens.
        items_a = [f"item{i:04d} VNĐ" for i in range(260)]
        items_b = list(items_a)
        items_b[20] = "item9991 VNĐ"
        items_b[240] = "item9992 VNĐ"
        doc_ea = _make_doc([" ".join(items_a)])
        doc_eb = _make_doc([" ".join(items_b)])

        t1 = time.monotonic()
        res_edits = compute_diff(doc_ea, doc_eb)
        assert (time.monotonic() - t1) < 0.3
        assert [(c.original_text, c.modified_text) for c in res_edits.changes] == [
            ("0020", "9991"),
            ("0240", "9992"),
        ]
        assert res_edits.similarity.strict_exact_match is False
        assert res_edits.similarity.strict_similarity < 100.0
        _assert_token_reconstruction(res_edits, doc_ea, doc_eb)

    def test_large_page_count_alignment_fast_and_accurate(self) -> None:
        # 25 vs 26 pages (650 cells > EXACT_ALIGNMENT_CELL_LIMIT) with 1 middle page inserted.
        pages_a = [
            f"Điều {i + 1}. Nội dung hợp đồng riêng biệt cho trang số {i + 1} với mã số K{i + 1000}."
            for i in range(25)
        ]
        inserted = "PHỤ LỤC ĐẶC BIỆT MỚI CHÈN VÀO GIỮA HỢP ĐỒNG KHÔNG TRÙNG TRANG NÀO."
        pages_b = pages_a[:12] + [inserted] + pages_a[12:]

        doc_a = _make_doc(pages_a)
        doc_b = _make_doc(pages_b)

        start = time.monotonic()
        result = compute_diff(doc_a, doc_b)
        elapsed = time.monotonic() - start

        assert elapsed < 1.0
        assert len(result.page_diffs) == 26
        assert result.page_diffs[12].status == "added"
        assert result.page_diffs[12].page_original is None
        assert result.page_diffs[12].page_modified == 13
        assert sum(1 for pd in result.page_diffs if pd.status == "matched") == 25
        _assert_token_reconstruction(result, doc_a, doc_b)


@pytest.mark.parametrize("budget_name", ["DIFF_PAGE_WORK_LIMIT", "DIFF_TASK_WORK_LIMIT"])
def test_alignment_budgets_counter_work_before_counting_pages(
    monkeypatch: pytest.MonkeyPatch, budget_name: str,
) -> None:
    original = _make_doc(["First document page " * 10, "Signatures " * 10])
    modified = _make_doc(["First updated page " * 10, "Approvals " * 10])
    monkeypatch.setattr(diff_engine, budget_name, 40)
    result = compute_diff(original, modified)
    assert result.incomplete
    assert any("Counter budget exceeded" in warning for warning in result.warnings)
    assert all(alignment.incomplete for alignment in result.alignments)
    _assert_token_reconstruction(result, original, modified)
