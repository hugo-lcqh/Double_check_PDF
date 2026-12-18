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
    WorkBudget,
)

_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\u00ad]")
_WS_RE = re.compile(r"\s+")


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Trang/ Page 1", (1, None)),
        ("TRANG / PAGE 12/30", (12, 30)),
        ("Trang/Page 2", (2, None)),
        ("Trang/ Page 1 của phụ lục", None),
        ("Phụ lục - Trang/ Page 1", None),
        ("Page/Trang 1", (1, None)),
        ("Page / Trang 2", (2, None)),
        ("Page/Trang 2/5", (2, 5)),
        ("Page / Trang 12 / 30", (12, 30)),
        ("Page/Trang 3 of 10", (3, 10)),
        ("PAGE / TRANG 4 of 12", (4, 12)),
        ("Page / Trang 5 trên 15", (5, 15)),
        ("Page/Trang 1 của phụ lục", None),
        ("Phụ lục - Page / Trang 1", None),
    ],
)
def test_parse_bilingual_page_number_line(line: str, expected: tuple[int, int | None] | None) -> None:
    assert diff_engine._parse_page_number_line(line) == expected


def test_page_number_line_re_stays_linear_on_adversarial_whitespace() -> None:
    for prefix in ("Page", "Page /", "Page / Trang 1", "Trang", "Trang /"):
        adversarial = prefix + " " * 25_000 + "X"
        start = time.perf_counter()
        assert diff_engine._parse_page_number_line(adversarial) is None
        assert time.perf_counter() - start < 0.1


def _normalize_content(text: str) -> str:
    """Mirror extractor normalized_text rules for test fixture construction."""
    nfkc = unicodedata.normalize("NFKC", text)
    cleaned = _INVISIBLE_RE.sub("", nfkc).replace("\u00a0", " ")
    return _WS_RE.sub(" ", cleaned).strip()


def test_header_footer_skeleton_keeps_long_interior_punctuation_in_linear_time() -> None:
    text = "A" + "." * 49_998 + "B"
    start = time.perf_counter()
    assert diff_engine._header_footer_skeleton(text) == (text.lower(), False)
    assert time.perf_counter() - start < 0.2
    assert diff_engine._header_footer_skeleton("\t· | Header : /.,\u00a0") == ("header", False)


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
    @pytest.mark.parametrize(
        ("original_footer", "modified_footer", "expected_edit"),
        [
            ("Trang/ Page 2", "Trang/ Page 3", None),
            ("Page/Trang 2", "Page/Trang 3", None),
            ("Page / Trang 2/2", "Page / Trang 3/3", None),
            ("Page / Trang 2 of 2", "Page / Trang 3 of 3", None),
            ("Trang/ Page ２/2", "Trang/ Page ３/3", None),
            ("Trang/ Page 2", "Trang/ Page 9", ("2", "9")),
            ("Trang/ Page 9", "Trang/ Page 3", ("9", "3")),
            ("Trang/ Page 2/2", "Trang/ Page 3/9", ("2/2", "3/9")),
            ("Trang/ Page 2", "Trang/ Page 3\nAdded text", ("2", "3\nAdded text")),
        ],
    )
    def test_filters_only_valid_pagination_on_shifted_pages(
        self, original_footer: str, modified_footer: str, expected_edit: tuple[str, str] | None
    ) -> None:
        first = "The parties agree to the terms and definitions in this document."
        inserted = "ANNEX: Independent inventory of purchased laboratory equipment."
        body = "Payment is due within thirty calendar days after receipt of the invoice."
        doc_a = _make_doc([first, f"{body}\n{original_footer}"])
        doc_b = _make_doc([first, inserted, f"{body}\n{modified_footer}"])

        result = compute_diff(doc_a, doc_b)

        added, *paired_changes = result.changes
        assert added.change_type == ChangeType.PAGE_ADDED
        assert added.page_modified == 2
        paired_page = result.page_diffs[-1]
        assert (paired_page.page_original, paired_page.page_modified) == (2, 3)
        assert paired_page.change_count == len(paired_changes)
        assert [(c.original_text, c.modified_text) for c in paired_changes] == (
            [] if expected_edit is None else [expected_edit]
        )
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_preserves_body_reference_and_change_ids_after_filtering_pagination(self) -> None:
        first = "The parties agree to the terms and definitions in this document."
        inserted = "ANNEX: Independent inventory of purchased laboratory equipment."
        body = "See Page {} for the payment schedule and invoicing instructions."
        closing = "Either party may terminate the agreement with {} days of written notice."
        doc_a = _make_doc([first, f"{body.format(2)}\nTrang/ Page 2", closing.format(30)])
        doc_b = _make_doc([first, inserted, f"{body.format(3)}\nTrang/ Page 3", closing.format(60)])

        result = compute_diff(doc_a, doc_b)

        added, reference, notice = result.changes
        assert added.change_type == ChangeType.PAGE_ADDED
        assert (reference.page_original, reference.page_modified) == (2, 3)
        assert (reference.original_text, reference.modified_text) == ("2", "3")
        assert reference.context_before == "See Page "
        assert (notice.page_original, notice.page_modified) == (3, 4)
        assert (notice.original_text, notice.modified_text) == ("3", "6")
        assert [c.id for c in result.changes] == ["chg-0001", "chg-0002", "chg-0004"]
        _assert_token_reconstruction(result, doc_a, doc_b)

    @pytest.mark.parametrize(
        ("middle_orig", "middle_mod", "expected_edit"),
        [
            ("Page 2", "Page 3", ("2", "3")),
            ("2", "3", ("2", "3")),
        ],
    )
    def test_reports_standalone_middle_body_edit_on_shifted_pages(
        self,
        middle_orig: str,
        middle_mod: str,
        expected_edit: tuple[str, str],
    ) -> None:
        first = "The parties agree to the terms and definitions in this document."
        inserted = "ANNEX: Independent inventory of purchased laboratory equipment."

        def _make_body_page(middle_line: str, footer_page: int, total_pages: int) -> str:
            return "\n".join(
                [
                    "ACME CORP - SUPPLY AGREEMENT",
                    "Section 2. Delivery schedule and item quantities:",
                    "",
                    middle_line,
                    "",
                    "Payment is due within thirty calendar days after receipt.",
                    f"Page / Trang {footer_page} of {total_pages}",
                ]
            )

        doc_a = _make_doc([first, _make_body_page(middle_orig, 2, 2)])
        doc_b = _make_doc([first, inserted, _make_body_page(middle_mod, 3, 3)])

        result = compute_diff(doc_a, doc_b)

        added, *paired_changes = result.changes
        assert added.change_type == ChangeType.PAGE_ADDED
        assert added.page_modified == 2
        assert [(c.original_text, c.modified_text) for c in paired_changes] == [expected_edit]
        assert (paired_changes[0].page_original, paired_changes[0].page_modified) == (2, 3)
        paired_page = result.page_diffs[-1]
        assert paired_page.change_count == 1
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_page_number_line_spans_restricted_to_header_footer_zones(self) -> None:
        page = _make_page(
            2,
            "\n".join(
                [
                    "Page 2",
                    "Header line 2",
                    "Page 2",
                    "2",
                    "Body line 5",
                    "Trang / Page 2 of 4",
                ]
            ),
        )
        spans = diff_engine._page_number_line_spans(page, total_pages=4)
        matched_lines = [page.raw_text[start:end] for start, end in spans]
        assert matched_lines == ["Page 2", "Trang / Page 2 of 4"]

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


