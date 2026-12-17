"""Classify atomic changes and project them into report items."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from pdf_checker.diff_engine import DiffResult
from pdf_checker.models import DiffChange, PageGroup, WorkBudget
from pdf_checker.moved_blocks import MOVE_WORK_LIMIT, merge_moved_blocks
from pdf_checker.page_coverage import PageCoverage, build_page_groups
from pdf_checker.risk_analyzer import analyze_changes

ReportItem = DiffChange | PageGroup


@dataclass(frozen=True)
class ReportItems:
    """Changes and groups for serialization alongside the two display lists."""

    changes: list[DiffChange]
    page_groups: list[PageGroup]
    main_items: list[ReportItem]
    whitespace_changes: list[DiffChange]
    diff_incomplete: bool


def project_report_items(
    changes: Sequence[DiffChange], page_groups: Sequence[PageGroup] = (),
) -> tuple[list[ReportItem], list[DiffChange]]:
    """Return main items in change order and the changes for whitespace disclosure."""
    group_by_child = {
        change_id: group
        for group in page_groups
        for member in group.members
        for change_id in member.change_ids
    }
    main_items: list[ReportItem] = []
    whitespace_changes: list[DiffChange] = []
    emitted_groups: set[str] = set()
    for change in changes:
        if change.whitespace_only:
            whitespace_changes.append(change)
        elif (group := group_by_child.get(change.id)) is None:
            main_items.append(change)
        elif group.id not in emitted_groups:
            main_items.append(group)
            emitted_groups.add(group.id)
    return main_items, whitespace_changes


def _claim_page_coverage(
    coverage: Sequence[PageCoverage], claimed: set[str],
) -> list[PageCoverage]:
    """Keep coverage for children that were not assigned to an earlier item."""
    runs: list[PageCoverage] = []
    for run in coverage:
        members = []
        for member in run.members:
            change_ids = []
            for change_id in member.change_ids:
                if change_id not in claimed:
                    claimed.add(change_id)
                    change_ids.append(change_id)
            if change_ids:
                members.append(member.model_copy(update={"change_ids": change_ids}))
        if members:
            runs.append(run.model_copy(update={"members": members}))
    return runs


def build_report_items(
    diff: DiffResult, *, move_budget: WorkBudget | None = None,
) -> ReportItems:
    """Assign whitespace and confirmed page coverage before matching moved blocks."""
    changes = [
        change.model_copy(update={"whitespace_only": change.is_whitespace_only()})
        for change in analyze_changes(diff.changes)
    ]
    claimed = {change.id for change in changes if change.whitespace_only}
    page_groups = build_page_groups(_claim_page_coverage(diff.page_coverage, claimed), changes)

    budget = move_budget if move_budget is not None else WorkBudget(MOVE_WORK_LIMIT)
    changes = merge_moved_blocks(
        changes, excluded_change_ids=claimed, diff_incomplete=diff.incomplete, budget=budget,
    )
    main_items, whitespace_changes = project_report_items(changes, page_groups)
    return ReportItems(
        changes=changes, page_groups=page_groups, main_items=main_items,
        whitespace_changes=whitespace_changes, diff_incomplete=diff.incomplete or budget.incomplete,
    )
