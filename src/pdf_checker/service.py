"""High-level orchestration service coordinating extraction, hidden-text forensics, diffing, risk scoring, and visual diff."""

from __future__ import annotations

import logging
import os
import signal
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from functools import partial
from multiprocessing import get_context
from pathlib import Path
from types import MethodType
from urllib.parse import urlsplit, urlunsplit

import pymupdf
from PIL import Image

from pdf_checker.diff_engine import DiffResult, compute_diff
from pdf_checker.docx_converter import (
    DOCX_CONVERT_TIMEOUT_SECONDS,
    DocxConversionResult,
    convert_docx_to_pdf,
)
from pdf_checker.docx_extractor import (
    DocxExtractionResult,
    extract_docx_document,
    get_unsafe_conversion_reasons,
)
from pdf_checker.extractor import DEFAULT_OCR_LANG, TRACE_TASK_WORK_LIMIT, extract_from_open_document
from pdf_checker.hidden_text import HIDDEN_TASK_WORK_LIMIT, detect_anomalies
from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonChecks,
    ComparisonMetadata,
    ComparisonReport,
    DocxConverterEngine,
    DocxMode,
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
    DEFAULT_DOCX_FILENAME,
    DEFAULT_DPI,
    MAX_FILE_SIZE_BYTES,
    MAX_PAGES,
    MAX_RENDER_AXIS_PX,
    UPLOAD_CHUNK_SIZE,
    PdfSecurityError,
    detect_document_format,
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
    render_single_pdf_page_preview,
    render_visual_page_diff,
    rgb_pixels_match,
)

DEFAULT_VISUAL_PAGE_DPI: int = 150
MAX_VISUAL_PAGE_BASE64_BYTES = REPORT_IMAGE_MAX_BASE64_BYTES
PDF_WORKER_TIMEOUT_SECONDS = 120
FONT_DRIFT_MIN_NORMALIZED_SIMILARITY: float = 90.0
_FONT_DRIFT_MAX_SINGLE_BLOCK_NONWS_CHARS: int = 40
_FONT_DRIFT_MAX_NET_DELTA_NONWS_CHARS: int = 80
_DOCX_TEXT_ONLY_MODE_WARNING = (
    "Đang sử dụng chế độ đối chiếu văn bản thuần (text_only) cho bản gốc Word (.docx); "
    "chưa có đối chiếu pixel 1:1 với bản Word gốc."
)
_DOCX_DEDUP_ANOMALY_TYPES: frozenset[AnomalyType] = frozenset({
    AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
    AnomalyType.TINY_FONT_TEXT,
    AnomalyType.INVISIBLE_UNICODE,
    AnomalyType.BIDI_OVERRIDE,
    AnomalyType.HOMOGLYPH_CHAR,
})
logger = logging.getLogger(__name__)


def _init_pdf_worker(ocr_temp_dir: str | None) -> None:
    if hasattr(os, "setsid"):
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
            if hasattr(os, "killpg") and hasattr(signal, "SIGKILL"):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # Darwin can reject group signals while a crashed child is being
                    # reaped. A worker that has not called setsid also needs this fallback.
                    process.kill()
            else:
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


def _dedupe_strings(items: Sequence[str]) -> list[str]:
    """Preserve insertion order while dropping empty and duplicate strings."""
    return list(dict.fromkeys(item for item in items if item))


def _format_unsafe_conversion_warning(reasons: Sequence[str]) -> str:
    """Build a Vietnamese security warning explaining why Phase-2 Word/LibreOffice conversion was blocked."""
    summary = "; ".join(reasons[:3])
    if len(reasons) > 3:
        summary += f" (và {len(reasons) - 3} lý do bảo mật khác)"
    return (
        "Cảnh báo bảo mật: Đã chặn chuyển đổi tệp Word (.docx) bằng Microsoft Word/LibreOffice "
        "để phòng chống SSRF, rò rỉ thông tin mạng (Net-NTLMv2) hoặc thực thi liên kết/tài nguyên ngoài; "
        "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần. "
        f"Lý do: {summary}"
    )


def _reindex_anomalies(
    orig_anomalies: Sequence[HiddenTextAnomaly],
    mod_anomalies: Sequence[HiddenTextAnomaly],
) -> list[HiddenTextAnomaly]:
    """Combine anomalies from both documents with globally unique sequential IDs."""
    return [
        anomaly.model_copy(update={"id": f"anom-{idx:04d}"})
        for idx, anomaly in enumerate((*orig_anomalies, *mod_anomalies), start=1)
    ]


def _anomaly_dedup_key(anomaly: HiddenTextAnomaly) -> tuple[str, AnomalyType, str]:
    normalized_snippet = " ".join(anomaly.snippet.split()).casefold()
    return (anomaly.document_side, anomaly.anomaly_type, normalized_snippet)


def _merge_docx_and_pdf_anomalies(
    docx_anomalies: Sequence[HiddenTextAnomaly],
    orig_pdf_anomalies: Sequence[HiddenTextAnomaly],
    mod_pdf_anomalies: Sequence[HiddenTextAnomaly],
) -> list[HiddenTextAnomaly]:
    """Merge .docx XML and PDF anomalies while deduplicating overlapping white/tiny/unicode hits."""
    merged_orig: list[HiddenTextAnomaly] = list(orig_pdf_anomalies)
    seen_pdf_keys = {
        _anomaly_dedup_key(anomaly)
        for anomaly in orig_pdf_anomalies
        if anomaly.anomaly_type in _DOCX_DEDUP_ANOMALY_TYPES
    }
    for anomaly in docx_anomalies:
        if anomaly.anomaly_type in _DOCX_DEDUP_ANOMALY_TYPES:
            if _anomaly_dedup_key(anomaly) in seen_pdf_keys:
                continue
        merged_orig.append(anomaly)
    return _reindex_anomalies(merged_orig, mod_pdf_anomalies)


