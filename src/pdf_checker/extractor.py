"""Digital PDF text/span extraction with automatic Tesseract OCR fallback."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import pymupdf
import pytesseract
from PIL import Image

from pdf_checker.models import (
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    OcrMode,
    PdfLink,
    TextSpan,
    WorkBudget,
)
from pdf_checker.security import (
    DEFAULT_FILENAME,
    MAX_CHARS_PER_PAGE,
    MAX_OCR_PAGES,
    MAX_PAGES,
    MAX_TOTAL_CHARS,
    PdfSecurityError,
    compute_render_scale,
    open_pdf_safely,
    preflight_pdf_document,
    sanitize_filename,
    validate_ocr_lang,
)

logger = logging.getLogger(__name__)

AUTO_OCR_MIN_CHARS: int = 30
DEFAULT_OCR_DPI: int = 200
DEFAULT_OCR_LANG: str = "vie+eng"
OCR_TESSERACT_CONFIG: str = "--psm 6"
OCR_TIMEOUT_SECONDS: int = 30
TRACE_PAGE_WORK_LIMIT = 1_000_000
TRACE_TASK_WORK_LIMIT = 10_000_000
INTERACTION_WORK_LIMIT = 1_000_000

_OPTIONAL_CONTENT = "Optional content layers (/OCProperties, /OCGs or /OCMD)"
_HIDDEN_LINK_FLAGS = (
    pymupdf.PDF_ANNOT_IS_INVISIBLE | pymupdf.PDF_ANNOT_IS_HIDDEN
    | pymupdf.PDF_ANNOT_IS_NO_VIEW | pymupdf.PDF_ANNOT_IS_TOGGLE_NO_VIEW
)
_OUTLINES = "Bookmarks and destinations (/Outlines)"
_ALTERNATE_IMAGES = "Alternate images for printing (/Alternates or /DefaultForPrinting)"
_INTERACTIVE_KEYS = {
    "AA": "Additional actions (AA)",
    "OpenAction": "Document open action",
    "AcroForm": "Form widgets",
    "XFA": "XFA forms",
    "JS": "JavaScript",
    "JavaScript": "JavaScript",
    "EmbeddedFiles": "Embedded files",
    "EF": "Embedded files",
    "AF": "Associated files",
    "Outlines": _OUTLINES,
    "OCProperties": _OPTIONAL_CONTENT,
    "OCGs": _OPTIONAL_CONTENT,
    "OC": _OPTIONAL_CONTENT,
    "Collection": "PDF portfolio (/Collection)",
    "RichMedia": "Rich media (/RichMedia)",
    "3D": "3D content (/3D)",
    "DefaultForPrinting": _ALTERNATE_IMAGES,
}
_LINK_ACTIONS = {"URI", "GoTo", "GoToR", "Launch", "Named"}
_BOOKMARK_ACTIONS = _LINK_ACTIONS | {"JavaScript"}

_TRACE_BUCKET_PT: float = 20.0
_TRACE_MAX_BUCKETS_PER_ENTRY: int = 200
_TRACE_TOLERANCE_PT: float = 2.0

_INVISIBLE_FORMAT_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\u00ad]"
)
_NBSP_RE = re.compile(r"[\u00a0\u2007\u202f]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(slots=True)
class _TraceEntry:
    """Normalized texttrace item used to map PDF render modes onto extracted spans."""

    bbox: tuple[float, float, float, float]
    render_mode: int
    text: str


class _TraceIndex:
    """Spatial y-bucket index with bounded candidate collection and scoring."""

    def __init__(self, entries: list[_TraceEntry], budget: WorkBudget) -> None:
        self._entries = entries
        self._budget = budget
        self._buckets: dict[int, list[int]] = {}
        self._overflow: list[int] = []

        for idx, entry in enumerate(entries):
            _, y0, _, y1 = entry.bbox
            b_start = math.floor((y0 - _TRACE_TOLERANCE_PT) / _TRACE_BUCKET_PT)
            b_end = math.floor((y1 + _TRACE_TOLERANCE_PT) / _TRACE_BUCKET_PT)
            if (b_end - b_start) > _TRACE_MAX_BUCKETS_PER_ENTRY:
                self._overflow.append(idx)
                continue
            if not budget.consume(b_end - b_start + 1):
                break
            for bucket in range(b_start, b_end + 1):
                self._buckets.setdefault(bucket, []).append(idx)

    def resolve_render_mode(
        self,
        span_bbox: tuple[float, float, float, float],
        span_text: str,
    ) -> int | None:
        """Return the best-matching PDF render_mode for a text span, or None."""
        if not self._entries or self._budget.incomplete:
            return None

        sx0, sy0, sx1, sy1 = span_bbox
        if not all(math.isfinite(coordinate) for coordinate in span_bbox):
            self._budget.incomplete = True
            return None
        b_start = math.floor((sy0 - _TRACE_TOLERANCE_PT) / _TRACE_BUCKET_PT)
        b_end = math.floor((sy1 + _TRACE_TOLERANCE_PT) / _TRACE_BUCKET_PT)

        candidate_indices: Collection[int]
        if (b_end - b_start) <= _TRACE_MAX_BUCKETS_PER_ENTRY:
            buckets = [self._overflow]
            for bucket in range(b_start, b_end + 1):
                bucket_items = self._buckets.get(bucket)
                if bucket_items:
                    buckets.append(bucket_items)
            if not self._budget.consume(sum(map(len, buckets)) + b_end - b_start + 1):
                return None
            candidate_indices = {idx for bucket in buckets for idx in bucket}
        else:
            if not self._budget.consume(len(self._entries)):
                return None
            candidate_indices = range(len(self._entries))

        if not candidate_indices:
            return None

        span_area = max((sx1 - sx0) * (sy1 - sy0), 0.0)
        span_cx = (sx0 + sx1) * 0.5
        span_cy = (sy0 + sy1) * 0.5
        span_norm = span_text.strip()

        best_key: tuple[int, float, int] | None = None
        best_mode: int | None = None

        for idx in candidate_indices:
            entry = self._entries[idx]
            tx0, ty0, tx1, ty1 = entry.bbox

            ix0 = max(sx0, tx0)
            iy0 = max(sy0, ty0)
            ix1 = min(sx1, tx1)
            iy1 = min(sy1, ty1)

            overlap_score = 0.0
            if ix1 > ix0 and iy1 > iy0:
                inter_area = (ix1 - ix0) * (iy1 - iy0)
                trace_area = max((tx1 - tx0) * (ty1 - ty0), 1e-9)
                min_area = min(max(span_area, 1e-9), trace_area)
                containment = inter_area / min_area
                union_area = max(span_area + trace_area - inter_area, 1e-9)
                iou = inter_area / union_area
                if containment >= 0.5 or iou >= 0.3:
                    overlap_score = max(iou, containment * 0.8)
            elif (
                (tx0 - _TRACE_TOLERANCE_PT) <= span_cx <= (tx1 + _TRACE_TOLERANCE_PT)
                and (ty0 - _TRACE_TOLERANCE_PT) <= span_cy <= (ty1 + _TRACE_TOLERANCE_PT)
            ):
                overlap_score = 0.25

            if overlap_score <= 0.0:
                continue

            trace_norm = entry.text
            if not self._budget.consume(len(trace_norm) + len(span_norm)):
                return None
            text_rank = 0
            if span_norm and trace_norm:
                if span_norm == trace_norm:
                    text_rank = 2
                elif span_norm in trace_norm or trace_norm in span_norm:
                    text_rank = 1

            # Prefer exact/substring text match first, then higher spatial overlap,
            # then invisible render mode (3) on exact ties so hidden text is not missed.
            invisible_tiebreak = 1 if entry.render_mode == 3 else 0
            key = (text_rank, round(overlap_score, 4), invisible_tiebreak)
            if best_key is None or key > best_key:
                best_key = key
                best_mode = entry.render_mode

        return best_mode


def normalize_strict_text(text: str) -> str:
    """Normalize line endings to '\\n' while preserving every character, space, and mark."""
    if not text:
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def normalize_content_text(text: str) -> str:
    """Normalize text for content comparison (NFKC, strip invisible marks, collapse spaces)."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _INVISIBLE_FORMAT_RE.sub("", normalized)
    normalized = _NBSP_RE.sub(" ", normalized)
    normalized = _WHITESPACE_RE.sub(" ", normalized)
    return normalized.strip()