def _make_docx_doc(
    body_text: str,
    *,
    filename: str = "original.docx",
    headers_footers: list[str] | None = None,
) -> ExtractedDocument:
    pages = [_make_page(1, body_text)] if body_text or headers_footers is not None else []
    return ExtractedDocument(
        filename=filename,
        page_count=len(pages),
        pages=pages,
        source_format="docx",
        docx_headers_footers=list(headers_footers or ()),
    )


def _assert_stream_invariants(
    result: DiffResult,
    doc_a: ExtractedDocument,
    doc_b: ExtractedDocument,
) -> None:
    """Verify 100% stream-to-pages token reconstruction, char accounting, and no fake page ops."""
    orig_texts, mod_texts = diff_engine._deduplicate_pdf_headers_footers(doc_a, doc_b)
    orig_stream, _ = diff_engine._join_page_stream(orig_texts)
    mod_stream, mod_spans = diff_engine._join_page_stream(mod_texts)

    assert len(result.page_diffs) == len(doc_b.pages)
    assert len(result.alignments) == len(doc_b.pages)

    # No fake PAGE_ADDED or PAGE_REMOVED changes or page statuses in stream mode.
    for chg in result.changes:
        assert chg.change_type not in (ChangeType.PAGE_ADDED, ChangeType.PAGE_REMOVED)
        if doc_b.pages:
            assert chg.page_modified is not None
            assert 1 <= chg.page_modified <= len(doc_b.pages)

    for pd, aln, (pb_start, pb_end) in zip(
        result.page_diffs, result.alignments, mod_spans, strict=True
    ):
        assert pd.status in ("matched", "modified")
        assert aln.status == pd.status
        reconstructed_a_k = "".join(t.text for t in pd.inline_tokens if t.op != DiffTokenOp.INSERT)
        reconstructed_b_k = "".join(t.text for t in pd.inline_tokens if t.op != DiffTokenOp.DELETE)
        assert reconstructed_b_k == mod_stream[pb_start:pb_end]
        assert len(reconstructed_a_k) - pd.deleted_chars == len(reconstructed_b_k) - pd.inserted_chars

        for prev, curr in zip(pd.inline_tokens, pd.inline_tokens[1:]):
            assert prev.op != curr.op

    if doc_b.pages:
        full_reconstructed_a = "".join(
            t.text for pd in result.page_diffs for t in pd.inline_tokens if t.op != DiffTokenOp.INSERT
        )
        full_reconstructed_b = "".join(
            t.text for pd in result.page_diffs for t in pd.inline_tokens if t.op != DiffTokenOp.DELETE
        )
        assert full_reconstructed_a == orig_stream
        assert full_reconstructed_b == mod_stream
        assert sum(pd.change_count for pd in result.page_diffs) == len(result.changes)

    sim = result.similarity
    assert sim.original_char_count == len(orig_stream)
    assert sim.modified_char_count == len(mod_stream)
    assert (
        sim.original_char_count - sim.total_deleted_chars
        == sim.modified_char_count - sim.total_inserted_chars
    )