def _normalize_external_uri(uri: str) -> str:
    """Normalize an external URI for cross-format comparison between .docx and PDF."""
    raw = uri.strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https", "ftp"} and parsed.netloc:
        netloc = parsed.netloc.lower()
        path = "" if parsed.path == "/" else parsed.path
        return urlunsplit((scheme, netloc, path, parsed.query, parsed.fragment))
    if scheme == "mailto":
        return f"mailto:{parsed.path.strip().lower()}"
    return raw


def _extract_pdf_external_uris(doc: pymupdf.Document) -> list[tuple[int, str]]:
    """Extract normalized ``(1-based page_num, uri)`` pairs from an open PDF document."""
    entries: list[tuple[int, str]] = []
    for page_idx in range(doc.page_count):
        page = doc[page_idx]
        for link in page.get_links():
            uri = link.get("uri")
            if isinstance(uri, str) and uri.strip():
                normalized = _normalize_external_uri(uri)
                if normalized:
                    entries.append((page_idx + 1, normalized))
    return entries


def _compare_docx_and_pdf_external_links(
    docx_external_links: Sequence[str],
    doc_mod: pymupdf.Document,
    extracted_mod: ExtractedDocument,
) -> list[str]:
    """Compare external URI links from .docx XML against external links/actions on the modified PDF."""
    orig_uris = [norm for uri in docx_external_links if (norm := _normalize_external_uri(uri))]
    mod_entries = _extract_pdf_external_uris(doc_mod)

    orig_counts = Counter(orig_uris)
    mod_counts: Counter[str] = Counter()
    mod_pages_by_uri: dict[str, list[int]] = {}
    for page_num, norm_uri in mod_entries:
        mod_counts[norm_uri] += 1
        pages = mod_pages_by_uri.setdefault(norm_uri, [])
        if page_num not in pages:
            pages.append(page_num)

    changes: list[str] = []
    ordered_uris = list(dict.fromkeys([*orig_uris, *(uri for _, uri in mod_entries)]))
    for uri in ordered_uris:
        orig_cnt = orig_counts[uri]
        mod_cnt = mod_counts[uri]
        if orig_cnt == mod_cnt:
            continue
        short_uri = uri[:170]
        if orig_cnt > mod_cnt:
            changes.append(
                f"Liên kết ngoài (URI) khác biệt giữa Word (.docx) và PDF: "
                f"thiếu/giảm liên kết {short_uri} (gốc: {orig_cnt} → đối chiếu: {mod_cnt})."
            )
        else:
            pages_str = ", ".join(str(p) for p in mod_pages_by_uri.get(uri, ()))
            page_note = f" tại trang {pages_str}" if pages_str else ""
            changes.append(
                f"Liên kết ngoài (URI) khác biệt giữa Word (.docx) và PDF{page_note}: "
                f"phát sinh/tăng liên kết {short_uri} (gốc: {orig_cnt} → đối chiếu: {mod_cnt})."
            )

    for page in extracted_mod.pages:
        for link in page.links:
            if link.description.startswith(("Launch ", "GoToR ")):
                changes.append(
                    f"Phát hiện liên kết hành động ngoài trên PDF đối chiếu (trang {page.page_num}): "
                    f"{link.description}."
                )
    return changes


