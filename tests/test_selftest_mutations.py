"""Exercise PDF mutation generation using only synthetic documents."""

import random
import time
from contextlib import closing
from datetime import date

import pymupdf
import pytest

from conftest import _register_page_font
from pdf_checker.models import WorkBudget
from pdf_checker.security import PdfSecurityError
from pdf_checker.selftest_mutations import (
    _EXPECTED,
    _PATTERNS,
    Mutation,
    _text_edits,
    generate_mutations,
)
from pdf_checker.service import ComparisonService, PdfWorker, _read_file_limited


@pytest.fixture
def contract_pdf():
    with pymupdf.open() as doc:
        for line in (
            "Amount: 172.113.984 VND for services",
            "Effective date: 29/02/2024",
            "Deposit rate: 50% of the total",
            "Supplier không giao hang",
            "Bên A: Supplier",
        ):
            doc.new_page(width=360, height=240).insert_text((36, 85), line)
        return doc.tobytes()


def test_mutations_match_ground_truth_and_real_compare(contract_pdf):
    result = generate_mutations(contract_pdf, seed=13)
    mutations = {mutation.kind: mutation for mutation in result.mutations}
    assert set(mutations) == {
        "money", "date", "percent", "negation", "party_role", "white_text", "tiny_text",
    }
    assert all(mutation.skip_reason is None for mutation in mutations.values())
    assert len({mutation.id for mutation in mutations.values()}) == 7

    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as modified:
        for kind, page_num in zip(("money", "date", "percent", "negation", "party_role"), range(1, 6)):
            mutation = mutations[kind]
            assert mutation.page_num == page_num
            assert mutation.context_before != mutation.context_after
            actual = modified[page_num - 1].get_text(sort=True)
            assert " ".join(mutation.context_after.split()) in " ".join(actual.split())
        day, month, year = mutations["date"].context_after.split()[-1].split("/")
        assert date(int(year), int(month), int(day)) != date(2024, 2, 29)

    report = ComparisonService().compare_pdfs(
        contract_pdf, result.pdf_bytes, ocr_mode="off", visual_scope="none"
    )
    for kind in ("white_text", "tiny_text"):
        mutation = mutations[kind]
        matching = [
            finding for finding in report.anomalies
            if finding.document_side == "modified" and finding.page_num == mutation.page_num
            and finding.anomaly_type == mutation.expected_code and mutation.after in finding.snippet
        ]
        assert len(matching) == 1
        assert matching[0].risk_level == mutation.expected_risk
        assert pymupdf.Rect(matching[0].bbox).intersects(pymupdf.Rect(mutation.bbox))
    for kind in ("money", "date", "percent", "negation", "party_role"):
        mutation = mutations[kind]
        assert any(
            change.page_modified == mutation.page_num and mutation.expected_code in change.risk_codes
            and change.risk_level == mutation.expected_risk
            for change in report.changes
        ), (kind, report.changes)


def test_seed_is_repeatable_and_regions_do_not_overlap(contract_pdf):
    result = generate_mutations(contract_pdf, seed=10)
    assert result == generate_mutations(contract_pdf, seed=10)
    assert result.mutations != generate_mutations(contract_pdf, seed=11).mutations
    for index, mutation in enumerate(result.mutations):
        for other in result.mutations[:index]:
            if mutation.page_num == other.page_num:
                assert not pymupdf.Rect(mutation.bbox).intersects(pymupdf.Rect(other.bbox))


def test_rotated_page_keeps_neighbouring_text_and_changes_only_the_selected_glyphs():
    with pymupdf.open() as doc:
        page = doc.new_page(width=320, height=180)
        page.insert_text((12, 35), "Amount 172 113 984 VND; tax 7.5%.")
        page.set_rotation(90)
        source = doc.tobytes()

    result = generate_mutations(source)
    selected = {mutation.kind: mutation for mutation in result.mutations}
    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as doc:
        page = doc[0]
        assert page.rotation == 90
        for kind in ("money", "percent", "white_text", "tiny_text"):
            mutation = selected[kind]
            assert mutation.skip_reason is None
            assert (page.rect * page.derotation_matrix).contains(pymupdf.Rect(mutation.bbox))
        line = next(line for line in page.get_text(sort=True).splitlines() if line.startswith("Amount"))
        original = expected = "Amount 172 113 984 VND; tax 7.5%."
        for kind in ("money", "percent"):
            mutation = selected[kind]
            assert len(mutation.before) == len(mutation.after) == 1
            before = mutation.context_before
            after = mutation.context_after
            assert " ".join(after.split()) in " ".join(line.split())
            start = original.index(before)
            changed = next(i for i, (a, b) in enumerate(zip(before, after)) if a != b) + start
            expected = expected[:changed] + mutation.after + expected[changed + 1:]
        assert " ".join(line.split()) == expected


