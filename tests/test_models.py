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
    ComparisonChecks,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    DocxMode,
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
    assert pdf_checker.__version__ == "0.4.0b1"


def test_enum_values_match_spec() -> None:
    assert [e.value for e in OcrMode] == ["auto", "force", "off"]
    assert [e.value for e in VisualScope] == ["changed_only", "all", "none"]
    assert [e.value for e in DocxMode] == ["auto", "text_only"]
    assert [e.value for e in ExtractionMethod] == ["digital", "ocr", "empty"]
    assert [e.value for e in RiskLevel] == ["critical", "high", "medium", "low"]
    assert [e.value for e in ChangeType] == [
        "insert",
        "delete",
        "replace",
        "page_added",
        "page_removed",
        "moved",
        "signature_added",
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
        "docx_vanished_text",
        "docx_track_changes",
        "docx_hidden_comment",
        "amount_words_mismatch",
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


@pytest.fixture
def sample_report() -> ComparisonReport:
    return ComparisonReport(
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


def test_comparison_report_full_json_round_trip(sample_report: ComparisonReport) -> None:
    report = sample_report
    serialized = report.model_dump_json()
    parsed_dict = json.loads(serialized)
    assert parsed_dict["verdict"] == "HIGH_RISK_ALERT"
    assert parsed_dict["metadata"]["ocr_mode"] == "auto"
    assert parsed_dict["changes"][0]["risk_level"] == "critical"
    assert parsed_dict["anomalies"][0]["anomaly_type"] == "invisible_unicode"

    restored = ComparisonReport.model_validate_json(serialized)
    assert restored == report
    assert ComparisonReport.model_validate(report.model_dump(mode="json")) == report

    del parsed_dict["page_groups"]
    del parsed_dict["changes"][0]["whitespace_only"]
    del parsed_dict["anomalies"][0]["amount_words"]
    assert ComparisonReport.model_validate_json(json.dumps(parsed_dict)) == report


@pytest.mark.parametrize(
    ("original", "modified", "before", "after", "change_type", "risk_level", "valid"),
    [
        ("Bên\xa0A", "Bên A", "", "", "replace", "low", True),
        ("x\t\nY", "x\r\nY", "", "", "replace", "low", True),
        ("\t", "", "Bên ", "A", "delete", "low", True),
        ("", " \n ", "Ông/ NGUYỄN HỮU KHOA", "", "insert", "low", True),
        ("", " \n ", "", "Điều 1. Phạm vi", "insert", "low", True),
        (" \n ", "", "Ông/ NGUYỄN HỮU KHOA", "", "delete", "low", True),
        ("", " ", "1", "000 đồng", "insert", "low", False),
        ("a ", "a", "", "b", "delete", "low", False),
        ("a", "a", "", "", "replace", "low", False),
        ("− 1", "- 1", "", "", "replace", "low", False),
        ("a ", "A", "", "", "replace", "low", False),
        ("1 ", "2", "", "", "replace", "low", False),
        ("a\u200b", "a ", "", "", "replace", "low", False),
        ("a\u202e", "a ", "", "", "replace", "low", False),
        ("a\xad", "a ", "", "", "replace", "low", False),
        ("a ", "a", "", "", "replace", "high", False),
        ("a ", "a", "", "", "moved", "low", False),
        ("", " ", "", "", "page_added", "low", False),
    ],
)
def test_whitespace_only_requires_low_text_diff_with_equal_tokens(
    sample_report: ComparisonReport, original: str, modified: str, before: str, after: str,
    change_type: str, risk_level: str, valid: bool,
) -> None:
    payload = sample_report.changes[0].model_dump(mode="json")
    payload.update(
        original_text=original, modified_text=modified, context_before=before,
        context_after=after, change_type=change_type, risk_level=risk_level, whitespace_only=True,
    )
    if valid:
        change = DiffChange.model_validate_json(json.dumps(payload))
        assert change.whitespace_only is True
        assert change.original_text == original and change.modified_text == modified
    else:
        with pytest.raises(ValidationError, match="whitespace_only"):
            DiffChange.model_validate_json(json.dumps(payload))


def test_boundary_whitespace_edits_at_original_edges_do_not_pull_modified_context() -> None:
    from pdf_checker.diff_engine import compute_diff

    doc_a = ExtractedDocument(
        filename="a.docx",
        page_count=1,
        source_format="docx",
        pages=[
            ExtractedPage(
                page_num=1,
                width=595.0,
                height=842.0,
                raw_text="Điều 1. Nội dung\nÔng/ NGUYỄN HỮU KHOA",
                normalized_text="Điều 1. Nội dung Ông/ NGUYỄN HỮU KHOA",
                extraction_method=ExtractionMethod.DIGITAL,
            )
        ],
    )
    doc_b = ExtractedDocument(
        filename="b.pdf",
        page_count=3,
        source_format="pdf",
        pages=[
            ExtractedPage(
                page_num=1,
                width=595.0,
                height=842.0,
                raw_text="Trang bìa\n",
                normalized_text="Trang bìa",
                extraction_method=ExtractionMethod.DIGITAL,
            ),
            ExtractedPage(
                page_num=2,
                width=595.0,
                height=842.0,
                raw_text=" \nĐiều 1. Nội dung\nÔng/ NGUYỄN HỮU KHOA \n   \n",
                normalized_text="Điều 1. Nội dung Ông/ NGUYỄN HỮU KHOA",
                extraction_method=ExtractionMethod.DIGITAL,
            ),
            ExtractedPage(
                page_num=3,
                width=595.0,
                height=842.0,
                raw_text="Công Ty:\nCÔNG TY CP ABC",
                normalized_text="Công Ty: CÔNG TY CP ABC",
                extraction_method=ExtractionMethod.DIGITAL,
            ),
        ],
    )
    result = compute_diff(doc_a, doc_b)
    ws_inserts = [
        c for c in result.changes
        if c.original_text == "" and not c.modified_text.strip()
    ]
    assert ws_inserts
    for chg in ws_inserts:
        assert chg.is_whitespace_only() is True
    # Trailing whitespace on page 2 must not receive page 3 text as context_after.
    trailing = ws_inserts[-1]
    assert trailing.context_after == ""
    assert trailing.context_before.endswith("KHOA")


@pytest.fixture
def grouped_payload(sample_report: ComparisonReport) -> dict:
    payload = sample_report.model_dump(mode="json")
    partial = sample_report.changes[0].model_dump(mode="json")
    partial.update(id="partial", change_type="insert", original_text="", deleted_chars=0)
    added = dict(partial, id="added", change_type="page_added", page_original=None,
                 page_modified=3, original_text="", modified_text="", risk_level="high")
    payload["changes"].extend([partial, added])
    payload["risk_summary"].update(critical=2, high=0, total_changes=2)
    payload["page_groups"] = [{
        "id": "group-modified-partial", "document_side": "modified", "risk_level": "critical",
        "members": [
            {"page_num": 1, "slot_index": 0, "page_kind": "digital_signature",
             "partial": True, "change_ids": ["partial"]},
            {"page_num": 3, "page_kind": "appendix", "change_ids": ["added"]},
        ],
    }]
    return payload


@pytest.mark.parametrize("page_num", [None, 1])
def test_new_report_fields_round_trip(grouped_payload: dict, page_num: int | None) -> None:
    grouped_payload["changes"][0].update(change_type="moved", page_modified=2)
    grouped_payload["page_groups"][0]["members"][0]["page_num"] = page_num
    report = ComparisonReport.model_validate_json(json.dumps(grouped_payload))
    assert report.changes[0].change_type.value == "moved"
    assert (report.changes[0].page_original, report.changes[0].page_modified) == (1, 2)
    group = report.page_groups[0]
    assert group.risk_level is RiskLevel.CRITICAL
    assert [(member.page_num, member.page_kind) for member in group.members] == [
        (page_num, "digital_signature"), (3, "appendix"),
    ]
    assert group.members[0].partial is True and group.members[1].partial is False
    assert ComparisonReport.model_validate_json(report.model_dump_json()) == report


@pytest.mark.parametrize("slot_index", [None, 0])
def test_original_word_group_can_use_offsets_without_a_page(
    grouped_payload: dict, slot_index: int | None,
) -> None:
    grouped_payload["metadata"]["comparison_mode"] = "docx_vs_pdf"
    grouped_payload["metadata"]["original_format"] = "docx"
    grouped_payload["page_diffs"][0]["page_original"] = None
    grouped_payload["changes"][1].update(
        change_type="delete", page_original=None, original_text="Văn bản Word", modified_text="",
    )
    group = grouped_payload["page_groups"][0]
    group.update(document_side="original", members=[{"slot_index": slot_index, "change_ids": ["partial"]}])
    report = ComparisonReport.model_validate_json(json.dumps(grouped_payload))
    assert report.page_groups[0].members[0].page_num is None
    assert report.page_groups[0].members[0].slot_index == slot_index


@pytest.mark.parametrize(
    ("target", "updates", "message"),
    [
        ("group", {"members": []}, "members"),
        ("group", {"document_side": "original"}, "side"),
        ("group", {"risk_level": "high"}, "risk_level"),
        ("member", {"change_ids": []}, "change_ids"),
        ("member", {"change_ids": ["missing"]}, "unknown change"),
        ("member", {"change_ids": ["partial", "partial"]}, "more than once"),
        ("member", {"change_ids": ["chg-0001"]}, "side"),
        ("member", {"page_num": 2, "slot_index": None}, "page"),
        ("member", {"page_num": None, "slot_index": 1}, "page"),
        ("member", {"slot_index": 99}, "slot"),
        ("slot", {"slot_index": 1}, "unique slot indices"),
        ("member", {"page_kind": "signature"}, "page_kind"),
        ("change", {"change_type": "moved"}, "side"),
        ("change", {"id": "added"}, "unique change IDs"),
        ("change", {"original_text": "", "modified_text": " ", "risk_level": "low",
                    "whitespace_only": True}, "whitespace_only"),
    ],
)
def test_report_rejects_invalid_group_relations(
    grouped_payload: dict, target: str, updates: dict, message: str,
) -> None:
    group = grouped_payload["page_groups"][0]
    targets = {
        "group": group,
        "member": group["members"][0],
        "change": grouped_payload["changes"][1],
        "slot": grouped_payload["page_diffs"][0],
    }
    targets[target].update(updates)
    with pytest.raises(ValidationError, match=message):
        ComparisonReport.model_validate_json(json.dumps(grouped_payload))


@pytest.mark.parametrize(("second_group_id", "message"), [("other", "more than once"),
                                                         ("group-modified-partial", "unique group IDs")])
def test_report_rejects_duplicate_group_ownership(
    grouped_payload: dict, second_group_id: str, message: str,
) -> None:
    groups = grouped_payload["page_groups"]
    groups.append(dict(groups[0], id=second_group_id))
    with pytest.raises(ValidationError, match=message):
        ComparisonReport.model_validate_json(json.dumps(grouped_payload))


@pytest.mark.parametrize(
    ("anomaly_updates", "amount_updates", "message"),
    [
        ({}, {}, None),
        ({}, {"location_kind": "converted_pdf", "words_amount": 999_999_999_999_999}, None),
        ({"page_num": None, "bbox": None}, {"location_kind": "word_text"}, None),
        ({"page_num": None}, {"location_kind": "word_text"}, "page_num"),
        ({"page_num": 1}, {"location_kind": "word_text", "digits_amount": 0}, None),
        ({"page_num": None}, {}, "page_num"),
        ({"page_num": None}, {"location_kind": "converted_pdf"}, "page_num"),
        ({"amount_words": None}, {}, "amount_words"),
        ({"anomaly_type": "tiny_font_text"}, {}, "amount_words"),
        ({"risk_level": "high"}, {}, "critical"),
        ({}, {"words_amount": 1_000}, "differ"),
        ({}, {"words_amount": 1_000_000_000_000_000}, "words_amount"),
        ({}, {"digits_amount": -1}, "digits_amount"),
        ({}, {"digits_amount": True}, "digits_amount"),
        ({}, {"digits_amount": 1.5}, "digits_amount"),
        ({}, {"location_kind": "docx"}, "location_kind"),
        ({}, {"location_kind": "word_text"}, "page_num"),
    ],
)
def test_typed_amount_mismatch_payload(
    sample_report: ComparisonReport, anomaly_updates: dict, amount_updates: dict, message: str | None,
) -> None:
    payload = sample_report.anomalies[0].model_dump(mode="json")
    payload.update(
        anomaly_type="amount_words_mismatch", risk_level="critical",
        amount_words=dict(digits_text="1.000 đồng", digits_amount=1_000, words_text="hai nghìn đồng",
                          words_amount=2_000, location_kind="pdf") | amount_updates,
    )
    payload.update(anomaly_updates)
    if message is None:
        anomaly = HiddenTextAnomaly.model_validate_json(json.dumps(payload))
        assert anomaly.amount_words is not None
        assert anomaly.amount_words.model_dump(mode="json") == payload["amount_words"]
        assert HiddenTextAnomaly.model_validate_json(anomaly.model_dump_json()) == anomaly
    else:
        with pytest.raises(ValidationError, match=message):
            HiddenTextAnomaly.model_validate_json(json.dumps(payload))


def test_docx_model_fields_defaults_checks_and_validation() -> None:
    doc_pdf = ExtractedDocument(filename="a.pdf", page_count=0, pages=[])
    doc_docx = ExtractedDocument(
        filename="a.docx",
        page_count=0,
        pages=[],
        source_format="docx",
        docx_headers_footers=["Công ty TNHH ABC"],
    )
    assert doc_pdf.source_format == "pdf"
    assert doc_pdf.docx_headers_footers == []
    doc_pdf.docx_headers_footers.append("isolated")
    assert doc_docx.docx_headers_footers == ["Công ty TNHH ABC"]

    with pytest.raises(ValidationError):
        ExtractedDocument(
            filename="bad.doc",
            page_count=0,
            pages=[],
            source_format="doc",  # type: ignore[arg-type]
        )

    # ComparisonChecks: PDF-vs-PDF requires visual checks when visual_diff_applicable is True.
    complete_pdf_checks = ComparisonChecks(
        visual_status="completed",
        visual_diff_applicable=True,
        visual_exact_match=True,
        page_sizes_match=True,
        ocr_complete=True,
        link_inspection_complete=True,
    )
    assert complete_pdf_checks.incomplete is False

    for bad_visual_kwargs in (
        {"visual_status": "disabled"},
        {"visual_exact_match": None},
        {"page_sizes_match": None},
        {"png_budget_exhausted": True},
    ):
        updated = complete_pdf_checks.model_copy(update=bad_visual_kwargs)
        assert updated.incomplete is True

    # ComparisonChecks: docx_vs_pdf skips visual checks cleanly when visual_diff_applicable is False.
    complete_docx_text_checks = ComparisonChecks(
        visual_status="skipped_docx_source",
        visual_diff_applicable=False,
        visual_exact_match=None,
        page_sizes_match=None,
        png_budget_exhausted=True,
        ocr_complete=True,
        link_inspection_complete=True,
    )
    assert complete_docx_text_checks.incomplete is False

    for bad_non_visual_kwargs in (
        {"ocr_complete": False},
        {"extraction_incomplete": True},
        {"diff_incomplete": True},
        {"hidden_text_incomplete": True},
        {"link_inspection_complete": False},
        {"unverified_interactive_content": ["oleObject"]},
    ):
        updated = complete_docx_text_checks.model_copy(update=bad_non_visual_kwargs)
        assert updated.incomplete is True

    with pytest.raises(ValidationError):
        ComparisonChecks(visual_status="unknown")  # type: ignore[arg-type]

    # ComparisonMetadata defaults and DOCX modes
    meta_default = ComparisonMetadata(
        compared_at="2026-12-16T09:00:00Z",
        original_filename="orig.pdf",
        modified_filename="mod.pdf",
        original_page_count=2,
        modified_page_count=2,
        page_count_diff=0,
        ocr_mode=OcrMode.AUTO,
        ocr_lang="vie+eng",
    )
    assert meta_default.comparison_mode == "pdf_vs_pdf"
    assert meta_default.original_format == "pdf"
    assert meta_default.modified_format == "pdf"
    assert meta_default.docx_mode is DocxMode.AUTO
    assert meta_default.docx_converter_engine is None

    meta_tier1 = ComparisonMetadata(
        compared_at="2026-12-16T09:00:00Z",
        original_filename="orig.docx",
        modified_filename="mod.pdf",
        original_page_count=3,
        modified_page_count=3,
        page_count_diff=0,
        ocr_mode=OcrMode.AUTO,
        ocr_lang="vie+eng",
        comparison_mode="docx_via_pdf",
        original_format="docx",
        modified_format="pdf",
        docx_mode=DocxMode.AUTO,
        docx_converter_engine="libreoffice",
    )
    assert meta_tier1.docx_converter_engine == "libreoffice"

    meta_tier2 = ComparisonMetadata(
        compared_at="2026-12-16T09:00:00Z",
        original_filename="orig.docx",
        modified_filename="mod.pdf",
        original_page_count=0,
        modified_page_count=4,
        page_count_diff=0,
        ocr_mode=OcrMode.OFF,
        ocr_lang="vie+eng",
        comparison_mode="docx_vs_pdf",
        original_format="docx",
        modified_format="pdf",
        docx_mode=DocxMode.TEXT_ONLY,
        docx_converter_engine=None,
    )
    assert meta_tier2.original_page_count == 0
    assert meta_tier2.page_count_diff == 0

    for bad_meta in (
        {"comparison_mode": "word_only"},
        {"original_format": "doc"},
        {"modified_format": "rtf"},
        {"docx_mode": "hybrid"},
        {"docx_converter_engine": "pandoc"},
    ):
        with pytest.raises(ValidationError):
            ComparisonMetadata(
                compared_at="2026-12-16T09:00:00Z",
                original_filename="orig.docx",
                modified_filename="mod.pdf",
                original_page_count=1,
                modified_page_count=1,
                page_count_diff=0,
                ocr_mode=OcrMode.AUTO,
                ocr_lang="vie+eng",
                **bad_meta,  # type: ignore[arg-type]
            )


def test_legacy_pdf_vs_pdf_and_docx_reports_json_round_trip() -> None:
    # Legacy PDF-vs-PDF report JSON without any new DOCX fields must load cleanly.
    legacy_payload = {
        "verdict": "SAFE_EXACT_MATCH",
        "verdict_label": "AN TOÀN - KHỚP 100%",
        "verdict_summary": "Hai văn bản trùng khớp hoàn toàn.",
        "metadata": {
            "compared_at": "2026-01-15T10:00:00Z",
            "original_filename": "old_orig.pdf",
            "modified_filename": "old_mod.pdf",
            "original_page_count": 1,
            "modified_page_count": 1,
            "page_count_diff": 0,
            "ocr_mode": "auto",
            "ocr_lang": "vie+eng",
            "ocr_used_pages": [],
            "warnings": [],
            "checks": {
                "visual_status": "completed",
                "visual_exact_match": True,
                "page_sizes_match": True,
                "ocr_required": False,
                "ocr_complete": True,
                "extraction_incomplete": False,
                "diff_incomplete": False,
                "hidden_text_incomplete": False,
                "png_budget_exhausted": False,
                "link_inspection_complete": True,
                "link_changes": [],
                "unverified_interactive_content": [],
            },
            "incomplete": False,
        },
        "similarity": {
            "strict_similarity": 100.0,
            "normalized_similarity": 100.0,
            "strict_exact_match": True,
            "normalized_exact_match": True,
            "original_char_count": 100,
            "modified_char_count": 100,
            "total_deleted_chars": 0,
            "total_inserted_chars": 0,
        },
        "risk_summary": {
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
            "anomaly_count": 0,
            "total_changes": 0,
        },
        "page_diffs": [],
        "changes": [],
        "anomalies": [],
        "visual_pages": [],
    }
    legacy_report = ComparisonReport.model_validate_json(json.dumps(legacy_payload))
    assert legacy_report.metadata.comparison_mode == "pdf_vs_pdf"
    assert legacy_report.metadata.original_format == "pdf"
    assert legacy_report.metadata.modified_format == "pdf"
    assert legacy_report.metadata.docx_mode is DocxMode.AUTO
    assert legacy_report.metadata.docx_converter_engine is None
    assert legacy_report.metadata.checks.visual_diff_applicable is True
    assert legacy_report.metadata.checks.incomplete is False

    # DOCX report with all three new Word anomaly types round-trips cleanly.
    docx_report = ComparisonReport(
        verdict=Verdict.HIGH_RISK_ALERT,
        verdict_label=Verdict.HIGH_RISK_ALERT.label,
        verdict_summary="Phát hiện nội dung ẩn trong tệp Word gốc.",
        metadata=ComparisonMetadata(
            compared_at="2026-12-16T09:15:00Z",
            original_filename="hop_dong.docx",
            modified_filename="hop_dong_ky.pdf",
            original_page_count=0,
            modified_page_count=2,
            page_count_diff=0,
            ocr_mode=OcrMode.AUTO,
            ocr_lang="vie+eng",
            comparison_mode="docx_vs_pdf",
            original_format="docx",
            modified_format="pdf",
            docx_mode=DocxMode.TEXT_ONLY,
            docx_converter_engine=None,
            checks=ComparisonChecks(
                visual_status="skipped_docx_source",
                visual_diff_applicable=False,
                ocr_complete=True,
                link_inspection_complete=True,
            ),
        ),
        similarity=SimilarityMetrics(
            strict_similarity=99.0,
            normalized_similarity=99.5,
            strict_exact_match=False,
            normalized_exact_match=False,
            original_char_count=500,
            modified_char_count=502,
            total_deleted_chars=0,
            total_inserted_chars=2,
        ),
        risk_summary=RiskSummary(critical=1, high=1, medium=1, anomaly_count=3),
        page_diffs=[],
        changes=[],
        anomalies=[
            HiddenTextAnomaly(
                id="anom-docx-1",
                document_side="original",
                page_num=1,
                anomaly_type=AnomalyType.DOCX_VANISHED_TEXT,
                risk_level=RiskLevel.CRITICAL,
                description="Văn bản ẩn w:vanish trong Word",
                snippet="Điều khoản miễn trừ ẩn",
            ),
            HiddenTextAnomaly(
                id="anom-docx-2",
                document_side="original",
                page_num=1,
                anomaly_type=AnomalyType.DOCX_TRACK_CHANGES,
                risk_level=RiskLevel.HIGH,
                description="Track Changes chưa chấp nhận",
                snippet="20% -> 5%",
            ),
            HiddenTextAnomaly(
                id="anom-docx-3",
                document_side="original",
                page_num=1,
                anomaly_type=AnomalyType.DOCX_HIDDEN_COMMENT,
                risk_level=RiskLevel.MEDIUM,
                description="Comment ẩn trong Word",
                snippet="Lưu ý nội bộ",
            ),
        ],
    )
    serialized = docx_report.model_dump_json()
    reloaded = ComparisonReport.model_validate_json(serialized)
    assert reloaded == docx_report
    assert reloaded.metadata.checks.incomplete is False