def check_tesseract_availability() -> tuple[bool, list[str]]:
    """Safely check local Tesseract availability and installed OCR language packs."""
    try:
        languages = pytesseract.get_languages(config="")
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError, OSError, RuntimeError):
        return False, []
    except Exception:
        return False, []

    cleaned = sorted({str(lang).strip() for lang in languages if str(lang).strip()})
    return True, cleaned


def _collect_trace_index(page: pymupdf.Page, budget: WorkBudget) -> _TraceIndex:
    """Collect PyMuPDF texttrace entries to identify invisible/transparent render modes."""
    get_texttrace = getattr(page, "get_texttrace", None)
    if not budget.consume(1):
        return _TraceIndex([], budget)
    if not callable(get_texttrace):
        budget.incomplete = True
        return _TraceIndex([], budget)

    try:
        raw_traces = get_texttrace()
    except (RuntimeError, ValueError):
        budget.incomplete = True
        return _TraceIndex([], budget)

    entries: list[_TraceEntry] = []
    for trace in raw_traces:
        chars = trace.get("chars") or ()
        if not budget.consume(1 + len(chars)):
            break
        bbox_raw = trace.get("bbox")
        if not bbox_raw or len(bbox_raw) != 4:
            continue
        bbox = (
            float(bbox_raw[0]),
            float(bbox_raw[1]),
            float(bbox_raw[2]),
            float(bbox_raw[3]),
        )
        if not all(math.isfinite(coordinate) for coordinate in bbox) or bbox[3] < bbox[1]:
            budget.incomplete = True
            break
        trace_type = int(trace.get("type", 0))
        opacity = float(trace.get("opacity", 1.0))
        render_mode = 3 if (trace_type == 3 or opacity <= 0.0) else trace_type

        text_chars: list[str] = []
        for ch in chars:
            if ch and isinstance(ch[0], int) and 0 <= ch[0] <= 0x10FFFF:
                text_chars.append(chr(ch[0]))
        entries.append(_TraceEntry(bbox=bbox, render_mode=render_mode, text="".join(text_chars).strip()))

    return _TraceIndex(entries, budget)


