"""Pydantic v2 data models and enums shared across all pdf_checker modules."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

PageStatus = Literal["matched", "modified", "added", "removed"]
DocumentSide = Literal["original", "modified"]
DocumentFormat = Literal["pdf", "docx"]
ComparisonMode = Literal["pdf_vs_pdf", "docx_via_pdf", "docx_vs_pdf"]
DocxConverterEngine = Literal["ms_word", "libreoffice"]


class DocxMode(str, Enum):
    """Controls how Word (.docx) originals are compared against PDFs."""

    AUTO = "auto"
    TEXT_ONLY = "text_only"


class OcrMode(str, Enum):
    """Controls when Tesseract OCR is executed during PDF text extraction."""

    AUTO = "auto"
    FORCE = "force"
    OFF = "off"


class VisualScope(str, Enum):
    """Controls which pages receive visual pixel-diff rendering during comparison."""

    CHANGED_ONLY = "changed_only"
    ALL = "all"
    NONE = "none"


class ExtractionMethod(str, Enum):
    """Indicates how text was extracted for a single PDF page."""

    DIGITAL = "digital"
    OCR = "ocr"
    EMPTY = "empty"


class RiskLevel(str, Enum):
    """Severity classification for detected changes and hidden-text anomalies."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ChangeType(str, Enum):
    """Classification of a text or page-level diff change."""

    INSERT = "insert"
    DELETE = "delete"
    REPLACE = "replace"
    PAGE_ADDED = "page_added"
    PAGE_REMOVED = "page_removed"


class DiffTokenOp(str, Enum):
    """Token-level operation inside inline/character diffs."""

    EQUAL = "equal"
    INSERT = "insert"
    DELETE = "delete"


class AnomalyType(str, Enum):
    """Forensic hidden-text or deceptive-character anomaly categories."""

    WHITE_OR_CAMOUFLAGED_TEXT = "white_or_camouflaged_text"
    TINY_FONT_TEXT = "tiny_font_text"
    OFF_PAGE_TEXT = "off_page_text"
    INVISIBLE_RENDER_MODE = "invisible_render_mode"
    INVISIBLE_UNICODE = "invisible_unicode"
    BIDI_OVERRIDE = "bidi_override"
    HOMOGLYPH_CHAR = "homoglyph_char"
    DOCX_VANISHED_TEXT = "docx_vanished_text"
    DOCX_TRACK_CHANGES = "docx_track_changes"
    DOCX_HIDDEN_COMMENT = "docx_hidden_comment"


class Verdict(str, Enum):
    """Overall executive verdict of a contract comparison."""

    SAFE_EXACT_MATCH = "SAFE_EXACT_MATCH"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    HIGH_RISK_ALERT = "HIGH_RISK_ALERT"

    @property
    def label(self) -> str:
        """Return the standardized Vietnamese display label for this verdict."""
        return VERDICT_LABELS[self]


VERDICT_LABELS: dict[Verdict, str] = {
    Verdict.SAFE_EXACT_MATCH: "AN TOÀN - KHỚP 100%",
    Verdict.REVIEW_REQUIRED: "CẦN RÀ SOÁT",
    Verdict.HIGH_RISK_ALERT: "CẢNH BÁO RỦI RO CAO",
}


class TextSpan(BaseModel):
    """A single styled text span extracted from a PDF page."""

    text: str
    bbox: tuple[float, float, float, float]
    size: float = Field(ge=0.0)
    color: int = Field(ge=0, le=0xFFFFFF)
    font: str
    flags: int
    render_mode: int | None = None


class PdfLink(BaseModel):
    fingerprint: str
    description: str


class ExtractedPage(BaseModel):
    """Extracted text, spans, and metadata for a 1-based PDF page."""

    page_num: int = Field(ge=1)
    width: float = Field(ge=0.0)
    height: float = Field(ge=0.0)
    raw_text: str
    normalized_text: str
    extraction_method: ExtractionMethod
    spans: list[TextSpan] = Field(default_factory=list)
    image_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)
    incomplete: bool = False
    ocr_status: Literal["not_required", "disabled", "completed", "skipped", "failed"] = "not_required"
    links: list[PdfLink] = Field(default_factory=list)