class TestStreamVsPdfDiffDocxAndFontDrift:
    def test_docx_vs_pdf_exact_multipage_stream_match(self) -> None:
        p1 = "Điều 1. Phạm vi công việc và tiêu chuẩn nghiệm thu."
        p2 = "Điều 2. Giá trị hợp đồng là 500.000.000 VNĐ thanh toán trong 30 ngày."
        p3 = "Điều 3. Hiệu lực hợp đồng và chữ ký đại diện hai bên."

        doc_word = _make_docx_doc(f"{p1}\n{p2}\n{p3}")
        doc_pdf = _make_doc([p1, p2, p3], filename="returned.pdf")

        result = compute_diff(doc_word, doc_pdf)

        assert result.changes == []
        assert result.incomplete is False
        assert result.similarity.strict_exact_match is True
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.strict_similarity == 100.0
        assert result.similarity.normalized_similarity == 100.0
        assert [(pd.page_original, pd.page_modified, pd.status) for pd in result.page_diffs] == [
            (None, 1, "matched"),
            (None, 2, "matched"),
            (None, 3, "matched"),
        ]
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_line_wrap_reflow_normalized_100_strict_below_100(self) -> None:
        word_text = (
            "Điều 1. Bên B có trách nhiệm cung cấp giải pháp phần mềm theo đúng tiến độ cam kết.\n"
            "Điều 2. Giá trị hợp đồng là 250.000.000 VNĐ và được thanh toán trong vòng 15 ngày làm việc."
        )
        pdf_pages = [
            "Điều 1. Bên B có trách nhiệm\ncung cấp giải pháp phần mềm\ntheo đúng tiến độ cam kết.",
            "Điều 2. Giá trị hợp đồng là 250.000.000 VNĐ\nvà được thanh toán trong vòng\n15 ngày làm việc.",
        ]
        doc_word = _make_docx_doc(word_text)
        doc_pdf = _make_doc(pdf_pages, filename="returned.pdf")

        result = compute_diff(doc_word, doc_pdf)

        assert result.similarity.normalized_exact_match is True
        assert result.similarity.normalized_similarity == 100.0
        assert result.similarity.strict_exact_match is False
        assert result.similarity.strict_similarity < 100.0
        assert result.changes
        for chg in result.changes:
            assert chg.page_original is None
            assert chg.page_modified in (1, 2)
            assert chg.original_text.strip() == ""
            assert chg.modified_text.strip() == ""
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_header_footer_and_page_number_deduplication(self) -> None:
        word_body = (
            "Điều 1. Quy định chung về cung cấp dịch vụ.\n"
            "Điều 2. Quyền và nghĩa vụ của các bên.\n"
            "Điều 3. Điều khoản thanh toán và bảo mật."
        )
        doc_word = _make_docx_doc(
            word_body,
            headers_footers=["CÔNG TY TNHH ABC - HỢP ĐỒNG DỊCH VỤ", "Trang /"],
        )
        pdf_pages = [
            "CÔNG TY TNHH ABC - HỢP ĐỒNG DỊCH VỤ\nĐiều 1. Quy định chung về cung cấp dịch vụ.\nTrang 1/3",
            "CÔNG TY TNHH ABC - HỢP ĐỒNG DỊCH VỤ\nĐiều 2. Quyền và nghĩa vụ của các bên.\nTrang 2/3",
            "CÔNG TY TNHH ABC - HỢP ĐỒNG DỊCH VỤ\nĐiều 3. Điều khoản thanh toán và bảo mật.\nTrang 3/3",
        ]
        doc_pdf = _make_doc(pdf_pages, filename="returned.pdf")

        result = compute_diff(doc_word, doc_pdf)

        assert result.changes == []
        assert result.similarity.strict_exact_match is True
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.normalized_similarity == 100.0
        _assert_stream_invariants(result, doc_word, doc_pdf)

    @pytest.mark.parametrize("footer", ["{page}", "Trang/ Page {page}"])
    def test_docx_vs_pdf_sequential_page_numbers_deduplicated(self, footer: str) -> None:
        word_body = "Trang đầu hợp đồng.\nTrang giữa hợp đồng.\nTrang cuối hợp đồng."
        doc_word = _make_docx_doc(word_body, headers_footers=[])
        pdf_pages = [
            f"Trang đầu hợp đồng.\n{footer.format(page=1)}",
            f"Trang giữa hợp đồng.\n{footer.format(page=2)}",
            f"Trang cuối hợp đồng.\n{footer.format(page=3)}",
        ]
        doc_pdf = _make_doc(pdf_pages, filename="returned.pdf")

        result = compute_diff(doc_word, doc_pdf)
        assert result.changes == []
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.normalized_similarity == 100.0
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_tampered_header_on_single_page_is_detected(self) -> None:
        word_body = "Điều 1. Nội dung một.\nĐiều 2. Nội dung hai.\nĐiều 3. Nội dung ba."
        doc_word = _make_docx_doc(word_body, headers_footers=["CÔNG TY TNHH ABC"])
        pdf_pages = [
            "CÔNG TY TNHH ABC\nĐiều 1. Nội dung một.",
            "CÔNG TY GIẢ MẠO XYZ\nĐiều 2. Nội dung hai.",
            "CÔNG TY TNHH ABC\nĐiều 3. Nội dung ba.",
        ]
        doc_pdf = _make_doc(pdf_pages, filename="returned.pdf")

        result = compute_diff(doc_word, doc_pdf)
        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.change_type is ChangeType.INSERT
        assert chg.page_modified == 2
        assert "CÔNG TY GIẢ MẠO XYZ" in chg.modified_text
        assert result.similarity.normalized_exact_match is False
        assert result.similarity.normalized_similarity < 100.0
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_single_char_edit_maps_page_modified_and_caps_at_99_99(self) -> None:
        boilerplate = (
            "Điều khoản tiêu chuẩn về thực hiện hợp đồng, nghiệm thu và bàn giao sản phẩm theo tiến độ.\n"
        )
        page_chunk = boilerplate * 130
        target_orig = "Điều 12. Phí phạt chậm thanh toán là 5% trên tổng giá trị hợp đồng chưa thanh toán.\n"
        target_mod = "Điều 12. Phí phạt chậm thanh toán là 8% trên tổng giá trị hợp đồng chưa thanh toán.\n"

        pdf_pages = [
            f"Phần 1\n{page_chunk}",
            f"Phần 2\n{page_chunk}",
            f"Phần 3\n{boilerplate * 60}{target_mod}{boilerplate * 60}",
            f"Phần 4\n{page_chunk}",
            f"Phần 5\n{page_chunk}",
        ]
        word_pages = list(pdf_pages)
        word_pages[2] = f"Phần 3\n{boilerplate * 60}{target_orig}{boilerplate * 60}"
        doc_word = _make_docx_doc("".join(word_pages))
        doc_pdf = _make_doc(pdf_pages, filename="returned.pdf")

        result = compute_diff(doc_word, doc_pdf)

        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.page_original is None
        assert chg.page_modified == 3
        assert chg.change_type is ChangeType.REPLACE
        assert chg.original_text == "5"
        assert chg.modified_text == "8"
        assert result.similarity.strict_exact_match is False
        assert result.similarity.normalized_exact_match is False
        assert result.similarity.strict_similarity == 99.99
        assert result.similarity.normalized_similarity == 99.99
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_cross_page_context_and_large_anchored_diff(self) -> None:
        # 25 pages (> 6,000 tokens) to exercise token-anchored 1-gram + 3-gram path.
        word_sections = [
            f"Điều {i + 1}. Nội dung chuẩn hóa của hạng mục K{1000 + i} gồm "
            + " ".join(f"mục_{i}_{w}" for w in range(110))
            + " kết thúc điều khoản."
            for i in range(25)
        ]
        word_sections[1] = word_sections[1].replace("mục_1_50", "Bên A chịu chi phí")
        word_sections[12] = word_sections[12].replace("mục_12_50", "Phạt vi phạm 10% giá trị")
        word_sections[23] = word_sections[23].replace("mục_23_50", "không chịu trách nhiệm")

        pdf_sections = list(word_sections)
        pdf_sections[1] = pdf_sections[1].replace("Bên A chịu chi phí", "Bên B chịu chi phí")
        pdf_sections[12] = pdf_sections[12].replace("Phạt vi phạm 10% giá trị", "Phạt vi phạm 2% giá trị")
        pdf_sections[23] = pdf_sections[23].replace("không chịu trách nhiệm", "chịu trách nhiệm")

        doc_word = _make_docx_doc("\n".join(word_sections))
        doc_pdf = _make_doc(pdf_sections, filename="returned.pdf")

        start = time.monotonic()
        result = compute_diff(doc_word, doc_pdf)
        elapsed = time.monotonic() - start

        assert elapsed < 1.5
        assert result.incomplete is False
        assert [c.page_modified for c in result.changes] == [2, 13, 24]
        assert result.changes[0].original_text == "A"
        assert result.changes[0].modified_text == "B"
        assert result.changes[1].original_text == "10"
        assert result.changes[1].modified_text == "2"
        assert "không" in result.changes[2].original_text
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_cross_page_replace_and_boundary_context(self) -> None:
        # "Bên " at end of PDF page 1 and "A" -> "B" at start of PDF page 2.
        doc_word = _make_docx_doc("Điều 4: Nghĩa vụ thuộc về Bên A chịu toàn bộ chi phí vận chuyển.")
        doc_pdf = _make_doc(
            ["Điều 4: Nghĩa vụ thuộc về Bên", "B chịu toàn bộ chi phí vận chuyển."],
            filename="returned.pdf",
        )

        result = compute_diff(doc_word, doc_pdf)
        role_changes = [c for c in result.changes if c.original_text == "A" and c.modified_text == "B"]
        assert len(role_changes) == 1
        assert role_changes[0].page_modified == 2
        assert role_changes[0].context_before.rstrip().endswith("Bên")
        _assert_stream_invariants(result, doc_word, doc_pdf)

        # Cross-page single replace block slices cleanly across pages 1 and 2.
        doc_word2 = _make_docx_doc("Mở đầu.\nĐoạn văn gốc hoàn toàn khác biệt.\nKết thúc.")
        doc_pdf2 = _make_doc(
            ["Mở đầu.\nNội dung mới phần đầu", "và nội dung mới phần sau.\nKết thúc."],
            filename="returned.pdf",
        )
        res2 = compute_diff(doc_word2, doc_pdf2)
        assert res2.changes
        _assert_stream_invariants(res2, doc_word2, doc_pdf2)

    def test_docx_vs_pdf_budget_exhaustion_preserves_reconstruction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(diff_engine, "DIFF_TASK_WORK_LIMIT", 50)
        doc_word = _make_docx_doc("Điều 1. Nội dung hợp đồng bản gốc rất dài.\nĐiều 2. Thanh toán 100%.")
        doc_pdf = _make_doc(
            ["Điều 1. Nội dung hợp đồng bản sửa đổi rất dài.", "Điều 2. Thanh toán 50%."],
            filename="returned.pdf",
        )
        result = compute_diff(doc_word, doc_pdf)
        assert result.incomplete is True
        assert result.warnings
        assert all(a.incomplete for a in result.alignments)
        _assert_stream_invariants(result, doc_word, doc_pdf)

    def test_docx_vs_pdf_empty_sides_and_single_page_header(self) -> None:
        # Empty PDF against non-empty Word
        doc_word = _make_docx_doc("Nội dung gốc.")
        empty_pdf = _make_doc([], filename="empty.pdf")
        res_empty_pdf = compute_diff(doc_word, empty_pdf)
        assert len(res_empty_pdf.changes) == 1
        assert res_empty_pdf.changes[0].change_type is ChangeType.DELETE
        assert res_empty_pdf.changes[0].page_modified is None
        assert res_empty_pdf.similarity.strict_similarity == 0.0

        # Empty Word against non-empty PDF
        empty_word = _make_docx_doc("")
        pdf_two = _make_doc(["Trang 1", "Trang 2"], filename="two.pdf")
        res_empty_word = compute_diff(empty_word, pdf_two)
        assert all(c.change_type is ChangeType.INSERT for c in res_empty_word.changes)
        _assert_stream_invariants(res_empty_word, empty_word, pdf_two)

        # Single-page PDF with exact Word header not in body
        word_1p = _make_docx_doc("Điều 1. Nội dung chính.", headers_footers=["TIÊU ĐỀ ĐẦU TRANG"])
        pdf_1p = _make_doc(["TIÊU ĐỀ ĐẦU TRANG\nĐiều 1. Nội dung chính."], filename="one.pdf")
        res_1p = compute_diff(word_1p, pdf_1p)
        assert res_1p.changes == []
        assert res_1p.similarity.normalized_exact_match is True
        _assert_stream_invariants(res_1p, word_1p, pdf_1p)

    def test_font_drift_guard_stream_vs_pages_2_vs_3_no_false_page_added(self) -> None:
        converted_pdf = _make_doc(
            [
                "CÔNG TY ABC\nĐiều 1. Nội dung một.\nĐiều 2. Nội dung hai.\nTrang 1/2",
                "CÔNG TY ABC\nĐiều 3. Nội dung ba.\nTrang 2/2",
            ],
            filename="converted.pdf",
        )
        returned_pdf = _make_doc(
            [
                "CÔNG TY ABC\nĐiều 1. Nội dung một.\nTrang 1/3",
                "CÔNG TY ABC\nĐiều 2. Nội dung hai.\nTrang 2/3",
                "CÔNG TY ABC\nĐiều 3. Nội dung ba.\nTrang 3/3",
            ],
            filename="returned.pdf",
        )

        result = compute_diff(converted_pdf, returned_pdf, stream_vs_pages=True)
        assert result.changes == []
        assert result.similarity.strict_exact_match is True
        assert result.similarity.normalized_exact_match is True
        assert result.similarity.normalized_similarity == 100.0
        assert all(pd.status == "matched" for pd in result.page_diffs)
        _assert_stream_invariants(result, converted_pdf, returned_pdf)

    def test_font_drift_guard_detects_real_edit_with_both_page_mappings(self) -> None:
        converted_pdf = _make_doc(
            [
                "Điều 1. Giới thiệu chung.\nĐiều 2. Phạm vi dịch vụ.",
                "Điều 3. Giá trị hợp đồng: 500.000.000 VNĐ.",
            ],
            filename="converted.pdf",
        )
        returned_pdf = _make_doc(
            [
                "Điều 1. Giới thiệu chung.",
                "Điều 2. Phạm vi dịch vụ.",
                "Điều 3. Giá trị hợp đồng: 800.000.000 VNĐ.",
            ],
            filename="returned.pdf",
        )

        result = compute_diff(converted_pdf, returned_pdf, stream_vs_pages=True)
        assert len(result.changes) == 1
        chg = result.changes[0]
        assert chg.change_type is ChangeType.REPLACE
        assert chg.page_original == 2
        assert chg.page_modified == 3
        assert chg.original_text == "5"
        assert chg.modified_text == "8"
        _assert_stream_invariants(result, converted_pdf, returned_pdf)

    @pytest.mark.parametrize("label", ["Trang", "Trang/ Page"])
    def test_font_drift_guard_1_vs_2_pages_deduplicates_shared_header_footer(self, label: str) -> None:
        converted_pdf = _make_doc(
            [f"CÔNG TY ABC\nĐiều 1. Nội dung A.\nĐiều 2. Nội dung B.\n{label} 1/1"],
            filename="converted.pdf",
        )
        returned_pdf = _make_doc(
            [
                f"CÔNG TY ABC\nĐiều 1. Nội dung A.\n{label} 1/2",
                f"CÔNG TY ABC\nĐiều 2. Nội dung B.\n{label} 2/2",
            ],
            filename="returned.pdf",
        )
        result = compute_diff(converted_pdf, returned_pdf, stream_vs_pages=True)
        assert result.changes == []
        assert result.similarity.normalized_exact_match is True
        _assert_stream_invariants(result, converted_pdf, returned_pdf)

    def test_docx_vs_pdf_header_contract_number_tampering_not_masked_by_page_skeleton(self) -> None:
        word_body = "Điều 1. Nội dung một.\nĐiều 2. Nội dung hai."
        doc_word = _make_docx_doc(
            word_body,
            headers_footers=["Hợp đồng số 01/2026 - Trang /"],
        )
        # Valid contract number matches -> stripped cleanly
        pdf_valid = _make_doc(
            [
                "Hợp đồng số 01/2026 - Trang 1/2\nĐiều 1. Nội dung một.",
                "Hợp đồng số 01/2026 - Trang 2/2\nĐiều 2. Nội dung hai.",
            ],
            filename="valid.pdf",
        )
        res_valid = compute_diff(doc_word, pdf_valid)
        assert res_valid.changes == []
        assert res_valid.similarity.normalized_exact_match is True
        _assert_stream_invariants(res_valid, doc_word, pdf_valid)

        # Counterparty altered contract number 01/2026 -> 99/2026 on every page -> MUST be detected!
        pdf_tampered = _make_doc(
            [
                "Hợp đồng số 99/2026 - Trang 1/2\nĐiều 1. Nội dung một.",
                "Hợp đồng số 99/2026 - Trang 2/2\nĐiều 2. Nội dung hai.",
            ],
            filename="tampered.pdf",
        )
        res_tampered = compute_diff(doc_word, pdf_tampered)
        assert res_tampered.changes
        assert any("99/2026" in c.modified_text for c in res_tampered.changes)
        assert res_tampered.similarity.normalized_exact_match is False
        _assert_stream_invariants(res_tampered, doc_word, pdf_tampered)