def _count_page_images(page: pymupdf.Page) -> int:
    """Count XObject and inline raster images on a page without decoding pixel payloads."""
    xref_count = len(page.get_images(full=True))
    try:
        info_count = len(page.get_image_info())
    except Exception:
        info_count = 0
    return max(xref_count, info_count)


def _extract_digital_page(
    page: pymupdf.Page,
    page_num: int,
    max_chars_per_page: int,
    trace_budget: WorkBudget,
) -> tuple[str, list[TextSpan], int]:
    """Extract reading-ordered digital text, span metadata, and image count for one page."""
    # Use INFINITE_RECT so off-page/clipped forensic spans remain visible to hidden_text.py.
    text_dict = page.get_text(
        "dict",
        sort=True,
        flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
        clip=pymupdf.INFINITE_RECT(),
    )
    trace_index = _collect_trace_index(page, trace_budget)

    spans: list[TextSpan] = []
    page_lines: list[str] = []
    char_count = 0

    for block in text_dict.get("blocks", ()):
        if block.get("type") != 0:
            continue

        for line in block.get("lines", ()):
            line_parts: list[str] = []
            for raw_span in line.get("spans", ()):
                span_text = str(raw_span.get("text", ""))
                char_count += len(span_text)
                if char_count > max_chars_per_page:
                    raise PdfSecurityError(
                        f"Page {page_num} exceeds maximum text limit of {max_chars_per_page} characters.",
                        error_code="TEXT_LIMIT_EXCEEDED",
                        status_code=413,
                    )

                bbox_raw = raw_span.get("bbox", (0.0, 0.0, 0.0, 0.0))
                bbox = (
                    float(bbox_raw[0]),
                    float(bbox_raw[1]),
                    float(bbox_raw[2]),
                    float(bbox_raw[3]),
                )
                size = max(0.0, float(raw_span.get("size", 0.0)))
                color = max(0, min(0xFFFFFF, int(raw_span.get("color", 0))))
                font = str(raw_span.get("font", ""))
                flags = int(raw_span.get("flags", 0))
                render_mode = trace_index.resolve_render_mode(bbox, span_text)

                spans.append(
                    TextSpan(
                        text=span_text,
                        bbox=bbox,
                        size=size,
                        color=color,
                        font=font,
                        flags=flags,
                        render_mode=render_mode,
                    )
                )
                line_parts.append(span_text)

            if page_lines:
                char_count += 1
                if char_count > max_chars_per_page:
                    raise PdfSecurityError(
                        f"Page {page_num} exceeds maximum text limit of {max_chars_per_page} characters.",
                        error_code="TEXT_LIMIT_EXCEEDED",
                        status_code=413,
                    )
            page_lines.append("".join(line_parts))

    raw_text = normalize_strict_text("\n".join(page_lines))
    image_count = _count_page_images(page)
    return raw_text, spans, image_count