class ExtractedDocument(BaseModel):
    """Full extracted representation of a PDF or Word (.docx) document."""

    filename: str
    page_count: int = Field(ge=0)
    pages: list[ExtractedPage]
    warnings: list[str] = Field(default_factory=list)
    incomplete: bool = False
    hidden_text_incomplete: bool = False
    interactive_content: list[str] = Field(default_factory=list)
    link_inspection_complete: bool = False
    source_format: DocumentFormat = "pdf"
    docx_headers_footers: list[str] = Field(default_factory=list)


class PageAlignment(BaseModel):
    """Alignment entry pairing pages between original and modified documents."""

    slot_index: int = Field(ge=0)
    page_original: int | None = Field(ge=1)
    page_modified: int | None = Field(ge=1)
    status: PageStatus
    strict_similarity: float = Field(ge=0.0, le=100.0)
    normalized_similarity: float = Field(ge=0.0, le=100.0)
    exact_match: bool
    incomplete: bool = False


class DiffToken(BaseModel):
    """Atomic diff token for inline character/phrase highlighting."""

    op: DiffTokenOp
    text: str


class DiffChange(BaseModel):
    """Detailed text or page difference with surrounding context and risk tags."""

    id: str
    page_original: int | None = Field(ge=1)
    page_modified: int | None = Field(ge=1)
    change_type: ChangeType
    original_text: str
    modified_text: str
    context_before: str
    context_after: str
    char_offset_original: int = Field(ge=0)
    char_offset_modified: int = Field(ge=0)
    deleted_chars: int = Field(ge=0)
    inserted_chars: int = Field(ge=0)
    tokens: list[DiffToken] = Field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.LOW
    risk_codes: list[str] = Field(default_factory=list)
    risk_reasons: list[str] = Field(default_factory=list)


class PageDiffSummary(BaseModel):
    """Per-page diff summary including similarity metrics and inline diff tokens."""

    slot_index: int = Field(ge=0)
    page_original: int | None = Field(ge=1)
    page_modified: int | None = Field(ge=1)
    status: PageStatus
    strict_similarity: float = Field(ge=0.0, le=100.0)
    normalized_similarity: float = Field(ge=0.0, le=100.0)
    exact_match: bool
    change_count: int = Field(ge=0)
    deleted_chars: int = Field(ge=0)
    inserted_chars: int = Field(ge=0)
    extraction_method_original: ExtractionMethod | None = None
    extraction_method_modified: ExtractionMethod | None = None
    inline_tokens: list[DiffToken] = Field(default_factory=list)


class HiddenTextAnomaly(BaseModel):
    """Forensic finding representing hidden text or deceptive Unicode characters."""

    id: str
    document_side: DocumentSide
    page_num: int = Field(ge=1)
    anomaly_type: AnomalyType
    risk_level: RiskLevel
    description: str
    snippet: str
    codepoints: list[str] = Field(default_factory=list)
    bbox: tuple[float, float, float, float] | None = None


class VisualDiffBox(BaseModel):
    """Normalized [0.0..1.0] axis-aligned bounding box highlighting a visual diff region."""

    x0: float = Field(ge=0.0, le=1.0)
    y0: float = Field(ge=0.0, le=1.0)
    x1: float = Field(ge=0.0, le=1.0)
    y1: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_box_order(self) -> VisualDiffBox:
        if self.x1 < self.x0 or self.y1 < self.y0:
            raise ValueError("VisualDiffBox coordinates must satisfy x0 <= x1 and y0 <= y1")
        return self


class VisualPageResult(BaseModel):
    """Pixel-level visual diff metrics, bounding boxes, and optional PNG payloads."""

    page_original: int | None = Field(ge=1)
    page_modified: int | None = Field(ge=1)
    diff_pixel_ratio: float = Field(ge=0.0, le=100.0)
    has_visual_diff: bool
    size_mismatch: bool
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    diff_boxes: list[VisualDiffBox] = Field(default_factory=list)
    original_png_b64: str | None = None
    modified_png_b64: str | None = None
    diff_png_b64: str | None = None
    pixel_exact_match: bool | None = None


class SimilarityMetrics(BaseModel):
    """Document-wide strict and normalized similarity metrics."""

    strict_similarity: float = Field(ge=0.0, le=100.0)
    normalized_similarity: float = Field(ge=0.0, le=100.0)
    strict_exact_match: bool
    normalized_exact_match: bool
    original_char_count: int = Field(ge=0)
    modified_char_count: int = Field(ge=0)
    total_deleted_chars: int = Field(ge=0)
    total_inserted_chars: int = Field(ge=0)


