"""Unit tests for pdf_checker.models enums, validation, defaults, and JSON round-trip."""

from __future__ import annotations

import json
import pytest
from pydantic import ValidationError

import pdf_checker
from pdf_checker.models import (
    VERDICT_LABELS,
    AnomalyType,
    ChangeType,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageAlignment,
    PageDiffSummary,
    RiskLevel,
    RiskSummary,
    SimilarityMetrics,
    TextSpan,
    Verdict,
    VisualDiffBox,
    VisualPageResult,
    VisualScope,
)


def test_package_version() -> None:
    assert pdf_checker.__version__ == "0.1.0"


def test_enum_values_match_spec() -> None:
    assert [e.value for e in OcrMode] == ["auto", "force", "off"]
    assert [e.value for e in VisualScope] == ["changed_only", "all", "none"]
    assert [e.value for e in ExtractionMethod] == ["digital", "ocr", "empty"]
    assert [e.value for e in RiskLevel] == ["critical", "high", "medium", "low"]
    assert [e.value for e in ChangeType] == [
        "insert",
        "delete",
        "replace",
        "page_added",
        "page_removed",
    ]
    assert [e.value for e in DiffTokenOp] == ["equal", "insert", "delete"]
    assert [e.value for e in AnomalyType] == [
        "white_or_camouflaged_text",
        "tiny_font_text",
        "off_page_text",
        "invisible_render_mode",
        "invisible_unicode",
        "bidi_override",
        "homoglyph_char",
    ]
    assert [e.value for e in Verdict] == [
        "SAFE_EXACT_MATCH",
        "REVIEW_REQUIRED",
        "HIGH_RISK_ALERT",
    ]
    assert Verdict.SAFE_EXACT_MATCH.label == "AN TOÀN - KHỚP 100%"
    assert Verdict.REVIEW_REQUIRED.label == "CẦN RÀ SOÁT"
    assert Verdict.HIGH_RISK_ALERT.label == "CẢNH BÁO RỦI RO CAO"
    assert set(VERDICT_LABELS.keys()) == set(Verdict)


def test_model_defaults_and_isolated_list_factories() -> None:
    span = TextSpan(
        text="Điều 1",
        bbox=(10.0, 20.0, 100.0, 35.0),
        size=12.0,
        color=0x000000,
        font="Helvetica",
        flags=0,
    )
    assert span.render_mode is None

    page_a = ExtractedPage(
        page_num=1,
        width=595.0,
        height=842.0,
        raw_text="Hợp đồng",
        normalized_text="Hợp đồng",
        extraction_method=ExtractionMethod.DIGITAL,
    )
    page_b = ExtractedPage(
        page_num=2,
        width=595.0,
        height=842.0,
        raw_text="",
        normalized_text="",
        extraction_method=ExtractionMethod.EMPTY,
    )
    assert page_a.spans == []
    assert page_a.image_count == 0
    assert page_a.warnings == []
    page_a.warnings.append("w1")
    assert page_b.warnings == []

    doc = ExtractedDocument(filename="contract.pdf", page_count=1, pages=[page_a])
    assert doc.warnings == []

    chg = DiffChange(
        id="chg-0001",
        page_original=1,
        page_modified=1,
        change_type=ChangeType.REPLACE,
        original_text="10%",
        modified_text="15%",
        context_before="Phạt vi phạm ",
        context_after=" giá trị hợp đồng",
        char_offset_original=13,
        char_offset_modified=13,
        deleted_chars=3,
        inserted_chars=3,
    )
    assert chg.tokens == []
    assert chg.risk_level is RiskLevel.LOW
    assert chg.risk_codes == []
    assert chg.risk_reasons == []

    page_summary = PageDiffSummary(
        slot_index=0,
        page_original=1,
        page_modified=1,
        status="matched",
        strict_similarity=100.0,
        normalized_similarity=100.0,
        exact_match=True,
        change_count=0,
        deleted_chars=0,
        inserted_chars=0,
    )
    assert page_summary.extraction_method_original is None
    assert page_summary.extraction_method_modified is None
    assert page_summary.inline_tokens == []

    anomaly = HiddenTextAnomaly(
        id="anom-0001",
        document_side="modified",
        page_num=1,
        anomaly_type=AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
        risk_level=RiskLevel.CRITICAL,
        description="White text on white background",
        snippet="Miễn trừ trách nhiệm",
    )
    assert anomaly.codepoints == []
    assert anomaly.bbox is None

    visual = VisualPageResult(
        page_original=1,
        page_modified=1,
        diff_pixel_ratio=0.0,
        has_visual_diff=False,
        size_mismatch=False,
        width=992,
        height=1403,
    )
    assert visual.diff_boxes == []
    assert visual.original_png_b64 is None
    assert visual.modified_png_b64 is None
    assert visual.diff_png_b64 is None

    risk = RiskSummary()
    assert risk.critical == 0
    assert risk.high == 0
    assert risk.medium == 0
    assert risk.low == 0
    assert risk.anomaly_count == 0
    assert risk.total_changes == 0

    meta = ComparisonMetadata(
        compared_at="2026-01-01T00:00:00Z",
        original_filename="orig.pdf",
        modified_filename="mod.pdf",
        original_page_count=2,
        modified_page_count=1,
        page_count_diff=-1,
        ocr_mode=OcrMode.AUTO,
        ocr_lang="vie+eng",
    )
    assert meta.ocr_used_pages == []
    assert meta.warnings == []


