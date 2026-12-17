"""Run and score seeded PDF mutations using the isolated comparison service."""

from contextlib import closing
from dataclasses import asdict, dataclass
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize

import pymupdf

from pdf_checker.hidden_text import _bboxes_overlap
from pdf_checker.models import (
    ChangeType, ComparisonReport, DiffChange, DiffTokenOp, HiddenTextAnomaly, OcrMode, VisualScope,
)
from pdf_checker.risk_analyzer import RISK_SEVERITY_ORDER
from pdf_checker.selftest_mutations import Mutation, generate_mutations
from pdf_checker.service import PDF_WORKER_TIMEOUT_SECONDS, ComparisonService, PdfWorker, _read_file_limited


@dataclass(frozen=True)
class MutationScore:
    mutation: Mutation
    finding_id: str | None
    code_mismatch: bool = False
    matched_codes: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        if self.mutation.skip_reason is not None:
            return "skipped"
        return "detected" if self.finding_id is not None else "missed"


def format_status_label(score: MutationScore) -> str:
    """Format the Vietnamese status label, distinguishing mismatched risk codes."""
    if score.status == "skipped":
        return "Bỏ qua"
    if score.status == "missed":
        return "Bỏ sót"
    if score.code_mismatch:
        codes = ", ".join(score.matched_codes) if score.matched_codes else "không rõ"
        return f"Bắt được (mã khác: {codes})"
    return "Bắt được"


@dataclass(frozen=True)
class SelftestResult:
    seed: int
    mutations: tuple[MutationScore, ...]

    @property
    def detected(self) -> int:
        return sum(item.status == "detected" for item in self.mutations)

    @property
    def skipped(self) -> int:
        return sum(item.status == "skipped" for item in self.mutations)

    @property
    def applied(self) -> int:
        return len(self.mutations) - self.skipped

    @property
    def missed(self) -> int:
        return self.applied - self.detected

    @property
    def detection_rate(self) -> float | None:
        return self.detected / self.applied if self.applied else None

    def to_dict(self) -> dict:
        return {
            "seed": self.seed,
            "mutations": [
                {
                    **asdict(item.mutation),
                    "status": item.status,
                    "finding_id": item.finding_id,
                    "code_mismatch": item.code_mismatch,
                    "matched_codes": list(item.matched_codes),
                }
                for item in self.mutations
            ],
            "applied": self.applied, "detected": self.detected, "missed": self.missed,
            "skipped": self.skipped, "detection_rate": self.detection_rate,
        }


def _compact(text: str) -> str:
    return " ".join(normalize("NFC", text).split())


def _mutation_contexts(mutation: Mutation):
    for index in range(len(mutation.context_before) - len(mutation.before) + 1):
        left = mutation.context_before[:index]
        right = mutation.context_before[index + len(mutation.before):]
        if (
            left + mutation.before + right == mutation.context_before
            and left + mutation.after + right == mutation.context_after
        ):
            yield _compact(left), _compact(right)


def _matches_text(mutation: Mutation, change: DiffChange, pages: tuple[str, str]) -> bool:
    if (
        change.page_original != mutation.page_num or change.page_modified != mutation.page_num
        or change.change_type not in (ChangeType.REPLACE, ChangeType.DELETE)
        or RISK_SEVERITY_ORDER[change.risk_level] < RISK_SEVERITY_ORDER[mutation.expected_risk]
    ):
        return False

    original, modified = pages
    start_a, start_b = change.char_offset_original, change.char_offset_modified
    if not (original.startswith(change.original_text, start_a) and modified.startswith(change.modified_text, start_b)):
        return False

    # Anchor both snippets to the same edit run, using the real text from each side.
    contexts = tuple(_mutation_contexts(mutation))
    expected = (_compact(mutation.before), _compact(mutation.after))
    for equal, tokens in groupby(change.tokens, key=lambda token: token.op == DiffTokenOp.EQUAL):
        run = list(tokens)
        before = "".join(token.text for token in run if token.op != DiffTokenOp.INSERT)
        after = "".join(token.text for token in run if token.op != DiffTokenOp.DELETE)
        if not equal and (_compact(before), _compact(after)) == expected:
            if any(all(
                text.startswith(glyphs, start)
                and _compact(text[max(0, start - 96):start]).endswith(left)
                and _compact(text[end:end + 96]).startswith(right)
                for text, glyphs, start, end in (
                    (original, before, start_a, start_a + len(before)),
                    (modified, after, start_b, start_b + len(after)),
                )
            ) for left, right in contexts):
                return True
        start_a += len(before)
        start_b += len(after)
    return False


