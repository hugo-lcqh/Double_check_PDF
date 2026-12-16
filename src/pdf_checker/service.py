"""High-level orchestration service coordinating extraction, hidden-text forensics, diffing, risk scoring, and visual diff."""

from __future__ import annotations

import logging
import os
import signal
import tempfile
from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from functools import partial
from multiprocessing import get_context
from pathlib import Path
from types import MethodType

import pymupdf
from PIL import Image

from pdf_checker.diff_engine import compute_diff
from pdf_checker.extractor import DEFAULT_OCR_LANG, TRACE_TASK_WORK_LIMIT, extract_from_open_document
from pdf_checker.hidden_text import HIDDEN_TASK_WORK_LIMIT, detect_anomalies
from pdf_checker.models import (
    ComparisonChecks,
    ComparisonMetadata,
    ComparisonReport,
    ExtractedDocument,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageDiffSummary,
    VisualPageResult,
    VisualScope,
    WorkBudget,
)
from pdf_checker.reporter import (
    IMAGE_BUDGET_WARNING, REPORT_IMAGE_MAX_BASE64_BYTES, VISUAL_PNG_FIELDS, ReportImageBudget,
)
from pdf_checker.risk_analyzer import analyze_risks
from pdf_checker.security import (
    DEFAULT_DPI,
    MAX_FILE_SIZE_BYTES,
    MAX_PAGES,
    MAX_RENDER_AXIS_PX,
    UPLOAD_CHUNK_SIZE,
    PdfSecurityError,
    limit_pdf_worker_memory,
    open_pdf_safely,
    sanitize_filename,
    validate_ocr_lang,
    validate_pdf_bytes,
)
from pdf_checker.visual_diff import (
    WHITE_RGB,
    compute_image_visual_diff,
    render_page_to_image,
    render_visual_page_diff,
    rgb_pixels_match,
)

DEFAULT_VISUAL_PAGE_DPI: int = 150
MAX_VISUAL_PAGE_BASE64_BYTES = REPORT_IMAGE_MAX_BASE64_BYTES
PDF_WORKER_TIMEOUT_SECONDS = 120
logger = logging.getLogger(__name__)


def _init_pdf_worker(ocr_temp_dir: str | None) -> None:
    os.setsid()  # Tesseract inherits the worker's process group.
    limit_pdf_worker_memory()
    if ocr_temp_dir is not None:
        tempfile.tempdir = ocr_temp_dir


def _call_pdf_service[T](
    call: Callable[[], T], report_input_errors: bool,
) -> tuple[T | None, tuple[str, str, int] | None]:
    try:
        return call(), None
    except PdfSecurityError as exc:
        return None, (exc.message, exc.error_code, exc.status_code)
    except MemoryError:
        return None, ("PDF processing exceeded the memory budget.", "PDF_RESOURCE_LIMIT", 413)
    except (ValueError, OSError) as exc:
        if not report_input_errors:
            raise
        return None, (str(exc), "INVALID_INPUT", 400)


class PdfWorker[T]:
    """Own one spawned PDF job and the resources needed to reap it."""

    def __init__(self, method: Callable[..., T], *, report_input_errors: bool = False, **kwargs) -> None:
        self._resources = ExitStack()
        self._finished = False
        # Bind the function explicitly so importable test replacements survive spawn.
        call = (
            partial(method.__func__, method.__self__, **kwargs)
            if isinstance(method, MethodType) else partial(method, **kwargs)
        )
        try:
            scratch = None
            if kwargs.get("ocr_mode", OcrMode.OFF) != OcrMode.OFF:
                scratch = self._resources.enter_context(tempfile.TemporaryDirectory(prefix="pdfcheck-worker-"))
            self._pool = ProcessPoolExecutor(
                max_workers=1, mp_context=get_context("spawn"),
                initializer=_init_pdf_worker, initargs=(scratch,),
            )
            self._resources.callback(self._pool.shutdown, cancel_futures=True)
            self.future: Future[tuple[T | None, tuple[str, str, int] | None]] = self._pool.submit(
                _call_pdf_service, call, report_input_errors,
            )
        except Exception:
            self._resources.close()
            logger.error("Could not start PDF worker")
            raise PdfSecurityError("PDF processing failed.", "PDF_WORKER_ERROR", 500) from None

    def result(self, timeout: float | None = None) -> T:
        try:
            result, error = self.future.result(timeout)
            self._finished = True
        except TimeoutError:
            raise PdfSecurityError("PDF processing timed out.", "PDF_TIMEOUT", 504) from None
        except Exception:
            logger.error("PDF worker failed")
            raise PdfSecurityError("PDF processing failed.", "PDF_WORKER_ERROR", 500) from None
        if error is not None:
            raise PdfSecurityError(*error)
        if result is None:
            raise PdfSecurityError("PDF processing failed.", "PDF_WORKER_ERROR", 500)
        return result

    def stop(self) -> None:
        if self._finished:
            return
        # Python 3.13 has no public executor method to kill native work.
        for process in tuple((self._pool._processes or {}).values()):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                # Darwin can reject group signals while a crashed child is being
                # reaped. A worker that has not called setsid also needs this fallback.
                process.kill()
        self._finished = True

    def close(self) -> None:
        try:
            self.stop()
        finally:
            self._resources.close()