def test_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValidationError):
        TextSpan(
            text="bad color",
            bbox=(0.0, 0.0, 10.0, 10.0),
            size=10.0,
            color=0x1000000,
            font="Arial",
            flags=0,
        )

    with pytest.raises(ValidationError):
        TextSpan(
            text="negative size",
            bbox=(0.0, 0.0, 10.0, 10.0),
            size=-1.0,
            color=0,
            font="Arial",
            flags=0,
        )

    with pytest.raises(ValidationError):
        ExtractedPage(
            page_num=0,
            width=595.0,
            height=842.0,
            raw_text="",
            normalized_text="",
            extraction_method=ExtractionMethod.DIGITAL,
        )

    with pytest.raises(ValidationError):
        PageAlignment(
            slot_index=0,
            page_original=0,
            page_modified=1,
            status="matched",
            strict_similarity=100.0,
            normalized_similarity=100.0,
            exact_match=True,
        )

    with pytest.raises(ValidationError):
        PageAlignment(
            slot_index=0,
            page_original=1,
            page_modified=1,
            status="unknown",  # type: ignore[arg-type]
            strict_similarity=100.0,
            normalized_similarity=100.0,
            exact_match=True,
        )

    with pytest.raises(ValidationError):
        SimilarityMetrics(
            strict_similarity=100.5,
            normalized_similarity=100.0,
            strict_exact_match=False,
            normalized_exact_match=False,
            original_char_count=10,
            modified_char_count=10,
            total_deleted_chars=0,
            total_inserted_chars=0,
        )

    with pytest.raises(ValidationError):
        VisualDiffBox(x0=0.6, y0=0.1, x1=0.4, y1=0.2)

    with pytest.raises(ValidationError):
        VisualDiffBox(x0=0.1, y0=0.1, x1=1.2, y1=0.2)

    with pytest.raises(ValidationError):
        HiddenTextAnomaly(
            id="anom-1",
            document_side="both",  # type: ignore[arg-type]
            page_num=1,
            anomaly_type=AnomalyType.BIDI_OVERRIDE,
            risk_level=RiskLevel.CRITICAL,
            description="bidi",
            snippet="\u202e",
        )


def test_extracted_document_and_alignment_json_round_trip() -> None:
    doc = ExtractedDocument(
        filename="hop_dong_goc.pdf",
        page_count=1,
        pages=[
            ExtractedPage(
                page_num=1,
                width=595.28,
                height=841.89,
                raw_text="Giá trị hợp đồng: 100.000.000 VNĐ",
                normalized_text="Giá trị hợp đồng: 100.000.000 VNĐ",
                extraction_method=ExtractionMethod.DIGITAL,
                spans=[
                    TextSpan(
                        text="100.000.000 VNĐ",
                        bbox=(120.5, 200.0, 260.0, 214.0),
                        size=11.5,
                        color=0x112233,
                        font="Times-Roman",
                        flags=4,
                        render_mode=0,
                    )
                ],
                image_count=1,
                warnings=[],
            )
        ],
    )
    reloaded_doc = ExtractedDocument.model_validate_json(doc.model_dump_json())
    assert reloaded_doc == doc

    alignment = PageAlignment(
        slot_index=0,
        page_original=1,
        page_modified=None,
        status="removed",
        strict_similarity=0.0,
        normalized_similarity=0.0,
        exact_match=False,
    )
    reloaded_alignment = PageAlignment.model_validate_json(alignment.model_dump_json())
    assert reloaded_alignment == alignment