def _build_vietnamese_contract_page(page_idx: int, clause_count: int = 22) -> str:
    """Build a realistic ~2,300-2,600 char Vietnamese contract page with natural word repetition."""
    topics = [
        "thanh toán và quyết toán chi phí tổ chức sự kiện",
        "nghiệm thu hạng mục dịch vụ và bàn giao hồ sơ",
        "trách nhiệm bảo mật thông tin và dữ liệu khách hàng",
        "quy định phạt vi phạm tiến độ và bồi thường thiệt hại",
        "điều kiện bất khả kháng và thông báo bằng văn bản",
        "phạm vi cung cấp nhân sự, âm thanh, ánh sáng và vận chuyển",
    ]
    lines = [f"ĐIỀU {page_idx + 1}. QUY ĐỊNH CHI TIẾT PHẦN {page_idx + 1} CỦA HỢP ĐỒNG DỊCH VỤ"]
    for c in range(clause_count):
        topic = topics[(page_idx + c) % len(topics)]
        lines.append(
            f"Khoản {page_idx + 1}.{c + 1}: Bên A và Bên B thống nhất thực hiện nội dung {topic} "
            f"theo mã hạng mục HD{page_idx + 1:02d}-{c + 1:02d} trong thời hạn {7 + (c % 15)} ngày làm việc "
            f"kể từ ngày xác nhận biên bản."
        )
    return "\n".join(lines)