def _read_file_limited(path: Path, max_bytes: int) -> bytes:
    """Read a local file in chunks up to ``max_bytes`` to prevent unbounded RAM allocation."""
    safe_name = sanitize_filename(path.name)
    if max_bytes <= 0:
        raise PdfSecurityError(
            f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
            error_code="FILE_TOO_LARGE",
            status_code=413,
        )

    if not path.exists():
        raise FileNotFoundError(f"PDF file not found: {path}")
    if not path.is_file():
        raise PdfSecurityError(
            f"Path '{safe_name}' is not a regular file.",
            error_code="CORRUPT_PDF",
            status_code=400,
        )

    buffer = bytearray()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            if len(buffer) + len(chunk) > max_bytes:
                raise PdfSecurityError(
                    f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
                    error_code="FILE_TOO_LARGE",
                    status_code=413,
                )
            buffer.extend(chunk)

    if len(buffer) == 0:
        raise PdfSecurityError(
            f"File '{safe_name}' is empty.",
            error_code="EMPTY_FILE",
            status_code=400,
        )

    return bytes(buffer)


def _collect_ocr_used_pages(
    extracted_orig: ExtractedDocument,
    extracted_mod: ExtractedDocument,
) -> list[str]:
    """Collect 1-based page references extracted via Tesseract OCR across both sides."""
    pages: list[str] = []
    for page in extracted_orig.pages:
        if page.extraction_method is ExtractionMethod.OCR:
            pages.append(f"original:{page.page_num}")
    for page in extracted_mod.pages:
        if page.extraction_method is ExtractionMethod.OCR:
            pages.append(f"modified:{page.page_num}")
    return pages


def _collect_warnings(
    extracted_orig: ExtractedDocument,
    extracted_mod: ExtractedDocument,
) -> list[str]:
    """Merge document-level and page-level extraction warnings without duplicates."""
    seen: dict[str, None] = {}
    for side, extracted in (("original", extracted_orig), ("modified", extracted_mod)):
        for warning in extracted.warnings:
            if warning:
                seen.setdefault(f"[{side}] {warning}", None)
        for page in extracted.pages:
            for warning in page.warnings:
                if warning:
                    seen.setdefault(f"[{side}] {warning}", None)
    return list(seen.keys())


def _reindex_anomalies(
    orig_anomalies: list[HiddenTextAnomaly],
    mod_anomalies: list[HiddenTextAnomaly],
) -> list[HiddenTextAnomaly]:
    """Combine anomalies from both documents with globally unique sequential IDs."""
    return [
        anomaly.model_copy(update={"id": f"anom-{idx:04d}"})
        for idx, anomaly in enumerate((*orig_anomalies, *mod_anomalies), start=1)
    ]


def _compare_page_links(
    original: ExtractedDocument, modified: ExtractedDocument, pages: list[PageDiffSummary],
) -> list[str]:
    changes: list[str] = []
    for pair in pages:
        a, b = pair.page_original, pair.page_modified
        before = original.pages[a - 1].links if a is not None else []
        after = modified.pages[b - 1].links if b is not None else []
        if [link.fingerprint for link in before] == [link.fingerprint for link in after]:
            continue
        first = next(
            (i for i, (left, right) in enumerate(zip(before, after)) if left.fingerprint != right.fingerprint),
            min(len(before), len(after)),
        )
        left = before[first].description if first < len(before) else "không có"
        right = after[first].description if first < len(after) else "không có"
        changes.append(
            f"Liên kết PDF tại trang {a or '–'}/{b or '–'}, vị trí {first + 1} "
            f"({len(before)} → {len(after)} liên kết): {left} → {right}."
        )
    return changes