def _should_trigger_auto_ocr(
    page: pymupdf.Page,
    digital_raw_text: str,
    image_count: int,
) -> bool:
    """Return True when a page looks scanned/low-text under OcrMode.AUTO."""
    stripped_len = len(digital_raw_text.strip())
    if stripped_len >= AUTO_OCR_MIN_CHARS:
        return False
    if image_count > 0 or stripped_len == 0:
        return True
    try:
        return len(page.get_drawings()) > 0
    except (RuntimeError, ValueError):
        return True


def _run_page_ocr(page: pymupdf.Page, ocr_lang: str, ocr_dpi: int) -> str:
    """Rasterize a PDF page with DPI clamping and execute local Tesseract OCR."""
    scale = compute_render_scale(ocr_dpi, page.rect.width, page.rect.height)
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale),
        colorspace=pymupdf.csRGB,
        alpha=False,
    )
    # The high-level pytesseract API always creates its own shared-temp prefix.
    # Its runner accepts explicit paths without changing process-wide temp state.
    with TemporaryDirectory(prefix="pdfcheck-ocr-") as temp_dir:
        input_path = Path(temp_dir) / "page.png"
        output_prefix = Path(temp_dir) / "output"
        with Image.frombytes("RGB", (pix.width, pix.height), pix.samples) as image:
            image.save(input_path, format="PNG")
        pytesseract.pytesseract.run_tesseract(
            input_filename=str(input_path),
            output_filename_base=str(output_prefix),
            extension="txt",
            lang=ocr_lang,
            config=OCR_TESSERACT_CONFIG,
            timeout=OCR_TIMEOUT_SECONDS,
        )
        ocr_output = output_prefix.with_suffix(".txt").read_text(encoding="utf-8")

    cleaned = ocr_output.replace("\x0c", "")
    return normalize_strict_text(cleaned)


class _InteractionBudgetExceeded(Exception):
    pass