def _non_whitespace_len(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


def _should_use_font_drift_guard(
    extracted_orig: ExtractedDocument,
    extracted_mod: ExtractedDocument,
    stream_diff: DiffResult,
) -> bool:
    """Return True when page counts differ due to font reflow rather than added/removed content."""
    if extracted_orig.page_count == extracted_mod.page_count:
        return False
    if extracted_orig.page_count <= 0 or extracted_mod.page_count <= 0:
        return False
    if stream_diff.similarity.normalized_exact_match:
        return True
    if stream_diff.similarity.normalized_similarity < FONT_DRIFT_MIN_NORMALIZED_SIMILARITY:
        return False

    page_delta = extracted_mod.page_count - extracted_orig.page_count
    total_ins_nonws = 0
    total_del_nonws = 0
    for change in stream_diff.changes:
        ins_len = _non_whitespace_len(change.modified_text)
        del_len = _non_whitespace_len(change.original_text)
        total_ins_nonws += ins_len
        total_del_nonws += del_len
        if page_delta > 0 and change.change_type is ChangeType.INSERT:
            if ins_len >= _FONT_DRIFT_MAX_SINGLE_BLOCK_NONWS_CHARS:
                return False
        elif page_delta < 0 and change.change_type is ChangeType.DELETE:
            if del_len >= _FONT_DRIFT_MAX_SINGLE_BLOCK_NONWS_CHARS:
                return False

    if page_delta > 0 and (total_ins_nonws - total_del_nonws) >= _FONT_DRIFT_MAX_NET_DELTA_NONWS_CHARS:
        return False
    if page_delta < 0 and (total_del_nonws - total_ins_nonws) >= _FONT_DRIFT_MAX_NET_DELTA_NONWS_CHARS:
        return False
    return True


def _build_font_drift_visual_slots(
    orig_page_count: int,
    mod_page_count: int,
) -> list[PageDiffSummary]:
    """Build per-index visual slots covering all pages of both PDFs during font-drift reflow."""
    total_slots = max(orig_page_count, mod_page_count)
    slots: list[PageDiffSummary] = []
    for idx in range(total_slots):
        page_a = idx + 1 if idx < orig_page_count else None
        page_b = idx + 1 if idx < mod_page_count else None
        if page_a is not None and page_b is not None:
            status = "modified"
        elif page_a is not None:
            status = "removed"
        else:
            status = "added"
        slots.append(
            PageDiffSummary(
                slot_index=idx,
                page_original=page_a,
                page_modified=page_b,
                status=status,
                strict_similarity=0.0,
                normalized_similarity=0.0,
                exact_match=False,
                change_count=0,
                deleted_chars=0,
                inserted_chars=0,
            )
        )
    return slots


def _render_docx_mode_pdf_previews(
    doc_mod: pymupdf.Document,
    scope: VisualScope,
    dpi: int,
    max_axis_px: int,
    warnings: list[str],
) -> tuple[list[VisualPageResult], bool]:
    """Render clean modified-PDF page previews for Tier-2 (docx_vs_pdf) within image budgets."""
    if scope == VisualScope.NONE:
        return [], False

    budget = ReportImageBudget()
    results: list[VisualPageResult] = []
    for page_num in range(1, doc_mod.page_count + 1):
        include_images = not budget.exhausted and budget.remaining_bytes > 0 and budget.remaining_pixels > 0
        if not include_images:
            budget.exhausted = True
        result = render_single_pdf_page_preview(
            doc_mod,
            page_num,
            dpi=dpi,
            include_images=include_images,
            max_axis_px=max_axis_px,
        )
        if include_images:
            pixels = result.width * result.height
            byte_count = len(result.modified_png_b64 or "")
            if max(result.width, result.height) > MAX_RENDER_AXIS_PX or not budget.consume(byte_count, pixels):
                budget.exhausted = True
                result.modified_png_b64 = None
        results.append(result)

    if budget.exhausted:
        warnings.append(IMAGE_BUDGET_WARNING)
    return results, budget.exhausted


def _compare_page_links(
    original: ExtractedDocument, modified: ExtractedDocument, pages: list[PageDiffSummary],
) -> tuple[list[str], list[str]]:
    changes: list[str] = []
    ocr_lost_links: list[str] = []
    for pair in pages:
        a, b = pair.page_original, pair.page_modified
        orig_page = original.pages[a - 1] if a is not None else None
        mod_page = modified.pages[b - 1] if b is not None else None
        before = orig_page.links if orig_page is not None else []
        after = mod_page.links if mod_page is not None else []
        if [link.fingerprint for link in before] == [link.fingerprint for link in after]:
            continue
        if (
            before
            and not after
            and mod_page is not None
            and mod_page.extraction_method is ExtractionMethod.OCR
        ):
            for idx, lost_link in enumerate(before, start=1):
                ocr_lost_links.append(
                    f"Liên kết PDF tại trang {a or '–'}/{b or '–'}, vị trí {idx} "
                    f"({len(before)} → 0 liên kết): {lost_link.description} → không có "
                    "(trang đối chiếu là bản scan OCR)."
                )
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
    return changes, ocr_lost_links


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

    def inspect_docx_bytes(
        self,
        orig_bytes: bytes,
        orig_name: str = DEFAULT_DOCX_FILENAME,
    ) -> DocxExtractionResult:
        """Phase 1 (safe inside ``PdfWorker``): validate OOXML and run XML forensics on a ``.docx``."""
        safe_orig_name = sanitize_filename(orig_name)
        return extract_docx_document(
            orig_bytes,
            filename=safe_orig_name,
            document_side="original",
            max_bytes=self.max_file_size_bytes,
            max_total_chars=self.max_total_chars,
        )

    def compare_hybrid_with_converted_pdf(
        self,
        docx_result: DocxExtractionResult,
        converted_pdf_bytes: bytes,
        mod_bytes: bytes,
        *,
        orig_name: str = DEFAULT_DOCX_FILENAME,
        mod_name: str = "modified.pdf",
        ocr_mode: OcrMode | str = OcrMode.AUTO,
        ocr_lang: str = DEFAULT_OCR_LANG,
        visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
        visual_dpi: int = DEFAULT_DPI,
        docx_mode: DocxMode | str = DocxMode.AUTO,
        converter_engine: DocxConverterEngine | None = None,
        extra_warnings: Sequence[str] = (),
    ) -> ComparisonReport:
        """Phase 3 Tier 1 (``docx_via_pdf``, inside ``PdfWorker``): PDF↔PDF diff merged with .docx XML forensics."""
        safe_orig_name = sanitize_filename(orig_name)
        safe_mod_name = sanitize_filename(mod_name)
        resolved_ocr_mode = OcrMode(ocr_mode)
        validated_ocr_lang = validate_ocr_lang(ocr_lang)
        resolved_visual_scope = VisualScope(visual_scope)
        resolved_docx_mode = DocxMode(docx_mode)

        if isinstance(visual_dpi, bool) or not isinstance(visual_dpi, int):
            raise ValueError("visual_dpi must be an integer")

        detect_document_format(
            mod_bytes,
            filename=safe_mod_name,
            side="modified",
            max_bytes=self.max_file_size_bytes,
        )

        doc_orig: pymupdf.Document | None = None
        doc_mod: pymupdf.Document | None = None
        converted_fallback_error: str | None = None

        try:
            doc_mod = open_pdf_safely(
                mod_bytes,
                max_pages=self.max_pages,
                filename=safe_mod_name,
                max_bytes=self.max_file_size_bytes,
            )

            trace_budget = WorkBudget(TRACE_TASK_WORK_LIMIT)
            try:
                doc_orig = open_pdf_safely(
                    converted_pdf_bytes,
                    max_pages=self.max_pages,
                    filename=safe_orig_name,
                    max_bytes=self.max_file_size_bytes,
                )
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
            except PdfSecurityError as exc:
                converted_fallback_error = exc.error_code
                extracted_orig = None

            if extracted_orig is not None:
                docx_doc = docx_result.document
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
                orig_pdf_anomalies = detect_anomalies(
                    converted_pdf_bytes, extracted_orig, "original", _task_budget=hidden_budget
                )
                mod_pdf_anomalies = detect_anomalies(
                    mod_bytes, extracted_mod, "modified", _task_budget=hidden_budget
                )
                combined_anomalies = _merge_docx_and_pdf_anomalies(
                    docx_result.anomalies, orig_pdf_anomalies, mod_pdf_anomalies
                )

                font_drift_paginated = False
                if extracted_orig.page_count != extracted_mod.page_count:
                    stream_diff = compute_diff(extracted_orig, extracted_mod, stream_vs_pages=True)
                    if _should_use_font_drift_guard(extracted_orig, extracted_mod, stream_diff):
                        font_drift_paginated = True
                        diff_result = stream_diff
                    else:
                        diff_result = compute_diff(extracted_orig, extracted_mod)
                else:
                    diff_result = compute_diff(extracted_orig, extracted_mod)

                ocr_used_pages = _collect_ocr_used_pages(extracted_orig, extracted_mod)
                warnings: list[str] = []
                warnings.extend(f"[original] {w}" for w in docx_doc.warnings if w)
                warnings.extend(_collect_warnings(extracted_orig, extracted_mod))
                warnings.extend(diff_result.warnings)
                warnings.extend(extra_warnings)
                if font_drift_paginated:
                    warnings.append(
                        f"Số trang khác nhau khi dựng Word→PDF "
                        f"({extracted_orig.page_count} → {extracted_mod.page_count} trang, "
                        "có thể do khác bộ font giữa hai máy); hệ thống đã đối chiếu văn bản toàn luồng "
                        "và giữ ảnh trực quan của cả hai bản."
                    )

                visual_slots = (
                    _build_font_drift_visual_slots(extracted_orig.page_count, extracted_mod.page_count)
                    if font_drift_paginated
                    else diff_result.page_diffs
                )
                visual_pages, page_sizes_match, png_budget_exhausted = _check_visual_pages(
                    doc_orig,
                    doc_mod,
                    visual_slots,
                    resolved_visual_scope,
                    visual_dpi,
                    self.max_render_axis_px,
                    warnings,
                )
                visual_enabled = resolved_visual_scope != VisualScope.NONE
                if not visual_enabled:
                    warnings.append("So sánh hình ảnh đã tắt. Chưa xác minh mức độ khớp hình ảnh.")

                ocr_statuses = {page.ocr_status for doc in (extracted_orig, extracted_mod) for page in doc.pages}

                docx_uri_changes = _compare_docx_and_pdf_external_links(
                    docx_result.external_links, doc_mod, extracted_mod
                )
                ocr_lost_links: list[str] = []
                if font_drift_paginated:
                    link_changes = docx_uri_changes
                else:
                    page_link_changes, ocr_lost_links = _compare_page_links(
                        extracted_orig, extracted_mod, diff_result.page_diffs
                    )
                    if page_link_changes or ocr_lost_links:
                        docx_uri_counts = Counter(
                            norm for u in docx_result.external_links if (norm := _normalize_external_uri(u))
                        )
                        orig_pdf_uri_counts = Counter(uri for _, uri in _extract_pdf_external_uris(doc_orig))
                        link_changes = (
                            _dedupe_strings([*page_link_changes, *docx_uri_changes])
                            if docx_uri_counts != orig_pdf_uri_counts
                            else page_link_changes
                        )
                    else:
                        link_changes = docx_uri_changes

                interactive = _dedupe_strings([
                    *(f"[original] {item}" for item in docx_doc.interactive_content),
                    *(f"[original] {item}" for item in extracted_orig.interactive_content),
                    *(f"[modified] {item}" for item in extracted_mod.interactive_content),
                ])
                warnings.extend(link_changes)
                warnings.extend(ocr_lost_links)
                warnings.extend(f"Nội dung tương tác chưa xác minh: {item}." for item in interactive)
                warnings = _dedupe_strings(warnings)

                checks = ComparisonChecks(
                    visual_status="completed" if visual_enabled else "disabled",
                    visual_diff_applicable=True,
                    visual_exact_match=(
                        all(page.pixel_exact_match is True for page in visual_pages)
                        if visual_enabled else None
                    ),
                    page_sizes_match=page_sizes_match,
                    ocr_required=bool(ocr_statuses - {"not_required"}),
                    ocr_complete=not (ocr_statuses & {"disabled", "skipped", "failed"}),
                    extraction_incomplete=(
                        docx_doc.incomplete or extracted_orig.incomplete or extracted_mod.incomplete
                    ),
                    diff_incomplete=diff_result.incomplete,
                    hidden_text_incomplete=bool(
                        docx_result.hidden_text_incomplete
                        or docx_doc.hidden_text_incomplete
                        or extracted_orig.hidden_text_incomplete
                        or extracted_mod.hidden_text_incomplete
                    ),
                    png_budget_exhausted=png_budget_exhausted,
                    link_inspection_complete=(
                        docx_doc.link_inspection_complete
                        and extracted_orig.link_inspection_complete
                        and extracted_mod.link_inspection_complete
                    ),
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
                        comparison_mode="docx_via_pdf",
                        font_drift_paginated=font_drift_paginated,
                        ocr_lost_links=ocr_lost_links,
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
                    comparison_mode="docx_via_pdf",
                    original_format="docx",
                    modified_format="pdf",
                    docx_mode=resolved_docx_mode,
                    docx_converter_engine=converter_engine,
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

        assert converted_fallback_error is not None
        fallback_msg = (
            f"Không thể xử lý tệp PDF sinh ra từ Word ({converted_fallback_error}); "
            "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
        )
        return self.compare_docx_text_only(
            docx_result,
            mod_bytes,
            orig_name=safe_orig_name,
            mod_name=safe_mod_name,
            ocr_mode=resolved_ocr_mode,
            ocr_lang=validated_ocr_lang,
            visual_scope=resolved_visual_scope,
            visual_dpi=visual_dpi,
            docx_mode=resolved_docx_mode,
            fallback_warning=fallback_msg,
            extra_warnings=extra_warnings,
        )

    def compare_docx_text_only(
        self,
        docx_result: DocxExtractionResult,
        mod_bytes: bytes,
        *,
        orig_name: str = DEFAULT_DOCX_FILENAME,
        mod_name: str = "modified.pdf",
        ocr_mode: OcrMode | str = OcrMode.AUTO,
        ocr_lang: str = DEFAULT_OCR_LANG,
        visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
        visual_dpi: int = DEFAULT_DPI,
        docx_mode: DocxMode | str = DocxMode.AUTO,
        fallback_warning: str | None = None,
        extra_warnings: Sequence[str] = (),
    ) -> ComparisonReport:
        """Phase 3 Tier 2 (``docx_vs_pdf``, inside ``PdfWorker``): pure-Python offline .docx vs PDF diff."""
        safe_orig_name = sanitize_filename(orig_name)
        safe_mod_name = sanitize_filename(mod_name)
        resolved_ocr_mode = OcrMode(ocr_mode)
        validated_ocr_lang = validate_ocr_lang(ocr_lang)
        resolved_visual_scope = VisualScope(visual_scope)
        resolved_docx_mode = DocxMode(docx_mode)

        if isinstance(visual_dpi, bool) or not isinstance(visual_dpi, int):
            raise ValueError("visual_dpi must be an integer")

        detect_document_format(
            mod_bytes,
            filename=safe_mod_name,
            side="modified",
            max_bytes=self.max_file_size_bytes,
        )

        doc_mod: pymupdf.Document | None = None
        try:
            doc_mod = open_pdf_safely(
                mod_bytes,
                max_pages=self.max_pages,
                filename=safe_mod_name,
                max_bytes=self.max_file_size_bytes,
            )

            trace_budget = WorkBudget(TRACE_TASK_WORK_LIMIT)
            extracted_orig = docx_result.document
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
            mod_anomalies = detect_anomalies(
                mod_bytes, extracted_mod, "modified", _task_budget=hidden_budget
            )
            combined_anomalies = _reindex_anomalies(docx_result.anomalies, mod_anomalies)

            diff_result = compute_diff(extracted_orig, extracted_mod)

            ocr_used_pages = _collect_ocr_used_pages(extracted_orig, extracted_mod)
            warnings: list[str] = []
            if fallback_warning:
                warnings.append(fallback_warning)
            elif resolved_docx_mode is DocxMode.TEXT_ONLY:
                warnings.append(_DOCX_TEXT_ONLY_MODE_WARNING)
            warnings.extend(extra_warnings)
            warnings.extend(_collect_warnings(extracted_orig, extracted_mod))
            warnings.extend(diff_result.warnings)

            visual_pages, png_budget_exhausted = _render_docx_mode_pdf_previews(
                doc_mod,
                resolved_visual_scope,
                visual_dpi,
                self.max_render_axis_px,
                warnings,
            )

            ocr_statuses = {page.ocr_status for page in extracted_mod.pages}
            link_changes = _compare_docx_and_pdf_external_links(
                docx_result.external_links, doc_mod, extracted_mod
            )
            interactive = _dedupe_strings([
                *(f"[original] {item}" for item in extracted_orig.interactive_content),
                *(f"[modified] {item}" for item in extracted_mod.interactive_content),
            ])
            warnings.extend(link_changes)
            warnings.extend(f"Nội dung tương tác chưa xác minh: {item}." for item in interactive)
            warnings = _dedupe_strings(warnings)

            checks = ComparisonChecks(
                visual_status="skipped_docx_source",
                visual_diff_applicable=False,
                visual_exact_match=None,
                page_sizes_match=None,
                ocr_required=bool(ocr_statuses - {"not_required"}),
                ocr_complete=not (ocr_statuses & {"disabled", "skipped", "failed"}),
                extraction_incomplete=extracted_orig.incomplete or extracted_mod.incomplete,
                diff_incomplete=diff_result.incomplete,
                hidden_text_incomplete=bool(
                    docx_result.hidden_text_incomplete
                    or extracted_orig.hidden_text_incomplete
                    or extracted_mod.hidden_text_incomplete
                ),
                png_budget_exhausted=png_budget_exhausted,
                link_inspection_complete=(
                    extracted_orig.link_inspection_complete and extracted_mod.link_inspection_complete
                ),
                link_changes=link_changes,
                unverified_interactive_content=interactive,
            )

            classified_changes, risk_summary, verdict, verdict_label, verdict_summary = (
                analyze_risks(
                    changes=diff_result.changes,
                    anomalies=combined_anomalies,
                    similarity=diff_result.similarity,
                    original_page_count=0,
                    modified_page_count=extracted_mod.page_count,
                    visual_pages=visual_pages,
                    ocr_used_pages=ocr_used_pages,
                    checks=checks,
                    comparison_mode="docx_vs_pdf",
                )
            )

            metadata = ComparisonMetadata(
                compared_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                original_filename=safe_orig_name,
                modified_filename=safe_mod_name,
                original_page_count=0,
                modified_page_count=extracted_mod.page_count,
                page_count_diff=0,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                ocr_used_pages=ocr_used_pages,
                warnings=warnings,
                checks=checks,
                incomplete=checks.incomplete,
                comparison_mode="docx_vs_pdf",
                original_format="docx",
                modified_format="pdf",
                docx_mode=resolved_docx_mode,
                docx_converter_engine=None,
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
            if doc_mod is not None:
                doc_mod.close()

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
        docx_mode: DocxMode | str = DocxMode.AUTO,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ComparisonReport:
        """Compare two in-memory document payloads (PDF↔PDF or DOCX↔PDF) and return a ``ComparisonReport``.

        Validates both inputs at the trust boundary, orchestrates extraction,
        hidden-text forensics, exact diffing, visual diffing, and risk analysis,
        and guarantees closing PyMuPDF document handles in ``try/finally``.
        """
        safe_orig_name = sanitize_filename(orig_name)
        safe_mod_name = sanitize_filename(mod_name)
        resolved_ocr_mode = OcrMode(ocr_mode)
        validated_ocr_lang = validate_ocr_lang(ocr_lang)
        resolved_visual_scope = VisualScope(visual_scope)
        resolved_docx_mode = DocxMode(docx_mode)

        if isinstance(visual_dpi, bool) or not isinstance(visual_dpi, int):
            raise ValueError("visual_dpi must be an integer")

        orig_fmt = detect_document_format(
            orig_bytes,
            filename=safe_orig_name,
            side="original",
            max_bytes=self.max_file_size_bytes,
        )
        detect_document_format(
            mod_bytes,
            filename=safe_mod_name,
            side="modified",
            max_bytes=self.max_file_size_bytes,
        )

        if orig_fmt == "docx":
            docx_result = self.inspect_docx_bytes(orig_bytes, orig_name=safe_orig_name)
            unsafe_reasons = get_unsafe_conversion_reasons(docx_result)
            if unsafe_reasons:
                return self.compare_docx_text_only(
                    docx_result,
                    mod_bytes,
                    orig_name=safe_orig_name,
                    mod_name=safe_mod_name,
                    ocr_mode=resolved_ocr_mode,
                    ocr_lang=validated_ocr_lang,
                    visual_scope=resolved_visual_scope,
                    visual_dpi=visual_dpi,
                    docx_mode=resolved_docx_mode,
                    fallback_warning=_format_unsafe_conversion_warning(unsafe_reasons),
                )
            if resolved_docx_mode is DocxMode.AUTO:
                conversion = convert_docx_to_pdf(
                    orig_bytes,
                    filename=safe_orig_name,
                    max_input_bytes=self.max_file_size_bytes,
                    max_output_bytes=self.max_file_size_bytes,
                    cancel_event=cancel_event,
                    skip_preflight=True,
                )
                if conversion.success and conversion.pdf_bytes is not None:
                    return self.compare_hybrid_with_converted_pdf(
                        docx_result,
                        conversion.pdf_bytes,
                        mod_bytes,
                        orig_name=safe_orig_name,
                        mod_name=safe_mod_name,
                        ocr_mode=resolved_ocr_mode,
                        ocr_lang=validated_ocr_lang,
                        visual_scope=resolved_visual_scope,
                        visual_dpi=visual_dpi,
                        docx_mode=resolved_docx_mode,
                        converter_engine=conversion.engine,
                    )
                return self.compare_docx_text_only(
                    docx_result,
                    mod_bytes,
                    orig_name=safe_orig_name,
                    mod_name=safe_mod_name,
                    ocr_mode=resolved_ocr_mode,
                    ocr_lang=validated_ocr_lang,
                    visual_scope=resolved_visual_scope,
                    visual_dpi=visual_dpi,
                    docx_mode=resolved_docx_mode,
                    fallback_warning=conversion.warning,
                )
            return self.compare_docx_text_only(
                docx_result,
                mod_bytes,
                orig_name=safe_orig_name,
                mod_name=safe_mod_name,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                visual_scope=resolved_visual_scope,
                visual_dpi=visual_dpi,
                docx_mode=resolved_docx_mode,
            )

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
            link_changes, ocr_lost_links = _compare_page_links(extracted_orig, extracted_mod, diff_result.page_diffs)
            interactive = [
                f"[{side}] {item}"
                for side, doc in (("original", extracted_orig), ("modified", extracted_mod))
                for item in doc.interactive_content
            ]
            warnings.extend(link_changes)
            warnings.extend(ocr_lost_links)
            warnings.extend(f"Nội dung tương tác chưa xác minh: {item}." for item in interactive)
            checks = ComparisonChecks(
                visual_status="completed" if visual_enabled else "disabled",
                visual_diff_applicable=True,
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
                    comparison_mode="pdf_vs_pdf",
                    ocr_lost_links=ocr_lost_links,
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
                comparison_mode="pdf_vs_pdf",
                original_format="pdf",
                modified_format="pdf",
                docx_mode=resolved_docx_mode,
                docx_converter_engine=None,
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
        docx_mode: DocxMode | str = DocxMode.AUTO,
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
            docx_mode=docx_mode,
        )

    def compare_files(
        self,
        orig_path: str | Path,
        mod_path: str | Path,
        ocr_mode: OcrMode | str = OcrMode.AUTO,
        ocr_lang: str = DEFAULT_OCR_LANG,
        visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
        visual_dpi: int = DEFAULT_DPI,
        docx_mode: DocxMode | str = DocxMode.AUTO,
    ) -> ComparisonReport:
        """Load two local document files with size enforcement and run full comparison."""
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
            docx_mode=docx_mode,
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
        preview_only: bool = False,
    ) -> VisualPageResult:
        """Statelessly render an on-demand visual pixel diff or clean single-page PDF preview."""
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

        orig_fmt: str | None = None
        if orig_bytes is not None and len(orig_bytes) > 0:
            orig_fmt = detect_document_format(
                orig_bytes,
                filename=safe_orig_name,
                side="original",
                max_bytes=self.max_file_size_bytes,
            )

        if orig_fmt == "docx" and page_original is not None:
            raise PdfSecurityError(
                "Không thể đối chiếu trực quan trang gốc trực tiếp từ tệp Word (.docx) "
                "khi chưa chuyển đổi sang PDF.",
                error_code="VISUAL_DIFF_UNSUPPORTED_FOR_DOCX",
                status_code=400,
            )

        doc_orig: pymupdf.Document | None = None
        doc_mod: pymupdf.Document | None = None

        try:
            if preview_only or (orig_fmt == "docx" and page_original is None):
                if page_original is not None:
                    raise PdfSecurityError(
                        "page_original is not supported when preview_only=True.",
                        error_code="INVALID_PAGE_NUMBER",
                        status_code=400,
                    )
                if page_modified is None:
                    raise PdfSecurityError(
                        "page_modified is required when preview_only=True.",
                        error_code="INVALID_PAGE_NUMBER",
                        status_code=400,
                    )
                if mod_bytes is None:
                    raise PdfSecurityError(
                        f"File '{safe_mod_name}' is empty.",
                        error_code="EMPTY_FILE",
                        status_code=400,
                    )
                detect_document_format(
                    mod_bytes,
                    filename=safe_mod_name,
                    side="modified",
                    max_bytes=self.max_file_size_bytes,
                )
                doc_mod = open_pdf_safely(
                    mod_bytes,
                    max_pages=self.max_pages,
                    filename=safe_mod_name,
                    max_bytes=self.max_file_size_bytes,
                )
                result = render_single_pdf_page_preview(
                    doc_mod,
                    page_modified,
                    dpi=dpi,
                    include_images=include_images,
                    max_axis_px=self.max_render_axis_px,
                )
                if sum(len(getattr(result, field) or "") for field in VISUAL_PNG_FIELDS) > MAX_VISUAL_PAGE_BASE64_BYTES:
                    raise PdfSecurityError("Page images exceed the response byte budget.", "PDF_RESOURCE_LIMIT")
                return result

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
                detect_document_format(
                    mod_bytes,
                    filename=safe_mod_name,
                    side="modified",
                    max_bytes=self.max_file_size_bytes,
                )
                doc_mod = open_pdf_safely(
                    mod_bytes,
                    max_pages=self.max_pages,
                    filename=safe_mod_name,
                    max_bytes=self.max_file_size_bytes,
                )
            elif mod_bytes is not None and len(mod_bytes) > 0:
                detect_document_format(
                    mod_bytes,
                    filename=safe_mod_name,
                    side="modified",
                    max_bytes=self.max_file_size_bytes,
                )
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


def compare_documents_isolated(
    service: ComparisonService,
    orig_bytes: bytes,
    mod_bytes: bytes,
    *,
    orig_name: str = "original.pdf",
    mod_name: str = "modified.pdf",
    ocr_mode: OcrMode | str = OcrMode.AUTO,
    ocr_lang: str = DEFAULT_OCR_LANG,
    visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
    visual_dpi: int = DEFAULT_DPI,
    docx_mode: DocxMode | str = DocxMode.AUTO,
    worker_timeout: float = PDF_WORKER_TIMEOUT_SECONDS,
    convert_timeout: float = DOCX_CONVERT_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
    report_input_errors: bool = False,
) -> ComparisonReport:
    """Run 3-phase isolated comparison keeping Phase-2 DOCX conversion outside ``PdfWorker``."""
    safe_orig_name = sanitize_filename(orig_name)
    safe_mod_name = sanitize_filename(mod_name)
    resolved_ocr_mode = OcrMode(ocr_mode)
    validated_ocr_lang = validate_ocr_lang(ocr_lang)
    resolved_visual_scope = VisualScope(visual_scope)
    resolved_docx_mode = DocxMode(docx_mode)

    if isinstance(visual_dpi, bool) or not isinstance(visual_dpi, int):
        raise ValueError("visual_dpi must be an integer")

    orig_fmt = detect_document_format(
        orig_bytes,
        filename=safe_orig_name,
        side="original",
        max_bytes=service.max_file_size_bytes,
    )
    detect_document_format(
        mod_bytes,
        filename=safe_mod_name,
        side="modified",
        max_bytes=service.max_file_size_bytes,
    )

    if orig_fmt == "pdf":
        with closing(
            PdfWorker(
                service.compare_pdfs,
                report_input_errors=report_input_errors,
                orig_bytes=orig_bytes,
                mod_bytes=mod_bytes,
                orig_name=safe_orig_name,
                mod_name=safe_mod_name,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                visual_scope=resolved_visual_scope,
                visual_dpi=visual_dpi,
                docx_mode=resolved_docx_mode,
            )
        ) as worker:
            return worker.result(worker_timeout)

    # Phase 1: OOXML trust-boundary + XML forensics inside 1 GiB PdfWorker.
    with closing(
        PdfWorker(
            service.inspect_docx_bytes,
            report_input_errors=report_input_errors,
            orig_bytes=orig_bytes,
            orig_name=safe_orig_name,
        )
    ) as worker:
        docx_result = worker.result(worker_timeout)

    # Security gate: block Phase-2 Word/LibreOffice conversion if DOCX has SSRF/DDE/external/OLE triggers.
    unsafe_reasons = get_unsafe_conversion_reasons(docx_result)

    # Phase 2: External converter runs in parent process (outside RLIMIT_AS / Job Object).
    conversion: DocxConversionResult | None = None
    fallback_warning: str | None = None
    if unsafe_reasons:
        fallback_warning = _format_unsafe_conversion_warning(unsafe_reasons)
    elif resolved_docx_mode is DocxMode.AUTO:
        conversion = convert_docx_to_pdf(
            orig_bytes,
            filename=safe_orig_name,
            timeout_seconds=convert_timeout,
            max_input_bytes=service.max_file_size_bytes,
            max_output_bytes=service.max_file_size_bytes,
            cancel_event=cancel_event,
            skip_preflight=True,
        )
        if not conversion.success:
            fallback_warning = conversion.warning

    # Phase 3: Tier-1 PDF↔PDF or Tier-2 docx_vs_pdf inside 1 GiB PdfWorker.
    if conversion is not None and conversion.success and conversion.pdf_bytes is not None:
        with closing(
            PdfWorker(
                service.compare_hybrid_with_converted_pdf,
                report_input_errors=report_input_errors,
                docx_result=docx_result,
                converted_pdf_bytes=conversion.pdf_bytes,
                mod_bytes=mod_bytes,
                orig_name=safe_orig_name,
                mod_name=safe_mod_name,
                ocr_mode=resolved_ocr_mode,
                ocr_lang=validated_ocr_lang,
                visual_scope=resolved_visual_scope,
                visual_dpi=visual_dpi,
                docx_mode=resolved_docx_mode,
                converter_engine=conversion.engine,
            )
        ) as worker:
            return worker.result(worker_timeout)

    with closing(
        PdfWorker(
            service.compare_docx_text_only,
            report_input_errors=report_input_errors,
            docx_result=docx_result,
            mod_bytes=mod_bytes,
            orig_name=safe_orig_name,
            mod_name=safe_mod_name,
            ocr_mode=resolved_ocr_mode,
            ocr_lang=validated_ocr_lang,
            visual_scope=resolved_visual_scope,
            visual_dpi=visual_dpi,
            docx_mode=resolved_docx_mode,
            fallback_warning=fallback_warning,
        )
    ) as worker:
        return worker.result(worker_timeout)


def compare_files_isolated(
    service: ComparisonService,
    orig_path: str | Path,
    mod_path: str | Path,
    *,
    ocr_mode: OcrMode | str = OcrMode.AUTO,
    ocr_lang: str = DEFAULT_OCR_LANG,
    visual_scope: VisualScope | str = VisualScope.CHANGED_ONLY,
    visual_dpi: int = DEFAULT_DPI,
    docx_mode: DocxMode | str = DocxMode.AUTO,
    worker_timeout: float = PDF_WORKER_TIMEOUT_SECONDS,
    convert_timeout: float = DOCX_CONVERT_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
    report_input_errors: bool = False,
) -> ComparisonReport:
    """Read local files with bounded size checks and execute 3-phase isolated comparison."""
    path_orig = Path(orig_path)
    path_mod = Path(mod_path)
    orig_bytes = _read_file_limited(path_orig, service.max_file_size_bytes)
    mod_bytes = _read_file_limited(path_mod, service.max_file_size_bytes)
    return compare_documents_isolated(
        service,
        orig_bytes,
        mod_bytes,
        orig_name=path_orig.name,
        mod_name=path_mod.name,
        ocr_mode=ocr_mode,
        ocr_lang=ocr_lang,
        visual_scope=visual_scope,
        visual_dpi=visual_dpi,
        docx_mode=docx_mode,
        worker_timeout=worker_timeout,
        convert_timeout=convert_timeout,
        cancel_event=cancel_event,
        report_input_errors=report_input_errors,
    )


def render_visual_page_isolated(
    service: ComparisonService,
    orig_bytes: bytes | None,
    mod_bytes: bytes | None,
    page_original: int | None,
    page_modified: int | None,
    dpi: int = DEFAULT_VISUAL_PAGE_DPI,
    *,
    orig_name: str = "original.pdf",
    mod_name: str = "modified.pdf",
    include_images: bool = True,
    preview_only: bool = False,
    worker_timeout: float = PDF_WORKER_TIMEOUT_SECONDS,
    convert_timeout: float = DOCX_CONVERT_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
) -> VisualPageResult:
    """Render an on-demand visual page using ``PdfWorker``, converting ``.docx`` outside the worker when needed."""
    safe_orig_name = sanitize_filename(orig_name)
    safe_mod_name = sanitize_filename(mod_name)

    orig_fmt: str | None = None
    if orig_bytes is not None and len(orig_bytes) > 0:
        orig_fmt = detect_document_format(
            orig_bytes,
            filename=safe_orig_name,
            side="original",
            max_bytes=service.max_file_size_bytes,
        )

    effective_orig_bytes = orig_bytes
    if orig_fmt == "docx" and page_original is not None and not preview_only:
        assert orig_bytes is not None
        with closing(
            PdfWorker(
                service.inspect_docx_bytes,
                orig_bytes=orig_bytes,
                orig_name=safe_orig_name,
            )
        ) as worker:
            docx_result = worker.result(worker_timeout)

        unsafe_reasons = get_unsafe_conversion_reasons(docx_result)
        if unsafe_reasons:
            raise PdfSecurityError(
                _format_unsafe_conversion_warning(unsafe_reasons),
                error_code="VISUAL_DIFF_UNSUPPORTED_FOR_DOCX",
                status_code=400,
            )

        conversion = convert_docx_to_pdf(
            orig_bytes,
            filename=safe_orig_name,
            timeout_seconds=convert_timeout,
            max_input_bytes=service.max_file_size_bytes,
            max_output_bytes=service.max_file_size_bytes,
            cancel_event=cancel_event,
            skip_preflight=True,
        )
        if not conversion.success or conversion.pdf_bytes is None:
            raise PdfSecurityError(
                conversion.warning
                or "Không thể chuyển đổi tệp Word (.docx) sang PDF để hiển thị đối chiếu trực quan.",
                error_code="VISUAL_DIFF_UNSUPPORTED_FOR_DOCX",
                status_code=400,
            )
        effective_orig_bytes = conversion.pdf_bytes

    with closing(
        PdfWorker(
            service.render_visual_page,
            orig_bytes=effective_orig_bytes,
            mod_bytes=mod_bytes,
            page_original=page_original,
            page_modified=page_modified,
            dpi=dpi,
            orig_name=safe_orig_name,
            mod_name=safe_mod_name,
            include_images=include_images,
            preview_only=preview_only,
        )
    ) as worker:
        return worker.result(worker_timeout)


__all__ = [
    "ComparisonService",
    "DEFAULT_VISUAL_PAGE_DPI",
    "FONT_DRIFT_MIN_NORMALIZED_SIMILARITY",
    "PDF_WORKER_TIMEOUT_SECONDS",
    "PdfWorker",
    "compare_documents_isolated",
    "compare_files_isolated",
    "render_visual_page_isolated",
]