def _matches_hidden(mutation: Mutation, finding: HiddenTextAnomaly) -> bool:
    return (
        finding.document_side == "modified" and finding.page_num == mutation.page_num
        and finding.anomaly_type.value == mutation.expected_code
        and RISK_SEVERITY_ORDER[finding.risk_level] >= RISK_SEVERITY_ORDER[mutation.expected_risk]
        and mutation.after in finding.snippet
        and (finding.bbox is None or mutation.bbox is None or _bboxes_overlap(finding.bbox, mutation.bbox))
    )


def score_mutations(
    mutations: tuple[Mutation, ...], report: ComparisonReport, *, seed: int = 0,
) -> SelftestResult:
    """Score against detailed findings, consuming each matching finding at most once."""
    text_pages = {item.page_num for item in mutations if item.skip_reason is None and item.before}
    pages = {
        page.page_original: (
            "".join(token.text for token in page.inline_tokens if token.op != DiffTokenOp.INSERT),
            "".join(token.text for token in page.inline_tokens if token.op != DiffTokenOp.DELETE),
        )
        for page in report.page_diffs
        if page.page_original == page.page_modified and page.page_original in text_pages
    }
    used: set[str] = set()
    scores = []
    for mutation in mutations:
        match: str | None = None
        code_mismatch = False
        matched_codes: tuple[str, ...] = ()
        if mutation.skip_reason is None:
            if not mutation.before:
                anomaly = next((
                    item for item in report.anomalies
                    if item.id not in used and _matches_hidden(mutation, item)
                ), None)
                if anomaly is not None:
                    match = anomaly.id
                    matched_codes = (anomaly.anomaly_type.value,)
            elif (page_text := pages.get(mutation.page_num)) is not None:
                candidates = [
                    item for item in report.changes
                    if item.id not in used and _matches_text(mutation, item, page_text)
                ]
                change = next(
                    (item for item in candidates if mutation.expected_code in item.risk_codes),
                    candidates[0] if candidates else None,
                )
                if change is not None:
                    match = change.id
                    matched_codes = tuple(change.risk_codes)
                    code_mismatch = mutation.expected_code not in change.risk_codes
        if match is not None:
            used.add(match)
        scores.append(MutationScore(mutation, match, code_mismatch=code_mismatch, matched_codes=matched_codes))
    return SelftestResult(seed, tuple(scores))


def _run_in_worker(path: Path, directory: Path, seed: int) -> SelftestResult:
    # Keep native parser messages out of stdout. Processing exceptions go through PdfWorker.
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    service = ComparisonService()
    original = _read_file_limited(path, service.max_file_size_bytes)
    variant = generate_mutations(
        original, seed, filename=path.name, max_bytes=service.max_file_size_bytes,
        max_pages=service.max_pages,
    )
    mutations = variant.mutations
    if all(item.skip_reason is not None for item in mutations):
        return SelftestResult(seed, tuple(MutationScore(item, None) for item in mutations))

    source_path = directory / "original.pdf"
    variant_path = directory / "mutated.pdf"
    source_path.write_bytes(original)
    variant_path.write_bytes(variant.pdf_bytes)
    del original, variant
    report = service.compare_files(source_path, variant_path, ocr_mode=OcrMode.OFF, visual_scope=VisualScope.NONE)
    return score_mutations(mutations, report, seed=seed)


def run_selftest(path: Path, *, seed: int = 0) -> SelftestResult:
    """Validate and mutate a PDF, then compare the original snapshot and its variant."""
    with TemporaryDirectory(prefix="pdfcheck-selftest-") as directory:
        with closing(PdfWorker(
            _run_in_worker, path=path, directory=Path(directory), seed=seed, report_input_errors=True,
        )) as worker:
            return worker.result(PDF_WORKER_TIMEOUT_SECONDS)