class _PdfInteractionInspector:
    """Read PDF actions as data, including links omitted by MuPDF's link API."""

    def __init__(self, doc: pymupdf.Document) -> None:
        self.doc = doc
        self.pdf = pymupdf._as_pdf_document(doc.this)
        self.m = pymupdf.mupdf
        self.budget = WorkBudget(INTERACTION_WORK_LIMIT)
        self.flags: set[str] = set()
        self.complete = True
        self.page_numbers = {doc.page_xref(i): i + 1 for i in range(doc.page_count)}
        self.catalog = self.m.pdf_load_object(self.pdf, doc.pdf_catalog())

    def _charge(self, cost: int, depth: int) -> None:
        if depth > 32 or not self.budget.consume(cost):
            raise _InteractionBudgetExceeded

    def _items(self, obj):
        m = self.m
        for index in range(m.pdf_dict_len(obj)):
            yield m.pdf_to_name(m.pdf_dict_get_key(obj, index)), m.pdf_dict_get_val(obj, index)

    def _find_interactions(self, obj, depth: int = 0) -> None:
        self._charge(1, depth)
        m = self.m
        if m.pdf_is_indirect(obj):
            return  # Every indirect object is checked in the xref pass.
        if m.pdf_is_dict(obj):
            action = m.pdf_to_name(m.pdf_dict_gets(obj, "S"))
            if action == "JavaScript":
                self.flags.add("JavaScript")
            if m.pdf_to_name(m.pdf_dict_gets(obj, "Type")) in {"OCG", "OCMD"}:
                self.flags.add(_OPTIONAL_CONTENT)
            subtype = m.pdf_to_name(m.pdf_dict_gets(obj, "Subtype"))
            if subtype in {"RichMedia", "3D"}:
                self.flags.add(_INTERACTIVE_KEYS[subtype])
            if subtype == "Image" and not m.pdf_is_null(m.pdf_dict_gets(obj, "Alternates")):
                self.flags.add(_ALTERNATE_IMAGES)
            if subtype == "Form" and not m.pdf_is_null(m.pdf_dict_gets(obj, "Ref")):
                self.flags.add("External reference XObjects (/Ref)")
            if subtype in {"Image", "Form"} and not m.pdf_is_null(m.pdf_dict_gets(obj, "OPI")):
                self.flags.add("OPI print substitutions (/OPI)")
            for key, value in self._items(obj):
                if (label := _INTERACTIVE_KEYS.get(key)) and not m.pdf_is_null(value):
                    self.flags.add(label)
                self._find_interactions(value, depth + 1)
        elif m.pdf_is_array(obj):
            for index in range(m.pdf_array_len(obj)):
                self._find_interactions(m.pdf_array_get(obj, index), depth + 1)

    def _scan_outlines(self) -> None:
        m = self.m
        root = m.pdf_dict_gets(self.catalog, "Outlines")
        if m.pdf_is_null(root):
            return
        # Rendering and text extraction cannot verify bookmark behavior.
        self.flags.add(_OUTLINES)
        pending = [m.pdf_dict_gets(root, "First")]
        seen: set[int] = set()
        while pending:
            self._charge(1, 0)
            item = pending.pop()
            if not m.pdf_is_dict(item):
                continue
            xref = m.pdf_to_num(item)
            if xref:
                if xref in seen:
                    continue
                seen.add(xref)
            action = m.pdf_dict_gets(item, "A")
            if not m.pdf_is_null(action):
                kind = m.pdf_to_name(m.pdf_dict_gets(action, "S"))
                label = kind if kind in _BOOKMARK_ACTIONS else "other"
                self.flags.add(f"Bookmark action (/Outlines /A: {label})")
            if not m.pdf_is_null(m.pdf_dict_gets(item, "Dest")):
                self.flags.add("Bookmark destination (/Outlines /Dest)")
            pending.extend((m.pdf_dict_gets(item, "Next"), m.pdf_dict_gets(item, "First")))

    def scan_document(self) -> None:
        try:
            self._scan_outlines()
            for xref in range(1, self.doc.xref_length()):
                if self.m.ll_pdf_get_xref_entry(self.pdf.m_internal, xref).type in {"n", "o"}:
                    self._find_interactions(self.m.pdf_load_object(self.pdf, xref))
        except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase, _InteractionBudgetExceeded):
            self.complete = False

    def _canonical(self, obj, depth: int = 0):
        self._charge(1, depth)
        m = self.m
        if m.pdf_is_indirect(obj):
            if page_num := self.page_numbers.get(m.pdf_to_num(obj)):
                return ("page", page_num)
            return self._canonical(m.pdf_resolve_indirect(obj), depth + 1)
        if m.pdf_is_dict(obj):
            return sorted((key, self._canonical(value, depth + 1)) for key, value in self._items(obj))
        if m.pdf_is_array(obj):
            return tuple(self._canonical(m.pdf_array_get(obj, i), depth + 1) for i in range(m.pdf_array_len(obj)))
        if m.pdf_is_string(obj):
            self._charge(m.pdf_to_str_len(obj), depth)
        # PDF syntax preserves binary strings and distinguishes names from strings.
        return m.pdf_sprint_obj(None, 0, obj, True, True)[0]

    def _read_link(self, annot) -> PdfLink:
        m = self.m
        if not m.pdf_is_null(m.pdf_dict_gets(annot, "AP")):
            self.flags.add("Unverified link appearance (/Link /AP)")
        visibility = m.pdf_dict_gets(annot, "F")
        if not m.pdf_is_null(visibility) and (
            not m.pdf_is_int(visibility) or m.pdf_to_int64(visibility) & _HIDDEN_LINK_FLAGS
        ):
            self.flags.add("Unverified link visibility (/Link /F)")
        if not m.pdf_is_null(m.pdf_dict_gets(annot, "OC")):
            self.flags.add("Optional link visibility (/Link /OC)")
        action = m.pdf_dict_gets(annot, "A")
        direct_dest = m.pdf_dict_gets(annot, "Dest")
        kind = m.pdf_to_name(m.pdf_dict_gets(action, "S")) if m.pdf_is_dict(action) else "GoTo"
        if kind not in _LINK_ACTIONS or not m.pdf_is_null(m.pdf_dict_gets(action, "Next")):
            self.flags.add("Unsupported or chained link action")
        destination = m.pdf_dict_gets(action, "D") if m.pdf_is_dict(action) else direct_dest
        context = None
        if kind == "URI":
            context = self._canonical(m.pdf_dict_gets(self.catalog, "URI"))
        elif kind == "GoTo" and (m.pdf_is_name(destination) or m.pdf_is_string(destination)):
            resolved = m.pdf_lookup_dest(self.pdf, destination)
            if m.pdf_is_null(resolved):
                self.flags.add("Unresolved named link destination")
            else:
                context = self._canonical(resolved)
        elif kind == "GoTo" and not m.pdf_is_array(destination):
            self.flags.add("Link without a readable destination")
        fields = tuple(self._canonical(m.pdf_dict_gets(annot, key)) for key in ("Rect", "QuadPoints", "F", "OC"))
        target = self._canonical(action)
        destination_data = self._canonical(direct_dest)
        signature = (fields, destination_data, target, context)
        digest = sha256(repr(signature).encode("utf-8", errors="backslashreplace")).hexdigest()
        description = repr((destination_data, target, context))[:180]
        return PdfLink(fingerprint=digest, description=f"{kind or 'unknown'} {description}")

    def read_page(self, page: pymupdf.Page) -> list[PdfLink]:
        links: list[PdfLink] = []
        m = self.m
        try:
            self._charge(1, 0)
            annotations = m.pdf_dict_gets(m.pdf_load_object(self.pdf, page.xref), "Annots")
            if not m.pdf_is_null(annotations) and not m.pdf_is_array(annotations):
                self.flags.add("Unreadable page annotations")
            for index in range(m.pdf_array_len(annotations)):
                self._charge(1, 0)
                annot = m.pdf_array_get(annotations, index)
                subtype = m.pdf_to_name(m.pdf_dict_gets(annot, "Subtype"))
                if subtype == "Link":
                    links.append(self._read_link(annot))
                else:
                    self.flags.add("Form widgets" if subtype == "Widget" else "Non-link annotations")
            # A parser disagreement means some interactive behavior remains unchecked.
            resolved_links = page.get_links()
            if len(resolved_links) != len(links) or any(link.get("kind") == pymupdf.LINK_NONE for link in resolved_links):
                self.flags.add("Links not fully resolved by the PDF reader")
            else:
                for link, resolved in zip(links, resolved_links, strict=True):
                    target = {key: value for key, value in resolved.items() if key not in {"xref", "id"}}
                    link.fingerprint = sha256(
                        repr((link.fingerprint, sorted(target.items()))).encode("utf-8", errors="backslashreplace")
                    ).hexdigest()
        except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase, _InteractionBudgetExceeded):
            self.complete = False
        return links