def _compare_visual_slot(
    doc_orig: pymupdf.Document,
    doc_mod: pymupdf.Document,
    page_diff: PageDiffSummary,
    scope: VisualScope,
    dpi: int,
    max_axis_px: int,
    budget: ReportImageBudget,
    size_mismatch: bool,
) -> VisualPageResult | None:
    page_a, page_b = page_diff.page_original, page_diff.page_modified
    with ExitStack() as stack:
        images = [
            stack.enter_context(closing(render_page_to_image(doc, page, dpi, max_axis_px=max_axis_px)))
            if page is not None else None
            for doc, page in ((doc_orig, page_a), (doc_mod, page_b))
        ]
        img_a, img_b = images
        pixel_exact = None
        if img_a is None:
            assert img_b is not None
            img_a = stack.enter_context(closing(Image.new("RGB", img_b.size, WHITE_RGB)))
        elif img_b is None:
            img_b = stack.enter_context(closing(Image.new("RGB", img_a.size, WHITE_RGB)))
        else:
            size_mismatch = size_mismatch or img_a.size != img_b.size
            pixel_exact = rgb_pixels_match(img_a, img_b)

        if scope == VisualScope.CHANGED_ONLY and page_diff.exact_match and pixel_exact and not size_mismatch:
            return None

        width, height = max(img_a.width, img_b.width), max(img_a.height, img_b.height)
        pixels = width * height * (1 + int(page_a is not None) + int(page_b is not None))
        if (
            pixels > budget.remaining_pixels
            or max(width, height) > MAX_RENDER_AXIS_PX
            or not budget.remaining_bytes
        ):
            budget.exhausted = True
        result = compute_image_visual_diff(
            img_a, img_b,
            page_original=page_a,
            page_modified=page_b,
            include_images=not budget.exhausted,
            encode_original=page_a is not None,
            encode_modified=page_b is not None,
            size_mismatch_override=size_mismatch,
        )
        result.pixel_exact_match = pixel_exact
        if result.pixel_exact_match is False:
            result.has_visual_diff = True
        if not budget.exhausted:
            byte_count = sum(len(getattr(result, field) or "") for field in VISUAL_PNG_FIELDS)
            if not budget.consume(byte_count, pixels):
                for field in VISUAL_PNG_FIELDS:
                    setattr(result, field, None)
        return result


def _check_visual_pages(
    doc_orig: pymupdf.Document,
    doc_mod: pymupdf.Document,
    page_diffs: list[PageDiffSummary],
    scope: VisualScope,
    dpi: int,
    max_axis_px: int,
    warnings: list[str],
) -> tuple[list[VisualPageResult], bool | None, bool]:
    budget = ReportImageBudget()
    results: list[VisualPageResult] = []
    size_mismatches: list[str] = []
    below_overlay_threshold: list[str] = []
    all_paired = True
    for page_diff in page_diffs:
        page_a, page_b = page_diff.page_original, page_diff.page_modified
        size_mismatch = False
        if page_a is not None and page_b is not None:
            rect_a = doc_orig[page_a - 1].rect
            rect_b = doc_mod[page_b - 1].rect
            size_mismatch = (rect_a.width, rect_a.height) != (rect_b.width, rect_b.height)
        else:
            all_paired = False
        if scope != VisualScope.NONE:
            result = _compare_visual_slot(
                doc_orig, doc_mod, page_diff, scope, dpi, max_axis_px, budget, size_mismatch,
            )
            if result is not None:
                results.append(result)
                size_mismatch = result.size_mismatch
                if result.pixel_exact_match is False and not size_mismatch and not result.diff_boxes:
                    below_overlay_threshold.append(f"{page_a}/{page_b}")
        if size_mismatch:
            size_mismatches.append(f"{page_a}/{page_b}")
    if budget.exhausted:
        warnings.append(IMAGE_BUDGET_WARNING)
    if below_overlay_threshold:
        warnings.append(
            "So sánh RGB phát hiện sai khác dưới ngưỡng tô màu của ảnh phủ tại các trang "
            f"(gốc/đối chiếu): {', '.join(below_overlay_threshold)}."
        )
    if size_mismatches:
        warnings.append(f"Khác kích thước trang (gốc/đối chiếu): {', '.join(size_mismatches)}.")
        return results, False, budget.exhausted
    return results, True if all_paired else None, budget.exhausted