def _inject_light_ocr_noise(text: str, seed: int) -> str:
    """Inject deterministic ~2-3% Vietnamese OCR diacritic and spacing noise."""
    diac_map = {
        "ệ": "ê",
        "ợ": "ơ",
        "ộ": "ô",
        "ả": "a",
        "à": "a",
        "á": "a",
        "ạ": "a",
        "ầ": "â",
        "ề": "ê",
        "đ": "d",
        "Đ": "D",
        "ư": "u",
        "ứ": "u",
        "ồ": "ô",
        "ố": "ô",
        "ỉ": "i",
        "ị": "i",
    }
    out: list[str] = []
    # Deterministic lightweight hash so tests never depend on global random state.
    state = (seed * 1103515245 + 12345) & 0x7FFFFFFF
    for ch in text:
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        bucket = state % 100
        if ch in diac_map and bucket < 7:
            out.append(diac_map[ch])
        elif ch == "\n" and bucket < 5:
            out.append(" ")
        elif ch == " " and bucket < 1:
            out.append("  ")
        else:
            out.append(ch)
    return "".join(out)


class TestBugC1AndBugC2Regressions:
    def test_bug_c1_12_page_noisy_ocr_alignment_keeps_budget_and_high_similarity(self) -> None:
        """BUG-C1: 12-page digital vs noisy OCR must not exhaust budget in align_pages."""
        digital_pages = [
            _build_vietnamese_contract_page(i, clause_count=16) for i in range(12)
        ]
        # Embed a real financial clause on page 6 to verify localized change detection.
        digital_pages[5] = digital_pages[5] + "\nTổng giá trị thanh toán đợt 1 là 500.000.000 VND."

        ocr_pages_text = [_inject_light_ocr_noise(text, seed=100 + i) for i, text in enumerate(digital_pages)]
        ocr_pages_text[5] = ocr_pages_text[5].replace("500.000.000", "800.000.000")

        doc_digital = _make_doc(digital_pages, filename="digital_12p.pdf")
        doc_ocr = ExtractedDocument(
            filename="scan_150dpi_12p.pdf",
            page_count=len(ocr_pages_text),
            pages=[
                _make_page(i + 1, txt, method=ExtractionMethod.OCR)
                for i, txt in enumerate(ocr_pages_text)
            ],
        )

        # Verify _align_page_indices uses only a tiny fraction of its own WorkBudget.
        align_budget = WorkBudget(diff_engine.DIFF_TASK_WORK_LIMIT)
        align_warnings: list[str] = []
        aligned_idx = diff_engine._align_page_indices(
            doc_digital.pages, doc_ocr.pages, budget=align_budget, warnings=align_warnings
        )
        assert align_warnings == []
        assert align_budget.incomplete is False
        used_align_work = diff_engine.DIFF_TASK_WORK_LIMIT - align_budget.remaining
        assert used_align_work < diff_engine.DIFF_TASK_WORK_LIMIT // 10
        assert aligned_idx == [(i, i) for i in range(12)]

        # Full compute_diff must keep strict > 85%, normalized > 90%, complete=True.
        result = compute_diff(doc_digital, doc_ocr)
        assert result.incomplete is False
        assert result.warnings == []
        assert result.similarity.strict_similarity > 85.0
        assert result.similarity.normalized_similarity > 90.0
        assert len(result.page_diffs) == 12
        for idx, pd in enumerate(result.page_diffs):
            assert pd.page_original == idx + 1
            assert pd.page_modified == idx + 1
            assert pd.strict_similarity > 85.0
            assert pd.normalized_similarity > 90.0

        # The tampered amount on page 6 must be captured as a crisp change, not a whole-page blob.
        page6_amount_changes = [
            c
            for c in result.changes
            if c.page_original == 6 and "5" in c.original_text and "8" in c.modified_text and len(c.original_text) < 40
        ]
        assert page6_amount_changes
        _assert_token_reconstruction(result, doc_digital, doc_ocr)

    def test_bug_c1_align_budget_is_isolated_from_page_diff_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exhausting the alignment budget must never starve the per-page diff WorkBudget."""
        p1_orig = _build_vietnamese_contract_page(0, clause_count=8)
        p2_orig = _build_vietnamese_contract_page(1, clause_count=8)
        p1_mod = p1_orig.replace("HD01-04", "HD01-99")
        p2_mod = p2_orig.replace("HD02-04", "HD02-88")

        doc_a = _make_doc([p1_orig, p2_orig])
        doc_b = _make_doc([p1_mod, p2_mod])

        def _exhausting_align(
            pages_a: list[ExtractedPage],
            pages_b: list[ExtractedPage],
            *,
            match_threshold: float = diff_engine.PAGE_MATCH_THRESHOLD,
            budget: WorkBudget,
            warnings: list[str],
        ) -> list[tuple[int | None, int | None]]:
            budget.consume(budget.remaining + 1)
            assert budget.incomplete is True
            return [(i, i) for i in range(min(len(pages_a), len(pages_b)))]

        monkeypatch.setattr(diff_engine, "_align_page_indices", _exhausting_align)
        result = compute_diff(doc_a, doc_b)

        # Page diff budget was NOT starved: both pages get exact localized diffs (> 99% similar).
        assert result.similarity.strict_similarity > 99.0
        assert result.similarity.normalized_similarity > 99.0
        assert [(c.original_text, c.modified_text) for c in result.changes] == [
            ("04", "99"),
            ("04", "88"),
        ]
        _assert_token_reconstruction(result, doc_a, doc_b)

    def test_bug_c2_over_4m_pairs_vietnamese_page_99pct_similar_does_not_collapse(self) -> None:
        """BUG-C2: 2,300+ char Vietnamese page (>4M pairs) at ~99% match must stay >98%, not ~7.91%."""
        page_orig = _build_vietnamese_contract_page(2, clause_count=20)
        norm_orig = _normalize_content(page_orig)
        assert len(norm_orig) >= 2_300
        assert len(norm_orig) * len(norm_orig) > CHAR_DIFF_PAIR_LIMIT

        # Place two small localized edits near start and end so prefix/suffix trim leaves >2,100 chars.
        page_mod = page_orig.replace("HD03-01", "HD03-91").replace("HD03-20", "HD03-99")
        # Also test single-line reflow so raw_text differs from normalized_text and enters >4M fallback.
        single_line_orig = norm_orig
        single_line_mod = _normalize_content(page_mod)
        assert len(single_line_orig) * len(single_line_mod) > CHAR_DIFF_PAIR_LIMIT

        # 1) PDF-vs-PDF path (_diff_word_tokens_to_char_opcodes)
        doc_a = _make_doc([single_line_orig])
        doc_b = _make_doc([single_line_mod])
        res_pdf = compute_diff(doc_a, doc_b)
        assert res_pdf.incomplete is False
        assert res_pdf.similarity.strict_similarity > 98.0
        assert res_pdf.similarity.normalized_similarity > 98.0
        assert res_pdf.page_diffs[0].normalized_similarity > 98.0
        assert [(c.original_text, c.modified_text) for c in res_pdf.changes] == [
            ("0", "9"),
            ("20", "99"),
        ]
        _assert_token_reconstruction(res_pdf, doc_a, doc_b)

        # 2) DOCX-vs-PDF stream path (_diff_token_subrange & per-page normalized_similarity)
        doc_word = _make_docx_doc(page_orig)
        doc_returned = _make_doc([page_mod], filename="returned.pdf")
        res_stream = compute_diff(doc_word, doc_returned)
        assert res_stream.incomplete is False
        assert res_stream.similarity.strict_similarity > 98.0
        assert res_stream.similarity.normalized_similarity > 98.0
        assert res_stream.page_diffs[0].normalized_similarity > 98.0
        assert [(c.original_text, c.modified_text) for c in res_stream.changes] == [
            ("0", "9"),
            ("20", "99"),
        ]
        _assert_stream_invariants(res_stream, doc_word, doc_returned)

    def test_bug_c2_over_4m_pairs_ocr_noise_page_preserves_high_similarity(self) -> None:
        """BUG-C2: Single >2,400-char OCR page (>5.7M pairs) with spread noise stays >90% similar."""
        page_orig = _normalize_content(_build_vietnamese_contract_page(3, clause_count=22))
        page_ocr = _normalize_content(_inject_light_ocr_noise(page_orig, seed=77))
        assert len(page_orig) * len(page_ocr) > CHAR_DIFF_PAIR_LIMIT

        doc_a = _make_doc([page_orig])
        doc_b = _make_doc([page_ocr])
        result = compute_diff(doc_a, doc_b)

        assert result.incomplete is False
        assert result.similarity.strict_similarity > 90.0
        assert result.similarity.normalized_similarity > 90.0
        assert result.page_diffs[0].normalized_similarity > 90.0
        _assert_token_reconstruction(result, doc_a, doc_b)


class TestFormDotLeaderDiffRegression:
    """FIX-DOTS: Replacing text with dot-leaders on one form line must yield exactly 1 DiffChange."""

    @pytest.mark.parametrize("sinh_ngay_shift_pt", [0.0, 1.5, -1.5])
    def test_replacing_name_with_dot_leaders_yields_single_medium_replace_change(
        self,
        sinh_ngay_shift_pt: float,
    ) -> None:
        import pymupdf
        from conftest import _register_page_font
        from pdf_checker.extractor import extract_document
        from pdf_checker.models import OcrMode, RiskLevel
        from pdf_checker.risk_analyzer import analyze_changes

        def _build_form_pdf(*, include_name: bool, right_shift: float = 0.0) -> bytes:
            with pymupdf.open() as pdf:
                page = pdf.new_page(width=595.0, height=842.0)
                uni_font = _register_page_font(page)
                page.insert_text((50.0, 80.0), "GIẤY ĐĂNG KÝ THÔNG TIN", fontname=uni_font, fontsize=12.0)

                left_text = "Tên tôi là: Lê Chí Quốc Hùng" if include_name else "Tên tôi là: "
                page.insert_text((50.0, 120.0), left_text, fontname=uni_font, fontsize=12.0)
                left_x1 = max(
                    float(s["bbox"][2])
                    for b in page.get_text("dict")["blocks"]
                    if b.get("type") == 0
                    for ln in b.get("lines", ())
                    for s in ln.get("spans", ())
                    if "Tên tôi là:" in s.get("text", "")
                )

                dots_x0 = left_x1 + 1.5
                right_x0 = 360.0 + right_shift
                dot_w = pymupdf.get_text_length(".", fontname="times-roman", fontsize=11.0)
                dot_count = max(7, int((right_x0 - dots_x0 - 2.0) / dot_w))
                dots_text = "." * dot_count

                # Draw "Sinh ngày ..." BEFORE the dot-leader (exact out-of-order stream scenario).
                page.insert_text((right_x0, 120.0), "Sinh ngày 29 / 03 / 2002", fontname=uni_font, fontsize=12.0)
                page.insert_text((dots_x0, 120.0), dots_text, fontname="tiro", fontsize=11.0)
                page.insert_text((50.0, 150.0), "Địa chỉ thường trú: TP. Hồ Chí Minh", fontname=uni_font, fontsize=12.0)
                return pdf.tobytes()

        pdf_orig = _build_form_pdf(include_name=True, right_shift=0.0)
        pdf_mod = _build_form_pdf(include_name=False, right_shift=sinh_ngay_shift_pt)

        doc_orig = extract_document(pdf_orig, filename="Test01.pdf", ocr_mode=OcrMode.OFF)
        doc_mod = extract_document(pdf_mod, filename="Test02.pdf", ocr_mode=OcrMode.OFF)

        result = compute_diff(doc_orig, doc_mod)
        classified = analyze_changes(result.changes)

        assert len(result.changes) == 1
        assert len(classified) == 1
        chg = classified[0]
        assert chg.id == "chg-0001"
        assert chg.change_type == ChangeType.REPLACE
        assert chg.risk_level == RiskLevel.MEDIUM
        assert "Lê Chí Quốc Hùng" in chg.original_text
        assert chg.modified_text and set(chg.modified_text.strip()) == {"."}
        assert not any(c.risk_level == RiskLevel.LOW for c in classified)
        _assert_token_reconstruction(result, doc_orig, doc_mod)