def extract_from_open_document(
    doc: pymupdf.Document,
    filename: str = DEFAULT_FILENAME,
    ocr_mode: OcrMode | str = OcrMode.AUTO,
    ocr_lang: str = DEFAULT_OCR_LANG,
    *,
    max_ocr_pages: int | None = None,
    max_chars_per_page: int | None = None,
    max_total_chars: int | None = None,
    ocr_dpi: int = DEFAULT_OCR_DPI,
    _trace_task_budget: WorkBudget | None = None,
) -> ExtractedDocument:
    """Extract all pages from an already-validated open PyMuPDF document handle."""
    safe_name = sanitize_filename(filename)
    mode = OcrMode(ocr_mode)
    validated_lang = validate_ocr_lang(ocr_lang)
    preflight_pdf_document(doc)
    inspector = _PdfInteractionInspector(doc)
    inspector.scan_document()

    eff_max_ocr_pages = MAX_OCR_PAGES if max_ocr_pages is None else max(0, int(max_ocr_pages))
    eff_max_chars_per_page = (
        MAX_CHARS_PER_PAGE if max_chars_per_page is None else max(1, int(max_chars_per_page))
    )
    eff_max_total_chars = (
        MAX_TOTAL_CHARS if max_total_chars is None else max(1, int(max_total_chars))
    )

    pages: list[ExtractedPage] = []
    doc_warnings: list[str] = []
    total_chars = 0
    ocr_pages_used = 0
    ocr_limit_warned = False
    tesseract_missing = False
    trace_task_budget = _trace_task_budget or WorkBudget(TRACE_TASK_WORK_LIMIT)

    for page_idx in range(doc.page_count):
        page_num = page_idx + 1
        page = doc[page_idx]
        page_warnings: list[str] = []
        trace_budget = WorkBudget(TRACE_PAGE_WORK_LIMIT, trace_task_budget)

        digital_raw, spans, image_count = _extract_digital_page(
            page,
            page_num=page_num,
            max_chars_per_page=eff_max_chars_per_page,
            trace_budget=trace_budget,
        )
        if trace_budget.incomplete:
            page_warnings.append(
                f"Page {page_num}: text render-mode inspection incomplete "
                "(work budget exceeded or trace unavailable). Digital text was retained."
            )

        needs_ocr = mode == OcrMode.FORCE or _should_trigger_auto_ocr(page, digital_raw, image_count)
        ocr_status: Literal["not_required", "disabled", "completed", "skipped", "failed"] = "not_required"

        raw_text = digital_raw
        extraction_method = (
            ExtractionMethod.DIGITAL if digital_raw.strip() else ExtractionMethod.EMPTY
        )

        if needs_ocr and mode == OcrMode.OFF:
            ocr_status = "disabled"
            page_warnings.append(f"Page {page_num}: OCR is needed but was disabled.")
        elif needs_ocr:
            ocr_status = "skipped"
            if tesseract_missing:
                page_warnings.append(
                    f"Page {page_num}: OCR skipped because Tesseract executable is not available; "
                    "fell back to digital text."
                )
            elif ocr_pages_used >= eff_max_ocr_pages:
                page_warnings.append(
                    f"Page {page_num}: OCR skipped because MAX_OCR_PAGES ({eff_max_ocr_pages}) "
                    "limit was reached."
                )
                if not ocr_limit_warned:
                    doc_warnings.append(
                        f"OCR page limit ({eff_max_ocr_pages}) reached; "
                        "remaining pages fell back to digital extraction."
                    )
                    ocr_limit_warned = True
            else:
                ocr_pages_used += 1
                try:
                    ocr_raw = _run_page_ocr(page, ocr_lang=validated_lang, ocr_dpi=ocr_dpi)
                except pytesseract.TesseractNotFoundError:
                    tesseract_missing = True
                    ocr_status = "failed"
                    msg = (
                        "Tesseract OCR executable not found; fell back to digital text extraction."
                    )
                    logger.warning("Page %d: %s", page_num, msg)
                    page_warnings.append(f"Page {page_num}: {msg}")
                    doc_warnings.append(msg)
                except (pytesseract.TesseractError, OSError, RuntimeError, UnicodeError):
                    ocr_status = "failed"
                    msg = (
                        f"Page {page_num}: Tesseract OCR failed; "
                        "fell back to digital text."
                    )
                    logger.warning("%s", msg)
                    page_warnings.append(msg)
                    doc_warnings.append(msg)
                else:
                    ocr_status = "completed"
                    if ocr_raw.strip():
                        raw_text = ocr_raw
                        extraction_method = ExtractionMethod.OCR
                    elif mode == OcrMode.FORCE:
                        raw_text = ""
                        extraction_method = ExtractionMethod.EMPTY
                    else:
                        # AUTO mode: keep digital text if any existed, else mark EMPTY.
                        raw_text = digital_raw
                        extraction_method = (
                            ExtractionMethod.DIGITAL
                            if digital_raw.strip()
                            else ExtractionMethod.EMPTY
                        )

        if len(raw_text) > eff_max_chars_per_page:
            raise PdfSecurityError(
                f"Page {page_num} exceeds maximum text limit of {eff_max_chars_per_page} characters.",
                error_code="TEXT_LIMIT_EXCEEDED",
                status_code=413,
            )

        total_chars += len(raw_text)
        if total_chars > eff_max_total_chars:
            raise PdfSecurityError(
                f"Document '{safe_name}' exceeds maximum total text limit of "
                f"{eff_max_total_chars} characters.",
                error_code="TEXT_LIMIT_EXCEEDED",
                status_code=413,
            )

        normalized_text = normalize_content_text(raw_text)
        pages.append(
            ExtractedPage(
                page_num=page_num,
                width=max(0.0, float(page.rect.width)),
                height=max(0.0, float(page.rect.height)),
                raw_text=raw_text,
                normalized_text=normalized_text,
                extraction_method=extraction_method,
                spans=spans,
                image_count=image_count,
                warnings=page_warnings,
                incomplete=trace_budget.incomplete,
                ocr_status=ocr_status,
                links=inspector.read_page(page),
            )
        )

    return ExtractedDocument(
        filename=safe_name,
        page_count=doc.page_count,
        pages=pages,
        warnings=doc_warnings,
        incomplete=any(page.incomplete for page in pages),
        interactive_content=sorted(inspector.flags),
        link_inspection_complete=inspector.complete,
    )