class RiskSummary(BaseModel):
    """Aggregate counts of changes by risk severity and total anomalies."""

    critical: int = Field(default=0, ge=0)
    high: int = Field(default=0, ge=0)
    medium: int = Field(default=0, ge=0)
    low: int = Field(default=0, ge=0)
    anomaly_count: int = Field(default=0, ge=0)
    total_changes: int = Field(default=0, ge=0)


class ComparisonChecks(BaseModel):
    """Evidence available to the verdict, with conservative defaults for older reports."""

    visual_status: Literal["not_checked", "disabled", "completed", "skipped_docx_source"] = "not_checked"
    visual_diff_applicable: bool = True
    visual_exact_match: bool | None = None
    page_sizes_match: bool | None = None
    ocr_required: bool = False
    ocr_complete: bool = False
    extraction_incomplete: bool = False
    diff_incomplete: bool = False
    hidden_text_incomplete: bool = False
    png_budget_exhausted: bool = False
    link_inspection_complete: bool = False
    link_changes: list[str] = Field(default_factory=list)
    unverified_interactive_content: list[str] = Field(default_factory=list)

    @property
    def incomplete(self) -> bool:
        visual_incomplete = self.visual_diff_applicable and (
            self.visual_status != "completed"
            or self.visual_exact_match is None
            or self.page_sizes_match is None
            or self.png_budget_exhausted
        )
        return (
            visual_incomplete
            or not self.ocr_complete
            or self.extraction_incomplete
            or self.diff_incomplete
            or self.hidden_text_incomplete
            or not self.link_inspection_complete
            or bool(self.unverified_interactive_content)
        )


class WorkBudget:
    """A local work quota that can also draw from a shared task quota."""

    def __init__(self, limit: int, shared: WorkBudget | None = None) -> None:
        self.remaining = limit
        self.shared = shared
        self.incomplete = False

    def consume(self, work: int) -> bool:
        if (
            self.incomplete
            or work > self.remaining
            or (self.shared is not None and not self.shared.consume(work))
        ):
            self.incomplete = True
            return False
        self.remaining -= work
        return True


class ComparisonMetadata(BaseModel):
    """Execution metadata for a completed document comparison."""

    compared_at: str
    original_filename: str
    modified_filename: str
    original_page_count: int = Field(ge=0)
    modified_page_count: int = Field(ge=0)
    page_count_diff: int
    ocr_mode: OcrMode
    ocr_lang: str
    ocr_used_pages: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    checks: ComparisonChecks = Field(default_factory=ComparisonChecks)
    incomplete: bool = False
    comparison_mode: ComparisonMode = "pdf_vs_pdf"
    original_format: DocumentFormat = "pdf"
    modified_format: DocumentFormat = "pdf"
    docx_mode: DocxMode = DocxMode.AUTO
    docx_converter_engine: DocxConverterEngine | None = None


class ComparisonReport(BaseModel):
    """Top-level report returned by the comparison service, CLI, and REST API."""

    verdict: Verdict
    verdict_label: str
    verdict_summary: str
    metadata: ComparisonMetadata
    similarity: SimilarityMetrics
    risk_summary: RiskSummary
    page_diffs: list[PageDiffSummary]
    changes: list[DiffChange]
    anomalies: list[HiddenTextAnomaly]
    visual_pages: list[VisualPageResult] = Field(default_factory=list)


__all__ = [
    "AnomalyType",
    "ChangeType",
    "ComparisonChecks",
    "ComparisonMetadata",
    "ComparisonMode",
    "ComparisonReport",
    "DiffChange",
    "DiffToken",
    "DiffTokenOp",
    "DocumentFormat",
    "DocumentSide",
    "DocxConverterEngine",
    "DocxMode",
    "ExtractedDocument",
    "ExtractedPage",
    "ExtractionMethod",
    "HiddenTextAnomaly",
    "OcrMode",
    "PageAlignment",
    "PageDiffSummary",
    "PageStatus",
    "RiskLevel",
    "RiskSummary",
    "SimilarityMetrics",
    "TextSpan",
    "VERDICT_LABELS",
    "Verdict",
    "VisualDiffBox",
    "VisualPageResult",
    "VisualScope",
]