class ComparisonService:
    """Stateless orchestrator for full PDF contract comparison and on-demand visual diffing."""

    def __init__(
        self,
        *,
        max_file_size_bytes: int | None = None,
        max_pages: int | None = None,
        max_ocr_pages: int | None = None,
        max_chars_per_page: int | None = None,
        max_total_chars: int | None = None,
        max_render_axis_px: int | None = None,
    ) -> None:
        self.max_file_size_bytes: int = (
            MAX_FILE_SIZE_BYTES if max_file_size_bytes is None else int(max_file_size_bytes)
        )
        self.max_pages: int = MAX_PAGES if max_pages is None else int(max_pages)
        self.max_ocr_pages: int | None = max_ocr_pages
        self.max_chars_per_page: int | None = max_chars_per_page
        self.max_total_chars: int | None = max_total_chars
        self.max_render_axis_px: int = (
            MAX_RENDER_AXIS_PX if max_render_axis_px is None else int(max_render_axis_px)
        )

    def compare_bytes(
        self,
        orig_bytes: bytes,
        mod_bytes: bytes,
        orig_name: str = "original.pdf",
        mod_name: str = "modified.pdf",
        ocr_mode: OcrMode | str = OcrMode.AUTO,
        ocr_lang: str = DEFAULT_OCR_LANG,
        visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
        visual_dpi: int = DEFAULT_DPI,
    ) -> ComparisonReport:
        """Compare two in-memory PDF payloads and return a full ``ComparisonReport``.

        Validates both inputs at the trust boundary, orchestrates extraction,
        hidden-text forensics, exact diffing, visual diffing, and risk analysis,
        and guarantees closing both PyMuPDF document handles in ``try/finally``.
        """
        safe_orig_name = sanitize_filename(orig_name)
        safe_mod_name = sanitize_filename(mod_name)
        resolved_ocr_mode = OcrMode(ocr_mode)
        validated_ocr_lang = validate_ocr_lang(ocr_lang)
        resolved_visual_scope = VisualScope(visual_scope)

        if isinstance(visual_dpi, bool) or not isinstance(visual_dpi, int):
            raise ValueError("visual_dpi must be an integer")

        doc_orig: pymupdf.Document | None = None
        doc_mod: pymupdf.Document | None = None

        try:
            doc_orig = open_pdf_safely(
                orig_bytes,
                max_pages=self.max_pages,
                filename=safe_orig_name,
                max_bytes=self.max_file_size_bytes,
            )
            doc_mod = open_pdf_safely(
                mod_bytes,
                max_pages=self.max_pages,
                filename=safe_mod_name,
                max_bytes=self.max_file_size_bytes,
            )

            trace_budget = WorkBudget(TRACE_TASK_WORK_LIMIT)
            extracted_orig = extract_from_open_document(
                doc_orig,
                filename=safe_orig_name,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                max_ocr_pages=self.max_ocr_pages,
                max_chars_per_page=self.max_chars_per_page,
                max_total_chars=self.max_total_chars,
                _trace_task_budget=trace_budget,
            )
            extracted_mod = extract_from_open_document(
                doc_mod,
                filename=safe_mod_name,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                max_ocr_pages=self.max_ocr_pages,
                max_chars_per_page=self.max_chars_per_page,
                max_total_chars=self.max_total_chars,
                _trace_task_budget=trace_budget,
            )

            hidden_budget = WorkBudget(HIDDEN_TASK_WORK_LIMIT)
            orig_anomalies = detect_anomalies(orig_bytes, extracted_orig, "original", _task_budget=hidden_budget)
            mod_anomalies = detect_anomalies(mod_bytes, extracted_mod, "modified", _task_budget=hidden_budget)
            combined_anomalies = _reindex_anomalies(orig_anomalies, mod_anomalies)

            diff_result = compute_diff(extracted_orig, extracted_mod)

            ocr_used_pages = _collect_ocr_used_pages(extracted_orig, extracted_mod)
            warnings = _collect_warnings(extracted_orig, extracted_mod)
            warnings.extend(diff_result.warnings)
            visual_pages, page_sizes_match, png_budget_exhausted = _check_visual_pages(
                doc_orig, doc_mod, diff_result.page_diffs, resolved_visual_scope,
                visual_dpi, self.max_render_axis_px, warnings,
            )
            visual_enabled = resolved_visual_scope != VisualScope.NONE
            if not visual_enabled:
                warnings.append("So sánh hình ảnh đã tắt. Chưa xác minh mức độ khớp hình ảnh.")
            ocr_statuses = {page.ocr_status for doc in (extracted_orig, extracted_mod) for page in doc.pages}
            link_changes = _compare_page_links(extracted_orig, extracted_mod, diff_result.page_diffs)
            interactive = [
                f"[{side}] {item}"
                for side, doc in (("original", extracted_orig), ("modified", extracted_mod))
                for item in doc.interactive_content
            ]
            warnings.extend(link_changes)
            warnings.extend(f"Nội dung tương tác chưa xác minh: {item}." for item in interactive)
            checks = ComparisonChecks(
                visual_status="completed" if visual_enabled else "disabled",
                visual_exact_match=(
                    all(page.pixel_exact_match is True for page in visual_pages)
                    if visual_enabled else None
                ),
                page_sizes_match=page_sizes_match,
                ocr_required=bool(ocr_statuses - {"not_required"}),
                ocr_complete=not (ocr_statuses & {"disabled", "skipped", "failed"}),
                extraction_incomplete=extracted_orig.incomplete or extracted_mod.incomplete,
                diff_incomplete=diff_result.incomplete,
                hidden_text_incomplete=extracted_orig.hidden_text_incomplete or extracted_mod.hidden_text_incomplete,
                png_budget_exhausted=png_budget_exhausted,
                link_inspection_complete=extracted_orig.link_inspection_complete and extracted_mod.link_inspection_complete,
                link_changes=link_changes,
                unverified_interactive_content=interactive,
            )

            classified_changes, risk_summary, verdict, verdict_label, verdict_summary = (
                analyze_risks(
                    changes=diff_result.changes,
                    anomalies=combined_anomalies,
                    similarity=diff_result.similarity,
                    original_page_count=extracted_orig.page_count,
                    modified_page_count=extracted_mod.page_count,
                    visual_pages=visual_pages,
                    ocr_used_pages=ocr_used_pages,
                    checks=checks,
                )
            )

            metadata = ComparisonMetadata(
                compared_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                original_filename=safe_orig_name,
                modified_filename=safe_mod_name,
                original_page_count=extracted_orig.page_count,
                modified_page_count=extracted_mod.page_count,
                page_count_diff=extracted_mod.page_count - extracted_orig.page_count,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                ocr_used_pages=ocr_used_pages,
                warnings=warnings,
                checks=checks,
                incomplete=checks.incomplete,
            )

            return ComparisonReport(
                verdict=verdict,
                verdict_label=verdict_label,
                verdict_summary=verdict_summary,
                metadata=metadata,
                similarity=diff_result.similarity,
                risk_summary=risk_summary,
                page_diffs=diff_result.page_diffs,
                changes=classified_changes,
                anomalies=combined_anomalies,
                visual_pages=visual_pages,
            )
        finally:
            if doc_orig is not None:
                doc_orig.close()
            if doc_mod is not None:
                doc_mod.close()

    def compare_pdfs(
        self,
        orig_bytes: bytes,
        mod_bytes: bytes,
        orig_name: str = "original.pdf",
        mod_name: str = "modified.pdf",
        ocr_mode: OcrMode | str = OcrMode.AUTO,
        ocr_lang: str = DEFAULT_OCR_LANG,
        visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
        visual_dpi: int = DEFAULT_DPI,
    ) -> ComparisonReport:
        """Alias for :meth:`compare_bytes` matching the technical specification name."""
        return self.compare_bytes(
            orig_bytes=orig_bytes,
            mod_bytes=mod_bytes,
            orig_name=orig_name,
            mod_name=mod_name,
            ocr_mode=ocr_mode,
            ocr_lang=ocr_lang,
            visual_scope=visual_scope,
            visual_dpi=visual_dpi,
        )

    def compare_files(
        self,
        orig_path: str | Path,
        mod_path: str | Path,
        ocr_mode: OcrMode | str = OcrMode.AUTO,
        ocr_lang: str = DEFAULT_OCR_LANG,
        visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
        visual_dpi: int = DEFAULT_DPI,
    ) -> ComparisonReport:
        """Load two local PDF files with size enforcement and run full comparison."""
        path_orig = Path(orig_path)
        path_mod = Path(mod_path)

        orig_bytes = _read_file_limited(path_orig, self.max_file_size_bytes)
        mod_bytes = _read_file_limited(path_mod, self.max_file_size_bytes)

        return self.compare_bytes(
            orig_bytes=orig_bytes,
            mod_bytes=mod_bytes,
            orig_name=path_orig.name,
            mod_name=path_mod.name,
            ocr_mode=ocr_mode,
            ocr_lang=ocr_lang,
            visual_scope=visual_scope,
            visual_dpi=visual_dpi,
        )

    def render_visual_page(
        self,
        orig_bytes: bytes | None,
        mod_bytes: bytes | None,
        page_original: int | None,
        page_modified: int | None,
        dpi: int = DEFAULT_VISUAL_PAGE_DPI,
        *,
        orig_name: str = "original.pdf",
        mod_name: str = "modified.pdf",
        include_images: bool = True,
    ) -> VisualPageResult:
        """Statelessly render an on-demand visual pixel diff for a single page pair."""
        if isinstance(dpi, bool) or not isinstance(dpi, int):
            raise ValueError("dpi must be an integer")

        if page_original is None and page_modified is None:
            raise PdfSecurityError(
                "At least one of page_original or page_modified must be provided.",
                error_code="INVALID_PAGE_NUMBER",
                status_code=400,
            )

        safe_orig_name = sanitize_filename(orig_name)
        safe_mod_name = sanitize_filename(mod_name)

        doc_orig: pymupdf.Document | None = None
        doc_mod: pymupdf.Document | None = None

        try:
            if page_original is not None:
                if orig_bytes is None:
                    raise PdfSecurityError(
                        f"File '{safe_orig_name}' is empty.",
                        error_code="EMPTY_FILE",
                        status_code=400,
                    )
                doc_orig = open_pdf_safely(
                    orig_bytes,
                    max_pages=self.max_pages,
                    filename=safe_orig_name,
                    max_bytes=self.max_file_size_bytes,
                )
            elif orig_bytes is not None and len(orig_bytes) > 0:
                validate_pdf_bytes(
                    orig_bytes,
                    filename=safe_orig_name,
                    max_bytes=self.max_file_size_bytes,
                )

            if page_modified is not None:
                if mod_bytes is None:
                    raise PdfSecurityError(
                        f"File '{safe_mod_name}' is empty.",
                        error_code="EMPTY_FILE",
                        status_code=400,
                    )
                doc_mod = open_pdf_safely(
                    mod_bytes,
                    max_pages=self.max_pages,
                    filename=safe_mod_name,
                    max_bytes=self.max_file_size_bytes,
                )
            elif mod_bytes is not None and len(mod_bytes) > 0:
                validate_pdf_bytes(
                    mod_bytes,
                    filename=safe_mod_name,
                    max_bytes=self.max_file_size_bytes,
                )

            result = render_visual_page_diff(
                doc_orig,
                doc_mod,
                page_original,
                page_modified,
                dpi=dpi,
                include_images=include_images,
                max_axis_px=self.max_render_axis_px,
            )
            if sum(len(getattr(result, field) or "") for field in VISUAL_PNG_FIELDS) > MAX_VISUAL_PAGE_BASE64_BYTES:
                raise PdfSecurityError("Page images exceed the response byte budget.", "PDF_RESOURCE_LIMIT")
            return result
        finally:
            if doc_orig is not None:
                doc_orig.close()
            if doc_mod is not None:
                doc_mod.close()


__all__ = [
    "ComparisonService",
    "DEFAULT_VISUAL_PAGE_DPI",
]