def extract_document(
    data: bytes,
    filename: str = DEFAULT_FILENAME,
    ocr_mode: OcrMode | str = OcrMode.AUTO,
    ocr_lang: str = DEFAULT_OCR_LANG,
    *,
    max_pages: int | None = None,
    max_ocr_pages: int | None = None,
    max_chars_per_page: int | None = None,
    max_total_chars: int | None = None,
    ocr_dpi: int = DEFAULT_OCR_DPI,
) -> ExtractedDocument:
    """Validate and extract text, span metadata, and optional OCR from PDF bytes."""
    safe_name = sanitize_filename(filename)
    mode = OcrMode(ocr_mode)
    validated_lang = validate_ocr_lang(ocr_lang)

    eff_max_pages = MAX_PAGES if max_pages is None else max_pages
    doc = open_pdf_safely(data, max_pages=eff_max_pages, filename=safe_name)
    try:
        return extract_from_open_document(
            doc,
            filename=safe_name,
            ocr_mode=mode,
            ocr_lang=validated_lang,
            max_ocr_pages=max_ocr_pages,
            max_chars_per_page=max_chars_per_page,
            max_total_chars=max_total_chars,
            ocr_dpi=ocr_dpi,
        )
    finally:
        doc.close()


__all__ = [
    "AUTO_OCR_MIN_CHARS",
    "DEFAULT_OCR_DPI",
    "DEFAULT_OCR_LANG",
    "OCR_TESSERACT_CONFIG",
    "OCR_TIMEOUT_SECONDS",
    "check_tesseract_availability",
    "extract_document",
    "extract_from_open_document",
    "normalize_content_text",
    "normalize_strict_text",
]
