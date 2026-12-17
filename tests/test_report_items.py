"""Regression tests for the Python report projection."""

import pytest

from pdf_checker.cli import should_fail_report
from pdf_checker.diff_engine import DiffResult, compute_diff
from pdf_checker.models import (
    AnomalyType, ChangeType, ComparisonChecks, ComparisonMetadata, ComparisonReport,
    DiffChange, DocumentFormat, ExtractedDocument, ExtractedPage, ExtractionMethod,
    HiddenTextAnomaly, OcrMode, PageGroupMember, RiskLevel, SimilarityMetrics, Verdict,
    WorkBudget,
)
from pdf_checker.page_coverage import PageCoverage
from pdf_checker.report_items import build_report_items, project_report_items
from pdf_checker.risk_analyzer import analyze_risks, classify_change, compute_verdict, summarize_risks


def _document(text: str, source_format: DocumentFormat) -> ExtractedDocument:
    return ExtractedDocument(filename=f"input.{source_format}", page_count=1, source_format=source_format, pages=[
        ExtractedPage(page_num=1, width=595, height=842, raw_text=text,
                      normalized_text=" ".join(text.split()), extraction_method=ExtractionMethod.DIGITAL),
    ])


def _change(
    change_id: str, before: str, after: str, *, page: int = 1, left: str = "", right: str = "",
) -> DiffChange:
    kind = ChangeType.REPLACE if before and after else ChangeType.DELETE if before else ChangeType.INSERT
    return DiffChange(
        id=change_id, page_original=page, page_modified=page, change_type=kind,
        original_text=before, modified_text=after, context_before=left, context_after=right,
        char_offset_original=len(left), char_offset_modified=len(left),
        deleted_chars=len(before), inserted_chars=len(after),
    )


def _checks(**updates) -> ComparisonChecks:
    return ComparisonChecks(visual_status="completed", visual_exact_match=True, page_sizes_match=True,
                            ocr_complete=True, link_inspection_complete=True).model_copy(update=updates)


def _similarity(*, exact: bool = False, normalized: bool = False) -> SimilarityMetrics:
    return SimilarityMetrics(
        strict_similarity=100 if exact else 90, normalized_similarity=100 if normalized else 90,
        strict_exact_match=exact, normalized_exact_match=normalized,
        original_char_count=100, modified_char_count=100, total_deleted_chars=0, total_inserted_chars=0,
    )


@pytest.mark.parametrize("source_format", ["pdf", "docx"])
def test_whitespace_only_keeps_raw_evidence_and_strict_verdict(source_format: DocumentFormat) -> None:
    before = "Thanh toán 90.000 đồng cho lô hàng này.\r\nĐiều khoản vẫn có hiệu lực."
    after = "Thanh toán\t90.000\u00a0đồng cho lô hàng này.\nĐiều khoản vẫn có hiệu lực."
    diff = compute_diff(_document(before, source_format), _document(after, "pdf"))
    items = build_report_items(diff)
    assert not items.main_items and not items.page_groups
    assert items.whitespace_changes == items.changes
    assert len(items.changes) == len(diff.changes) > 0
    assert any("\u00a0" in change.modified_text for change in items.changes)
    assert all(change.risk_level is RiskLevel.LOW for change in items.changes)
    for raw, classified in zip(diff.changes, items.changes, strict=True):
        exclude = {"risk_codes", "risk_reasons", "whitespace_only"}
        assert raw.model_dump(exclude=exclude) == classified.model_dump(exclude=exclude)
    assert not diff.similarity.strict_exact_match and diff.similarity.normalized_exact_match
    summary = summarize_risks(items.main_items)
    assert summary.total_changes == summary.low == 0
    mode = "docx_vs_pdf" if source_format == "docx" else "pdf_vs_pdf"
    verdict, label, explanation = compute_verdict(
        items.main_items, [], diff.similarity, checks=_checks(), comparison_mode=mode,
        has_whitespace_changes=bool(items.whitespace_changes),
    )
    assert verdict is Verdict.REVIEW_REQUIRED
    assert "khoảng trắng" in explanation
    report = ComparisonReport.model_validate_json(ComparisonReport(
        verdict=verdict, verdict_label=label, verdict_summary=explanation, similarity=diff.similarity,
        metadata=ComparisonMetadata(
            compared_at="2026-01-01", original_filename=f"input.{source_format}", modified_filename="input.pdf",
            original_page_count=1, modified_page_count=1, page_count_diff=0,
            ocr_mode=OcrMode.AUTO, ocr_lang="vie+eng", checks=_checks(), comparison_mode=mode,
        ),
        risk_summary=summary, changes=items.changes, page_groups=items.page_groups,
        page_diffs=diff.page_diffs, anomalies=[],
    ).model_dump_json())
    assert report.changes == items.changes
    assert should_fail_report(report, "any")
    assert not should_fail_report(report, "high")
    legacy = report.model_dump(mode="json")
    legacy.pop("page_groups")
    for change in legacy["changes"]:
        change.pop("whitespace_only")
    legacy = ComparisonReport.model_validate(legacy)
    assert project_report_items(legacy.changes, legacy.page_groups) == (legacy.changes, [])
    classified, summary, verdict, _, _ = analyze_risks(diff.changes, [], diff.similarity, checks=_checks())
    assert summary.total_changes == summary.low == len(classified)
    assert verdict is Verdict.REVIEW_REQUIRED


