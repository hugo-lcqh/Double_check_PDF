"""Self-contained XSS-safe HTML report generator and UTF-8 JSON report serializer."""

from __future__ import annotations

import base64
import binascii
import html
import re
import zlib
from collections.abc import Mapping, Sequence
from itertools import pairwise
from struct import Struct

from pdf_checker.diff_engine import CONTEXT_CHARS
from pdf_checker.hidden_text import BIDI_OVERRIDE_CHARS, INVISIBLE_UNICODE_CHARS, format_codepoint
from pdf_checker.models import (
    AmountWordsMismatch,
    AnomalyType,
    ChangeType,
    ComparisonMode,
    ComparisonReport,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    DocumentFormat,
    DocumentSide,
    DocxConverterEngine,
    DocxMode,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageDiffSummary,
    PageGroup,
    PageKind,
    RiskLevel,
    SIGNATURE_APPEARANCE_NOTE,
    Verdict,
    VisualPageResult,
)
from pdf_checker.report_items import ReportItem, project_report_items
from pdf_checker.risk_analyzer import RISK_SEVERITY_ORDER, summarize_risks
from pdf_checker.security import MAX_RENDER_AXIS_PX, PdfSecurityError

PNG_MAGIC: bytes = b"\x89PNG\r\n\x1a\n"
MAX_HTML_REPORT_BYTES: int = 50 * 1024 * 1024
REPORT_IMAGE_MAX_BASE64_BYTES = 24 * 1024 * 1024
REPORT_IMAGE_MAX_PIXELS = 36_000_000
PNG_MAX_PIXELS = MAX_RENDER_AXIS_PX ** 2
VISUAL_PNG_FIELDS = ("diff_png_b64", "original_png_b64", "modified_png_b64")
IMAGE_BUDGET_WARNING = (
    "Đã đạt giới hạn dung lượng hoặc số pixel của ảnh nhúng. "
    "Tải các ảnh còn thiếu theo từng trang qua /api/visual-page."
)
_PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
_PNG_CHUNK_HEADER = Struct(">I4s")
_PNG_U32 = Struct(">I")
_PNG_DEPTHS = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8}, 4: {8, 16}, 6: {8, 16}}
_PNG_MAX_CHUNKS = 4096
_PNG_DECODE_CHUNK_BYTES = 65_536
_BASE64_STRICT_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}\Z")
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
          (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
_UNSUPPORTED_CHUNKS = {b"acTL", b"fcTL", b"fdAT", b"iCCP", b"zTXt"}
_DIFF_TEXT_TRANSLATION = str.maketrans({
    **{ch: f"⟨{format_codepoint(ch)}⟩" for ch in BIDI_OVERRIDE_CHARS | INVISIBLE_UNICODE_CHARS},
    "\u00a0": " ",
})
_PageLinks = Mapping[tuple[DocumentSide, int], str]


class ReportImageBudget:
    def __init__(self) -> None:
        self.remaining_bytes = REPORT_IMAGE_MAX_BASE64_BYTES
        self.remaining_pixels = REPORT_IMAGE_MAX_PIXELS
        self.exhausted = False

    def consume(self, byte_count: int, pixels: int) -> bool:
        if self.exhausted or byte_count > self.remaining_bytes or pixels > self.remaining_pixels:
            self.exhausted = True
            return False
        self.remaining_bytes -= byte_count
        self.remaining_pixels -= pixels
        return True

_VERDICT_CSS_CLASS: dict[Verdict, str] = {
    Verdict.SAFE_EXACT_MATCH: "verdict-safe",
    Verdict.REVIEW_REQUIRED: "verdict-review",
    Verdict.HIGH_RISK_ALERT: "verdict-high-risk",
}

_RISK_CSS_CLASS: dict[RiskLevel, str] = {
    RiskLevel.CRITICAL: "risk-critical",
    RiskLevel.HIGH: "risk-high",
    RiskLevel.MEDIUM: "risk-medium",
    RiskLevel.LOW: "risk-low",
}

_RISK_LABELS: dict[RiskLevel, str] = {
    RiskLevel.CRITICAL: "NGHIÊM TRỌNG (CRITICAL)",
    RiskLevel.HIGH: "CAO (HIGH)",
    RiskLevel.MEDIUM: "TRUNG BÌNH (MEDIUM)",
    RiskLevel.LOW: "THẤP (LOW)",
}

_CHANGE_TYPE_LABELS: dict[ChangeType, str] = {
    ChangeType.SIGNATURE_ADDED: "Có chữ ký số được thêm vào",
    ChangeType.INSERT: "Thêm nội dung",
    ChangeType.DELETE: "Xoá nội dung",
    ChangeType.REPLACE: "Thay đổi nội dung",
    ChangeType.PAGE_ADDED: "Thêm trang mới",
    ChangeType.PAGE_REMOVED: "Xoá trang",
    ChangeType.MOVED: "Đoạn di chuyển",
}

_PAGE_KIND_LABELS: dict[PageKind, str] = {
    "digital_signature": "Trang ký số",
    "appendix": "Phụ lục",
}

_PAGE_STATUS_LABELS: dict[str, str] = {
    "matched": "Khớp hoàn toàn",
    "modified": "Có thay đổi",
    "added": "Trang mới thêm",
    "removed": "Trang bị xoá",
}

_PAGE_STATUS_CSS: dict[str, str] = {
    "matched": "status-matched",
    "modified": "status-modified",
    "added": "status-added",
    "removed": "status-removed",
}

_EXTRACTION_LABELS: dict[ExtractionMethod, str] = {
    ExtractionMethod.DIGITAL: "Digital",
    ExtractionMethod.OCR: "OCR",
    ExtractionMethod.EMPTY: "Trống",
}

_OCR_MODE_LABELS: dict[OcrMode, str] = {
    OcrMode.AUTO: "Tự động (auto)",
    OcrMode.FORCE: "Bắt buộc (force)",
    OcrMode.OFF: "Tắt (off)",
}

_ANOMALY_TYPE_LABELS: dict[AnomalyType, str] = {
    AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT: "Chữ trắng / Ngụy trang nền",
    AnomalyType.TINY_FONT_TEXT: "Cỡ chữ siêu nhỏ",
    AnomalyType.OFF_PAGE_TEXT: "Văn bản ngoài lề trang",
    AnomalyType.INVISIBLE_RENDER_MODE: "Chế độ hiển thị ẩn (Tr 3)",
    AnomalyType.INVISIBLE_UNICODE: "Ký tự Unicode vô hình",
    AnomalyType.BIDI_OVERRIDE: "Ký tự đảo hướng Bidi",
    AnomalyType.HOMOGLYPH_CHAR: "Ký tự đồng hình giả mạo",
    AnomalyType.DOCX_VANISHED_TEXT: "Chữ ẩn trong Word (w:vanish / webHidden)",
    AnomalyType.DOCX_TRACK_CHANGES: "Theo dõi chỉnh sửa Word (Track Changes)",
    AnomalyType.DOCX_HIDDEN_COMMENT: "Ghi chú ẩn trong Word (Comment)",
    AnomalyType.AMOUNT_WORDS_MISMATCH: "Số tiền bằng số và bằng chữ không khớp",
}

_COMPARISON_MODE_LABELS: dict[str, str] = {
    "pdf_vs_pdf": "PDF vs PDF",
    "docx_via_pdf": "Word (.docx) → PDF (Tầng 1 — Hybrid trực quan)",
    "docx_vs_pdf": "Word (.docx) vs PDF (Tầng 2 — Văn bản thuần)",
}

_DOCX_CONVERTER_ENGINE_LABELS: dict[str, str] = {
    "ms_word": "Microsoft Word",
    "libreoffice": "LibreOffice",
}

_DOCX_MODE_LABELS: dict[DocxMode, str] = {
    DocxMode.AUTO: "Tự động (auto)",
    DocxMode.TEXT_ONLY: "Chỉ văn bản (text_only)",
}

_SIDE_LABELS: dict[str, str] = {
    "original": "PDF Gốc",
    "modified": "PDF Đối chiếu",
}
_VERSION_LETTERS: dict[DocumentSide, str] = {"original": "A", "modified": "B"}

_REPORT_CSS: str = """
:root {
  --bg: #f6f8fb;
  --surface: #ffffff;
  --surface-muted: #f1f5f9;
  --border: #d8e0ea;
  --text: #0f172a;
  --text-muted: #475569;
  --safe-bg: #ecfdf5;
  --safe-fg: #065f46;
  --safe-border: #6ee7b7;
  --review-bg: #fffbeb;
  --review-fg: #92400e;
  --review-border: #fcd34d;
  --danger-bg: #fef2f2;
  --danger-fg: #991b1b;
  --danger-border: #fca5a5;
  --critical: #b91c1c;
  --high: #c2410c;
  --medium: #b45309;
  --low: #334155;
  --del-bg: #fee2e2;
  --del-fg: #991b1b;
  --ins-bg: #dcfce7;
  --ins-fg: #166534;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px 16px 48px;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  line-height: 1.55;
  font-size: 14px;
}
.container {
  max-width: 1180px;
  margin: 0 auto;
}
h1, h2, h3 { margin: 0 0 12px; line-height: 1.3; }
h1 { font-size: 22px; }
h2 { font-size: 17px; padding-bottom: 8px; border-bottom: 1px solid var(--border); margin-top: 28px; }
h3 { font-size: 15px; }
.section {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 18px 20px;
  margin-top: 18px;
}
.verdict-banner {
  border-radius: 12px;
  padding: 20px 22px;
  border: 2px solid var(--border);
  margin-bottom: 18px;
}
.verdict-safe { background: var(--safe-bg); border-color: var(--safe-border); color: var(--safe-fg); }
.verdict-review { background: var(--review-bg); border-color: var(--review-border); color: var(--review-fg); }
.verdict-high-risk { background: var(--danger-bg); border-color: var(--danger-border); color: var(--danger-fg); }
.verdict-kicker {
  font-size: 11px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  font-weight: 700;
  opacity: 0.85;
  margin-bottom: 6px;
}
.verdict-title { font-size: 24px; font-weight: 800; margin: 0 0 8px; }
.verdict-summary { margin: 0; font-size: 14px; }
.meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 10px 16px;
  margin-top: 14px;
  font-size: 13px;
}
.meta-item {
  background: rgba(255, 255, 255, 0.7);
  border: 1px solid rgba(15, 23, 42, 0.12);
  border-radius: 8px;
  padding: 8px 10px;
  color: var(--text);
}
.meta-label {
  display: block;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--text-muted);
  margin-bottom: 2px;
}
.meta-value { font-weight: 600; word-break: break-word; }
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
}
.kpi-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px 16px;
}
.kpi-label { font-size: 12px; color: var(--text-muted); margin-bottom: 6px; }
.kpi-value { font-size: 26px; font-weight: 800; line-height: 1.15; }
.kpi-sub { font-size: 12px; color: var(--text-muted); margin-top: 6px; }
.risk-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}
.badge {
  display: inline-block;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.02em;
  vertical-align: middle;
}
.risk-critical { background: #fee2e2; color: var(--critical); border: 1px solid #fca5a5; }
.risk-high { background: #ffedd5; color: var(--high); border: 1px solid #fdba74; }
.risk-medium { background: #fef3c7; color: var(--medium); border: 1px solid #fcd34d; }
.risk-low { background: #e2e8f0; color: var(--low); border: 1px solid #cbd5e1; }
.status-matched { background: #dcfce7; color: #166534; }
.status-modified { background: #fef3c7; color: #92400e; }
.status-added { background: #dbeafe; color: #1e40af; }
.status-removed { background: #fee2e2; color: #991b1b; }
.warning-box {
  background: #fffbeb;
  border: 1px solid #fcd34d;
  color: #78350f;
  border-radius: 8px;
  padding: 12px 14px;
  margin-top: 14px;
}
.warning-box ul { margin: 6px 0 0; padding-left: 18px; }
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th, td {
  text-align: left;
  padding: 9px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th {
  background: var(--surface-muted);
  font-weight: 700;
  font-size: 12px;
  color: var(--text-muted);
}
.table-wrap { overflow-x: auto; }
.summary-clause { margin-top: 18px; }
.summary-clause td { width: 40%; overflow-wrap: anywhere; }
.summary-note { color: var(--text-muted); }
.empty-state {
  padding: 14px 16px;
  border-radius: 8px;
  background: var(--surface-muted);
  color: var(--text-muted);
  font-size: 13px;
}
.change-card {
  border: 1px solid var(--border);
  border-left: 4px solid var(--low);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 14px;
  background: var(--surface);
}
.change-card.risk-critical { border-left-color: var(--critical); background: var(--surface); color: var(--text); }
.change-card.risk-high { border-left-color: var(--high); background: var(--surface); color: var(--text); }
.change-card.risk-medium { border-left-color: var(--medium); background: var(--surface); color: var(--text); }
.change-card.risk-low { border-left-color: var(--low); background: var(--surface); color: var(--text); }
.change-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.change-meta { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  font-size: 12.5px;
}
.diff-inline {
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  white-space: pre-wrap;
  word-break: break-word;
  margin-bottom: 10px;
}
.ctx { color: var(--text-muted); }
del.tok-del {
  background: var(--del-bg);
  color: var(--del-fg);
  text-decoration: line-through;
  padding: 1px 3px;
  border-radius: 3px;
}
ins.tok-ins {
  background: var(--ins-bg);
  color: var(--ins-fg);
  text-decoration: none;
  font-weight: 600;
  padding: 1px 3px;
  border-radius: 3px;
}
.side-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 10px;
  margin-bottom: 8px;
}
.side-box {
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 10px;
  white-space: pre-wrap;
  word-break: break-word;
}
.side-box-title {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  color: var(--text-muted);
  margin-bottom: 4px;
}
.reasons-list {
  margin: 8px 0 0;
  padding-left: 18px;
  font-size: 13px;
  color: var(--text);
}
.code-pill {
  display: inline-block;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 1px 6px;
  font-size: 11px;
  margin: 0 4px 4px 0;
}
details.page-tokens, details.change-disclosure {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 10px;
  background: #fafcff;
}
details.page-tokens summary, details.change-disclosure summary {
  cursor: pointer;
  font-weight: 600;
}
details.page-tokens .diff-inline {
  margin-top: 10px;
}
.group-note { display: block; color: var(--text-muted); }
.group-member { margin-top: 14px; }
.page-links { display: flex; flex-wrap: wrap; gap: 6px 12px; }
.page-links a { color: #1e40af; }
.visual-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 16px;
}
.visual-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 12px;
  color: var(--text-muted);
  margin: 6px 0 12px;
}
.swatch {
  display: inline-block;
  width: 10px;
  height: 10px;
  border-radius: 2px;
  margin-right: 4px;
  vertical-align: middle;
}
.swatch-del { background: #ef4444; }
.swatch-ins { background: #16a34a; }
.swatch-mod { background: #f59e0b; }
.visual-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 12px;
}
.visual-grid-single {
  grid-template-columns: minmax(0, 760px);
  justify-content: center;
}
.mode-note {
  background: #eff6ff;
  border: 1px solid #bfdbfe;
  color: #1e3a8a;
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 12px;
  font-size: 13px;
}
.visual-pane {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px;
  background: var(--surface-muted);
}
.visual-pane-title {
  font-size: 12px;
  font-weight: 700;
  color: var(--text-muted);
  margin-bottom: 6px;
}
.visual-img {
  display: block;
  width: 100%;
  height: auto;
  border: 1px solid var(--border);
  background: #ffffff;
}
.invalid-img-note {
  padding: 10px;
  border-radius: 6px;
  background: var(--danger-bg);
  color: var(--danger-fg);
  border: 1px solid var(--danger-border);
  font-size: 12px;
}
.footer {
  margin-top: 28px;
  text-align: center;
  color: var(--text-muted);
  font-size: 12px;
}
@media print {
  body { background: #ffffff; padding: 0; }
  .section, .kpi-card, .change-card, .visual-card { break-inside: avoid; }
}
""".strip()


class HTMLReportTooLargeError(PdfSecurityError):
    """Raised when rendered HTML output exceeds MAX_HTML_REPORT_BYTES."""

    def __init__(self, max_bytes: int = MAX_HTML_REPORT_BYTES) -> None:
        super().__init__(
            f"Rendered HTML report exceeds maximum allowed size of {max_bytes} bytes.",
            error_code="REPORT_TOO_LARGE",
            status_code=413,
        )
        self.max_bytes = max_bytes


class _BoundedHtmlBuilder:
    """Incrementally accumulate HTML chunks while enforcing a UTF-8 byte cap."""

    def __init__(self, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise HTMLReportTooLargeError(max_bytes)
        self.max_bytes = max_bytes
        self._byte_count = 0
        self._chunks: list[str] = []

    def _charge(self, chunk: str) -> None:
        chunk_bytes = len(chunk) if chunk.isascii() else len(chunk.encode("utf-8"))
        if self._byte_count + chunk_bytes > self.max_bytes:
            self._chunks.clear()
            raise HTMLReportTooLargeError(self.max_bytes)
        self._byte_count += chunk_bytes

    def append(self, chunk: str) -> None:
        if not chunk:
            return
        self._charge(chunk)
        self._chunks.append(chunk)

    def append_escaped(self, value: object, *, chunk_chars: int = 65_536, diff_text: bool = False) -> None:
        text = str(value)
        for start in range(0, len(text), chunk_chars):
            chunk = text[start:start + chunk_chars]
            if diff_text:
                chunk = chunk.translate(_DIFF_TEXT_TRANSLATION)
            self.append(html.escape(chunk, quote=True))

    def reserve_slot(self) -> int:
        index = len(self._chunks)
        self._chunks.append("")
        return index

    def fill_slot(self, index: int, chunk: str) -> None:
        if not chunk:
            return
        self._charge(chunk)
        self._chunks[index] = chunk

    def build(self) -> str:
        result = "".join(self._chunks)
        self._chunks.clear()
        return result


def _esc(value: object) -> str:
    """Strictly HTML-escape any dynamic text with quotes escaped."""
    return html.escape(str(value), quote=True)


class _PngImageData:
    """Validate IDAT in bounded chunks without allocating a raster."""

    def __init__(self, width: int, height: int, bits_per_pixel: int, interlace: int) -> None:
        self.decoder = zlib.decompressobj()
        self.offset = self.size = self.row_index = 0
        self.row_starts: list[int] = []
        for x, y, dx, dy in _ADAM7 if interlace else ((0, 0, 1, 1),):
            columns = len(range(x, width, dx))
            rows = len(range(y, height, dy))
            if columns and rows:
                stride = 1 + (columns * bits_per_pixel + 7) // 8
                end = self.size + stride * rows
                self.row_starts.extend(range(self.size, end, stride))
                self.size = end

    def feed(self, data: bytes | memoryview) -> bool:
        while data:
            if self.decoder.eof:
                return False
            output = self.decoder.decompress(data, min(_PNG_DECODE_CHUNK_BYTES, self.size - self.offset + 1))
            end = self.offset + len(output)
            if end > self.size or self.decoder.unused_data:
                return False
            while self.row_index < len(self.row_starts) and self.row_starts[self.row_index] < end:
                if output[self.row_starts[self.row_index] - self.offset] > 4:
                    return False
                self.row_index += 1
            self.offset = end
            data = self.decoder.unconsumed_tail
        return True


def _has_valid_png_chunks(data: bytes, width: int, height: int) -> bool:
    """Validate the static PNG container and its decoded scanlines."""
    if not data.endswith(_PNG_IEND) or len(data) < 45:
        return False
    depth, color, compression, filtering, interlace = data[24:29]
    if depth not in _PNG_DEPTHS.get(color, ()) or compression or filtering or interlace > 1:
        return False
    image_data = _PngImageData(width, height, depth * _PNG_CHANNELS[color], interlace)
    view = memoryview(data)
    offset = 8
    has_palette = False
    has_data = False
    data_finished = False
    for _ in range(_PNG_MAX_CHUNKS):
        if offset + 12 > len(data):
            return False
        size, kind = _PNG_CHUNK_HEADER.unpack_from(data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or not kind.isalpha() or not kind[2:3].isupper() or kind in _UNSUPPORTED_CHUNKS:
            return False
        if kind == b"iTXt":
            keyword_end = data.find(b"\0", offset + 8, min(end, offset + 88))
            if keyword_end < 0 or keyword_end + 2 >= end or data[keyword_end + 1] != 0:
                return False  # Compressed metadata has an independent expansion cost.
        if _PNG_U32.unpack_from(data, end)[0] != binascii.crc32(view[offset + 4:end]):
            return False
        if kind == b"IEND":
            return (
                has_data and size == 0 and end + 4 == len(data)
                and image_data.decoder.eof and image_data.offset == image_data.size
            )
        if kind == b"IHDR":
            if offset != 8 or size != 13:
                return False
        elif kind == b"PLTE":
            if has_palette or has_data or color in (0, 4) or not (0 < size <= 768 and size % 3 == 0):
                return False
            has_palette = True
        elif kind == b"IDAT":
            if data_finished or (color == 3 and not has_palette):
                return False
            for start in range(offset + 8, end, _PNG_DECODE_CHUNK_BYTES):
                if not image_data.feed(view[start:min(start + _PNG_DECODE_CHUNK_BYTES, end)]):
                    return False
            has_data = has_data or size > 0
        elif kind[:1].isupper():
            return False
        elif has_data:
            data_finished = True
        offset = end + 4
    return False


def _validated_png_pixels(value: str | None, budget: ReportImageBudget | None = None) -> int | None:
    if (
        not isinstance(value, str) or not value
        or len(value) > REPORT_IMAGE_MAX_BASE64_BYTES
        or len(value) % 4 != 0 or not _BASE64_STRICT_RE.fullmatch(value)
    ):
        return None
    try:
        # Check IHDR before allocating the full decoded buffer.
        header = base64.b64decode(value[:32], validate=True)
        if header[:16] != PNG_MAGIC + b"\x00\x00\x00\x0dIHDR" or len(header) < 24:
            return None
        width = int.from_bytes(header[16:20], "big")
        height = int.from_bytes(header[20:24], "big")
        pixels = width * height
        if not (0 < pixels <= PNG_MAX_PIXELS and max(width, height) <= MAX_RENDER_AXIS_PX):
            return None
        if budget is not None and not budget.consume(len(value), pixels):
            return None
        decoded = base64.b64decode(value, validate=True)
        if _has_valid_png_chunks(decoded, width, height):
            return pixels
    except (binascii.Error, ValueError, zlib.error):
        return None
    return None


def validate_base64_png(value: str | None) -> str | None:
    """Return strict base64 only when it encodes a bounded, structurally valid PNG."""
    return value if _validated_png_pixels(value) is not None else None


def is_valid_base64_png(value: str | None) -> bool:
    """Return True iff `value` is a strictly validated base64-encoded PNG."""
    return validate_base64_png(value) is not None


def _format_page_pair(
    page_original: int | None,
    page_modified: int | None,
    *,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
) -> str:
    if comparison_mode == "docx_vs_pdf" and page_original is None and page_modified is not None:
        return f"Trang PDF trả về {page_modified}"
    if page_original is not None and page_modified is not None:
        if page_original == page_modified:
            return f"Trang {page_original}"
        return f"Trang gốc {page_original} → Trang đối chiếu {page_modified}"
    if page_original is not None:
        return f"Trang gốc {page_original} (đã bị xoá)"
    if page_modified is not None:
        return f"Trang đối chiếu {page_modified} (mới thêm)"
    return "Không xác định"


def _write_tokens(out: _BoundedHtmlBuilder, tokens: Sequence[DiffToken]) -> None:
    for token in tokens:
        if token.op == DiffTokenOp.DELETE:
            out.append('<del class="tok-del"><bdi>')
            closing_tag = "</bdi></del>"
        elif token.op == DiffTokenOp.INSERT:
            out.append('<ins class="tok-ins"><bdi>')
            closing_tag = "</bdi></ins>"
        else:
            out.append('<span class="tok-eq"><bdi>')
            closing_tag = "</bdi></span>"
        out.append_escaped(token.text, diff_text=True)
        out.append(closing_tag)


def _write_warnings(out: _BoundedHtmlBuilder, warnings: Sequence[str], *, leading_newline: bool = False) -> None:
    if not warnings:
        return
    if leading_newline:
        out.append("\n")
    out.append('<div class="warning-box"><strong>Cảnh báo trong quá trình xử lý:</strong><ul>')
    for warning in warnings:
        out.append("<li><bdi>")
        out.append_escaped(warning)
        out.append("</bdi></li>")
    out.append("</ul></div>")


def _write_page_diffs_table(
    out: _BoundedHtmlBuilder,
    page_diffs: Sequence[PageDiffSummary],
    *,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
) -> None:
    if not page_diffs:
        out.append('<div class="empty-state">Không có dữ liệu tổng hợp theo trang.</div>')
        return

    out.append(
        '<div class="table-wrap"><table>'
        "<thead><tr>"
        "<th>STT</th>"
        "<th>Trang gốc</th>"
        "<th>Trang đối chiếu</th>"
        "<th>Trạng thái</th>"
        "<th>Khớp nghiêm ngặt</th>"
        "<th>Khớp chuẩn hoá</th>"
        "<th>Số thay đổi</th>"
        "<th>Ký tự (-/+)</th>"
        "<th>Trích xuất (Gốc/Đối chiếu)</th>"
        "</tr></thead><tbody>"
    )
    for index, page in enumerate(page_diffs, start=1):
        status_label = _PAGE_STATUS_LABELS.get(page.status, page.status)
        status_css = _PAGE_STATUS_CSS.get(page.status, "status-modified")
        if page.page_original is not None:
            orig_p = str(page.page_original)
        elif comparison_mode == "docx_vs_pdf":
            orig_p = "Word (.docx)"
        else:
            orig_p = "—"
        mod_p = str(page.page_modified) if page.page_modified is not None else "—"
        m_orig = (
            _EXTRACTION_LABELS.get(page.extraction_method_original, page.extraction_method_original.value)
            if page.extraction_method_original is not None
            else "—"
        )
        m_mod = (
            _EXTRACTION_LABELS.get(page.extraction_method_modified, page.extraction_method_modified.value)
            if page.extraction_method_modified is not None
            else "—"
        )
        out.append(
            f'<tr id="page-diff-{index}"><td>{page.slot_index + 1}</td><td>{_esc(orig_p)}</td><td>{_esc(mod_p)}</td>'
            f'<td><span class="badge {status_css}">{_esc(status_label)}</span></td>'
            f"<td>{page.strict_similarity:.2f}%</td><td>{page.normalized_similarity:.2f}%</td>"
            f"<td>{page.change_count}</td>"
            f'<td class="mono">-{page.deleted_chars} / +{page.inserted_chars}</td>'
            f"<td>{_esc(m_orig)} / {_esc(m_mod)}</td></tr>"
        )
    out.append("</tbody></table></div>")


def _index_page_links(
    page_diffs: Sequence[PageDiffSummary], visual_pages: Sequence[VisualPageResult],
) -> _PageLinks:
    links: dict[tuple[DocumentSide, int], str] = {}
    for prefix, pages in (("page-diff", page_diffs), ("visual-page", visual_pages)):
        for index, page in enumerate(pages, start=1):
            if page.page_original is not None:
                links.setdefault(("original", page.page_original), f"{prefix}-{index}")
            if page.page_modified is not None:
                links.setdefault(("modified", page.page_modified), f"{prefix}-{index}")
    return links


def _write_amount_words(out: _BoundedHtmlBuilder, amount: AmountWordsMismatch) -> None:
    digits_amount = f"{amount.digits_amount:,}".replace(",", ".")
    words_amount = f"{amount.words_amount:,}".replace(",", ".")
    out.append('<dl><dt>Số ghi</dt><dd><bdi>')
    out.append_escaped(amount.digits_text)
    out.append(f"</bdi> ({_esc(digits_amount)} đồng)</dd><dt>Bằng chữ</dt><dd><bdi>")
    out.append_escaped(amount.words_text)
    out.append(f"</bdi></dd><dt>Số đọc được</dt><dd>{_esc(words_amount)} đồng</dd></dl>")


def _write_anomalies_section(
    out: _BoundedHtmlBuilder,
    anomalies: Sequence[HiddenTextAnomaly],
    *,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
    original_format: DocumentFormat = "pdf",
) -> None:
    if not anomalies:
        out.append('<div class="empty-state">Không phát hiện văn bản ẩn, chữ siêu nhỏ, ký tự đánh lừa '
                   'hoặc số tiền bằng số và bằng chữ không khớp.</div>')
        return

    is_docx_original = original_format == "docx" or comparison_mode in ("docx_via_pdf", "docx_vs_pdf")
    out.append(
        '<div class="table-wrap"><table>'
        "<thead><tr>"
        "<th>Mã</th>"
        "<th>Tài liệu</th>"
        "<th>Trang</th>"
        "<th>Loại bất thường</th>"
        "<th>Rủi ro</th>"
        "<th>Mô tả</th>"
        "<th>Trích đoạn</th>"
        "<th>Mã Unicode</th>"
        "<th>Toạ độ (bbox)</th>"
        "</tr></thead><tbody>"
    )
    for anom in anomalies:
        is_original_word = anom.document_side == "original" and is_docx_original
        side_label = (
            "Word Gốc (.docx)" if is_original_word else _SIDE_LABELS.get(anom.document_side, anom.document_side)
        )
        is_word_xml = (
            anom.page_num is None or anom.anomaly_type.value.startswith("docx_")
            or (is_original_word and comparison_mode == "docx_vs_pdf")
        )
        location_label = "XML Word" if is_word_xml else f"Trang {anom.page_num}"
        if anom.anomaly_type is AnomalyType.DOCX_TRACK_CHANGES:
            location_label = "Văn bản Word"
        if anom.amount_words is not None:
            side_label = f"Bản {_VERSION_LETTERS[anom.document_side]}"
            if anom.amount_words.location_kind == "word_text":
                location_label = "Văn bản Word"
            elif anom.amount_words.location_kind == "converted_pdf":
                location_label = f"Trang {anom.page_num} của bản dựng Word"
            else:
                location_label = f"Trang {anom.page_num}"
        anom_label = _ANOMALY_TYPE_LABELS.get(anom.anomaly_type, anom.anomaly_type.value)
        risk_css = _RISK_CSS_CLASS.get(anom.risk_level, "risk-low")
        risk_label = _RISK_LABELS.get(anom.risk_level, anom.risk_level.value)
        out.append('<tr><td class="mono"><bdi>')
        out.append_escaped(anom.id)
        out.append(f"</bdi></td><td>{_esc(side_label)}</td><td>{_esc(location_label)}</td>")
        out.append(f'<td><strong>{_esc(anom_label)}</strong><br><span class="mono">{_esc(anom.anomaly_type.value)}</span></td>')
        out.append(f'<td><span class="badge {risk_css}">{_esc(risk_label)}</span></td><td><bdi>')
        out.append_escaped(anom.description)
        out.append('</bdi></td><td class="mono"><bdi>')
        out.append_escaped(anom.snippet)
        out.append("</bdi>")
        if anom.amount_words is not None:
            _write_amount_words(out, anom.amount_words)
        out.append("</td><td>")
        if anom.codepoints:
            for cp in anom.codepoints:
                out.append('<span class="code-pill mono">')
                out.append_escaped(cp)
                out.append("</span>")
        else:
            out.append("—")
        out.append("</td><td>")
        if anom.bbox is not None:
            out.append(f'<span class="mono">({anom.bbox[0]:.1f}, {anom.bbox[1]:.1f}, {anom.bbox[2]:.1f}, {anom.bbox[3]:.1f})</span>')
        else:
            out.append("—")
        out.append("</td></tr>")
    out.append("</tbody></table></div>")


def _write_change_card(
    out: _BoundedHtmlBuilder,
    change: DiffChange,
    *,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
    page_links: _PageLinks,
) -> None:
    risk_css = _RISK_CSS_CLASS.get(change.risk_level, "risk-low")
    risk_label = _RISK_LABELS.get(change.risk_level, change.risk_level.value)
    change_type_label = _CHANGE_TYPE_LABELS.get(change.change_type, change.change_type.value)
    page_label = _format_page_pair(
        change.page_original, change.page_modified, comparison_mode=comparison_mode
    )
    if change.change_type == ChangeType.SIGNATURE_ADDED:
        page_label = f"Trang {change.page_modified}"
    if change.change_type == ChangeType.MOVED:
        source_document = "văn bản Word" if comparison_mode == "docx_vs_pdf" else "bản A"
        source = (f"trang {change.page_original}" if change.page_original is not None
                  else f"vị trí {change.char_offset_original} trong {source_document}")
        target = (f"trang {change.page_modified}" if change.page_modified is not None
                  else f"vị trí {change.char_offset_modified} trong bản B")
        change_type_label = f"{change_type_label} từ {source} sang {target}"
        page_label = ""
    orig_box_title = "Bản gốc (Word .docx)" if comparison_mode in ("docx_via_pdf", "docx_vs_pdf") else "Bản gốc"
    mod_box_title = "Bản đối chiếu (PDF)" if comparison_mode in ("docx_via_pdf", "docx_vs_pdf") else "Bản đối chiếu"

    out.append(
        f'<article class="change-card {risk_css}">'
        '<div class="change-header"><div class="change-meta">'
        f'<span class="badge {risk_css}">{_esc(risk_label)}</span>'
    )
    if SIGNATURE_APPEARANCE_NOTE in change.risk_reasons:
        out.append('<span class="code-pill" title="')
        out.append_escaped(SIGNATURE_APPEARANCE_NOTE)
        out.append('">Có thể có chữ ký số</span>')
    out.append('<span class="code-pill mono"><bdi>')
    out.append_escaped(change.id)
    out.append(f"</bdi></span><strong>{_esc(change_type_label)}</strong>")
    if page_label:
        out.append(f"<span>• {_esc(page_label)}</span>")
    out.append(
        f'</div><div class="mono">-{change.deleted_chars} / +{change.inserted_chars} ký tự '
        f"(vị trí {change.char_offset_original} → {change.char_offset_modified})</div></div>"
    )
    if change.change_type == ChangeType.MOVED or change.whitespace_only:
        _write_change_page_links(out, change, page_links)
    out.append('<div class="diff-inline mono">')
    if change.context_before:
        out.append('<span class="ctx"><bdi>')
        out.append_escaped(change.context_before, diff_text=True)
        out.append("</bdi></span>")
    if change.tokens:
        _write_tokens(out, change.tokens)
    else:
        if change.original_text:
            out.append('<del class="tok-del"><bdi>')
            out.append_escaped(change.original_text, diff_text=True)
            out.append("</bdi></del>")
        if change.modified_text:
            out.append('<ins class="tok-ins"><bdi>')
            out.append_escaped(change.modified_text, diff_text=True)
            out.append("</bdi></ins>")
    if change.context_after:
        out.append('<span class="ctx"><bdi>')
        out.append_escaped(change.context_after, diff_text=True)
        out.append("</bdi></span>")
    out.append(
        f'</div><div class="side-grid"><div class="side-box"><div class="side-box-title">{_esc(orig_box_title)}</div><div class="mono"><bdi>'
    )
    if change.original_text:
        out.append_escaped(change.original_text, diff_text=True)
    else:
        out.append("<em>(Trống)</em>")
    out.append(
        f'</bdi></div></div><div class="side-box"><div class="side-box-title">{_esc(mod_box_title)}</div><div class="mono"><bdi>'
    )
    if change.modified_text:
        out.append_escaped(change.modified_text, diff_text=True)
    else:
        out.append("<em>(Trống)</em>")
    out.append("</bdi></div></div></div>")
    if change.risk_codes:
        out.append("<div>")
        for code in change.risk_codes:
            out.append('<span class="code-pill mono">')
            out.append_escaped(code)
            out.append("</span>")
        out.append("</div>")
    if change.risk_reasons:
        out.append('<ul class="reasons-list">')
        for reason in change.risk_reasons:
            out.append("<li><bdi>")
            out.append_escaped(reason)
            out.append("</bdi></li>")
        out.append("</ul>")
    out.append("</article>")


def _write_change_page_links(out: _BoundedHtmlBuilder, change: DiffChange, page_links: _PageLinks) -> None:
    links = []
    for side, page_num in (("original", change.page_original), ("modified", change.page_modified)):
        if page_num is not None and (target := page_links.get((side, page_num))):
            links.append(f'<a href="#{_esc(target)}">Xem trang {page_num} bản {_VERSION_LETTERS[side]}</a>')
    if links:
        out.append('<div class="page-links">')
        out.append("".join(links))
        out.append("</div>")


def _write_page_group(
    out: _BoundedHtmlBuilder,
    group: PageGroup,
    changes_by_id: Mapping[str, DiffChange],
    *,
    comparison_mode: ComparisonMode,
    page_links: _PageLinks,
) -> None:
    # Validated child positions also resolve members that specify only a slot.
    original = group.document_side == "original"
    first_changes = [changes_by_id[member.change_ids[0]] for member in group.members]
    member_pages = [change.page_original if original else change.page_modified for change in first_changes]
    pages = list(dict.fromkeys(page for page in member_pages if page is not None))
    span_label = "Khối văn bản"
    if pages:
        consecutive = all(right == left + 1 for left, right in pairwise(pages))
        span_label = (f"Trang {pages[0]}–{pages[-1]}" if len(pages) > 1 and consecutive
                      else f"Trang {', '.join(map(str, pages))}")
    version = _VERSION_LETTERS[group.document_side]
    risk_css = _RISK_CSS_CLASS[group.risk_level]
    risk_label = _RISK_LABELS[group.risk_level]
    out.append(
        f'<details class="change-disclosure"><summary>{_esc(span_label)} chỉ có trong bản {version} '
        f'<span class="badge {risk_css}">{_esc(risk_label)}</span>'
    )
    partial_pages = dict.fromkeys(
        page for page, member in zip(member_pages, group.members) if page is not None and member.partial
    )
    for page_num in partial_pages:
        out.append(f'<span class="group-note">Trang {page_num} có phần nội dung trùng</span>')
    out.append("</summary>")
    for index, (member, page_num, first_change) in enumerate(zip(group.members, member_pages, first_changes), start=1):
        offset = first_change.char_offset_original if original else first_change.char_offset_modified
        location = f"Trang {page_num}" if page_num is not None else f"Khối {index} (vị trí {offset})"
        if member.page_kind is not None:
            location += f" — {_PAGE_KIND_LABELS[member.page_kind]}"
        out.append(f'<section class="group-member"><h3>{_esc(location)}</h3>')
        _write_change_page_links(out, first_change, page_links)
        for change_id in member.change_ids:
            _write_change_card(out, changes_by_id[change_id], comparison_mode=comparison_mode, page_links=page_links)
        out.append("</section>")
    out.append("</details>")


def _write_changes_section(
    out: _BoundedHtmlBuilder,
    items: Sequence[ReportItem],
    whitespace_changes: Sequence[DiffChange],
    changes_by_id: Mapping[str, DiffChange],
    *,
    comparison_mode: ComparisonMode,
    page_links: _PageLinks,
) -> None:
    if not items:
        empty_state = ("Phép so khớp nghiêm ngặt phát hiện sai khác về khoảng trắng."
                       if whitespace_changes else "Không phát hiện sai khác văn bản nào giữa hai tài liệu.")
        out.append(f'<div class="empty-state">{empty_state}</div>')
    for item in items:
        if isinstance(item, PageGroup):
            _write_page_group(out, item, changes_by_id, comparison_mode=comparison_mode, page_links=page_links)
        else:
            _write_change_card(out, item, comparison_mode=comparison_mode, page_links=page_links)
    if whitespace_changes:
        out.append(f'<details class="change-disclosure"><summary>{len(whitespace_changes)} '
                   'khác biệt chỉ do khoảng trắng — đã ẩn</summary>')
        for change in whitespace_changes:
            _write_change_card(out, change, comparison_mode=comparison_mode, page_links=page_links)
        out.append("</details>")


def _summary_clip(
    text: str, limit: int, *, tail: bool = False, context: bool = False,
) -> tuple[str, bool]:
    if limit <= 0:
        return "", bool(text)
    # Translate only the visible slice and count the Unicode markers toward the limit.
    visible = (text[-limit:] if tail else text[:limit]).translate(_DIFF_TEXT_TRANSLATION)
    if len(text) <= limit and len(visible) <= limit:
        # The diff engine caps context at CONTEXT_CHARS, so a full-length context can split a word ("day un").
        edge = visible[:1] if tail else visible[-1:]
        if context and len(text) >= CONTEXT_CHARS and edge.isalnum() and re.search(r"\s\S", visible):
            if tail:
                return "…" + re.sub(r"^\S*\s+", "", visible), True
            trimmed = re.sub(r"\s+\S*$", "", visible)
            if trimmed:
                return trimmed + "…", True
        return visible, False
    if tail:
        window = visible[-limit:]
        boundary = re.search(r"\s", window)
        kept = window[boundary.end():].lstrip() if boundary else ""
        if not kept and limit > 1:
            kept = window[-(limit - 1):]
        return "…" + kept, True
    boundary = re.search(r"\s\S*$", visible[:limit])
    kept = visible[:boundary.start()].rstrip() if boundary else ""
    if not kept and limit > 1:
        kept = visible[:limit - 1]
    return kept + "…", True


def _write_summary_excerpt(
    out: _BoundedHtmlBuilder, change: DiffChange, text: str, *, show_context: bool = True,
) -> None:
    changed, clipped = _summary_clip(text, 120)
    if clipped:
        # A long edit gets a plain preview so the highlighted span always contains the full edit.
        out.append(f'<td><bdi>{_esc(changed)}</bdi></td>')
        return
    if show_context:
        before_limit, extra = divmod(120 - len(changed), 2)
        before, _ = _summary_clip(change.context_before, before_limit, tail=True, context=True)
        after, _ = _summary_clip(change.context_after, before_limit + extra, context=True)
    elif changed:
        before = after = "…"
    else:
        before = after = ""
    out.append('<td><bdi>')
    out.append(f'<span class="ctx">{_esc(before)}</span>' if before else "")
    out.append(f"<strong>{_esc(changed)}</strong>" if changed else "")
    out.append(f'<span class="ctx">{_esc(after)}</span>' if after else "")
    if not (before or changed or after):
        out.append("—")
    out.append("</bdi></td>")


def _clean_summary_phrase(text: str) -> str:
    collapsed = " ".join(text.split())
    return collapsed.strip(" ,.;:") or collapsed


def _summary_note(change: DiffChange) -> str:
    kind = change.change_type
    if kind == ChangeType.PAGE_ADDED:
        return "File 2 có thêm một trang."
    if kind == ChangeType.PAGE_REMOVED:
        return "File 2 đã bỏ một trang."
    if kind == ChangeType.MOVED:
        return "File 2 đã chuyển đoạn này sang vị trí khác."
    if kind == ChangeType.SIGNATURE_ADDED:
        return "File 2 có thêm chữ ký số."

    original, modified = (
        _clean_summary_phrase(text) for text in (change.original_text, change.modified_text)
    )
    before, _ = _summary_clip(original, 55)
    after, _ = _summary_clip(modified, 55)
    if kind == ChangeType.DELETE:
        return f"File 2 đã bỏ cụm “{before}”."
    if kind == ChangeType.INSERT:
        return f"File 2 đã thêm cụm “{after}”."
    if all(re.fullmatch(r"[+−-]?\d+(?:[.,/ -]\d+)*", value) for value in (original, modified)):
        return f"Giá trị đổi từ “{before}” thành “{after}”."
    return f"File 2 thay “{before}” bằng “{after}”."


def _summary_heading(heading: str) -> str:
    heading = heading.translate(_DIFF_TEXT_TRANSLATION)
    clause = re.match(r"(\d+(?:\.\d+)+)(?=$|[\s.:–—(-])\.?\s*(?:[:–—-]\s*)?", heading)
    if clause is None:
        label = heading
    else:
        rest = heading[clause.end():].strip()
        label = f"Điều {clause[1]}"
        if rest:
            label += f" — {rest}"
    return label if len(label) <= 90 else label[:89].rstrip() + "…"


def _unsafe_modified_context_ids(changes: Sequence[DiffChange]) -> set[int]:
    """Return object ids of changes whose File 1 context overlaps another edit on the same page pair."""
    by_page_pair: dict[tuple[int | None, int | None], list[tuple[int, int, int]]] = {}
    for change in changes:
        start = change.char_offset_original
        end = start + len(change.original_text)
        by_page_pair.setdefault((change.page_original, change.page_modified), []).append(
            (id(change), start, end)
        )

    unsafe: set[int] = set()
    for group in by_page_pair.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda item: (item[1], item[2]))
        max_end = group[0][2]
        for change_id, start, end in group[1:]:
            if start - max_end <= CONTEXT_CHARS:
                unsafe.add(change_id)
            if end > max_end:
                max_end = end
        min_start = group[-1][1]
        for change_id, start, end in reversed(group[:-1]):
            if min_start - end <= CONTEXT_CHARS:
                unsafe.add(change_id)
            if start < min_start:
                min_start = start
    return unsafe


def _summary_position(change: DiffChange) -> tuple[float, int]:
    if change.page_original is not None:
        return change.page_original, change.char_offset_original
    if change.page_modified is not None:
        return change.page_modified, change.char_offset_modified
    return float("inf"), change.char_offset_original


def _write_summary(out: _BoundedHtmlBuilder, changes: Sequence[DiffChange]) -> None:
    unsafe_modified_context = _unsafe_modified_context_ids(changes)
    groups: dict[str | int | None, list[DiffChange]] = {}
    low_count = 0
    for change in changes:
        if change.risk_level == RiskLevel.LOW:
            low_count += 1
            continue
        heading = (change.clause_heading or "").strip()
        key = heading or change.page_original or change.page_modified
        groups.setdefault(key, []).append(change)

    def severity(change: DiffChange) -> int:
        return -RISK_SEVERITY_ORDER[change.risk_level]

    ordered = sorted(groups.items(), key=lambda group: (
        min(map(severity, group[1])), min(map(_summary_position, group[1])),
    ))
    out.append('<section class="section" aria-labelledby="report-summary">\n<h2 id="report-summary">Tóm tắt</h2>\n')
    if not changes:
        out.append('<p class="empty-state">Báo cáo chưa có thay đổi để tóm tắt.</p>\n')
    shown = 0
    for number, (key, group) in enumerate(ordered[:12], start=1):
        heading = _summary_heading(key) if isinstance(key, str) else (
            f"Trang {key}" if key is not None else "Không xác định trang"
        )
        rows = sorted(group, key=lambda change: (severity(change), _summary_position(change)))[:6]
        shown += len(rows)
        out.append(
            f'<section class="summary-clause"><h3>{number}. <bdi>{_esc(heading)}</bdi></h3>\n'
            '<div class="table-wrap"><table><thead><tr><th scope="col">Hạng mục</th>'
            '<th scope="col">File 1 (Bản mẫu)</th><th scope="col">File 2 (Bản đối chiếu)</th>'
            '</tr></thead><tbody>\n'
        )
        paragraph_number = 0
        for change in rows:
            if change.change_type == ChangeType.PAGE_ADDED:
                label = "Trang thêm"
            elif change.change_type == ChangeType.PAGE_REMOVED:
                label = "Trang bị bỏ"
            else:
                paragraph_number += 1
                label = f"Đoạn {paragraph_number}"
            out.append(f'<tr><th scope="row">{label}</th>')
            _write_summary_excerpt(out, change, change.original_text)
            _write_summary_excerpt(
                out,
                change,
                change.modified_text,
                show_context=id(change) not in unsafe_modified_context,
            )
            out.append("</tr>\n")
        sentences = list(dict.fromkeys(map(_summary_note, rows)))
        notes = " ".join(f"<bdi>{_esc(sentence)}</bdi>" for sentence in sentences[:4])
        if len(sentences) > 4:
            notes += f" Còn {len(sentences) - 4} thay đổi tương tự."
        out.append(f'</tbody></table></div>\n<p class="summary-note">{notes}</p></section>\n')

    remaining = len(changes) - low_count - shown
    if remaining:
        out.append(f"<p>Còn {remaining} thay đổi — xem phần chi tiết bên dưới.</p>\n")
    if low_count:
        out.append(f"<p>Thay đổi ít rủi ro ({low_count}).</p>\n")
    out.append("</section>\n")


def _write_inline_page_tokens_section(
    out: _BoundedHtmlBuilder,
    page_diffs: Sequence[PageDiffSummary],
    *,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
) -> None:
    pages_with_tokens = [p for p in page_diffs if p.inline_tokens]
    if not pages_with_tokens:
        return

    out.append('\n<section class="section"><h2>Đối chiếu ký tự toàn trang</h2>')
    for page in pages_with_tokens:
        page_label = _format_page_pair(
            page.page_original, page.page_modified, comparison_mode=comparison_mode
        )
        status_label = _PAGE_STATUS_LABELS.get(page.status, page.status)
        out.append(
            '<details class="page-tokens">'
            f"<summary>{_esc(page_label)} — {_esc(status_label)} "
            f"(Khớp nghiêm ngặt: {page.strict_similarity:.2f}%)</summary>"
            '<div class="diff-inline mono">'
        )
        _write_tokens(out, page.inline_tokens)
        out.append("</div></details>")
    out.append("</section>")


def _write_visual_image_pane(
    out: _BoundedHtmlBuilder, title: str, b64_data: str | None, alt_text: str, budget: ReportImageBudget,
) -> None:
    out.append(f'<div class="visual-pane"><div class="visual-pane-title">{_esc(title)}</div>')
    if b64_data is None:
        out.append('<div class="empty-state">Không có ảnh đính kèm.</div>')
    else:
        pixels = None
        if not budget.exhausted and len(b64_data) <= budget.remaining_bytes:
            pixels = _validated_png_pixels(b64_data, budget)
        elif len(b64_data) > budget.remaining_bytes:
            budget.exhausted = True
        if pixels is not None:
            out.append('<img class="visual-img" src="data:image/png;base64,')
            out.append(b64_data)
            out.append('" alt="')
            out.append_escaped(alt_text)
            out.append('">')
        elif budget.exhausted:
            out.append('<div class="empty-state">Ảnh vượt giới hạn nhúng của báo cáo.</div>')
        else:
            out.append(
                '<div class="invalid-img-note">'
                "Dữ liệu ảnh base64 PNG không hợp lệ — đã bị chặn để đảm bảo an toàn."
                "</div>"
            )
    out.append("</div>")


def _write_visual_section(
    out: _BoundedHtmlBuilder,
    visual_pages: Sequence[VisualPageResult],
    *,
    comparison_mode: ComparisonMode = "pdf_vs_pdf",
    docx_converter_engine: DocxConverterEngine | str | None = None,
) -> None:
    if comparison_mode == "docx_vs_pdf":
        out.append(
            '<div class="mode-note">'
            "Chế độ Tầng 2 (Word .docx vs PDF — văn bản thuần): không dựng ảnh gốc từ Word "
            "và không tạo ảnh phủ overlay pixel; hiển thị ảnh xem trước sạch của từng trang PDF trả về "
            "để kiểm tra chữ ký, con dấu và bố cục."
            "</div>"
        )
        if not visual_pages:
            out.append('<div class="empty-state">Báo cáo này không kèm dữ liệu ảnh xem trước trang PDF trả về.</div>')
            return

        warning_slot = out.reserve_slot()
        budget = ReportImageBudget()
        for index, vp in enumerate(visual_pages, start=1):
            page_label = _format_page_pair(
                vp.page_original, vp.page_modified, comparison_mode="docx_vs_pdf"
            )
            out.append(
                f'<article class="visual-card" id="visual-page-{index}"><div class="change-header">'
                f'<div><strong>{_esc(page_label)}</strong> '
                '<span class="badge status-added">Ảnh xem trước (Preview Only)</span></div>'
                f'<div class="mono">Kích thước: {vp.width} × {vp.height} px</div></div>'
                '<div class="visual-grid visual-grid-single">'
            )
            _write_visual_image_pane(
                out,
                "Ảnh xem trước PDF trả về (Modified)",
                vp.modified_png_b64,
                f"Preview - {page_label}",
                budget,
            )
            out.append("</div></article>")

        if budget.exhausted:
            out.fill_slot(
                warning_slot,
                '<div class="warning-box">'
                "<strong>Cảnh báo trong quá trình xử lý:</strong>"
                f"<ul><li><bdi>{_esc(IMAGE_BUDGET_WARNING)}</bdi></li></ul>"
                "</div>",
            )
        return

    if comparison_mode == "docx_via_pdf":
        out.append('<div class="mode-note">Hình ảnh trang ở Tầng 1 (Hybrid): bản gốc Word (.docx) được chuyển sang PDF')
        if docx_converter_engine is not None:
            engine_label = _DOCX_CONVERTER_ENGINE_LABELS.get(
                str(docx_converter_engine), str(docx_converter_engine)
            )
            out.append(" bằng <strong><bdi>")
            out.append_escaped(engine_label)
            out.append("</bdi></strong>")
        out.append(" để so sánh pixel 1:1 với PDF trả về.</div>")

    if not visual_pages:
        out.append('<div class="empty-state">Báo cáo này không kèm dữ liệu ảnh so sánh trực quan.</div>')
        return

    warning_slot = out.reserve_slot()
    budget = ReportImageBudget()
    orig_pane_title = (
        "Word dựng PDF (Original)" if comparison_mode == "docx_via_pdf" else "Trang gốc (Original)"
    )
    mod_pane_title = (
        "PDF trả về (Modified)" if comparison_mode == "docx_via_pdf" else "Trang đối chiếu (Modified)"
    )
    for index, vp in enumerate(visual_pages, start=1):
        page_label = _format_page_pair(
            vp.page_original, vp.page_modified, comparison_mode=comparison_mode
        )
        diff_badge = (
            '<span class="badge risk-high">Phát hiện khác biệt hình ảnh</span>'
            if vp.has_visual_diff
            else '<span class="badge status-matched">Không phát hiện khác biệt hình ảnh</span>'
        )
        size_badge = (
            ' <span class="badge risk-medium">Khác kích thước trang</span>'
            if vp.size_mismatch
            else ""
        )
        out.append(
            f'<article class="visual-card" id="visual-page-{index}"><div class="change-header">'
            f"<div><strong>{_esc(page_label)}</strong> {diff_badge}{size_badge}</div>"
            f'<div class="mono">Pixel khác biệt: {vp.diff_pixel_ratio:.3f}% • '
            f"Kích thước: {vp.width} × {vp.height} px • "
            f"Vùng khoanh: {len(vp.diff_boxes)}</div></div>"
            '<div class="visual-legend">'
            '<span><i class="swatch swatch-del"></i>Đỏ: Nội dung bị xoá</span>'
            '<span><i class="swatch swatch-ins"></i>Xanh lá: Nội dung mới thêm</span>'
            '<span><i class="swatch swatch-mod"></i>Cam: Vùng mực bị thay đổi</span>'
            '</div><div class="visual-grid">'
        )
        _write_visual_image_pane(out, "Ảnh phủ khác biệt (Diff Overlay)", vp.diff_png_b64, f"Diff overlay - {page_label}", budget)
        _write_visual_image_pane(out, orig_pane_title, vp.original_png_b64, f"Original - {page_label}", budget)
        _write_visual_image_pane(out, mod_pane_title, vp.modified_png_b64, f"Modified - {page_label}", budget)
        out.append("</div></article>")

    if budget.exhausted:
        out.fill_slot(
            warning_slot,
            '<div class="warning-box">'
            "<strong>Cảnh báo trong quá trình xử lý:</strong>"
            f"<ul><li><bdi>{_esc(IMAGE_BUDGET_WARNING)}</bdi></li></ul>"
            "</div>",
        )


def render_json_report(report: ComparisonReport) -> str:
    """Serialize a ComparisonReport to formatted UTF-8 JSON."""
    if not isinstance(report, ComparisonReport):
        raise TypeError("report must be a ComparisonReport instance")
    return report.model_dump_json(indent=2)


def render_html_report(report: ComparisonReport, *, max_bytes: int | None = None) -> str:
    """Render a 100% offline, self-contained, XSS-safe UTF-8 HTML report within a byte cap."""
    if not isinstance(report, ComparisonReport):
        raise TypeError("report must be a ComparisonReport instance")

    limit = MAX_HTML_REPORT_BYTES if max_bytes is None else max_bytes
    out = _BoundedHtmlBuilder(limit)

    meta = report.metadata
    sim = report.similarity
    main_items, whitespace_changes = project_report_items(report.changes, report.page_groups)
    risk = summarize_risks(main_items, report.anomalies)
    page_links = _index_page_links(report.page_diffs, report.visual_pages)
    changes_by_id = {change.id: change for change in report.changes} if report.page_groups else {}

    verdict_css = _VERDICT_CSS_CLASS.get(report.verdict, "verdict-review")
    ocr_mode_label = _OCR_MODE_LABELS.get(meta.ocr_mode, meta.ocr_mode.value)
    page_diff_str = f"{meta.page_count_diff:+d}" if meta.page_count_diff != 0 else "0"
    comparison_mode = meta.comparison_mode
    mode_label = _COMPARISON_MODE_LABELS.get(str(comparison_mode), str(comparison_mode))
    docx_mode_label = _DOCX_MODE_LABELS.get(meta.docx_mode, str(meta.docx_mode))
    show_docx_meta = (
        comparison_mode != "pdf_vs_pdf"
        or meta.original_format == "docx"
        or meta.docx_converter_engine is not None
    )
    report_title_prefix = (
        "Báo cáo đối chiếu Word (.docx) &amp; PDF: "
        if show_docx_meta
        else "Báo cáo đối chiếu PDF: "
    )

    strict_status = "Khớp tuyệt đối 100%" if sim.strict_exact_match else "Phát hiện sai khác ký tự"
    norm_status = "Khớp nội dung chuẩn hoá" if sim.normalized_exact_match else "Có khác biệt nội dung"

    out.append(
        "<!DOCTYPE html>\n"
        '<html lang="vi">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:;\">\n"
        f"<title>{report_title_prefix}"
    )
    out.append_escaped(meta.original_filename)
    out.append(" vs ")
    out.append_escaped(meta.modified_filename)
    out.append(
        "</title>\n"
        f"<style>{_REPORT_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="container">\n'
        f'<header class="verdict-banner {verdict_css}">\n'
        '<div class="verdict-kicker">Double Check PDF • Báo cáo đối chiếu hợp đồng cục bộ (100% Offline)</div>\n'
        '<h1 class="verdict-title"><bdi>'
    )
    out.append_escaped(report.verdict_label)
    out.append('</bdi></h1>\n<p class="verdict-summary"><bdi>')
    out.append_escaped(report.verdict_summary)
    out.append(
        '</bdi></p>\n<div class="meta-grid">\n'
        '<div class="meta-item"><span class="meta-label">Tài liệu gốc (Original)</span>'
        '<span class="meta-value"><bdi>'
    )
    out.append_escaped(meta.original_filename)
    out.append(
        '</bdi></span></div>\n'
        '<div class="meta-item"><span class="meta-label">Tài liệu đối chiếu (Modified)</span>'
        '<span class="meta-value"><bdi>'
    )
    out.append_escaped(meta.modified_filename)
    out.append(
        '</bdi></span></div>\n'
        '<div class="meta-item"><span class="meta-label">Chế độ đối chiếu</span>'
        '<span class="meta-value"><bdi>'
    )
    out.append_escaped(mode_label)
    out.append('</bdi> <span class="code-pill mono">')
    out.append_escaped(comparison_mode)
    out.append("</span></span></div>\n")
    if show_docx_meta:
        out.append(
            '<div class="meta-item"><span class="meta-label">Bộ chuyển đổi Word → PDF</span>'
            '<span class="meta-value"><bdi>'
        )
        if meta.docx_converter_engine is not None:
            engine_label = _DOCX_CONVERTER_ENGINE_LABELS.get(
                str(meta.docx_converter_engine), str(meta.docx_converter_engine)
            )
            out.append_escaped(engine_label)
            out.append('</bdi> <span class="code-pill mono">')
            out.append_escaped(meta.docx_converter_engine)
            out.append("</span> • <bdi>")
            out.append_escaped(docx_mode_label)
            out.append("</bdi></span></div>\n")
        else:
            no_engine_text = (
                "Không sử dụng (văn bản thuần)"
                if comparison_mode == "docx_vs_pdf"
                else "Không xác định"
            )
            out.append_escaped(no_engine_text)
            out.append(" • ")
            out.append_escaped(docx_mode_label)
            out.append("</bdi></span></div>\n")
    out.append(
        '<div class="meta-item"><span class="meta-label">Thời điểm kiểm tra</span>'
        '<span class="meta-value mono"><bdi>'
    )
    out.append_escaped(meta.compared_at)
    out.append(
        '</bdi></span></div>\n'
        '<div class="meta-item"><span class="meta-label">Số trang (Gốc / Đối chiếu)</span>'
    )
    if comparison_mode == "docx_vs_pdf":
        out.append(
            f'<span class="meta-value">Word (.docx) / {meta.modified_page_count} trang PDF</span></div>\n'
        )
    elif comparison_mode == "docx_via_pdf":
        out.append(
            f'<span class="meta-value">{meta.original_page_count} (từ Word) / {meta.modified_page_count} '
            f"(chênh lệch: {_esc(page_diff_str)})</span></div>\n"
        )
    else:
        out.append(
            f'<span class="meta-value">{meta.original_page_count} / {meta.modified_page_count} '
            f"(chênh lệch: {_esc(page_diff_str)})</span></div>\n"
        )
    out.append(
        '<div class="meta-item"><span class="meta-label">Chế độ OCR &amp; Ngôn ngữ</span>'
        f'<span class="meta-value">{_esc(ocr_mode_label)} • <bdi>'
    )
    out.append_escaped(meta.ocr_lang)
    out.append(
        '</bdi></span></div>\n'
        '<div class="meta-item"><span class="meta-label">Trang dùng OCR</span>'
        '<span class="meta-value"><bdi>'
    )
    if meta.ocr_used_pages:
        for idx, used_page in enumerate(meta.ocr_used_pages):
            if idx:
                out.append(", ")
            out.append_escaped(used_page)
    else:
        out.append("Không sử dụng OCR")
    out.append("</bdi></span></div>\n</div>")
    _write_warnings(out, meta.warnings, leading_newline=True)
    out.append("\n</header>\n")
    _write_summary(out, report.changes)
    out.append(
        '<section class="kpi-grid" aria-label="Chỉ số tổng quan">\n'
        '<div class="kpi-card">\n'
        '<div class="kpi-label">Độ khớp nghiêm ngặt (Strict)</div>\n'
        f'<div class="kpi-value">{sim.strict_similarity:.2f}%</div>\n'
        f'<div class="kpi-sub">{_esc(strict_status)}</div>\n'
        "</div>\n"
        '<div class="kpi-card">\n'
        '<div class="kpi-label">Độ khớp chuẩn hoá (Normalized)</div>\n'
        f'<div class="kpi-value">{sim.normalized_similarity:.2f}%</div>\n'
        f'<div class="kpi-sub">{_esc(norm_status)}</div>\n'
        "</div>\n"
        '<div class="kpi-card">\n'
        '<div class="kpi-label">Tổng số thay đổi &amp; Bất thường</div>\n'
        f'<div class="kpi-value">{risk.total_changes} / {risk.anomaly_count}</div>\n'
        '<div class="kpi-sub">Mục thay đổi / Bất thường</div>\n'
        "</div>\n"
        '<div class="kpi-card">\n'
        '<div class="kpi-label">Ký tự tài liệu (Gốc → Đối chiếu)</div>\n'
        f'<div class="kpi-value">{sim.original_char_count:,} → {sim.modified_char_count:,}</div>\n'
        f'<div class="kpi-sub mono">Xoá: -{sim.total_deleted_chars:,} • Thêm: +{sim.total_inserted_chars:,}</div>\n'
        "</div>\n"
        "</section>\n"
        '<section class="section">\n'
        "<h2>Phân bố mức độ rủi ro</h2>\n"
        '<div class="risk-strip">\n'
        f'<span class="badge risk-critical">Critical: {risk.critical}</span>\n'
        f'<span class="badge risk-high">High: {risk.high}</span>\n'
        f'<span class="badge risk-medium">Medium: {risk.medium}</span>\n'
        f'<span class="badge risk-low">Low: {risk.low}</span>\n'
        f'<span class="badge status-added">Văn bản ẩn / Bất thường: {risk.anomaly_count}</span>\n'
        "</div>\n"
        "</section>\n"
        '<section class="section">\n'
        "<h2>Tổng hợp đối chiếu theo trang</h2>\n"
    )
    _write_page_diffs_table(out, report.page_diffs, comparison_mode=comparison_mode)
    out.append(
        "\n</section>\n"
        '<section class="section">\n'
        f"<h2>Chữ ẩn &amp; ký tự lạ ({len(report.anomalies)})</h2>\n"
    )
    _write_anomalies_section(
        out,
        report.anomalies,
        comparison_mode=comparison_mode,
        original_format=meta.original_format,
    )
    out.append(
        "\n</section>\n"
        '<section class="section">\n'
        f"<h2>Chi tiết thay đổi &amp; Phân tích rủi ro ({len(main_items)})</h2>\n"
    )
    _write_changes_section(
        out, main_items, whitespace_changes, changes_by_id,
        comparison_mode=comparison_mode, page_links=page_links,
    )
    out.append("\n</section>")
    _write_inline_page_tokens_section(out, report.page_diffs, comparison_mode=comparison_mode)
    visual_section_heading = (
        f"Xem trước trang PDF trả về ({len(report.visual_pages)})"
        if comparison_mode == "docx_vs_pdf"
        else f"So sánh trực quan từng trang ({len(report.visual_pages)})"
    )
    out.append(
        '\n<section class="section">\n'
        f"<h2>{visual_section_heading}</h2>\n"
    )
    _write_visual_section(
        out,
        report.visual_pages,
        comparison_mode=comparison_mode,
        docx_converter_engine=meta.docx_converter_engine,
    )
    out.append(
        "\n</section>\n"
        '<footer class="footer">'
        "Báo cáo được tạo cục bộ bởi Double Check PDF — Không gửi dữ liệu ra mạng bên ngoài."
        "</footer>\n"
        "</main>\n"
        "</body>\n"
        "</html>"
    )
    return out.build()


__all__ = [
    "HTMLReportTooLargeError",
    "MAX_HTML_REPORT_BYTES",
    "PNG_MAGIC",
    "is_valid_base64_png",
    "render_html_report",
    "render_json_report",
    "validate_base64_png",
]