def test_dark_background_accepts_tiny_text_and_skips_white_text():
    with pymupdf.open() as doc:
        page = doc.new_page(width=360, height=240)
        page.draw_rect(page.rect, color=None, fill=(0, 0, 0))
        source = doc.tobytes()

    result = generate_mutations(source)
    selected = {mutation.kind: mutation for mutation in result.mutations}
    assert selected["white_text"].skip_reason
    assert selected["tiny_text"].skip_reason is None
    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as doc:
        span = doc[0].get_text("dict")["blocks"][0]["lines"][0]["spans"][0]
        assert span["text"] == selected["tiny_text"].after
        assert span["size"] == 2
        assert span["color"] == 0xFFFFFF


def test_missing_and_unsafe_candidates_are_skipped():
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=90)
        scan = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 160, 90), False)
        scan.clear_with(40)
        page.insert_image(page.rect, pixmap=scan)
        page.insert_text((7, 20), "31/02/2024 hàng không")
        page.insert_text((7, 45), "khôngg")
        page.insert_text((7, 66), "250 VND", render_mode=3)
        source = doc.tobytes()

    result = generate_mutations(source)
    assert result.pdf_bytes == source
    assert len(result.mutations) == 7
    assert all(mutation.skip_reason and mutation.page_num is None for mutation in result.mutations)


def test_spawn_worker_preserves_source_and_leaves_no_files_beside_it(tmp_path, contract_pdf):
    path = tmp_path / "original.pdf"
    path.write_bytes(contract_pdf)
    with closing(PdfWorker(generate_mutations, pdf_bytes=_read_file_limited(path, 1_000_000))) as worker:
        result = worker.result(timeout=30)

    assert result == generate_mutations(contract_pdf)
    assert result.pdf_bytes != contract_pdf
    assert path.read_bytes() == contract_pdf
    assert set(tmp_path.iterdir()) == {path}


def test_corrupt_pdf_is_rejected():
    with pytest.raises(PdfSecurityError):
        generate_mutations(b"%PDF-1.7\ninvalid")


def test_byte_limit_applies_to_serialized_output_too(contract_pdf):
    with pytest.raises(PdfSecurityError) as exc_info:
        generate_mutations(contract_pdf, max_bytes=len(contract_pdf))
    assert exc_info.value.error_code == "FILE_TOO_LARGE"


def test_money_and_percent_avoid_redos_on_24k_digit_groups():
    payload = "123 456 " * 3000  # 24,000 chars of grouped digits without unit suffix

    t0 = time.perf_counter()
    assert list(_PATTERNS["money"].finditer(payload)) == []
    assert list(_PATTERNS["percent"].finditer(payload)) == []
    assert list(_PATTERNS["percent"].finditer(payload + "%")) != []
    assert list(_PATTERNS["money"].finditer(payload + " VND")) != []
    assert time.perf_counter() - t0 < 0.5

    with pymupdf.open() as doc:
        page = doc.new_page(width=200_000, height=200)
        page.insert_text((10, 40), payload, fontsize=6)
        source = doc.tobytes()

    t1 = time.perf_counter()
    result = generate_mutations(source, seed=0)
    elapsed = time.perf_counter() - t1
    assert elapsed < 0.5
    by_kind = {mutation.kind: mutation for mutation in result.mutations}
    for kind in ("money", "date", "percent", "negation", "party_role"):
        assert by_kind[kind].skip_reason is not None


def test_negation_exclusions_88k_runs_linearly_and_consumes_work_budget():
    phrase = "hàng không " * 8000  # 88,000 chars
    chars = [
        {"c": ch, "bbox": (float(i), 10.0, float(i) + 0.8, 20.0), "origin": (float(i), 18.0)}
        for i, ch in enumerate(phrase)
    ]
    line = {
        "dir": (1.0, 0.0),
        "spans": [{"chars": chars, "size": 10.0, "color": 0, "alpha": 255}],
    }

    with pymupdf.open() as doc:
        page = doc.new_page(width=100_000, height=100)
        pending = {kind: Mutation(kind, kind, *expected) for kind, expected in _EXPECTED.items()}
        budget = WorkBudget(1_000_000)

        t0 = time.perf_counter()
        edits = list(_text_edits(page, pending, [line], chars, [], random.Random(0), budget=budget))
        elapsed = time.perf_counter() - t0

        assert elapsed < 0.5
        assert edits == []
        assert "negation" in pending
        assert not budget.incomplete
        assert budget.remaining < 1_000_000

        tight_budget = WorkBudget(50_000)
        pending_tight = {kind: Mutation(kind, kind, *expected) for kind, expected in _EXPECTED.items()}
        tight_edits = list(
            _text_edits(page, pending_tight, [line], chars, [], random.Random(0), budget=tight_budget)
        )
        assert tight_edits == []
        assert tight_budget.incomplete


def test_negation_exclusion_masking_preserves_subsequent_negation():
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=240)
        font = _register_page_font(page)
        page.insert_text((36, 85), "Dich vu hàng không và không thanh toan", fontname=font, fontsize=11)
        source = doc.tobytes()

    result = generate_mutations(source, seed=0)
    negation = next(mutation for mutation in result.mutations if mutation.kind == "negation")
    assert negation.skip_reason is None
    assert negation.before == "không"
    assert negation.context_before.endswith("và không thanh toan")
    assert negation.context_after.endswith("và  thanh toan")