@pytest.mark.parametrize(("before", "after", "left", "right", "level"), [
    ("−", "-", "", "120", RiskLevel.LOW),
    ("", "\u200b", "", "", RiskLevel.LOW),
    ("", "\u202e", "", "", RiskLevel.LOW),
    ("", "\u00ad", "", "", RiskLevel.LOW),
    ("a", "á", "", "", RiskLevel.MEDIUM),
    ("alpha", "Alpha", "", "", RiskLevel.MEDIUM),
    ("", " ", "blue", "print", RiskLevel.LOW),
    ("", "\u00a0", "Số lượng: 1", "000 bản", RiskLevel.HIGH),
    ("9", "8", "Thanh toán ", "0.000 đồng", RiskLevel.CRITICAL),
])
def test_non_spacing_edits_stay_visible(before, after, left, right, level) -> None:
    change = _change("text", before, after, left=left, right=right)
    items = build_report_items(DiffResult(changes=[change], similarity=_similarity()))
    assert not items.whitespace_changes
    assert items.main_items == items.changes
    assert items.changes[0].risk_level is level


def test_page_group_owns_children_before_move_and_counts_at_highest_level() -> None:
    block = "Materials supplied on site follow the agreed quality handbook."
    money = "Bên A phải thanh toán số tiền 900.000 đồng trong vòng ba ngày."
    spacing = _change("space", "", "\n", page=3)
    owned = _change("owned", "", block, page=3)
    critical = _change("payment", "", money, page=4)
    unpaired = _change("unpaired", block, "", page=1)
    move_text = "Review minutes reflect the decisions of the independent technical committee."
    move_from = _change("from", move_text, "", page=2)
    move_to = _change("to", "", move_text, page=5)
    coverage = [PageCoverage(document_side="modified", members=[
        PageGroupMember(page_num=3, partial=True, change_ids=[spacing.id, owned.id]),
        PageGroupMember(page_num=4, change_ids=[critical.id]),
    ])]
    diff = DiffResult(changes=[spacing, owned, critical, unpaired, move_from, move_to],
                      page_coverage=coverage, similarity=_similarity())
    items = build_report_items(diff)
    group, remaining, move = items.main_items
    assert items.page_groups == [group]
    assert group.id.endswith(owned.id)
    assert [m.change_ids for m in group.members] == [[owned.id], [critical.id]]
    assert group.members[0].partial
    assert group.risk_level is RiskLevel.CRITICAL
    assert [change.risk_level for change in items.changes[1:3]] == [RiskLevel.HIGH, RiskLevel.CRITICAL]
    assert items.whitespace_changes == [items.changes[0]]
    assert remaining.id == unpaired.id and remaining.change_type is ChangeType.DELETE
    assert (move.id, move.change_type, move.risk_level) == (move_from.id, ChangeType.MOVED, RiskLevel.LOW)
    assert classify_change(move) == move
    anomaly = HiddenTextAnomaly(id="anom", document_side="modified", page_num=1,
                               anomaly_type=AnomalyType.TINY_FONT_TEXT, risk_level=RiskLevel.HIGH,
                               description="Chữ nhỏ", snippet="text")
    summary = summarize_risks(items.main_items, [anomaly])
    assert (summary.critical, summary.high, summary.medium, summary.low) == (1, 1, 0, 1)
    assert (summary.total_changes, summary.anomaly_count) == (3, 1)
    verdict, _, explanation = compute_verdict(items.main_items, [anomaly], diff.similarity, checks=_checks())
    assert verdict is Verdict.HIGH_RISK_ALERT
    assert "1 thay đổi mức Nghiêm trọng" in explanation
    assert "1 thay đổi mức Cao" in explanation
    assert coverage[0].members[0].change_ids == [spacing.id, owned.id]


def test_edited_move_keeps_financial_risk_and_counts_once() -> None:
    before = "Các bên đồng ý thanh toán số tiền 100.000 đồng đúng theo thời hạn đã thỏa thuận."
    after = before.replace("100.000", "900.000")
    diff = DiffResult(changes=[_change("from", before, ""), _change("to", "", after, page=2)],
                      similarity=_similarity())
    items = build_report_items(diff)
    (move,) = items.changes
    assert items.main_items == [move]
    assert move.change_type is ChangeType.MOVED
    assert (move.original_text, move.modified_text) == (before, after)
    assert move.risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in move.risk_codes
    assert classify_change(move) == move
    summary = summarize_risks(items.main_items)
    assert summary.total_changes == summary.critical == 1


@pytest.mark.parametrize("diff_incomplete", [False, True])
def test_unverified_moves_stay_atomic_and_keep_incomplete_evidence(diff_incomplete: bool) -> None:
    block = "Materials supplied on site follow the agreed quality handbook."
    diff = DiffResult(changes=[_change("from", block, ""), _change("to", "", block, page=2)],
                      incomplete=diff_incomplete, similarity=_similarity())
    items = build_report_items(diff, move_budget=WorkBudget(0 if not diff_incomplete else 10000))
    assert [item.change_type for item in items.main_items] == [ChangeType.DELETE, ChangeType.INSERT]
    assert items.diff_incomplete
    verdict, _, explanation = compute_verdict(
        items.main_items, [], diff.similarity, checks=_checks(diff_incomplete=items.diff_incomplete),
    )
    assert verdict is Verdict.HIGH_RISK_ALERT
    assert "ngân sách xử lý" in explanation