def test_comparison_report_full_json_round_trip() -> None:
    report = ComparisonReport(
        verdict=Verdict.HIGH_RISK_ALERT,
        verdict_label=Verdict.HIGH_RISK_ALERT.label,
        verdict_summary="Phát hiện thay đổi rủi ro cao tại Điều 5 và văn bản ẩn.",
        metadata=ComparisonMetadata(
            compared_at="2026-12-16T04:00:00Z",
            original_filename="hop_dong_goc.pdf",
            modified_filename="hop_dong_ncc.pdf",
            original_page_count=2,
            modified_page_count=3,
            page_count_diff=1,
            ocr_mode=OcrMode.AUTO,
            ocr_lang="vie+eng",
            ocr_used_pages=["modified:3"],
            warnings=["Page 3 processed via OCR"],
        ),
        similarity=SimilarityMetrics(
            strict_similarity=98.45,
            normalized_similarity=98.72,
            strict_exact_match=False,
            normalized_exact_match=False,
            original_char_count=2400,
            modified_char_count=2460,
            total_deleted_chars=12,
            total_inserted_chars=72,
        ),
        risk_summary=RiskSummary(
            critical=2,
            high=1,
            medium=0,
            low=0,
            anomaly_count=1,
            total_changes=3,
        ),
        page_diffs=[
            PageDiffSummary(
                slot_index=0,
                page_original=1,
                page_modified=1,
                status="modified",
                strict_similarity=99.12,
                normalized_similarity=99.5,
                exact_match=False,
                change_count=1,
                deleted_chars=2,
                inserted_chars=2,
                extraction_method_original=ExtractionMethod.DIGITAL,
                extraction_method_modified=ExtractionMethod.DIGITAL,
                inline_tokens=[
                    DiffToken(op=DiffTokenOp.EQUAL, text="Phạt "),
                    DiffToken(op=DiffTokenOp.DELETE, text="10%"),
                    DiffToken(op=DiffTokenOp.INSERT, text="2%"),
                ],
            ),
            PageDiffSummary(
                slot_index=1,
                page_original=None,
                page_modified=3,
                status="added",
                strict_similarity=0.0,
                normalized_similarity=0.0,
                exact_match=False,
                change_count=1,
                deleted_chars=0,
                inserted_chars=50,
                extraction_method_original=None,
                extraction_method_modified=ExtractionMethod.OCR,
                inline_tokens=[DiffToken(op=DiffTokenOp.INSERT, text="Phụ lục bổ sung")],
            ),
        ],
        changes=[
            DiffChange(
                id="chg-0001",
                page_original=1,
                page_modified=1,
                change_type=ChangeType.REPLACE,
                original_text="10%",
                modified_text="2%",
                context_before="Bên B chịu mức phạt ",
                context_after=" tổng giá trị hợp đồng.",
                char_offset_original=20,
                char_offset_modified=20,
                deleted_chars=3,
                inserted_chars=2,
                tokens=[
                    DiffToken(op=DiffTokenOp.DELETE, text="10"),
                    DiffToken(op=DiffTokenOp.INSERT, text="2"),
                    DiffToken(op=DiffTokenOp.EQUAL, text="%"),
                ],
                risk_level=RiskLevel.CRITICAL,
                risk_codes=["FINANCIAL_OR_PERCENT_CHANGED"],
                risk_reasons=["Thay đổi tỷ lệ phần trăm trong điều khoản phạt"],
            )
        ],
        anomalies=[
            HiddenTextAnomaly(
                id="anom-0001",
                document_side="modified",
                page_num=2,
                anomaly_type=AnomalyType.INVISIBLE_UNICODE,
                risk_level=RiskLevel.HIGH,
                description="Phát hiện ký tự zero-width",
                snippet="không\u200b hoàn lại",
                codepoints=["U+200B"],
                bbox=(50.0, 100.0, 200.0, 112.0),
            )
        ],
        visual_pages=[
            VisualPageResult(
                page_original=1,
                page_modified=1,
                diff_pixel_ratio=0.452,
                has_visual_diff=True,
                size_mismatch=False,
                width=992,
                height=1403,
                diff_boxes=[VisualDiffBox(x0=0.1, y0=0.2, x1=0.35, y1=0.25)],
                original_png_b64="iVBORw0KGgo=",
                modified_png_b64="iVBORw0KGgo=",
                diff_png_b64="iVBORw0KGgo=",
            )
        ],
    )

    serialized = report.model_dump_json()
    parsed_dict = json.loads(serialized)
    assert parsed_dict["verdict"] == "HIGH_RISK_ALERT"
    assert parsed_dict["metadata"]["ocr_mode"] == "auto"
    assert parsed_dict["changes"][0]["risk_level"] == "critical"
    assert parsed_dict["anomalies"][0]["anomaly_type"] == "invisible_unicode"

    restored = ComparisonReport.model_validate_json(serialized)
    assert restored == report
    assert ComparisonReport.model_validate(report.model_dump(mode="json")) == report
