"""Digital PDF text/span extraction with automatic Tesseract OCR fallback."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, replace
from functools import wraps
from hashlib import sha256
from itertools import groupby
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Any, Literal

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
HYBRID_IMAGE_MIN_WIDTH_PX: int = 200
HYBRID_IMAGE_MIN_HEIGHT_PX: int = 80
HYBRID_IMAGE_MIN_PT_WIDTH: float = 72.0
HYBRID_IMAGE_MIN_PT_HEIGHT: float = 24.0
HYBRID_OCR_MIN_MEANINGFUL_CHARS: int = 15
HYBRID_OCR_MIN_MEANINGFUL_WORDS: int = 3
HYBRID_MAX_REGIONS_PER_PAGE: int = 6
HYBRID_SCAN_PAGE_WORK_LIMIT: int = 200_000
HYBRID_SCAN_TASK_WORK_LIMIT: int = 1_000_000
TRACE_PAGE_WORK_LIMIT = 1_000_000
TRACE_TASK_WORK_LIMIT = 10_000_000
SPLICE_PAGE_WORK_LIMIT: int = 1_000_000
SPLICE_TASK_WORK_LIMIT: int = 10_000_000
INTERACTION_WORK_LIMIT = 1_000_000
MAX_SIGNATURE_WIDGET_AREA_RATIO = 0.25
MAX_SIGNATURE_WIDGET_WIDTH_RATIO = 0.80
MAX_SIGNATURE_WIDGET_HEIGHT_RATIO = 0.35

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
    "XFA": "XFA forms",
    "JS": "JavaScript",
    "JavaScript": "JavaScript",
    "EmbeddedFiles": "Embedded files",
    "EF": "Embedded files",
    "AF": "Associated files",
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
_SAFE_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_ALNUM_WORD_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)

_TRACE_BUCKET_PT: float = 20.0
_TRACE_MAX_BUCKETS_PER_ENTRY: int = 200
_TRACE_TOLERANCE_PT: float = 2.0

_INVISIBLE_FORMAT_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\u00ad]"
)
_NBSP_RE = re.compile(r"[\u00a0\u2007\u202f]")
_WHITESPACE_RE = re.compile(r"\s+")

_DEFAULT_TESSERACT_CMD: str = "tesseract"
_ORIGINAL_GET_LANGUAGES = pytesseract.get_languages
_ORIGINAL_SHUTIL_WHICH = shutil.which
_SUBPROCESS_ARGS_PATCHED: bool = False
_TESSERACT_LIST_LANGS_TIMEOUT_SECONDS: int = 10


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


def _is_trusted_windows_tesseract_cmd(cmd: str | None) -> bool:
    """Return True only when cmd is a non-empty absolute executable path (never bare/relative)."""
    if not cmd or not str(cmd).strip():
        return False
    raw = str(cmd)
    if raw.strip().casefold() in {"tesseract", "tesseract.exe"}:
        return False
    if os.name == "nt":
        return Path(raw).is_absolute()
    return Path(raw).is_absolute() or PureWindowsPath(raw).is_absolute()


def _which_on_windows_path(cmd: str) -> str | None:
    """Resolve an executable strictly from absolute PATH directories, never CWD."""
    raw_path = os.environ.get("PATH", "")
    if not raw_path:
        return None

    seen: set[str] = set()
    for raw_entry in raw_path.split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry or entry in {".", ".."}:
            continue
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            continue
        norm_entry = os.path.normcase(str(entry_path))
        if norm_entry in seen:
            continue
        seen.add(norm_entry)

        exe_candidate = entry_path / f"{cmd}.exe"
        if exe_candidate.is_file():
            return str(exe_candidate)

        # Providing a non-empty directory prefix ensures shutil.which never prepends CWD.
        resolved = shutil.which(os.path.join(str(entry_path), cmd))
        if resolved:
            return resolved
    return None


def _resolve_program_files_dirs(program_files_dirs: Sequence[Path] | None) -> list[Path]:
    """Return deduplicated trusted Program Files roots for Windows Tesseract lookup."""
    if program_files_dirs is not None:
        return [Path(directory) for directory in program_files_dirs]

    roots: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path) -> None:
        if not candidate.is_absolute():
            return
        normalized = os.path.normcase(str(candidate))
        if normalized not in seen:
            seen.add(normalized)
            roots.append(candidate)

    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        raw_value = os.environ.get(env_key, "").strip()
        if raw_value:
            _add(Path(raw_value))

    if os.name == "nt":
        _add(Path(r"C:\Program Files"))
        _add(Path(r"C:\Program Files (x86)"))

    return roots


def _resolve_tesseract_paths_with_origin(
    *,
    app_dir: Path | None = None,
    meipass_dir: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    program_files_dirs: Sequence[Path] | None = None,
    platform: str | None = None,
) -> tuple[str | None, Path | None, bool]:
    """Resolve Tesseract executable, optional tessdata directory, and bundled origin flag."""
    target_platform = sys.platform if platform is None else platform
    effective_which = shutil.which if which_fn is None else which_fn

    if target_platform != "win32":
        return effective_which(_DEFAULT_TESSERACT_CMD), None, False

    bundled_roots: list[Path] = []
    effective_app_dir = (
        Path(app_dir)
        if app_dir is not None
        else (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False) and sys.executable
            else None
        )
    )
    if effective_app_dir is not None:
        bundled_roots.append(effective_app_dir)

    raw_meipass = getattr(sys, "_MEIPASS", None)
    effective_meipass_dir = (
        Path(meipass_dir)
        if meipass_dir is not None
        else (Path(raw_meipass) if raw_meipass else None)
    )
    if effective_meipass_dir is not None and effective_meipass_dir not in bundled_roots:
        bundled_roots.append(effective_meipass_dir)

    # Priority 1 & 2: bundled side-by-side (<exe_dir>/tesseract) then PyInstaller <_MEIPASS>/tesseract.
    for root in bundled_roots:
        candidate = root / "tesseract" / "tesseract.exe"
        if candidate.is_file():
            tessdata_candidate = candidate.parent / "tessdata"
            tessdata_dir = tessdata_candidate if tessdata_candidate.is_dir() else None
            return str(candidate), tessdata_dir, True

    tessdata_prefix_unset = not os.environ.get("TESSDATA_PREFIX", "").strip()

    # Priority 3: standard Windows Program Files installations.
    for pf_root in _resolve_program_files_dirs(program_files_dirs):
        candidate = pf_root / "Tesseract-OCR" / "tesseract.exe"
        if candidate.is_file():
            tessdata_candidate = candidate.parent / "tessdata"
            tessdata_dir = (
                tessdata_candidate
                if (tessdata_prefix_unset and tessdata_candidate.is_dir())
                else None
            )
            return str(candidate), tessdata_dir, False

    # Priority 4: PATH lookup without implicit CWD binary search.
    if effective_which is _ORIGINAL_SHUTIL_WHICH:
        resolved = _which_on_windows_path(_DEFAULT_TESSERACT_CMD)
    else:
        resolved = effective_which(_DEFAULT_TESSERACT_CMD)

    if resolved and _is_trusted_windows_tesseract_cmd(resolved):
        candidate = Path(resolved)
        tessdata_candidate = candidate.parent / "tessdata"
        tessdata_dir = (
            tessdata_candidate
            if (tessdata_prefix_unset and tessdata_candidate.is_dir())
            else None
        )
        return str(resolved), tessdata_dir, False

    return None, None, False


def resolve_tesseract_paths(
    *,
    app_dir: Path | None = None,
    meipass_dir: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    program_files_dirs: Sequence[Path] | None = None,
    platform: str | None = None,
) -> tuple[str | None, Path | None]:
    """Resolve trusted Tesseract executable and optional tessdata directory (never CWD)."""
    executable, tessdata_dir, _ = _resolve_tesseract_paths_with_origin(
        app_dir=app_dir,
        meipass_dir=meipass_dir,
        which_fn=which_fn,
        program_files_dirs=program_files_dirs,
        platform=platform,
    )
    return executable, tessdata_dir


def _ensure_windows_windowless_subprocess_args() -> None:
    """Wrap pytesseract.pytesseract.subprocess_args once to add CREATE_NO_WINDOW on Windows."""
    global _SUBPROCESS_ARGS_PATCHED
    current = pytesseract.pytesseract.subprocess_args
    if getattr(current, "_pdf_checker_windowless", False):
        _SUBPROCESS_ARGS_PATCHED = True
        return

    @wraps(current)
    def _windowless_subprocess_args(include_stdout: bool = True) -> dict[str, Any]:
        kwargs = current(include_stdout=include_stdout)
        if sys.platform == "win32":
            create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if create_no_window:
                kwargs["creationflags"] = int(kwargs.get("creationflags", 0)) | create_no_window
        return kwargs

    setattr(_windowless_subprocess_args, "_pdf_checker_windowless", True)
    pytesseract.pytesseract.subprocess_args = _windowless_subprocess_args
    _SUBPROCESS_ARGS_PATCHED = True


def _apply_tessdata_prefix(tessdata_dir: Path | None, *, is_bundled: bool) -> None:
    """Apply TESSDATA_PREFIX, prioritizing bundled tessdata over stale host env vars."""
    if tessdata_dir is None:
        return
    if is_bundled or not os.environ.get("TESSDATA_PREFIX", "").strip():
        os.environ["TESSDATA_PREFIX"] = str(tessdata_dir)


def configure_tesseract_runtime(
    *,
    app_dir: Path | None = None,
    meipass_dir: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    program_files_dirs: Sequence[Path] | None = None,
    platform: str | None = None,
) -> tuple[str | None, Path | None]:
    """Configure pytesseract executable, TESSDATA_PREFIX, and windowless Windows execution."""
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        _ensure_windows_windowless_subprocess_args()

    current_cmd = pytesseract.pytesseract.tesseract_cmd
    resolved_exe, tessdata_dir, is_bundled = _resolve_tesseract_paths_with_origin(
        app_dir=app_dir,
        meipass_dir=meipass_dir,
        which_fn=which_fn,
        program_files_dirs=program_files_dirs,
        platform=target_platform,
    )

    if current_cmd != _DEFAULT_TESSERACT_CMD:
        if resolved_exe is not None and current_cmd == resolved_exe:
            _apply_tessdata_prefix(tessdata_dir, is_bundled=is_bundled)
            return resolved_exe, tessdata_dir
        if target_platform == "win32" and not _is_trusted_windows_tesseract_cmd(current_cmd):
            return None, None
        return current_cmd, None

    if target_platform == "win32":
        if resolved_exe is not None and _is_trusted_windows_tesseract_cmd(resolved_exe):
            pytesseract.pytesseract.tesseract_cmd = resolved_exe
            _apply_tessdata_prefix(tessdata_dir, is_bundled=is_bundled)
            return resolved_exe, tessdata_dir
        return None, None

    return resolved_exe, tessdata_dir


def check_tesseract_availability() -> tuple[bool, list[str]]:
    """Safely check local Tesseract availability and installed OCR language packs."""
    resolved_exe, _ = configure_tesseract_runtime()

    if (
        sys.platform == "win32"
        and pytesseract.get_languages is _ORIGINAL_GET_LANGUAGES
        and pytesseract.pytesseract.get_languages is _ORIGINAL_GET_LANGUAGES
    ):
        cmd = pytesseract.pytesseract.tesseract_cmd
        if resolved_exe is None or not _is_trusted_windows_tesseract_cmd(cmd):
            return False, []
        try:
            result = subprocess.run(
                [cmd, "--list-langs"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_TESSERACT_LIST_LANGS_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return False, []

        if result.returncode not in (0, 1):
            return False, []

        languages: list[str] = []
        if result.stdout:
            for line in result.stdout.splitlines():
                lang = line.strip()
                if pytesseract.pytesseract.LANG_PATTERN.match(lang):
                    languages.append(lang)
        cleaned = sorted({lang for lang in languages if lang})
        return True, cleaned

    get_languages_fn = (
        pytesseract.get_languages
        if pytesseract.get_languages is not _ORIGINAL_GET_LANGUAGES
        else pytesseract.pytesseract.get_languages
    )
    try:
        languages = get_languages_fn(config="")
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


@dataclass(slots=True)
class _SpanFragment:
    """Raw span slice used to re-merge split diacritics and order table/column lines."""

    text: str
    bbox: tuple[float, float, float, float]
    origin_y: float
    size: float
    font: str
    line_id: int
    chars: Sequence[dict[str, Any]] = ()


@dataclass(slots=True)
class _ExtractedLine:
    """Line assembled from PyMuPDF text dict with spatial metadata for layout ordering."""

    text: str
    bbox: tuple[float, float, float, float]
    origin_y: float
    size: float
    fragments: list[_SpanFragment]
    order_index: int


_VIETNAMESE_CODA_TOKENS = frozenset({"c", "ch", "m", "n", "ng", "nh", "p", "t"})
_CLOSING_PUNCT = frozenset(",.;:!?)]}")


def _should_replace_space_with_fragment(host_text: str, space_idx: int) -> bool:
    """Return True if space_idx is an intra-word placeholder space rather than an inter-word space."""
    if space_idx + 1 >= len(host_text):
        return True
    next_ch = host_text[space_idx + 1]
    if next_ch in _CLOSING_PUNCT:
        return True
    next_tok = host_text[space_idx + 1 :].split(" ", 1)[0].rstrip(",.;:!?)]}")
    return next_tok.lower() in _VIETNAMESE_CODA_TOKENS


def _is_vietnamese_fragment_span(frag: _SpanFragment) -> bool:
    """Return True for short (1-4 char) fallback/diacritic spans typical of PDF24/Excel splits."""
    stripped = frag.text.strip()
    if not stripped or len(stripped) > 4:
        return False
    return any(
        ord(ch) > 127 and (ch.isalpha() or unicodedata.category(ch).startswith("M"))
        for ch in stripped
    )


def _merge_horizontal_run_fragments(run: list[_SpanFragment]) -> str:
    """Re-assemble fragments on the same baseline into natural text, healing split diacritics."""
    if not run:
        return ""

    # Step 1: Drop whitespace-only placeholder spans covered by an overlapping Vietnamese fragment.
    vn_frags = [frag for frag in run if _is_vietnamese_fragment_span(frag)]
    filtered: list[_SpanFragment] = []
    for frag in run:
        if not frag.text.strip():
            fx0, _, fx1, _ = frag.bbox
            fwidth = max(fx1 - fx0, 1e-6)
            covered = any(
                (min(fx1, v.bbox[2]) - max(fx0, v.bbox[0])) >= 0.45 * min(fwidth, max(v.bbox[2] - v.bbox[0], 1e-6))
                for v in vn_frags
                if v is not frag and v.bbox[0] < fx1 - 0.05 and fx0 < v.bbox[2] - 0.05
            )
            if covered:
                continue
        filtered.append(frag)

    if not filtered:
        return "".join(frag.text for frag in run)

    # Step 2: Embed short Vietnamese fragments that sit strictly inside a wider host span
    # (PyMuPDF often folds the placeholder space into the surrounding host span).
    absorbed_ids: set[int] = set()
    host_replacements: dict[int, list[tuple[int, str, bool]]] = {}

    for frag_idx, frag in enumerate(filtered):
        if not _is_vietnamese_fragment_span(frag):
            continue
        fx0, _, fx1, _ = frag.bbox
        fcx = (fx0 + fx1) * 0.5
        best_host_idx: int | None = None
        best_host_width = float("inf")
        for host_idx, host in enumerate(filtered):
            if host_idx == frag_idx or host_idx in absorbed_ids:
                continue
            if len(host.text) < 3 or not host.text.strip():
                continue
            hx0, _, hx1, _ = host.bbox
            if hx0 + 0.5 < fcx < hx1 - 0.5 and fx0 >= hx0 - 0.5 and fx1 <= hx1 + 0.5:
                hwidth = hx1 - hx0
                if hwidth < best_host_width:
                    best_host_width = hwidth
                    best_host_idx = host_idx

        if best_host_idx is None:
            continue

        host = filtered[best_host_idx]
        hx0, _, hx1, _ = host.bbox
        hwidth = max(hx1 - hx0, 1e-6)
        frac = (fcx - hx0) / hwidth
        text_len = len(host.text)
        space_indices = [i for i, ch in enumerate(host.text) if ch == " "]
        used_positions = {pos for pos, _, _ in host_replacements.get(best_host_idx, ())}

        best_space_idx: int | None = None
        best_dist = float("inf")
        for sp_idx in space_indices:
            if sp_idx in used_positions:
                continue
            dist = abs((sp_idx + 0.5) / text_len - frac)
            if dist < best_dist:
                best_dist = dist
                best_space_idx = sp_idx

        tol = max(2.5 / text_len, 0.14)
        if best_space_idx is not None and best_dist <= tol:
            replace_space = _should_replace_space_with_fragment(host.text, best_space_idx)
            host_replacements.setdefault(best_host_idx, []).append(
                (best_space_idx, frag.text, replace_space)
            )
            absorbed_ids.add(frag_idx)
        elif all(unicodedata.category(ch).startswith("M") for ch in frag.text):
            insert_pos = max(1, min(text_len, int(round(frac * text_len))))
            host_replacements.setdefault(best_host_idx, []).append((insert_pos, frag.text, False))
            absorbed_ids.add(frag_idx)

    assembled: list[tuple[float, float, int, str]] = []
    for idx, frag in enumerate(filtered):
        if idx in absorbed_ids:
            continue
        text = frag.text
        repls = host_replacements.get(idx)
        if repls:
            chars = list(text)
            for pos, insertion, replace_char in sorted(repls, key=lambda item: item[0], reverse=True):
                if replace_char and 0 <= pos < len(chars):
                    chars[pos] = insertion
                else:
                    chars.insert(pos, insertion)
            text = "".join(chars)
        assembled.append((frag.bbox[0], frag.bbox[2], idx, text))

    assembled.sort(key=lambda item: (item[0], item[1], item[2]))
    return "".join(item[3] for item in assembled)


def _remerge_split_vietnamese_lines(lines: list[_ExtractedLine]) -> list[_ExtractedLine]:
    """Heal Excel/PDF24 lines where fallback-font Vietnamese glyphs were split onto separate lines."""
    if len(lines) < 2:
        return lines

    # Fast path: only run if the page actually has short Vietnamese diacritic/fallback spans.
    has_candidate = any(
        _is_vietnamese_fragment_span(frag)
        for line in lines
        for frag in line.fragments
    )
    if not has_candidate:
        return lines

    # Cluster lines that share essentially the exact same baseline (origin_y).
    sorted_indices = sorted(range(len(lines)), key=lambda idx: (lines[idx].origin_y, lines[idx].bbox[0], idx))
    clusters: list[list[int]] = []
    for idx in sorted_indices:
        line = lines[idx]
        if not clusters:
            clusters.append([idx])
            continue
        anchor = lines[clusters[-1][0]]
        tol = max(1.2, 0.22 * min(anchor.size or 8.0, line.size or 8.0))
        if abs(line.origin_y - anchor.origin_y) <= tol:
            clusters[-1].append(idx)
        else:
            clusters.append([idx])

    rebuilt: list[_ExtractedLine] = []
    changed = False

    for cluster in clusters:
        if len(cluster) < 2:
            rebuilt.append(lines[cluster[0]])
            continue

        cluster_frags = [frag for idx in cluster for frag in lines[idx].fragments]
        if not any(_is_vietnamese_fragment_span(frag) for frag in cluster_frags):
            rebuilt.extend(lines[idx] for idx in sorted(cluster))
            continue

        # Sort spans left-to-right and partition into contiguous horizontal runs.
        cluster_frags.sort(key=lambda frag: (frag.bbox[0], frag.bbox[2], frag.line_id))
        runs: list[list[_SpanFragment]] = []
        run_max_x1 = 0.0
        for frag in cluster_frags:
            if not runs:
                runs.append([frag])
                run_max_x1 = frag.bbox[2]
                continue
            prev_frag = runs[-1][-1]
            min_size = max(min(frag.size, prev_frag.size), 4.0)
            same_size = abs(frag.size - prev_frag.size) <= max(0.6, 0.12 * min_size)
            max_gap = max(1.5, 0.28 * min_size)
            if same_size and (frag.bbox[0] - run_max_x1 <= max_gap):
                runs[-1].append(frag)
                run_max_x1 = max(run_max_x1, frag.bbox[2])
            else:
                runs.append([frag])
                run_max_x1 = frag.bbox[2]

        # Check whether any run actually combines spans from multiple lines with a Vietnamese fragment.
        cluster_needs_merge = any(
            len({frag.line_id for frag in run}) >= 2
            and any(_is_vietnamese_fragment_span(frag) for frag in run)
            for run in runs
        )
        if not cluster_needs_merge:
            rebuilt.extend(lines[idx] for idx in sorted(cluster))
            continue

        changed = True
        min_order = min(lines[idx].order_index for idx in cluster)
        for run_offset, run in enumerate(runs):
            merged_text = _merge_horizontal_run_fragments(run)
            rx0 = min(frag.bbox[0] for frag in run)
            ry0 = min(frag.bbox[1] for frag in run)
            rx1 = max(frag.bbox[2] for frag in run)
            ry1 = max(frag.bbox[3] for frag in run)
            avg_origin_y = sum(frag.origin_y for frag in run) / len(run)
            max_size = max((frag.size for frag in run), default=0.0)
            rebuilt.append(
                _ExtractedLine(
                    text=merged_text,
                    bbox=(rx0, ry0, rx1, ry1),
                    origin_y=avg_origin_y,
                    size=max_size,
                    fragments=run,
                    order_index=min_order + run_offset,
                )
            )

    if not changed:
        return lines

    rebuilt.sort(key=lambda item: (item.order_index, round(item.origin_y, 1), item.bbox[0]))
    for new_idx, line in enumerate(rebuilt):
        line.order_index = new_idx
    return rebuilt


_LEADER_CHARS: frozenset[str] = frozenset("._…-–—")


def _is_leader_fragment_text(text: str) -> bool:
    """Return True if text consists solely of repeated leader chars (>= 3) and whitespace."""
    if not text:
        return False
    leader_count = 0
    for ch in text:
        if ch in _LEADER_CHARS:
            leader_count += 1
        elif ch.isspace():
            continue
        else:
            return False
    return leader_count >= 3


def _has_leader_boundary(left_text: str, right_text: str) -> bool:
    """Return True if either side is a leader fragment or ends/starts with a >= 3 leader run."""
    if _is_leader_fragment_text(left_text) or _is_leader_fragment_text(right_text):
        return True
    trailing = 0
    seen_non_ws = False
    for ch in reversed(left_text):
        if not seen_non_ws and ch.isspace():
            continue
        seen_non_ws = True
        if ch in _LEADER_CHARS:
            trailing += 1
            if trailing >= 3:
                return True
        else:
            break
    leading = 0
    seen_non_ws = False
    for ch in right_text:
        if not seen_non_ws and ch.isspace():
            continue
        seen_non_ws = True
        if ch in _LEADER_CHARS:
            leading += 1
            if leading >= 3:
                return True
        else:
            break
    return False


_PATCH_EDGE_TOLERANCE = 0.05  # Points of rounding drift / sidebearing overlap between adjacent glyphs.
_TableCell = tuple[int, int, tuple[float, float, float, float]]


@dataclass(slots=True)
class _IndexedChars:
    """Precomputed x-bounds and non-whitespace prefix sums for O(log N) span splitting."""

    chars: Sequence[dict[str, Any]]
    x0s: list[float]
    x1s: list[float]
    non_ws_prefix: list[int]
    is_monotonic: bool


@dataclass(slots=True)
class _HostPiece:
    """Lightweight fragment slice inside a host line during batch patch splicing."""

    frag: _SpanFragment
    fx0: float
    fx1: float
    has_text: bool
    indexed: _IndexedChars | None = None
    start: int = 0
    end: int = 0


def _build_indexed_chars(chars: Sequence[dict[str, Any]]) -> _IndexedChars:
    """Build x-bound arrays and non-whitespace prefix sums in a single O(N) pass."""
    x0s: list[float] = []
    x1s: list[float] = []
    non_ws_prefix: list[int] = [0]
    is_monotonic = True
    prev_x0 = -math.inf
    prev_x1 = -math.inf
    non_ws_count = 0

    for char in chars:
        bbox = char["bbox"]
        cx0 = bbox[0]
        cx1 = bbox[2]
        if not (math.isfinite(cx0) and math.isfinite(cx1)) or cx0 < prev_x0 or cx1 < prev_x1:
            is_monotonic = False
        prev_x0 = cx0
        prev_x1 = cx1
        x0s.append(cx0)
        x1s.append(cx1)
        if not char["c"].isspace():
            non_ws_count += 1
        non_ws_prefix.append(non_ws_count)

    return _IndexedChars(
        chars=chars,
        x0s=x0s,
        x1s=x1s,
        non_ws_prefix=non_ws_prefix,
        is_monotonic=is_monotonic,
    )


def _make_host_piece(frag: _SpanFragment) -> _HostPiece:
    if frag.chars:
        indexed = _build_indexed_chars(frag.chars)
        return _HostPiece(
            frag=frag,
            fx0=frag.bbox[0],
            fx1=frag.bbox[2],
            has_text=indexed.non_ws_prefix[-1] > 0,
            indexed=indexed,
            start=0,
            end=len(frag.chars),
        )
    return _HostPiece(
        frag=frag,
        fx0=frag.bbox[0],
        fx1=frag.bbox[2],
        has_text=bool(frag.text.strip()),
    )


def _materialize_piece(piece: _HostPiece) -> _SpanFragment:
    indexed = piece.indexed
    if indexed is None or (piece.start == 0 and piece.end == len(indexed.chars)):
        return piece.frag
    chars = indexed.chars[piece.start : piece.end]
    _, fy0, _, fy1 = piece.frag.bbox
    fx0 = indexed.x0s[piece.start] if indexed.is_monotonic else min(char["bbox"][0] for char in chars)
    fx1 = indexed.x1s[piece.end - 1] if indexed.is_monotonic else max(char["bbox"][2] for char in chars)
    return replace(
        piece.frag,
        text="".join(char["c"] for char in chars),
        bbox=(fx0, fy0, fx1, fy1),
        chars=chars,
    )


def _anchor_cell(
    frag: _SpanFragment,
    *,
    from_end: bool,
    cells: Sequence[_TableCell],
) -> tuple[int, int]:
    """Return the table cell containing the glyph edge of frag nearest the patch."""
    if frag.chars:
        iterable = reversed(frag.chars) if from_end else frag.chars
        for char in iterable:
            if not char["c"].isspace():
                cx = (char["bbox"][0] + char["bbox"][2]) * 0.5
                cy = (char["bbox"][1] + char["bbox"][3]) * 0.5
                return _find_best_table_cell(cx, cy, cells)
    cx = max(frag.bbox[0], frag.bbox[2] - 0.5) if from_end else min(frag.bbox[2], frag.bbox[0] + 0.5)
    cy = (frag.bbox[1] + frag.bbox[3]) * 0.5
    return _find_best_table_cell(cx, cy, cells)


def _anchor_cell_piece(
    piece: _HostPiece,
    *,
    from_end: bool,
    cells: Sequence[_TableCell],
) -> tuple[int, int]:
    """Return the table cell containing the glyph edge of piece nearest the patch."""
    indexed = piece.indexed
    if indexed is not None and piece.start < piece.end:
        prefix = indexed.non_ws_prefix
        start, end = piece.start, piece.end
        if prefix[end] > prefix[start]:
            target = prefix[end] if from_end else prefix[start] + 1
            idx = bisect_left(prefix, target, start + 1, end + 1) - 1
            char = indexed.chars[idx]
            cx = (char["bbox"][0] + char["bbox"][2]) * 0.5
            cy = (char["bbox"][1] + char["bbox"][3]) * 0.5
            return _find_best_table_cell(cx, cy, cells)
    elif piece.frag.chars:
        return _anchor_cell(piece.frag, from_end=from_end, cells=cells)

    frag = piece.frag
    cx = max(piece.fx0, piece.fx1 - 0.5) if from_end else min(piece.fx1, piece.fx0 + 0.5)
    cy = (frag.bbox[1] + frag.bbox[3]) * 0.5
    return _find_best_table_cell(cx, cy, cells)


def _span_pieces_at_patch(frag: _SpanFragment, x0: float, x1: float) -> Iterator[_SpanFragment]:
    """Expose glyph advances when MuPDF folds the redacted gap into a larger span."""
    fx0, fy0, fx1, fy1 = frag.bbox
    if not frag.chars or not frag.text.strip() or fx1 <= x0 or fx0 >= x1:
        yield frag
        return

    chars = frag.chars
    left_bound = x0 + _PATCH_EDGE_TOLERANCE
    right_bound = x1 - _PATCH_EDGE_TOLERANCE

    is_monotonic = True
    prev_x0 = -math.inf
    prev_x1 = -math.inf
    for char in chars:
        bbox = char["bbox"]
        cx0, cx1 = bbox[0], bbox[2]
        if not (math.isfinite(cx0) and math.isfinite(cx1)) or cx0 < prev_x0 or cx1 < prev_x1:
            is_monotonic = False
            break
        prev_x0, prev_x1 = cx0, cx1

    if is_monotonic:
        mid_left = bisect_right(chars, left_bound, key=lambda char: char["bbox"][2])
        mid_right = bisect_left(chars, right_bound, lo=mid_left, key=lambda char: char["bbox"][0])
        for s, e in ((0, mid_left), (mid_left, mid_right), (mid_right, len(chars))):
            if e <= s:
                continue
            sub = chars[s:e]
            yield replace(
                frag,
                text="".join(char["c"] for char in sub),
                bbox=(sub[0]["bbox"][0], fy0, sub[-1]["bbox"][2], fy1),
                chars=sub,
            )
        return

    def side(char: dict[str, Any]) -> int:
        if char["bbox"][2] <= left_bound:
            return -1
        if char["bbox"][0] >= right_bound:
            return 1
        return 0

    for _, group in groupby(chars, side):
        group_chars = list(group)
        yield replace(
            frag,
            text="".join(char["c"] for char in group_chars),
            bbox=(min(char["bbox"][0] for char in group_chars), fy0, max(char["bbox"][2] for char in group_chars), fy1),
            chars=group_chars,
        )


def _split_piece_at_patch(
    piece: _HostPiece,
    x0: float,
    x1: float,
    budget: WorkBudget,
) -> list[_HostPiece] | None:
    """Split a host piece around [x0, x1] using bisect on monotonic char bounds."""
    indexed = piece.indexed
    if indexed is None or not piece.has_text or piece.fx1 <= x0 or piece.fx0 >= x1 or piece.start >= piece.end:
        return [piece]

    start, end = piece.start, piece.end
    left_bound = x0 + _PATCH_EDGE_TOLERANCE
    right_bound = x1 - _PATCH_EDGE_TOLERANCE

    if indexed.is_monotonic:
        x0s = indexed.x0s
        x1s = indexed.x1s
        prefix = indexed.non_ws_prefix
        mid_left = bisect_right(x1s, left_bound, start, end)
        mid_right = bisect_left(x0s, right_bound, mid_left, end)

        if (mid_left == start and mid_right == end) or mid_left == end or mid_right == start:
            return [piece]

        pieces: list[_HostPiece] = []
        for s, e in ((start, mid_left), (mid_left, mid_right), (mid_right, end)):
            if e <= s:
                continue
            pieces.append(
                _HostPiece(
                    frag=piece.frag,
                    fx0=x0s[s],
                    fx1=x1s[e - 1],
                    has_text=(prefix[e] - prefix[s]) > 0,
                    indexed=indexed,
                    start=s,
                    end=e,
                )
            )
        return pieces

    if not budget.consume(end - start):
        return None
    x0s = indexed.x0s
    x1s = indexed.x1s
    prefix = indexed.non_ws_prefix

    def _side(idx: int) -> int:
        if x1s[idx] <= left_bound:
            return -1
        if x0s[idx] >= right_bound:
            return 1
        return 0

    pieces = []
    for _, group in groupby(range(start, end), _side):
        idxs = list(group)
        s = idxs[0]
        e = idxs[-1] + 1
        pieces.append(
            _HostPiece(
                frag=piece.frag,
                fx0=min(x0s[i] for i in range(s, e)),
                fx1=max(x1s[i] for i in range(s, e)),
                has_text=(prefix[e] - prefix[s]) > 0,
                indexed=indexed,
                start=s,
                end=e,
            )
        )
    return pieces


def _can_splice_pair_geometry(host: _ExtractedLine, patch: _ExtractedLine) -> bool:
    min_size = min(host.size, patch.size)
    return (
        max(host.size, patch.size) <= 1.8 * min_size
        and abs(host.origin_y - patch.origin_y) <= max(1.5, 0.22 * min_size)
        and bool(host.fragments)
        and bool(patch.fragments)
    )


class _HostSpliceState:
    """Incremental splice state for a single host line across left-to-right candidate patches."""

    def __init__(self, host: _ExtractedLine, budget: WorkBudget) -> None:
        self.host = host
        self.budget = budget
        self.valid = False
        self.modified = False
        self.hy0 = host.bbox[1]
        self.hy1 = host.bbox[3]
        self.settled: list[_HostPiece] = []
        self.settled_left_edge = host.bbox[0]
        self.settled_left_piece: _HostPiece | None = None
        self.window: list[_HostPiece] = []
        self.pending: list[_HostPiece] = []
        self.pending_idx = 0
        self.non_ws_idx = 0

        if not host.fragments:
            return
        total_chars = sum(len(frag.chars) for frag in host.fragments)
        if not budget.consume(1 + len(host.fragments) + total_chars):
            return
        # The Vietnamese fallback pass can reconstruct text that differs from its source spans.
        if "".join(frag.text for frag in host.fragments) != host.text:
            return

        pieces = [_make_host_piece(frag) for frag in host.fragments]
        pieces.sort(key=lambda piece: (piece.fx0, piece.fx1))
        self.pending = pieces
        self._advance_non_ws_idx()
        self.valid = True

    def _advance_non_ws_idx(self) -> None:
        if self.non_ws_idx < self.pending_idx:
            self.non_ws_idx = self.pending_idx
        n = len(self.pending)
        while self.non_ws_idx < n and not self.pending[self.non_ws_idx].has_text:
            self.non_ws_idx += 1

    def try_splice(
        self,
        patch: _ExtractedLine,
        cells: Sequence[_TableCell] | None,
    ) -> bool:
        if not self.valid or self.budget.incomplete:
            return False
        if not _can_splice_pair_geometry(self.host, patch):
            return False

        patch_chars = sum(len(frag.chars) for frag in patch.fragments)
        if not self.budget.consume(1 + len(patch.fragments) + patch_chars):
            return False
        if "".join(frag.text for frag in patch.fragments) != patch.text:
            return False

        host = self.host
        min_size = min(host.size, patch.size)
        x0, y0, x1, y1 = patch.bbox

        n_pending = len(self.pending)
        while self.pending_idx < n_pending and self.pending[self.pending_idx].fx0 < x1:
            self.window.append(self.pending[self.pending_idx])
            self.pending_idx += 1
        self._advance_non_ws_idx()

        if self.window:
            remaining_window: list[_HostPiece] = []
            for piece in self.window:
                if piece.fx1 < x0 and piece.fx0 < x0:
                    self.settled.append(piece)
                    if piece.has_text and piece.fx1 >= self.settled_left_edge:
                        self.settled_left_edge = piece.fx1
                        self.settled_left_piece = piece
                else:
                    remaining_window.append(piece)
            self.window = remaining_window

        if not self.budget.consume(max(1, len(self.window))):
            return False

        new_window: list[_HostPiece] = []
        left_edge = self.settled_left_edge
        right_edge = host.bbox[2]
        left_piece: _HostPiece | None = self.settled_left_piece
        right_piece: _HostPiece | None = None

        for orig_piece in self.window:
            split_pieces = _split_piece_at_patch(orig_piece, x0, x1, self.budget)
            if split_pieces is None:
                return False
            for piece in split_pieces:
                fx0, fx1 = piece.fx0, piece.fx1
                overlap = min(x1, fx1) - max(x0, fx0)
                if piece.has_text:
                    if overlap > _PATCH_EDGE_TOLERANCE:
                        return False
                    if fx0 < x0:
                        if fx1 >= left_edge:
                            left_edge = fx1
                            left_piece = piece
                    else:
                        if fx0 <= right_edge:
                            right_edge = fx0
                            right_piece = piece
                elif overlap > 0.0 and overlap >= 0.5 * (fx1 - fx0):
                    continue
                new_window.append(piece)

        if self.non_ws_idx < n_pending:
            cand = self.pending[self.non_ws_idx]
            if cand.fx0 <= right_edge:
                right_edge = cand.fx0
                right_piece = cand
                k = self.non_ws_idx + 1
                while k < n_pending and self.pending[k].fx0 == right_edge:
                    if self.pending[k].has_text:
                        right_piece = self.pending[k]
                    k += 1

        # A gap as wide as a column gutter is not a missing glyph slot.
        if right_edge - left_edge >= max(24.0, 2.0 * min_size):
            return False

        if cells is not None:
            patch_cell = _find_best_table_cell((x0 + x1) * 0.5, (y0 + y1) * 0.5, cells)
            if left_piece is not None and _anchor_cell_piece(left_piece, from_end=True, cells=cells) != patch_cell:
                return False
            if right_piece is not None and _anchor_cell_piece(right_piece, from_end=False, cells=cells) != patch_cell:
                return False

        for patch_frag in patch.fragments:
            new_window.append(_make_host_piece(patch_frag))
        new_window.sort(key=lambda piece: (piece.fx0, piece.fx1))
        self.window = new_window
        if y0 < self.hy0:
            self.hy0 = y0
        if y1 > self.hy1:
            self.hy1 = y1
        self.modified = True
        return True

    def finalize(self) -> _ExtractedLine:
        if not self.modified:
            return self.host
        all_pieces = [*self.settled, *self.window, *self.pending[self.pending_idx :]]
        fragments = [_materialize_piece(piece) for piece in all_pieces]
        fragments.sort(key=lambda frag: (frag.bbox[0], frag.bbox[2]))
        hx0, _, hx1, _ = self.host.bbox
        return replace(
            self.host,
            text="".join(frag.text for frag in fragments),
            bbox=(hx0, self.hy0, hx1, self.hy1),
            fragments=fragments,
        )


def _splice_line_patch(
    host: _ExtractedLine,
    patch: _ExtractedLine,
    *,
    cells: Sequence[_TableCell] | None = None,
) -> _ExtractedLine | None:
    if (
        not _can_splice_pair_geometry(host, patch)
        # The Vietnamese fallback pass can reconstruct text that differs from its source spans.
        or any("".join(frag.text for frag in line.fragments) != line.text for line in (host, patch))
    ):
        return None

    x0, y0, x1, y1 = patch.bbox
    min_size = min(host.size, patch.size)
    fragments: list[_SpanFragment] = []
    left_edge, right_edge = host.bbox[0], host.bbox[2]
    left_frag: _SpanFragment | None = None
    right_frag: _SpanFragment | None = None
    for frag in (piece for frag in host.fragments for piece in _span_pieces_at_patch(frag, x0, x1)):
        fx0, _, fx1, _ = frag.bbox
        overlap = min(x1, fx1) - max(x0, fx0)
        if frag.text.strip():
            if overlap > _PATCH_EDGE_TOLERANCE:
                return None
            if fx0 < x0:
                if fx1 >= left_edge:
                    left_edge = fx1
                    left_frag = frag
            else:
                if fx0 <= right_edge:
                    right_edge = fx0
                    right_frag = frag
        elif overlap > 0.0 and overlap >= 0.5 * (fx1 - fx0):
            continue
        fragments.append(frag)

    # A gap as wide as a column gutter is not a missing glyph slot.
    if right_edge - left_edge >= max(24.0, 2.0 * min_size):
        return None
    if cells is not None:
        patch_cell = _find_best_table_cell((x0 + x1) * 0.5, (y0 + y1) * 0.5, cells)
        if left_frag is not None and _anchor_cell(left_frag, from_end=True, cells=cells) != patch_cell:
            return None
        if right_frag is not None and _anchor_cell(right_frag, from_end=False, cells=cells) != patch_cell:
            return None
    fragments.extend(patch.fragments)
    fragments.sort(key=lambda frag: (frag.bbox[0], frag.bbox[2]))
    hx0, hy0, hx1, hy1 = host.bbox
    return replace(
        host,
        text="".join(frag.text for frag in fragments),
        bbox=(hx0, min(hy0, y0), hx1, max(hy1, y1)),
        fragments=fragments,
    )


def _splice_cluster_patches_with_map(
    cluster: list[_ExtractedLine],
    two_column_ids: set[int],
    *,
    cells: Sequence[_TableCell] | None = None,
    budget: WorkBudget | None = None,
) -> tuple[list[_ExtractedLine], dict[int, _ExtractedLine], set[int]]:
    ordered = sorted(cluster, key=lambda item: (item.bbox[0], -item.bbox[2], item.order_index))
    work_budget = budget if budget is not None else WorkBudget(SPLICE_PAGE_WORK_LIMIT)
    if len(ordered) < 2 or work_budget.incomplete or not work_budget.consume(len(ordered)):
        return ordered, {}, set()

    rebuilt: list[_ExtractedLine] = []
    rebuilt_orig_ids: list[int] = []
    replacements: dict[int, _ExtractedLine] = {}
    consumed: set[int] = set()
    host_idx = 0
    host_state: _HostSpliceState | None = None

    def _flush_host() -> None:
        nonlocal host_state
        if host_state is not None and host_state.modified:
            finalized = host_state.finalize()
            rebuilt[host_idx] = finalized
            replacements[rebuilt_orig_ids[host_idx]] = finalized
        host_state = None

    # A left-to-right sweep keeps the host that extends farthest to the right.
    for line in ordered:
        x0, _, x1, _ = line.bbox
        width = x1 - x0
        if rebuilt and not work_budget.incomplete:
            host = rebuilt[host_idx]
            if (
                0.0 < width < host.bbox[2] - host.bbox[0]
                and x1 <= host.bbox[2]
                and (len(line.text.strip()) <= 4 or width <= 1.5 * line.size)
                and id(line) not in two_column_ids
                and _can_splice_pair_geometry(host, line)
            ):
                if not work_budget.consume(1):
                    _flush_host()
                else:
                    if host_state is None:
                        host_state = _HostSpliceState(host, work_budget)
                    if host_state.try_splice(line, cells):
                        consumed.add(id(line))
                        continue
        if not rebuilt or x1 > rebuilt[host_idx].bbox[2]:
            _flush_host()
            host_idx = len(rebuilt)
        rebuilt.append(line)
        rebuilt_orig_ids.append(id(line))

    _flush_host()
    return rebuilt, replacements, consumed


def _splice_cluster_patches(
    cluster: list[_ExtractedLine],
    two_column_ids: set[int],
    *,
    budget: WorkBudget | None = None,
) -> list[_ExtractedLine]:
    rebuilt, _, _ = _splice_cluster_patches_with_map(cluster, two_column_ids, budget=budget)
    return rebuilt


def _is_baseline_merge_eligible(line: _ExtractedLine, page_width: float, page_height: float) -> bool:
    return (
        bool(line.text.strip())
        and all(math.isfinite(c) for c in line.bbox)
        and math.isfinite(line.origin_y)
        and (page_width <= 0.0 or (line.bbox[2] > 0.0 and line.bbox[0] < page_width))
        and (page_height <= 0.0 or (line.bbox[3] > 0.0 and line.bbox[1] < page_height))
        and line.size >= 4.0
    )


def _cluster_lines_by_baseline(lines: Sequence[_ExtractedLine]) -> list[list[_ExtractedLine]]:
    """Group eligible lines sharing the same horizontal baseline within font-size tolerance."""
    ordered = sorted(lines, key=lambda line: (line.origin_y, line.bbox[0], line.order_index))
    clusters: list[list[_ExtractedLine]] = []
    for line in ordered:
        if not clusters:
            clusters.append([line])
            continue
        anchor = clusters[-1][0]
        tol = max(1.5, 0.22 * min(anchor.size, line.size))
        if abs(line.origin_y - anchor.origin_y) <= tol:
            clusters[-1].append(line)
        else:
            clusters.append([line])
    return clusters


def _splice_table_cell_patches(
    cell_map: dict[tuple[int, int], list[_ExtractedLine]],
    cells: Sequence[_TableCell],
    page_width: float,
    page_height: float,
    *,
    budget: WorkBudget | None = None,
) -> None:
    """Splice same-baseline glyph patches into host lines when patch and flanking glyphs share a cell."""
    eligible = [
        line
        for cell_lines in cell_map.values()
        for line in cell_lines
        if _is_baseline_merge_eligible(line, page_width, page_height)
    ]
    if len(eligible) < 2:
        return

    work_budget = budget if budget is not None else WorkBudget(SPLICE_PAGE_WORK_LIMIT)
    if work_budget.incomplete:
        return

    replacements: dict[int, _ExtractedLine] = {}
    consumed: set[int] = set()
    for cluster in _cluster_lines_by_baseline(eligible):
        if len(cluster) < 2:
            continue
        if work_budget.incomplete:
            break
        _, cluster_replacements, cluster_consumed = _splice_cluster_patches_with_map(
            cluster, set(), cells=cells, budget=work_budget,
        )
        replacements.update(cluster_replacements)
        consumed.update(cluster_consumed)

    if not replacements and not consumed:
        return

    for cell_key in list(cell_map):
        updated = [
            replacements.get(id(line), line)
            for line in cell_map[cell_key]
            if id(line) not in consumed
        ]
        if updated:
            cell_map[cell_key] = updated
        else:
            del cell_map[cell_key]


def _merge_same_baseline_form_lines(
    lines: list[_ExtractedLine],
    page_width: float,
    page_height: float,
    *,
    budget: WorkBudget | None = None,
) -> list[_ExtractedLine]:
    """Re-merge same-baseline form line fragments (including dot/dash leaders) in L->R order."""
    if len(lines) < 2:
        return lines

    eligible_lines: list[_ExtractedLine] = []
    passthrough_lines: list[_ExtractedLine] = []

    for line in lines:
        if _is_baseline_merge_eligible(line, page_width, page_height):
            eligible_lines.append(line)
        else:
            passthrough_lines.append(line)

    if len(eligible_lines) < 2:
        return lines

    clusters = _cluster_lines_by_baseline(eligible_lines)

    rebuilt: list[_ExtractedLine] = list(passthrough_lines)
    changed = False
    two_column_ids = {
        id(line)
        for band in _line_layout_slices(lines, page_width)
        if _try_order_two_column_slice(band, page_width, page_height) is not None
        for line in band
    }
    splice_budget = budget if budget is not None else WorkBudget(SPLICE_PAGE_WORK_LIMIT)

    for cluster in clusters:
        if len(cluster) < 2:
            rebuilt.append(cluster[0])
            continue

        cluster_lines = _splice_cluster_patches(cluster, two_column_ids, budget=splice_budget)
        spliced = len(cluster_lines) < len(cluster)
        cluster_lines.sort(key=lambda item: (item.bbox[0], item.bbox[2], item.order_index))

        runs: list[list[_ExtractedLine]] = []
        run_max_x1 = 0.0
        for curr in cluster_lines:
            if not runs:
                runs.append([curr])
                run_max_x1 = curr.bbox[2]
                continue

            prev = runs[-1][-1]
            min_s = min(prev.size, curr.size)
            max_s = max(prev.size, curr.size)
            gap = curr.bbox[0] - run_max_x1

            can_merge = False
            if (
                min_s > 0.0
                and (max_s / min_s) <= 1.8
                and curr.bbox[2] > run_max_x1
                and gap >= -max(2.0, 0.25 * min_s)
            ):
                is_leader_edge = _has_leader_boundary(prev.text, curr.text)
                leader_max_gap = min(max(24.0, 2.0 * min_s), max(28.0, 0.045 * page_width))
                non_leader_max_gap = max(8.0, 0.7 * min_s)
                max_gap = leader_max_gap if is_leader_edge else non_leader_max_gap
                can_merge = gap <= max_gap
            if can_merge:
                runs[-1].append(curr)
                run_max_x1 = max(run_max_x1, curr.bbox[2])
            else:
                runs.append([curr])
                run_max_x1 = curr.bbox[2]

        if not spliced and not any(len(run) > 1 for run in runs):
            rebuilt.extend(sorted(cluster, key=lambda item: item.order_index))
            continue

        changed = True
        for run in runs:
            if len(run) == 1:
                rebuilt.append(run[0])
                continue

            parts: list[str] = [run[0].text]
            prev_seg = run[0]
            prev_max_x1 = run[0].bbox[2]
            for curr_seg in run[1:]:
                gap = curr_seg.bbox[0] - prev_max_x1
                min_s = min(prev_seg.size, curr_seg.size)
                left_text = prev_seg.text
                right_text = curr_seg.text
                has_edge_ws = (
                    (bool(left_text) and left_text[-1].isspace())
                    or (bool(right_text) and right_text[0].isspace())
                )
                if not has_edge_ws:
                    if _has_leader_boundary(left_text, right_text):
                        if gap >= max(5.0, 0.45 * min_s):
                            parts.append(" ")
                    elif gap >= max(1.8, 0.18 * min_s):
                        parts.append(" ")
                parts.append(right_text)
                prev_seg = curr_seg
                prev_max_x1 = max(prev_max_x1, curr_seg.bbox[2])

            merged_frags = [frag for item in run for frag in item.fragments]
            rx0 = min(item.bbox[0] for item in run)
            ry0 = min(item.bbox[1] for item in run)
            rx1 = max(item.bbox[2] for item in run)
            ry1 = max(item.bbox[3] for item in run)
            avg_origin_y = (
                sum(frag.origin_y for frag in merged_frags) / len(merged_frags)
                if merged_frags
                else sum(item.origin_y for item in run) / len(run)
            )
            max_size = max(item.size for item in run)
            # Anchor reading order on the line's leftmost segment: a single out-of-stream patch
            # (e.g. an edited word drawn first) must not pull the whole line above its neighbours.
            run_min_order = run[0].order_index
            rebuilt.append(
                _ExtractedLine(
                    text="".join(parts),
                    bbox=(rx0, ry0, rx1, ry1),
                    origin_y=avg_origin_y,
                    size=max_size,
                    fragments=merged_frags,
                    order_index=run_min_order,
                )
            )

    if not changed:
        return lines

    rebuilt.sort(key=lambda item: (item.order_index, round(item.origin_y, 1), item.bbox[0]))
    return rebuilt


def _extract_page_tables(
    page: pymupdf.Page,
) -> list[tuple[tuple[float, float, float, float], list[tuple[int, int, tuple[float, float, float, float]]]]]:
    """Detect bordered multi-cell tables without triggering PyMuPDF layout stdout notices."""
    try:
        drawings = page.get_drawings()
    except (RuntimeError, ValueError):
        return []
    if len(drawings) < 4:
        return []

    no_recommend = getattr(pymupdf, "no_recommend_layout", None)
    if callable(no_recommend):
        no_recommend()

    try:
        finder = page.find_tables()
    except Exception:
        return []

    tables: list[tuple[tuple[float, float, float, float], list[tuple[int, int, tuple[float, float, float, float]]]]] = []
    for table in getattr(finder, "tables", ()) or ():
        if getattr(table, "row_count", 0) < 2 or getattr(table, "col_count", 0) < 2:
            continue
        tb = getattr(table, "bbox", None)
        if not tb or len(tb) != 4:
            continue
        table_bbox = (float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3]))
        if not all(math.isfinite(coord) for coord in table_bbox):
            continue
        if table_bbox[2] <= table_bbox[0] or table_bbox[3] <= table_bbox[1]:
            continue

        cells: list[tuple[int, int, tuple[float, float, float, float]]] = []
        for row_idx, row in enumerate(getattr(table, "rows", ()) or ()):
            for col_idx, cell in enumerate(getattr(row, "cells", ()) or ()):
                if cell is None or len(cell) != 4:
                    continue
                cb = (float(cell[0]), float(cell[1]), float(cell[2]), float(cell[3]))
                if all(math.isfinite(coord) for coord in cb) and cb[2] > cb[0] and cb[3] > cb[1]:
                    cells.append((row_idx, col_idx, cb))

        if len(cells) >= 4:
            tables.append((table_bbox, cells))

    tables.sort(key=lambda item: (item[0][1], item[0][0]))
    return tables


def _find_best_table_cell(
    cx: float,
    cy: float,
    cells: Sequence[tuple[int, int, tuple[float, float, float, float]]],
) -> tuple[int, int]:
    """Return the (row_idx, col_idx) containing (cx, cy), or nearest cell if on a border."""
    tol = 2.0
    for row_idx, col_idx, (x0, y0, x1, y1) in cells:
        if (x0 - tol) <= cx <= (x1 + tol) and (y0 - tol) <= cy <= (y1 + tol):
            return (row_idx, col_idx)

    best_rc = (cells[0][0], cells[0][1])
    best_dist = float("inf")
    for row_idx, col_idx, (x0, y0, x1, y1) in cells:
        dx = 0.0 if x0 <= cx <= x1 else min(abs(cx - x0), abs(cx - x1))
        dy = 0.0 if y0 <= cy <= y1 else min(abs(cy - y0), abs(cy - y1))
        dist = dy * dy * 4.0 + dx * dx
        if dist < best_dist:
            best_dist = dist
            best_rc = (row_idx, col_idx)
    return best_rc


def _count_distinct_y_rows(items: Sequence[_ExtractedLine], min_sep: float = 8.0) -> int:
    """Count vertically distinct rows in a sequence of lines."""
    if not items:
        return 0
    ys = sorted((item.bbox[1] + item.bbox[3]) * 0.5 for item in items)
    count = 1
    last_y = ys[0]
    for y in ys[1:]:
        if y - last_y >= min_sep:
            count += 1
            last_y = y
    return count


def _try_order_two_column_slice(
    slice_lines: list[_ExtractedLine],
    page_width: float,
    page_height: float,
) -> list[_ExtractedLine] | None:
    """If slice_lines forms a genuine two-column band, return left column then right column."""
    if len(slice_lines) < 4 or page_width <= 0.0:
        return None

    # Exclude whitespace-only and off-page lines from gutter geometry calculation.
    in_page_text = [
        line
        for line in slice_lines
        if line.text.strip()
        and line.bbox[2] > 0.0
        and line.bbox[0] < page_width
        and line.bbox[3] > 0.0
        and line.bbox[1] < page_height
    ]
    if len(in_page_text) < 4:
        return None

    by_x = sorted(in_page_text, key=lambda line: (line.bbox[0], line.bbox[2]))
    min_gutter = max(30.0, 0.05 * page_width)
    min_mid = 0.30 * page_width
    max_mid = 0.70 * page_width

    best_gutter: tuple[float, float] | None = None  # (gap_width, split_x)
    running_max_x1 = by_x[0].bbox[2]
    for line in by_x[1:]:
        gap = line.bbox[0] - running_max_x1
        if gap >= min_gutter:
            split_x = (running_max_x1 + line.bbox[0]) * 0.5
            if min_mid <= split_x <= max_mid:
                if best_gutter is None or gap > best_gutter[0]:
                    best_gutter = (gap, split_x)
        if line.bbox[2] > running_max_x1:
            running_max_x1 = line.bbox[2]

    if best_gutter is None:
        return None

    split_x = best_gutter[1]
    left_text = [line for line in in_page_text if line.bbox[2] <= split_x]
    right_text = [line for line in in_page_text if line.bbox[0] >= split_x]
    if not left_text or not right_text:
        return None

    # Require multi-row content on both sides and actual vertical side-by-side overlap.
    if _count_distinct_y_rows(left_text) < 2 or _count_distinct_y_rows(right_text) < 2:
        return None

    left_y0 = min(line.bbox[1] for line in left_text)
    left_y1 = max(line.bbox[3] for line in left_text)
    right_y0 = min(line.bbox[1] for line in right_text)
    right_y1 = max(line.bbox[3] for line in right_text)
    if max(left_y1, right_y1) - min(left_y0, right_y0) < 24.0:
        return None
    if min(left_y1, right_y1) <= max(left_y0, right_y0):
        return None

    # Do not split Label : Value blocks where the right side is colon-prefixed values.
    colon_right = sum(1 for line in right_text if line.text.lstrip().startswith(":"))
    if colon_right > len(right_text) / 2:
        return None

    band_y0 = min(left_y0, right_y0)
    band_y1 = max(left_y1, right_y1)
    before_all: list[_ExtractedLine] = []
    left_all: list[_ExtractedLine] = []
    right_all: list[_ExtractedLine] = []
    after_all: list[_ExtractedLine] = []
    off_page_all: list[_ExtractedLine] = []
    for line in slice_lines:
        if line.bbox[0] >= page_width or line.bbox[2] <= 0.0 or line.bbox[1] >= page_height or line.bbox[3] <= 0.0:
            off_page_all.append(line)
        elif line.bbox[3] < band_y0 - 2.0:
            before_all.append(line)
        elif line.bbox[1] > band_y1 + 2.0:
            after_all.append(line)
        elif (line.bbox[0] + line.bbox[2]) * 0.5 <= split_x:
            left_all.append(line)
        else:
            right_all.append(line)

    before_all.sort(key=lambda line: (round(line.origin_y, 1), line.bbox[0], line.order_index))
    left_all.sort(key=lambda line: (round(line.origin_y, 1), line.bbox[0], line.order_index))
    right_all.sort(key=lambda line: (round(line.origin_y, 1), line.bbox[0], line.order_index))
    after_all.sort(key=lambda line: (round(line.origin_y, 1), line.bbox[0], line.order_index))
    off_page_all.sort(key=lambda line: (round(line.origin_y, 1), line.bbox[0], line.order_index))
    return [*before_all, *left_all, *right_all, *after_all, *off_page_all]


def _line_layout_slices(lines: list[_ExtractedLine], page_width: float) -> Iterator[list[_ExtractedLine]]:
    """Yield bands delimited by full-width lines, including each separator on its own."""
    current_slice: list[_ExtractedLine] = []
    for line in lines:
        is_full_width_separator = (
            bool(line.text.strip())
            and line.bbox[0] < 0.45 * page_width
            and line.bbox[2] > 0.55 * page_width
            and line.bbox[0] >= 0.0
            and line.bbox[2] <= page_width + 5.0
        )
        if is_full_width_separator:
            if current_slice:
                yield current_slice
                current_slice = []
            yield [line]
        else:
            current_slice.append(line)
    if current_slice:
        yield current_slice


def _order_non_table_lines_with_columns(
    lines: list[_ExtractedLine],
    page_width: float,
    page_height: float,
) -> list[_ExtractedLine]:
    """Preserve top-to-bottom reading order while reading genuine two-column bands column-by-column."""
    if len(lines) < 4 or page_width <= 0.0:
        return lines

    ordered_out: list[_ExtractedLine] = []
    for band in _line_layout_slices(lines, page_width):
        ordered_out.extend(_try_order_two_column_slice(band, page_width, page_height) or band)
    return ordered_out


def _order_extracted_lines(
    page: pymupdf.Page,
    lines: list[_ExtractedLine],
    *,
    splice_budget: WorkBudget | None = None,
) -> list[_ExtractedLine]:
    """Order extracted lines using bordered-table cell order and two-column band awareness."""
    if not lines:
        return []

    page_width = max(0.0, float(page.rect.width))
    page_height = max(0.0, float(page.rect.height))
    tables = _extract_page_tables(page)
    eff_splice_budget = splice_budget if splice_budget is not None else WorkBudget(SPLICE_PAGE_WORK_LIMIT)

    if not tables:
        merged = _merge_same_baseline_form_lines(
            lines, page_width, page_height, budget=eff_splice_budget,
        )
        ordered = _order_non_table_lines_with_columns(merged, page_width, page_height)
        return ordered

    table_cell_buckets: list[dict[tuple[int, int], list[_ExtractedLine]]] = [{} for _ in tables]
    non_table_lines: list[_ExtractedLine] = []
    tol = 2.0

    for line in lines:
        lcx = (line.bbox[0] + line.bbox[2]) * 0.5
        lcy = (line.bbox[1] + line.bbox[3]) * 0.5
        matched_table_idx: int | None = None
        for t_idx, (tb, _) in enumerate(tables):
            if (tb[0] - tol) <= lcx <= (tb[2] + tol) and (tb[1] - tol) <= lcy <= (tb[3] + tol):
                matched_table_idx = t_idx
                break

        if matched_table_idx is None:
            non_table_lines.append(line)
            continue

        _, cells = tables[matched_table_idx]
        # Check if this line's fragments span multiple distinct cells on the same row.
        frag_cells: list[tuple[tuple[int, int], _SpanFragment]] = []
        for frag in line.fragments:
            fcx = (frag.bbox[0] + frag.bbox[2]) * 0.5
            fcy = (frag.bbox[1] + frag.bbox[3]) * 0.5
            frag_cells.append((_find_best_table_cell(fcx, fcy, cells), frag))

        unique_cells = {rc for rc, _ in frag_cells}
        if len(unique_cells) <= 1 or len(line.fragments) <= 1:
            row_idx, col_idx = _find_best_table_cell(lcx, lcy, cells)
            table_cell_buckets[matched_table_idx].setdefault((row_idx, col_idx), []).append(line)
        else:
            grouped: dict[tuple[int, int], list[_SpanFragment]] = {}
            for rc, frag in frag_cells:
                grouped.setdefault(rc, []).append(frag)
            for (row_idx, col_idx), frags in grouped.items():
                frags.sort(key=lambda item: (item.bbox[0], item.bbox[2]))
                cell_text = _merge_horizontal_run_fragments(frags)
                cell_bbox = (
                    min(item.bbox[0] for item in frags),
                    min(item.bbox[1] for item in frags),
                    max(item.bbox[2] for item in frags),
                    max(item.bbox[3] for item in frags),
                )
                cell_origin_y = sum(item.origin_y for item in frags) / len(frags)
                cell_size = max((item.size for item in frags), default=line.size)
                table_cell_buckets[matched_table_idx].setdefault((row_idx, col_idx), []).append(
                    _ExtractedLine(
                        text=cell_text,
                        bbox=cell_bbox,
                        origin_y=cell_origin_y,
                        size=cell_size,
                        fragments=frags,
                        order_index=line.order_index,
                    )
                )

    # Interleave non-table segments (with 2-column awareness) and table segments vertically.
    non_table_lines = _merge_same_baseline_form_lines(
        non_table_lines, page_width, page_height, budget=eff_splice_budget,
    )
    non_table_lines.sort(key=lambda item: (round(item.origin_y, 1), item.bbox[0], item.order_index))

    output_lines: list[_ExtractedLine] = []
    nt_cursor = 0
    for t_idx, (tb, cells) in enumerate(tables):
        table_top = tb[1]
        before_segment: list[_ExtractedLine] = []
        while nt_cursor < len(non_table_lines) and non_table_lines[nt_cursor].bbox[1] < table_top:
            before_segment.append(non_table_lines[nt_cursor])
            nt_cursor += 1
        if before_segment:
            ordered_before = _order_non_table_lines_with_columns(before_segment, page_width, page_height)
            output_lines.extend(ordered_before)

        cell_map = table_cell_buckets[t_idx]
        _splice_table_cell_patches(
            cell_map, cells, page_width, page_height, budget=eff_splice_budget,
        )
        for cell_key in sorted(cell_map):
            cell_lines = _merge_same_baseline_form_lines(
                cell_map[cell_key], page_width, page_height, budget=eff_splice_budget,
            )
            cell_lines.sort(key=lambda item: (round(item.origin_y, 1), item.bbox[0], item.order_index))
            output_lines.extend(cell_lines)

    if nt_cursor < len(non_table_lines):
        after_segment = non_table_lines[nt_cursor:]
        ordered_after = _order_non_table_lines_with_columns(after_segment, page_width, page_height)
        output_lines.extend(ordered_after)

    return output_lines


def _count_dict_chars_within_limit(
    text_dict: dict[str, Any],
    page_num: int,
    max_chars_per_page: int,
) -> int:
    """Count characters in a PyMuPDF text dict and abort early if max_chars_per_page is exceeded."""
    char_count = 0
    has_lines = False
    for block in text_dict.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for raw_span in line.get("spans", ()):
                span_len = (
                    len(raw_span["text"])
                    if "text" in raw_span
                    else len(raw_span.get("chars", ()))
                )
                char_count += span_len
                if char_count > max_chars_per_page:
                    raise PdfSecurityError(
                        f"Page {page_num} exceeds maximum text limit of {max_chars_per_page} characters.",
                        error_code="TEXT_LIMIT_EXCEEDED",
                        status_code=413,
                    )
            if has_lines:
                char_count += 1
                if char_count > max_chars_per_page:
                    raise PdfSecurityError(
                        f"Page {page_num} exceeds maximum text limit of {max_chars_per_page} characters.",
                        error_code="TEXT_LIMIT_EXCEEDED",
                        status_code=413,
                    )
            has_lines = True
    return char_count


def _visible_line_x_bounds(line: _ExtractedLine) -> tuple[float, float] | None:
    """Return horizontal bounds of non-whitespace glyphs in a line, excluding space overhang."""
    x0 = math.inf
    x1 = -math.inf
    for frag in line.fragments:
        if frag.chars:
            for char in frag.chars:
                if not str(char.get("c", "")).strip():
                    continue
                char_bbox = char.get("bbox")
                if not char_bbox or len(char_bbox) != 4:
                    continue
                cx0 = float(char_bbox[0])
                cx1 = float(char_bbox[2])
                if math.isfinite(cx0) and math.isfinite(cx1):
                    if cx0 < x0:
                        x0 = cx0
                    if cx1 > x1:
                        x1 = cx1
        elif frag.text.strip():
            fx0 = float(frag.bbox[0])
            fx1 = float(frag.bbox[2])
            if math.isfinite(fx0) and math.isfinite(fx1):
                if fx0 < x0:
                    x0 = fx0
                if fx1 > x1:
                    x1 = fx1
    if x0 <= x1 and math.isfinite(x0) and math.isfinite(x1):
        return (x0, x1)
    return None


def _extract_digital_page(
    page: pymupdf.Page,
    page_num: int,
    max_chars_per_page: int,
    trace_budget: WorkBudget,
    splice_budget: WorkBudget | None = None,
    signature_rects: Sequence[pymupdf.Rect] = (),
) -> tuple[str, list[TextSpan], int, dict[int, int]]:
    """Extract reading-ordered digital text, span metadata, and image count for one page."""
    # Bound page text size before rawdict allocates per-character dicts across the whole page.
    probe_text = page.get_text(
        "text",
        sort=False,
        flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
        clip=pymupdf.INFINITE_RECT(),
    )
    if isinstance(probe_text, str) and len(probe_text) > max_chars_per_page:
        if len(probe_text) > max_chars_per_page * 2 + 1024:
            raise PdfSecurityError(
                f"Page {page_num} exceeds maximum text limit of {max_chars_per_page} characters.",
                error_code="TEXT_LIMIT_EXCEEDED",
                status_code=413,
            )
        probe_dict = page.get_text(
            "dict",
            sort=False,
            flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
            clip=pymupdf.INFINITE_RECT(),
        )
        _count_dict_chars_within_limit(probe_dict, page_num, max_chars_per_page)
        del probe_dict
    del probe_text

    # Use INFINITE_RECT so off-page/clipped forensic spans remain visible to hidden_text.py.
    text_dict = page.get_text(
        "rawdict",
        sort=True,
        flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
        clip=pymupdf.INFINITE_RECT(),
    )
    trace_index = _collect_trace_index(page, trace_budget)

    spans: list[TextSpan] = []
    extracted_lines: list[_ExtractedLine] = []
    char_count = 0

    for block in text_dict.get("blocks", ()):
        if block.get("type") != 0:
            continue

        for line in block.get("lines", ()):
            line_id = len(extracted_lines)
            line_parts: list[str] = []
            line_fragments: list[_SpanFragment] = []
            line_origin_ys: list[float] = []
            line_max_size = 0.0

            for raw_span in line.get("spans", ()):
                chars = raw_span.get("chars", ())
                span_text = "".join(char["c"] for char in chars)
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

                origin_raw = raw_span.get("origin")
                origin_y = (
                    float(origin_raw[1])
                    if origin_raw and len(origin_raw) >= 2 and math.isfinite(float(origin_raw[1]))
                    else bbox[3]
                )
                line_origin_ys.append(origin_y)
                if size > line_max_size:
                    line_max_size = size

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
                line_fragments.append(
                    _SpanFragment(
                        text=span_text,
                        bbox=bbox,
                        origin_y=origin_y,
                        size=size,
                        font=font,
                        line_id=line_id,
                        chars=chars,
                    )
                )
                line_parts.append(span_text)

            if extracted_lines:
                char_count += 1
                if char_count > max_chars_per_page:
                    raise PdfSecurityError(
                        f"Page {page_num} exceeds maximum text limit of {max_chars_per_page} characters.",
                        error_code="TEXT_LIMIT_EXCEEDED",
                        status_code=413,
                    )

            line_bbox_raw = line.get("bbox")
            if line_bbox_raw and len(line_bbox_raw) == 4:
                line_bbox = (
                    float(line_bbox_raw[0]),
                    float(line_bbox_raw[1]),
                    float(line_bbox_raw[2]),
                    float(line_bbox_raw[3]),
                )
            elif line_fragments:
                line_bbox = (
                    min(frag.bbox[0] for frag in line_fragments),
                    min(frag.bbox[1] for frag in line_fragments),
                    max(frag.bbox[2] for frag in line_fragments),
                    max(frag.bbox[3] for frag in line_fragments),
                )
            else:
                line_bbox = (0.0, 0.0, 0.0, 0.0)

            avg_origin_y = (
                sum(line_origin_ys) / len(line_origin_ys) if line_origin_ys else line_bbox[3]
            )
            extracted_lines.append(
                _ExtractedLine(
                    text="".join(line_parts),
                    bbox=line_bbox,
                    origin_y=avg_origin_y,
                    size=line_max_size,
                    fragments=line_fragments,
                    order_index=line_id,
                )
            )

    healed_lines = _remerge_split_vietnamese_lines(extracted_lines)
    ordered_lines = _order_extracted_lines(page, healed_lines, splice_budget=splice_budget)
    raw_text = normalize_strict_text("\n".join(line.text for line in ordered_lines))
    signature_lines: dict[int, int] = {}
    if signature_rects and trace_budget.consume(len(signature_rects) * len(ordered_lines)):
        offset = 0
        for line in ordered_lines:
            line_count = normalize_strict_text(line.text).count("\n") + 1
            bbox = pymupdf.Rect(line.bbox)
            if line.text.strip() and not bbox.is_empty:
                vis_bounds: tuple[float, float] | None = None
                vis_checked = False
                # Small sub-glyph tolerance for font side-bearing/rounding at tight /Sig edges.
                edge_tol = min(1.0, max(0.5, 0.15 * line.size))
                for signature_id, rect in enumerate(signature_rects):
                    # A span box includes font ascenders/descenders beyond the
                    # painted glyphs. Require the full visible width and the baseline.
                    if not (
                        rect.y0 <= line.origin_y <= rect.y1
                        and rect.y0 <= (bbox.y0 + bbox.y1) / 2 <= rect.y1
                    ):
                        continue
                    if rect.x0 <= bbox.x0 <= bbox.x1 <= rect.x1:
                        signature_lines.update(dict.fromkeys(range(offset, offset + line_count), signature_id))
                        break
                    if bbox.x1 < rect.x0 - edge_tol or bbox.x0 > rect.x1 + edge_tol:
                        continue
                    # Trailing/leading spaces in wrapped signature text can cross a tight
                    # widget rect; verify that visible (non-whitespace) glyphs stay inside.
                    if not vis_checked:
                        vis_checked = True
                        char_cost = sum(len(frag.chars) for frag in line.fragments) or 1
                        if trace_budget.consume(char_cost):
                            vis_bounds = _visible_line_x_bounds(line)
                    if vis_bounds is not None:
                        vis_x0, vis_x1 = vis_bounds
                        if (
                            rect.x0 - edge_tol <= vis_x0 <= vis_x1 <= rect.x1 + edge_tol
                            and rect.x0 <= (vis_x0 + vis_x1) / 2 <= rect.x1
                        ):
                            signature_lines.update(dict.fromkeys(range(offset, offset + line_count), signature_id))
                            break
            offset += line_count
    image_count = _count_page_images(page)
    return raw_text, spans, image_count, signature_lines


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


def _image_has_transparency_mask(doc: pymupdf.Document, xref: int) -> bool:
    """Return True if an image XObject carries an /SMask or /Mask (typical of stamps/logos)."""
    if xref <= 0:
        return False
    try:
        smask_kind, _ = doc.xref_get_key(xref, "SMask")
        if smask_kind not in {"null", ""}:
            return True
        mask_kind, _ = doc.xref_get_key(xref, "Mask")
        if mask_kind not in {"null", ""}:
            return True
    except (RuntimeError, ValueError):
        return False
    return False


class _HybridSpanIndex:
    """Spatial y-bucket index of non-whitespace spans for bounded O(I + S) overlap checks."""

    def __init__(self, spans: Sequence[TextSpan], budget: WorkBudget) -> None:
        self._budget = budget
        self._entries: list[tuple[float, float, float, float, float, int]] = []
        self._buckets: dict[int, list[int]] = {}
        self._overflow: list[int] = []

        for span in spans:
            if not budget.consume(1):
                break
            stripped_len = len(span.text.strip())
            if stripped_len == 0:
                continue
            sx0, sy0, sx1, sy1 = span.bbox
            if not (
                math.isfinite(sx0)
                and math.isfinite(sy0)
                and math.isfinite(sx1)
                and math.isfinite(sy1)
            ):
                continue
            width = sx1 - sx0
            height = sy1 - sy0
            if width <= 0.0 or height <= 0.0:
                continue
            area = width * height
            idx = len(self._entries)
            self._entries.append((sx0, sy0, sx1, sy1, area, stripped_len))

            b_start = math.floor(sy0 / _TRACE_BUCKET_PT)
            b_end = math.floor(sy1 / _TRACE_BUCKET_PT)
            if (b_end - b_start) > _TRACE_MAX_BUCKETS_PER_ENTRY:
                self._overflow.append(idx)
                continue
            if not budget.consume(b_end - b_start + 1):
                break
            for bucket in range(b_start, b_end + 1):
                self._buckets.setdefault(bucket, []).append(idx)

    def overlaps_digital_text(self, bbox: tuple[float, float, float, float]) -> bool:
        """Return True if bbox significantly overlaps existing digital text spans."""
        if not self._entries or self._budget.incomplete:
            return False

        ix0, iy0, ix1, iy1 = bbox
        b_start = math.floor(iy0 / _TRACE_BUCKET_PT)
        b_end = math.floor(iy1 / _TRACE_BUCKET_PT)

        visited: set[int] = set()
        overlapping_chars = 0

        if (b_end - b_start) <= _TRACE_MAX_BUCKETS_PER_ENTRY:
            if not self._budget.consume(b_end - b_start + 1):
                return False
            bucket_lists = [self._overflow]
            for bucket in range(b_start, b_end + 1):
                items = self._buckets.get(bucket)
                if items:
                    bucket_lists.append(items)
            for items in bucket_lists:
                for idx in items:
                    if idx in visited:
                        continue
                    visited.add(idx)
                    if not self._budget.consume(1):
                        return False
                    sx0, sy0, sx1, sy1, sarea, slen = self._entries[idx]
                    ox0 = ix0 if ix0 >= sx0 else sx0
                    ox1 = ix1 if ix1 <= sx1 else sx1
                    if ox1 <= ox0:
                        continue
                    oy0 = iy0 if iy0 >= sy0 else sy0
                    oy1 = iy1 if iy1 <= sy1 else sy1
                    if oy1 <= oy0:
                        continue
                    if (ox1 - ox0) * (oy1 - oy0) >= 0.25 * sarea:
                        overlapping_chars += slen
                        if slen >= 2 or overlapping_chars >= 5:
                            return True
        else:
            for sx0, sy0, sx1, sy1, sarea, slen in self._entries:
                if not self._budget.consume(1):
                    return False
                ox0 = ix0 if ix0 >= sx0 else sx0
                ox1 = ix1 if ix1 <= sx1 else sx1
                if ox1 <= ox0:
                    continue
                oy0 = iy0 if iy0 >= sy0 else sy0
                oy1 = iy1 if iy1 <= sy1 else sy1
                if oy1 <= oy0:
                    continue
                if (ox1 - ox0) * (oy1 - oy0) >= 0.25 * sarea:
                    overlapping_chars += slen
                    if slen >= 2 or overlapping_chars >= 5:
                        return True
        return False


def _find_hybrid_ocr_image_rects(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    spans: Sequence[TextSpan],
    *,
    budget: WorkBudget | None = None,
    max_candidates: int = HYBRID_MAX_REGIONS_PER_PAGE,
) -> list[pymupdf.Rect]:
    """Identify large opaque embedded images outside existing digital text on a hybrid page."""
    scan_budget = budget if budget is not None else WorkBudget(HYBRID_SCAN_PAGE_WORK_LIMIT)
    if max_candidates <= 0 or scan_budget.incomplete:
        return []

    try:
        image_infos = page.get_image_info(xrefs=True)
    except Exception:
        return []

    if not image_infos:
        return []

    page_rect = page.rect
    px0 = float(page_rect.x0)
    py0 = float(page_rect.y0)
    px1 = float(page_rect.x1)
    py1 = float(page_rect.y1)

    seen_keys: set[tuple[int, tuple[float, float, float, float]]] = set()
    smask_cache: dict[int, bool] = {}
    raw_candidates: list[tuple[float, float, float, float]] = []

    for info in image_infos:
        if not scan_budget.consume(1):
            break
        width_px = int(info.get("width", 0) or 0)
        height_px = int(info.get("height", 0) or 0)
        if width_px < HYBRID_IMAGE_MIN_WIDTH_PX or height_px < HYBRID_IMAGE_MIN_HEIGHT_PX:
            continue

        bbox_raw = info.get("bbox")
        if not bbox_raw or len(bbox_raw) != 4:
            continue
        bx0 = float(bbox_raw[0])
        by0 = float(bbox_raw[1])
        bx1 = float(bbox_raw[2])
        by1 = float(bbox_raw[3])
        if not (math.isfinite(bx0) and math.isfinite(by0) and math.isfinite(bx1) and math.isfinite(by1)):
            continue

        cx0 = bx0 if bx0 >= px0 else px0
        cy0 = by0 if by0 >= py0 else py0
        cx1 = bx1 if bx1 <= px1 else px1
        cy1 = by1 if by1 <= py1 else py1
        if (cx1 - cx0) < HYBRID_IMAGE_MIN_PT_WIDTH or (cy1 - cy0) < HYBRID_IMAGE_MIN_PT_HEIGHT:
            continue

        xref = int(info.get("xref", 0) or 0)
        dedupe_key = (xref, (round(cx0, 1), round(cy0, 1), round(cx1, 1), round(cy1, 1)))
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        # Skip transparent stamps, signatures, logos, and banners (/SMask or /Mask).
        has_mask = smask_cache.get(xref)
        if has_mask is None:
            has_mask = _image_has_transparency_mask(doc, xref)
            smask_cache[xref] = has_mask
        if has_mask:
            continue

        raw_candidates.append((cx0, cy0, cx1, cy1))

    if not raw_candidates or scan_budget.incomplete:
        return []

    raw_candidates.sort(key=lambda b: (b[1], b[0]))
    span_index = _HybridSpanIndex(spans, scan_budget)
    if scan_budget.incomplete:
        return []

    candidates: list[pymupdf.Rect] = []
    for bbox in raw_candidates:
        if scan_budget.incomplete:
            break
        if span_index.overlaps_digital_text(bbox):
            continue
        if scan_budget.incomplete:
            break
        candidates.append(pymupdf.Rect(*bbox))
        if len(candidates) >= max_candidates:
            break

    return candidates


def _has_meaningful_ocr_text(text: str) -> bool:
    """Return True only when OCR output contains substantial readable text (not stamp/logo noise)."""
    if not text or not text.strip():
        return False
    alnum_chars = sum(1 for ch in text if ch.isalnum())
    if alnum_chars < HYBRID_OCR_MIN_MEANINGFUL_CHARS:
        return False
    meaningful_words = _ALNUM_WORD_RE.findall(text)
    return len(meaningful_words) >= HYBRID_OCR_MIN_MEANINGFUL_WORDS


def _run_region_ocr(
    page: pymupdf.Page,
    clip_rect: pymupdf.Rect,
    ocr_lang: str,
    ocr_dpi: int,
) -> str:
    """Rasterize a clipped image region on a page and execute local Tesseract OCR."""
    resolved_exe, _ = configure_tesseract_runtime()
    if sys.platform == "win32":
        cmd = pytesseract.pytesseract.tesseract_cmd
        if resolved_exe is None or not _is_trusted_windows_tesseract_cmd(cmd):
            raise pytesseract.TesseractNotFoundError()
    scale = compute_render_scale(ocr_dpi, clip_rect.width, clip_rect.height)
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale),
        clip=clip_rect,
        colorspace=pymupdf.csRGB,
        alpha=False,
    )
    with TemporaryDirectory(prefix="pdfcheck-ocr-") as temp_dir:
        input_path = Path(temp_dir) / "region.png"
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
    return normalize_strict_text(cleaned).strip()


def _run_page_ocr(page: pymupdf.Page, ocr_lang: str, ocr_dpi: int) -> str:
    """Rasterize a PDF page with DPI clamping and execute local Tesseract OCR."""
    resolved_exe, _ = configure_tesseract_runtime()
    if sys.platform == "win32":
        cmd = pytesseract.pytesseract.tesseract_cmd
        if resolved_exe is None or not _is_trusted_windows_tesseract_cmd(cmd):
            raise pytesseract.TesseractNotFoundError()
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
        self.has_signature_fields = False
        self.page_numbers = {doc.page_xref(i): i + 1 for i in range(doc.page_count)}
        self.catalog = self.m.pdf_load_object(self.pdf, doc.pdf_catalog())

    def _charge(self, cost: int, depth: int) -> None:
        if depth > 32 or not self.budget.consume(cost):
            raise _InteractionBudgetExceeded

    def _items(self, obj):
        m = self.m
        for index in range(m.pdf_dict_len(obj)):
            yield m.pdf_to_name(m.pdf_dict_get_key(obj, index)), m.pdf_dict_get_val(obj, index)

    def _resolve(self, obj, depth: int = 0):
        m = self.m
        while m.pdf_is_indirect(obj):
            self._charge(1, depth)
            depth += 1
            obj = m.pdf_resolve_indirect(obj)
        return obj

    def _is_safe_internal_destination(self, dest, depth: int = 0) -> bool:
        """Return True when dest resolves cleanly to an internal page destination array."""
        self._charge(1, depth)
        m = self.m
        dest = self._resolve(dest, depth)
        if m.pdf_is_null(dest):
            return False
        if m.pdf_is_array(dest):
            if m.pdf_array_len(dest) < 1:
                return False
            first = m.pdf_array_get(dest, 0)
            return m.pdf_is_indirect(first) and m.pdf_to_num(first) in self.page_numbers
        if m.pdf_is_name(dest) or m.pdf_is_string(dest):
            resolved = m.pdf_lookup_dest(self.pdf, dest)
            if m.pdf_is_null(resolved):
                return False
            resolved = self._resolve(resolved, depth + 1)
            if m.pdf_is_dict(resolved):
                resolved = m.pdf_dict_gets(resolved, "D")
            return self._is_safe_internal_destination(resolved, depth + 1)
        return False

    def _is_static_signature_field(self, obj, depth: int = 0, seen: set[int] | None = None) -> bool:
        """Return True only when a Widget/AcroForm field is a static /FT /Sig without actions."""
        self._charge(1, depth)
        m = self.m
        if seen is None:
            seen = set()
        if m.pdf_is_indirect(obj):
            xref = m.pdf_to_num(obj)
            if xref:
                if xref in seen:
                    return True
                seen.add(xref)
            obj = m.pdf_resolve_indirect(obj)
        if not m.pdf_is_dict(obj):
            return False

        # Reject any action, script, XFA, or optional-content visibility on the field itself.
        for forbidden_key in ("AA", "A", "JS", "JavaScript", "XFA", "OC"):
            if not m.pdf_is_null(m.pdf_dict_gets(obj, forbidden_key)):
                return False

        visibility = m.pdf_dict_gets(obj, "F")
        if not m.pdf_is_null(visibility):
            if not m.pdf_is_int(visibility) or (m.pdf_to_int64(visibility) & _HIDDEN_LINK_FLAGS):
                return False

        # Resolve inherited /FT through /Parent chain while checking parents for forbidden keys too.
        field_type = m.pdf_to_name(m.pdf_dict_gets(obj, "FT"))
        parent = m.pdf_dict_gets(obj, "Parent")
        parent_seen: set[int] = set()
        parent_depth = depth
        while not m.pdf_is_null(parent):
            self._charge(1, parent_depth)
            parent_depth += 1
            if m.pdf_is_indirect(parent):
                pxref = m.pdf_to_num(parent)
                if pxref in parent_seen:
                    return False
                parent_seen.add(pxref)
                parent = m.pdf_resolve_indirect(parent)
            if not m.pdf_is_dict(parent):
                return False
            for forbidden_key in ("AA", "A", "JS", "JavaScript", "XFA", "OC"):
                if not m.pdf_is_null(m.pdf_dict_gets(parent, forbidden_key)):
                    return False
            if not field_type:
                field_type = m.pdf_to_name(m.pdf_dict_gets(parent, "FT"))
            parent = m.pdf_dict_gets(parent, "Parent")

        if field_type != "Sig":
            return False
        self.has_signature_fields = True

        kids = m.pdf_dict_gets(obj, "Kids")
        if not m.pdf_is_null(kids):
            kids = self._resolve(kids, depth + 1)
            if not m.pdf_is_array(kids):
                return False
            for idx in range(m.pdf_array_len(kids)):
                if not self._is_static_signature_field(m.pdf_array_get(kids, idx), depth + 1, seen):
                    return False

        return True

    def _is_static_signature_acroform(self, obj, depth: int = 0) -> bool:
        """Return True when /AcroForm only holds static /FT /Sig fields (or empty /Fields) with no scripts."""
        self._charge(1, depth)
        m = self.m
        obj = self._resolve(obj, depth)
        if not m.pdf_is_dict(obj):
            return False

        for forbidden_key in ("XFA", "AA", "A", "JS", "JavaScript"):
            if not m.pdf_is_null(m.pdf_dict_gets(obj, forbidden_key)):
                return False

        calc_order = m.pdf_dict_gets(obj, "CO")
        if not m.pdf_is_null(calc_order):
            calc_order = self._resolve(calc_order, depth + 1)
            if not m.pdf_is_array(calc_order) or m.pdf_array_len(calc_order) > 0:
                return False

        need_app = m.pdf_dict_gets(obj, "NeedAppearances")
        if not m.pdf_is_null(need_app) and m.pdf_to_bool(need_app):
            return False

        fields = m.pdf_dict_gets(obj, "Fields")
        if m.pdf_is_null(fields):
            return True
        fields = self._resolve(fields, depth + 1)
        if not m.pdf_is_array(fields):
            return False
        seen: set[int] = set()
        for idx in range(m.pdf_array_len(fields)):
            if not self._is_static_signature_field(m.pdf_array_get(fields, idx), depth + 1, seen):
                return False
        return True

    def _inspect_outline_item(self, item) -> None:
        """Inspect a bookmark/outline item's /A action and /Dest destination independently."""
        m = self.m
        action = m.pdf_dict_gets(item, "A")
        dest = m.pdf_dict_gets(item, "Dest")
        if not m.pdf_is_null(action):
            resolved_action = self._resolve(action)
            kind = m.pdf_to_name(m.pdf_dict_gets(resolved_action, "S")) if m.pdf_is_dict(resolved_action) else ""
            is_safe_goto = (
                kind == "GoTo"
                and m.pdf_is_null(m.pdf_dict_gets(resolved_action, "Next"))
                and m.pdf_is_null(m.pdf_dict_gets(resolved_action, "JS"))
                and m.pdf_is_null(m.pdf_dict_gets(resolved_action, "JavaScript"))
                and self._is_safe_internal_destination(m.pdf_dict_gets(resolved_action, "D"))
            )
            if not is_safe_goto:
                label = kind if kind in _BOOKMARK_ACTIONS else "other"
                self.flags.add(f"Bookmark action (/Outlines /A: {label})")
        if not m.pdf_is_null(dest):
            if not self._is_safe_internal_destination(dest):
                self.flags.add("Bookmark destination (/Outlines /Dest)")

    def _find_interactions(self, obj, depth: int = 0) -> None:
        self._charge(1, depth)
        m = self.m
        if m.pdf_is_indirect(obj):
            return  # Every indirect object is checked in the xref pass.
        if m.pdf_is_dict(obj):
            if m.pdf_to_name(m.pdf_dict_gets(obj, "FT")) == "Sig":
                self.has_signature_fields = True
            action = m.pdf_to_name(m.pdf_dict_gets(obj, "S"))
            if action == "JavaScript":
                self.flags.add("JavaScript")
            if m.pdf_to_name(m.pdf_dict_gets(obj, "Type")) in {"OCG", "OCMD"}:
                self.flags.add(_OPTIONAL_CONTENT)
            subtype = m.pdf_to_name(m.pdf_dict_gets(obj, "Subtype"))
            if subtype in {"RichMedia", "3D"}:
                self.flags.add(_INTERACTIVE_KEYS[subtype])
            if subtype == "Widget" and not self._is_static_signature_field(obj, depth + 1):
                self.flags.add("Form widgets")
            # Inspect outline-like items even if MuPDF unlinked /Last or /Prev during load.
            if not subtype and not m.pdf_is_null(m.pdf_dict_gets(obj, "Title")) and (
                not m.pdf_is_null(m.pdf_dict_gets(obj, "A"))
                or not m.pdf_is_null(m.pdf_dict_gets(obj, "Dest"))
            ):
                self._inspect_outline_item(obj)
            if subtype == "Image" and not m.pdf_is_null(m.pdf_dict_gets(obj, "Alternates")):
                self.flags.add(_ALTERNATE_IMAGES)
            if subtype == "Form" and not m.pdf_is_null(m.pdf_dict_gets(obj, "Ref")):
                self.flags.add("External reference XObjects (/Ref)")
            if subtype in {"Image", "Form"} and not m.pdf_is_null(m.pdf_dict_gets(obj, "OPI")):
                self.flags.add("OPI print substitutions (/OPI)")
            for key, value in self._items(obj):
                if key == "AcroForm" and not m.pdf_is_null(value):
                    if not self._is_static_signature_acroform(value, depth + 1):
                        self.flags.add("Form widgets")
                elif (label := _INTERACTIVE_KEYS.get(key)) and not m.pdf_is_null(value):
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
        pending = [m.pdf_dict_gets(root, "First"), m.pdf_dict_gets(root, "Last")]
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
            self._inspect_outline_item(item)
            pending.extend(
                (
                    m.pdf_dict_gets(item, "Next"),
                    m.pdf_dict_gets(item, "Prev"),
                    m.pdf_dict_gets(item, "First"),
                    m.pdf_dict_gets(item, "Last"),
                )
            )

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

    def _pdf_string_text(self, obj) -> str:
        """Decode a PDF string or name object into a clean single-line text value."""
        m = self.m
        obj = self._resolve(obj)
        if m.pdf_is_null(obj):
            return ""
        if m.pdf_is_string(obj):
            raw = m.pdf_to_text_string(obj)
        elif m.pdf_is_name(obj):
            raw = m.pdf_to_name(obj)
        else:
            return ""
        return _SAFE_CONTROL_CHARS_RE.sub(" ", str(raw)).strip()

    def _extract_filespec_label(self, obj) -> str:
        """Extract a clean filename/target from a PDF file specification string or dict."""
        m = self.m
        obj = self._resolve(obj)
        if m.pdf_is_null(obj):
            return ""
        if m.pdf_is_string(obj):
            return self._pdf_string_text(obj)
        if m.pdf_is_dict(obj):
            for key in ("UF", "F", "DOS", "Mac", "Unix"):
                val = self._pdf_string_text(m.pdf_dict_gets(obj, key))
                if val:
                    return val
        return ""

    def _format_destination_label(self, dest) -> str:
        """Format a PDF destination (explicit array or named dest) cleanly for users."""
        m = self.m
        dest = self._resolve(dest)
        if m.pdf_is_null(dest):
            return ""
        if m.pdf_is_string(dest) or m.pdf_is_name(dest):
            name = self._pdf_string_text(dest)
            return f"#{name}" if name else ""
        if m.pdf_is_array(dest) and m.pdf_array_len(dest) >= 1:
            first = m.pdf_array_get(dest, 0)
            if m.pdf_is_indirect(first) and (page_num := self.page_numbers.get(m.pdf_to_num(first))):
                page_label = f"page {page_num}"
            elif m.pdf_is_int(first):
                page_label = f"page {m.pdf_to_int64(first) + 1}"
            else:
                page_label = ""
            extras: list[str] = []
            for idx in range(1, min(m.pdf_array_len(dest), 5)):
                el = m.pdf_array_get(dest, idx)
                if m.pdf_is_name(el):
                    extras.append(m.pdf_to_name(el))
                elif m.pdf_is_number(el):
                    num = m.pdf_to_real(el)
                    extras.append(str(int(num)) if float(num).is_integer() else f"{num:.1f}")
            if page_label and extras:
                return f"{page_label} ({' '.join(extras)})"
            if page_label:
                return page_label
            if extras:
                return " ".join(extras)
        return ""

    def _format_link_description(self, kind: str, action, destination) -> str:
        """Build a clean, user-readable link description without raw Python tuple dumps."""
        m = self.m
        prefix = kind or "unknown"
        resolved_action = self._resolve(action) if not m.pdf_is_null(action) else action
        detail = ""

        if kind == "URI" and m.pdf_is_dict(resolved_action):
            uri = self._pdf_string_text(m.pdf_dict_gets(resolved_action, "URI"))
            base_dict = self._resolve(m.pdf_dict_gets(self.catalog, "URI"))
            base_uri = (
                self._pdf_string_text(m.pdf_dict_gets(base_dict, "Base"))
                if m.pdf_is_dict(base_dict)
                else ""
            )
            if uri and base_uri and "://" not in uri and not uri.lower().startswith("mailto:"):
                detail = f"{base_uri}{uri}"
            else:
                detail = uri or base_uri
        elif kind == "GoTo":
            detail = self._format_destination_label(destination)
        elif kind == "GoToR" and m.pdf_is_dict(resolved_action):
            file_label = self._extract_filespec_label(m.pdf_dict_gets(resolved_action, "F"))
            dest_label = self._format_destination_label(m.pdf_dict_gets(resolved_action, "D"))
            if file_label and dest_label:
                detail = f"{file_label} ({dest_label})"
            else:
                detail = file_label or dest_label
        elif kind == "Launch" and m.pdf_is_dict(resolved_action):
            target_file = self._extract_filespec_label(m.pdf_dict_gets(resolved_action, "F"))
            if not target_file:
                for os_key in ("Win", "Unix", "Mac"):
                    os_dict = self._resolve(m.pdf_dict_gets(resolved_action, os_key))
                    if m.pdf_is_dict(os_dict):
                        target_file = self._extract_filespec_label(m.pdf_dict_gets(os_dict, "F"))
                        if target_file:
                            break
            detail = target_file
        elif kind == "Named" and m.pdf_is_dict(resolved_action):
            named = self._pdf_string_text(m.pdf_dict_gets(resolved_action, "N"))
            detail = f"/{named}" if named else ""

        if not detail:
            detail = "(không xác định)"
        return f"{prefix} {detail[:180]}"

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
        description = self._format_link_description(kind, action, destination)
        return PdfLink(fingerprint=digest, description=description)

    @staticmethod
    def _is_plausible_signature_rect(bounds: pymupdf.Rect, page_bounds: pymupdf.Rect) -> bool:
        """Reject empty, non-finite, off-page, or oversized /Sig widgets."""
        if not all(map(math.isfinite, bounds)) or bounds.is_empty or bounds.is_infinite:
            return False
        if not all(map(math.isfinite, page_bounds)) or page_bounds.is_empty or page_bounds.is_infinite:
            return False
        page_w = page_bounds.width
        page_h = page_bounds.height
        page_area = page_w * page_h
        widget_area = bounds.width * bounds.height
        if page_w <= 0.0 or page_h <= 0.0 or page_area <= 0.0 or widget_area <= 0.0:
            return False
        if (bounds & page_bounds).is_empty:
            return False
        return (
            bounds.width <= page_w * MAX_SIGNATURE_WIDGET_WIDTH_RATIO
            and bounds.height <= page_h * MAX_SIGNATURE_WIDGET_HEIGHT_RATIO
            and widget_area <= page_area * MAX_SIGNATURE_WIDGET_AREA_RATIO
        )

    def read_page(self, page: pymupdf.Page) -> tuple[list[PdfLink], list[pymupdf.Rect]]:
        links: list[PdfLink] = []
        signature_rects: list[pymupdf.Rect] = []
        text_coordinates: pymupdf.Matrix | None = None
        page_bounds: pymupdf.Rect | None = None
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
                elif subtype == "Widget":
                    if self._is_static_signature_field(annot):
                        if text_coordinates is None:
                            ctm = m.FzMatrix()
                            m.pdf_page_transform(page._pdf_page(), m.FzRect(m.FzRect.Fixed_UNIT), ctm)
                            # Match the unrotated, cropped coordinate system of get_text().
                            text_coordinates = (
                                pymupdf.Matrix(ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f)
                                * page.derotation_matrix
                            )
                            page_bounds = page.rect * page.derotation_matrix
                        rect = m.pdf_to_rect(m.pdf_dict_gets(annot, "Rect"))
                        bounds = pymupdf.Rect(rect.x0, rect.y0, rect.x1, rect.y1) * text_coordinates
                        if page_bounds is not None and self._is_plausible_signature_rect(bounds, page_bounds):
                            signature_rects.append(bounds)
                    else:
                        self.flags.add("Form widgets")
                else:
                    self.flags.add("Non-link annotations")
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
        return links, signature_rects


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
    _splice_task_budget: WorkBudget | None = None,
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
    hybrid_task_budget = WorkBudget(HYBRID_SCAN_TASK_WORK_LIMIT)
    splice_task_budget = _splice_task_budget or WorkBudget(SPLICE_TASK_WORK_LIMIT)

    for page_idx in range(doc.page_count):
        page_num = page_idx + 1
        page = doc[page_idx]
        page_warnings: list[str] = []
        trace_budget = WorkBudget(TRACE_PAGE_WORK_LIMIT, trace_task_budget)
        hybrid_budget = WorkBudget(HYBRID_SCAN_PAGE_WORK_LIMIT, hybrid_task_budget)
        splice_budget = WorkBudget(SPLICE_PAGE_WORK_LIMIT, splice_task_budget)

        links, signature_rects = inspector.read_page(page)
        digital_raw, spans, image_count, signature_lines = _extract_digital_page(
            page,
            page_num=page_num,
            max_chars_per_page=eff_max_chars_per_page,
            trace_budget=trace_budget,
            splice_budget=splice_budget,
            signature_rects=signature_rects,
        )
        if trace_budget.incomplete:
            page_warnings.append(
                f"Page {page_num}: text render-mode inspection incomplete "
                "(work budget exceeded or trace unavailable). Digital text was retained."
            )
        if splice_budget.incomplete:
            page_warnings.append(
                f"Page {page_num}: line patch splicing incomplete "
                "(work budget exceeded). Unmerged text was retained."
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
        elif image_count > 0:
            hybrid_rects = _find_hybrid_ocr_image_rects(
                doc,
                page,
                spans,
                budget=hybrid_budget,
                max_candidates=HYBRID_MAX_REGIONS_PER_PAGE,
            )
            if hybrid_budget.incomplete:
                page_warnings.append(
                    f"Page {page_num}: hybrid embedded-image inspection incomplete "
                    "(work budget exceeded). Digital text was retained."
                )
            if hybrid_rects:
                if mode == OcrMode.OFF:
                    page_warnings.append(
                        f"Page {page_num}: hybrid page contains {len(hybrid_rects)} large embedded "
                        "image(s) outside digital text that were not OCR'd because OCR is disabled."
                    )
                elif tesseract_missing:
                    ocr_status = "skipped"
                    page_warnings.append(
                        f"Page {page_num}: hybrid embedded-image OCR skipped because Tesseract "
                        "executable is not available; retained digital text only."
                    )
                elif ocr_pages_used >= eff_max_ocr_pages:
                    ocr_status = "skipped"
                    page_warnings.append(
                        f"Page {page_num}: hybrid embedded-image OCR skipped because MAX_OCR_PAGES "
                        f"({eff_max_ocr_pages}) limit was reached."
                    )
                    if not ocr_limit_warned:
                        doc_warnings.append(
                            f"OCR page limit ({eff_max_ocr_pages}) reached; "
                            "remaining pages fell back to digital extraction."
                        )
                        ocr_limit_warned = True
                else:
                    ocr_pages_used += 1
                    hybrid_snippets: list[str] = []
                    for clip_rect in hybrid_rects:
                        try:
                            region_text = _run_region_ocr(
                                page,
                                clip_rect=clip_rect,
                                ocr_lang=validated_lang,
                                ocr_dpi=ocr_dpi,
                            )
                        except pytesseract.TesseractNotFoundError:
                            tesseract_missing = True
                            ocr_status = "failed"
                            msg = (
                                "Tesseract OCR executable not found; "
                                "retained digital text extraction for hybrid page images."
                            )
                            logger.warning("Page %d: %s", page_num, msg)
                            page_warnings.append(f"Page {page_num}: {msg}")
                            doc_warnings.append(msg)
                            break
                        except (pytesseract.TesseractError, OSError, RuntimeError, UnicodeError):
                            ocr_status = "failed"
                            msg = (
                                f"Page {page_num}: Tesseract OCR failed on embedded image; "
                                "retained digital text."
                            )
                            logger.warning("%s", msg)
                            page_warnings.append(msg)
                            doc_warnings.append(msg)
                            break
                        else:
                            if _has_meaningful_ocr_text(region_text):
                                hybrid_snippets.append(region_text)

                    if hybrid_snippets:
                        supplemental = "\n".join(hybrid_snippets)
                        raw_text = normalize_strict_text(
                            f"{raw_text}\n{supplemental}" if raw_text else supplemental
                        )
                        page_warnings.append(
                            f"Page {page_num}: hybrid page supplemented with OCR from "
                            f"{len(hybrid_snippets)} embedded image region(s)."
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
                incomplete=trace_budget.incomplete or hybrid_budget.incomplete or splice_budget.incomplete,
                ocr_status=ocr_status,
                links=links,
                signature_lines=(
                    signature_lines
                    if extraction_method is not ExtractionMethod.OCR and raw_text.startswith(digital_raw)
                    else {}
                ),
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
        has_signature_fields=inspector.has_signature_fields,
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
    "configure_tesseract_runtime",
    "extract_document",
    "extract_from_open_document",
    "normalize_content_text",
    "normalize_strict_text",
    "resolve_tesseract_paths",
]
