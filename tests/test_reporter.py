"""Unit tests for XSS-safe HTML report generation and UTF-8 JSON serialization."""

from __future__ import annotations

import base64
import binascii
import html
import io
import json
import re
from html.parser import HTMLParser
from struct import pack

import pytest
from PIL import Image

import pdf_checker.reporter as reporter_module
from pdf_checker.models import (
    AmountLocationKind,
    AmountWordsMismatch,
    AnomalyType,
    ChangeType,
    ComparisonChecks,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    DocumentSide,
    DocxConverterEngine,
    DocxMode,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageDiffSummary,
    PageGroup,
    PageGroupMember,
    RiskLevel,
    RiskSummary,
    SimilarityMetrics,
    Verdict,
    VisualDiffBox,
    VisualPageResult,
)
from pdf_checker.reporter import (
    MAX_HTML_REPORT_BYTES,
    HTMLReportTooLargeError,
    is_valid_base64_png,
    render_html_report,
    render_json_report,
    validate_base64_png,
)
from pdf_checker.security import PdfSecurityError


class _DomAuditParser(HTMLParser):
    """Lightweight HTML parser that audits tags and attributes for XSS / external refs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tags: list[str] = []
        self.attrs_by_tag: list[tuple[str, list[tuple[str, str | None]]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        self.tags.append(lower_tag)
        self.attrs_by_tag.append((lower_tag, [(k.lower(), v) for k, v in attrs]))


def _make_valid_png_b64(color: tuple[int, int, int] = (239, 68, 68)) -> str:
    """Create a genuine 4x4 RGB PNG image encoded as pure base64."""
    img = Image.new("RGB", (4, 4), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _build_sample_report(
    *,
    verdict: Verdict = Verdict.HIGH_RISK_ALERT,
    include_visual: bool = True,
    png_b64: str | None = None,
) -> ComparisonReport:
    """Build a realistic Vietnamese contract ComparisonReport fixture."""
    valid_png = png_b64 if png_b64 is not None else _make_valid_png_b64()
    visual_pages = (
        [
            VisualPageResult(
                page_original=1,
                page_modified=1,
                diff_pixel_ratio=1.255,
                has_visual_diff=True,
                size_mismatch=False,
                width=992,
                height=1403,
                diff_boxes=[VisualDiffBox(x0=0.1, y0=0.2, x1=0.6, y1=0.35)],
                original_png_b64=valid_png,
                modified_png_b64=valid_png,
                diff_png_b64=valid_png,
            )
        ]
        if include_visual
        else []
    )
    return ComparisonReport(
        verdict=verdict,
        verdict_label=verdict.label,
        verdict_summary=(
            "Phát hiện thay đổi nghiêm trọng về giá trị hợp đồng (VNĐ), tỷ lệ phạt vi phạm "
            "và phủ định điều khoản chấm dứt hợp đồng."
        ),
        metadata=ComparisonMetadata(
            compared_at="2026-03-15T09:30:00+07:00",
            original_filename="Hợp_đồng_dịch_vụ_bản_gốc.pdf",
            modified_filename="Hợp_đồng_dịch_vụ_nhà_cung_cấp_ký.pdf",
            original_page_count=2,
            modified_page_count=2,
            page_count_diff=0,
            ocr_mode=OcrMode.AUTO,
            ocr_lang="vie+eng",
            ocr_used_pages=["modified:2"],
            warnings=["Trang 2 bản đối chiếu được nhận dạng qua OCR cục bộ."],
        ),
        similarity=SimilarityMetrics(
            strict_similarity=98.42,
            normalized_similarity=98.85,
            strict_exact_match=False,
            normalized_exact_match=False,
            original_char_count=1250,
            modified_char_count=1262,
            total_deleted_chars=12,
            total_inserted_chars=24,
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
                strict_similarity=97.10,
                normalized_similarity=97.60,
                exact_match=False,
                change_count=2,
                deleted_chars=8,
                inserted_chars=16,
                extraction_method_original=ExtractionMethod.DIGITAL,
                extraction_method_modified=ExtractionMethod.DIGITAL,
                inline_tokens=[
                    DiffToken(op=DiffTokenOp.EQUAL, text="Tổng giá trị hợp đồng là "),
                    DiffToken(op=DiffTokenOp.DELETE, text="500.000.000 VNĐ"),
                    DiffToken(op=DiffTokenOp.INSERT, text="550.000.000 VNĐ"),
                    DiffToken(op=DiffTokenOp.EQUAL, text=" (đã bao gồm VAT 10%)."),
                ],
            ),
            PageDiffSummary(
                slot_index=1,
                page_original=2,
                page_modified=2,
                status="matched",
                strict_similarity=100.0,
                normalized_similarity=100.0,
                exact_match=True,
                change_count=0,
                deleted_chars=0,
                inserted_chars=0,
                extraction_method_original=ExtractionMethod.DIGITAL,
                extraction_method_modified=ExtractionMethod.OCR,
                inline_tokens=[],
            ),
        ],
        changes=[
            DiffChange(
                id="chg-0001",
                page_original=1,
                page_modified=1,
                change_type=ChangeType.REPLACE,
                original_text="500.000.000 VNĐ",
                modified_text="550.000.000 VNĐ",
                context_before="Tổng giá trị hợp đồng là ",
                context_after=" (đã bao gồm thuế VAT 10%).",
                char_offset_original=120,
                char_offset_modified=120,
                deleted_chars=1,
                inserted_chars=1,
                tokens=[
                    DiffToken(op=DiffTokenOp.EQUAL, text="5"),
                    DiffToken(op=DiffTokenOp.DELETE, text="0"),
                    DiffToken(op=DiffTokenOp.INSERT, text="5"),
                    DiffToken(op=DiffTokenOp.EQUAL, text="0.000.000 VNĐ"),
                ],
                risk_level=RiskLevel.CRITICAL,
                risk_codes=["FINANCIAL_OR_PERCENT_CHANGED"],
                risk_reasons=["Thay đổi số tiền / giá trị hợp đồng bằng VNĐ."],
            ),
            DiffChange(
                id="chg-0002",
                page_original=1,
                page_modified=1,
                change_type=ChangeType.DELETE,
                original_text="không ",
                modified_text="",
                context_before="Bên B ",
                context_after="được đơn phương chấm dứt hợp đồng trước thời hạn.",
                char_offset_original=340,
                char_offset_modified=340,
                deleted_chars=6,
                inserted_chars=0,
                tokens=[],
                risk_level=RiskLevel.CRITICAL,
                risk_codes=["NEGATION_FLIP"],
                risk_reasons=["Xoá từ phủ định 'không' làm đảo ngược nghĩa vụ pháp lý."],
            ),
            DiffChange(
                id="chg-0003",
                page_original=None,
                page_modified=2,
                change_type=ChangeType.PAGE_ADDED,
                original_text="",
                modified_text="Phụ lục bổ sung phí dịch vụ.",
                context_before="",
                context_after="",
                char_offset_original=0,
                char_offset_modified=0,
                deleted_chars=0,
                inserted_chars=28,
                tokens=[DiffToken(op=DiffTokenOp.INSERT, text="Phụ lục bổ sung phí dịch vụ.")],
                risk_level=RiskLevel.HIGH,
                risk_codes=["SUBSTANTIAL_CLAUSE_CHANGE"],
                risk_reasons=["Thêm trang hoặc điều khoản mới."],
            ),
        ],
        anomalies=[
            HiddenTextAnomaly(
                id="anom-0001",
                document_side="modified",
                page_num=1,
                anomaly_type=AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
                risk_level=RiskLevel.CRITICAL,
                description="Phát hiện văn bản màu trắng trên nền trắng.",
                snippet="Bên A đồng ý tự động gia hạn 5 năm",
                codepoints=["U+200B", "U+202E"],
                bbox=(50.0, 720.5, 420.0, 735.0),
            )
        ],
        visual_pages=visual_pages,
    )


class TestJsonReport:
    """Tests for UTF-8 JSON report serialization and lossless round-trip."""

    def test_json_round_trip_preserves_full_model(self) -> None:
        report = _build_sample_report()
        serialized = render_json_report(report)

        parsed_dict = json.loads(serialized)
        assert parsed_dict["verdict"] == "HIGH_RISK_ALERT"
        assert parsed_dict["metadata"]["original_filename"] == "Hợp_đồng_dịch_vụ_bản_gốc.pdf"
        assert "500.000.000 VNĐ" in serialized

        restored = ComparisonReport.model_validate_json(serialized)
        assert restored == report

    def test_json_report_is_pretty_indented(self) -> None:
        report = _build_sample_report(include_visual=False)
        serialized = render_json_report(report)
        assert "\n  \"verdict\":" in serialized

    def test_json_report_rejects_non_report_type(self) -> None:
        with pytest.raises(TypeError, match="ComparisonReport"):
            render_json_report({"verdict": "SAFE_EXACT_MATCH"})  # type: ignore[arg-type]


class TestBase64PngValidation:
    """Tests for strict base64 PNG validation."""

    def test_accepts_valid_pillow_png_base64(self) -> None:
        valid_b64 = _make_valid_png_b64()
        assert validate_base64_png(valid_b64) == valid_b64
        assert is_valid_base64_png(valid_b64) is True

    def test_rejects_truncated_corrupt_and_oversized_pngs(self) -> None:
        png = base64.b64decode(_make_valid_png_b64())
        assert validate_base64_png(base64.b64encode(png[:-12]).decode("ascii")) is None
        corrupt = bytearray(png)
        corrupt[png.index(b"IDAT") + 4] ^= 1
        assert validate_base64_png(base64.b64encode(corrupt).decode("ascii")) is None
        oversized_header = png[12:16] + pack(">II", 20_000, 20_000) + png[24:29]
        oversized = png[:12] + oversized_header + pack(">I", binascii.crc32(oversized_header)) + png[33:]
        assert validate_base64_png(base64.b64encode(oversized).decode("ascii")) is None

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            "",
            "   ",
            "not-base64!!!",
            base64.b64encode(b"<svg onload=alert(1)></svg>").decode("ascii"),
            base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii"),
            base64.b64encode(b"plain text without png magic").decode("ascii"),
            'iVBORw0KGgo=" onerror="alert(1)',
            '"><script>alert(1)</script>',
            "data:image/png;base64," + _make_valid_png_b64(),
            _make_valid_png_b64() + "\n",
            " " + _make_valid_png_b64(),
            "iVBORw0KGgo",  # length not multiple of 4
            "iVBORw0=KGgo",  # padding char in middle
        ],
    )
    def test_rejects_invalid_or_malicious_base64_png(self, payload: str | None) -> None:
        assert validate_base64_png(payload) is None
        assert is_valid_base64_png(payload) is False


class TestHtmlReportRendering:
    @pytest.mark.parametrize("limit", ["bytes", "pixels"])
    def test_html_enforces_aggregate_image_limits(self, limit: str, monkeypatch: pytest.MonkeyPatch) -> None:
        png = _make_valid_png_b64()
        report = _build_sample_report(png_b64=png)
        report.visual_pages.append(report.visual_pages[0].model_copy())
        if limit == "bytes":
            monkeypatch.setattr(reporter_module, "REPORT_IMAGE_MAX_BASE64_BYTES", 2 * len(png))
        else:
            monkeypatch.setattr(reporter_module, "REPORT_IMAGE_MAX_PIXELS", 2 * 4 * 4)
        html = render_html_report(report)
        assert html.count("data:image/png;base64,") == 2
        assert "Tải các ảnh còn thiếu theo từng trang qua /api/visual-page" in html

    """Tests for self-contained offline HTML structure, Vietnamese text, and edge cases."""

    def test_html_is_self_contained_offline_utf8_with_zero_external_urls(self) -> None:
        report = _build_sample_report()
        doc = render_html_report(report)

        assert doc.startswith("<!DOCTYPE html>")
        assert '<html lang="vi">' in doc
        assert '<meta charset="utf-8">' in doc
        assert "Content-Security-Policy" in doc
        assert "<style>" in doc

        # Zero external URLs or external resource loaders anywhere in generated HTML.
        assert "http://" not in doc.lower()
        assert "https://" not in doc.lower()
        assert "@import" not in doc.lower()
        assert "url(" not in doc.lower()

        parser = _DomAuditParser()
        parser.feed(doc)
        forbidden_tags = {"script", "link", "iframe", "object", "embed", "svg", "base", "form"}
        assert forbidden_tags.isdisjoint(parser.tags)

        # Embedded images must strictly be data:image/png;base64,...
        img_srcs = [
            value
            for tag, attrs in parser.attrs_by_tag
            if tag == "img"
            for name, value in attrs
            if name == "src"
        ]
        assert len(img_srcs) == 3
        for src in img_srcs:
            assert src is not None
            assert src.startswith("data:image/png;base64,")
            b64_part = src.removeprefix("data:image/png;base64,")
            assert is_valid_base64_png(b64_part)

    def test_vietnamese_content_renders_cleanly_in_html(self) -> None:
        report = _build_sample_report()
        doc = render_html_report(report)

        expected_snippets = [
            "CẢNH BÁO RỦI RO CAO",
            "Hợp_đồng_dịch_vụ_bản_gốc.pdf",
            "Hợp_đồng_dịch_vụ_nhà_cung_cấp_ký.pdf",
            "500.000.000 VNĐ",
            "550.000.000 VNĐ",
            "được đơn phương chấm dứt hợp đồng trước thời hạn.",
            "Bên A đồng ý tự động gia hạn 5 năm",
            "Phát hiện văn bản màu trắng trên nền trắng.",
            "98.42%",
            "98.85%",
            '<del class="tok-del">',
            '<ins class="tok-ins">',
            "U+200B",
            "U+202E",
        ]
        for snippet in expected_snippets:
            assert snippet in doc

    def test_safe_exact_match_and_empty_sections(self) -> None:
        report = ComparisonReport(
            verdict=Verdict.SAFE_EXACT_MATCH,
            verdict_label=Verdict.SAFE_EXACT_MATCH.label,
            verdict_summary="Hai tài liệu khớp tuyệt đối 100%, không phát hiện bất thường.",
            metadata=ComparisonMetadata(
                compared_at="2026-03-15T10:00:00Z",
                original_filename="hop_dong_a.pdf",
                modified_filename="hop_dong_b.pdf",
                original_page_count=1,
                modified_page_count=1,
                page_count_diff=0,
                ocr_mode=OcrMode.OFF,
                ocr_lang="vie+eng",
            ),
            similarity=SimilarityMetrics(
                strict_similarity=100.0,
                normalized_similarity=100.0,
                strict_exact_match=True,
                normalized_exact_match=True,
                original_char_count=500,
                modified_char_count=500,
                total_deleted_chars=0,
                total_inserted_chars=0,
            ),
            risk_summary=RiskSummary(),
            page_diffs=[],
            changes=[],
            anomalies=[],
            visual_pages=[],
        )

        doc = render_html_report(report)
        assert "verdict-safe" in doc
        assert "AN TOÀN - KHỚP 100%" in doc
        assert "Không phát hiện văn bản ẩn" in doc
        assert "Không phát hiện sai khác văn bản nào" in doc
        assert "không kèm dữ liệu ảnh so sánh trực quan" in doc

    def test_html_report_rejects_non_report_type(self) -> None:
        with pytest.raises(TypeError, match="ComparisonReport"):
            render_html_report("not a report")  # type: ignore[arg-type]


class TestReportClarity:
    def test_page_range_discloses_child_evidence_and_counts_once(self) -> None:
        report = _build_sample_report(include_visual=False)
        ungrouped = report.changes[0]
        payload = '<img src=x onerror="alert(1)">'
        children = [
            report.changes[2].model_copy(update={
                "id": f"child-{page}", "page_modified": page,
                "change_type": ChangeType.INSERT if page == 7 else ChangeType.PAGE_ADDED,
                "modified_text": f"Trang bổ sung {page} {payload}", "tokens": [],
                "risk_level": RiskLevel.CRITICAL if page == 7 else RiskLevel.HIGH,
            })
            for page in range(7, 13)
        ]
        report.changes = [ungrouped, *children]
        report.page_diffs.append(report.page_diffs[1].model_copy(update={
            "slot_index": 2, "page_original": None, "page_modified": 8, "status": "added",
        }))
        report.page_groups = [PageGroup(
            id="group-b-7", document_side="modified", risk_level=RiskLevel.CRITICAL,
            members=[
                PageGroupMember(
                    page_num=None if page == 8 else page, slot_index=2 if page == 8 else None,
                    page_kind="digital_signature" if page == 7 else "appendix", partial=page == 7,
                    change_ids=[f"child-{page}"],
                )
                for page in range(7, 13)
            ],
        )]
        data = report.model_dump(mode="json")
        data["page_groups"][0]["members"][0]["page_kind"] = payload
        with pytest.raises(ValueError, match="page_kind"):
            ComparisonReport.model_validate(data)

        doc = render_html_report(ComparisonReport.model_validate_json(render_json_report(report)))
        assert "Chi tiết thay đổi &amp; Phân tích rủi ro (2)" in doc
        assert "Critical: 2" in doc and "High: 0" in doc
        assert '<details class="change-disclosure"><summary>Trang 7–12 chỉ có trong bản B' in doc
        summary, details = doc.split("Trang 7–12 chỉ có trong bản B", 1)[1].split("</summary>", 1)
        assert "Trang 7 có phần nội dung trùng" in summary
        assert "Trang 7 — Trang ký số" in details
        assert "Trang 8 — Phụ lục" in details
        assert 'href="#page-diff-3">Xem trang 8 bản B</a>' in details
        for child in children:
            assert doc.count(f"<bdi>{child.id}</bdi>") == 1
        assert doc.index(ungrouped.id) < doc.index("Trang 7–12 chỉ có trong bản B")
        assert payload not in doc
        assert '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;' in details

    def test_unpaginated_word_group_displays_text_offset_and_pdf_anchor(self) -> None:
        report = _build_sample_report(include_visual=False)
        report.metadata.comparison_mode = "docx_vs_pdf"
        report.page_diffs[0].page_original = None
        change = report.changes[1].model_copy(update={"page_original": None, "char_offset_original": 412})
        report.changes = [change]
        report.page_groups = [PageGroup(
            id="group-a-1", document_side="original", risk_level=change.risk_level,
            members=[PageGroupMember(slot_index=0, change_ids=[change.id])],
        )]

        doc = render_html_report(ComparisonReport.model_validate_json(render_json_report(report)))
        assert "Khối văn bản chỉ có trong bản A" in doc
        assert "Khối 1 (vị trí 412)" in doc
        assert 'href="#page-diff-1">Xem trang 1 bản B</a>' in doc
        assert "Xem trang 1 bản A" not in doc

    @pytest.mark.parametrize("source_page", [1, 2, None])
    def test_moved_shows_both_positions_and_inside_diff(self, source_page: int | None) -> None:
        report = _build_sample_report()
        report.visual_pages[0].page_modified = 2
        report.page_diffs.pop()  # The destination can still be reached in the visual section.
        if source_page == 2:
            report.page_diffs[0].page_original = 2
        elif source_page is None:
            report.metadata.comparison_mode = "docx_vs_pdf"
            report.page_diffs[0].page_original = None
            report.visual_pages[0].page_original = None
        change = report.changes[0]
        change.change_type = ChangeType.MOVED
        change.page_original = source_page
        change.page_modified = 2
        report.changes = [change]

        doc = render_html_report(report)
        source = f"trang {source_page}" if source_page is not None else "vị trí 120 trong văn bản Word"
        assert f"Đoạn di chuyển từ {source} sang trang 2" in doc
        assert '<del class="tok-del"><bdi>0</bdi></del>' in doc
        assert '<ins class="tok-ins"><bdi>5</bdi></ins>' in doc
        assert "FINANCIAL_OR_PERCENT_CHANGED" in doc
        if source_page is not None:
            assert f'href="#page-diff-1">Xem trang {source_page} bản A</a>' in doc
        assert 'href="#visual-page-1">Xem trang 2 bản B</a>' in doc
        assert 'id="visual-page-1"' in doc

    def test_whitespace_only_disclosure_preserves_raw_json_and_marks_invisible_characters(self) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes = [
            report.changes[0].model_copy(update={
                "id": f"spacing-{index}", "risk_level": RiskLevel.LOW, "whitespace_only": True,
                "original_text": raw, "modified_text": "Tổng số",
                "context_before": "Mục\u00a0", "context_after": "\u00a0đồng\u200b",
                "tokens": [DiffToken(op=DiffTokenOp.DELETE, text=raw)],
                "risk_codes": [], "risk_reasons": [],
            })
            for index, raw in enumerate(("Tổng\u00a0số", "Tổng\tsố", "Tổng\r\nsố"))
        ]
        report.page_diffs[0].inline_tokens = [DiffToken(op=DiffTokenOp.EQUAL, text="Trang\u00a0đầu\u202e")]
        encoded = render_json_report(report)
        doc = render_html_report(ComparisonReport.model_validate_json(encoded))

        assert "Tổng\u00a0số" in encoded and "\u00a0" not in doc
        assert "Phép so khớp nghiêm ngặt phát hiện sai khác về khoảng trắng." in doc
        assert "Chi tiết thay đổi &amp; Phân tích rủi ro (0)" in doc
        assert doc.count('<details class="change-disclosure"><summary>3 khác biệt chỉ do khoảng trắng — đã ẩn') == 1
        assert '<del class="tok-del"><bdi>Tổng số</bdi></del>' in doc
        assert "Mục " in doc and " đồng⟨U+200B⟩" in doc
        assert "Trang đầu⟨U+202E⟩" in doc
        assert 'href="#page-diff-1">Xem trang 1 bản A</a>' in doc

    @pytest.mark.parametrize(("side", "kind", "page", "location"), [
        ("modified", "pdf", 3, "Trang 3"),
        ("original", "word_text", 1, "Văn bản Word"),
        ("original", "converted_pdf", 4, "Trang 4 của bản dựng Word"),
    ])
    def test_amount_details_show_side_location_and_escaped_evidence(
        self, side: DocumentSide, kind: AmountLocationKind, page: int, location: str,
    ) -> None:
        report = _build_sample_report(include_visual=False)
        report.metadata.comparison_mode = "docx_via_pdf"
        report.anomalies = [HiddenTextAnomaly(
            id="amount-1", document_side=side, page_num=page, anomaly_type=AnomalyType.AMOUNT_WORDS_MISMATCH,
            risk_level=RiskLevel.CRITICAL, description="Khoản thanh toán", snippet="Đối chiếu hai cách ghi",
            amount_words=AmountWordsMismatch(
                digits_text="2.000 đồng <b>", digits_amount=2000,
                words_text='Một nghìn đồng <script>alert("amount")</script>', words_amount=1000,
                location_kind=kind,
            ),
        )]

        doc = render_html_report(report)
        version = "Bản A" if side == "original" else "Bản B"
        assert f"<td>{version}</td><td>{location}</td>" in doc
        assert "Số tiền bằng số và bằng chữ không khớp</strong>" in doc
        assert "<dt>Số ghi</dt><dd><bdi>2.000 đồng &lt;b&gt;" in doc
        assert "Một nghìn đồng &lt;script&gt;alert(&quot;amount&quot;)&lt;/script&gt;" in doc
        assert "<dt>Số đọc được</dt><dd>1.000 đồng</dd>" in doc
        assert "<script>" not in doc
        with pytest.raises(HTMLReportTooLargeError):
            render_html_report(report, max_bytes=doc.encode("utf-8").index(b"&lt;script&gt;"))

    def test_legacy_json_retains_anomaly_snippet_and_ordinary_change_cards(self) -> None:
        data = _build_sample_report(include_visual=False).model_dump(mode="json")
        del data["page_groups"]
        for change in data["changes"]:
            del change["whitespace_only"]
        del data["anomalies"][0]["amount_words"]
        data["anomalies"][0]["snippet"] = "Chữ\u00a0ẩn [U+200B]"

        doc = render_html_report(ComparisonReport.model_validate_json(json.dumps(data)))
        assert "Chữ\u00a0ẩn [U+200B]" in doc
        assert "Chữ trắng / Ngụy trang nền" in doc
        assert "Chi tiết thay đổi &amp; Phân tích rủi ro (3)" in doc
        assert '<details class="change-disclosure">' not in doc


def _html_summary(doc: str) -> str:
    return doc.split('<section class="section" aria-labelledby="report-summary">', 1)[1].split(
        '<section class="kpi-grid"', 1
    )[0]


class TestHtmlClauseSummary:
    def test_groups_by_heading_and_orders_by_worst_risk_then_position(self) -> None:
        report = _build_sample_report(include_visual=False)
        replace, delete, added_page = report.changes
        report.changes = [
            added_page.model_copy(update={"risk_level": RiskLevel.MEDIUM}),
            replace.model_copy(update={
                "clause_heading": "Điều 3", "page_original": 3, "risk_level": RiskLevel.HIGH,
            }),
            replace.model_copy(update={
                "id": "late-critical", "clause_heading": "Điều 2", "clause_anchor": "original:3:340",
                "page_original": 3, "original_text": "30 ngày", "modified_text": "60 ngày",
            }),
            delete.model_copy(update={
                "clause_heading": "Điều 2", "clause_anchor": "original:1:120", "risk_level": RiskLevel.HIGH,
            }),
            delete.model_copy(update={
                "id": "early-high", "clause_heading": "Điều 1", "change_type": ChangeType.INSERT,
                "risk_level": RiskLevel.HIGH, "original_text": "", "modified_text": "phụ phí",
            }),
            delete.model_copy(update={"id": "low", "clause_heading": "Lỗi gõ", "risk_level": RiskLevel.LOW}),
            replace.model_copy(update={
                "id": "earlier-high", "clause_heading": "Điều mở đầu", "risk_level": RiskLevel.HIGH,
            }),
        ]

        doc = render_html_report(report)
        summary = _html_summary(doc)

        assert doc.index("</header>") < doc.index(">Tóm tắt</h2>") < doc.index("Chi tiết thay đổi")
        assert re.findall(r"<h3>(\d+)\. <bdi>(.*?)</bdi></h3>", summary) == [
            ("1", "Điều 2"), ("2", "Điều mở đầu"), ("3", "Điều 1"), ("4", "Điều 3"), ("5", "Trang 2"),
        ]
        clauses = summary.split('<section class="summary-clause">')[1:]
        assert [re.findall(r'<th scope="row">(.*?)</th>', clause) for clause in clauses] == [
            ["Đoạn 1", "Đoạn 2"], ["Đoạn 1"], ["Đoạn 1"], ["Đoạn 1"], ["Trang thêm"],
        ]
        first_clause = clauses[0]
        assert first_clause.index("<strong>30 ngày</strong>") < first_clause.index("<strong>không </strong>")
        assert "Hạng mục</th>" in first_clause
        assert "File 1 (Bản mẫu)</th>" in first_clause
        assert "File 2 (Bản đối chiếu)</th>" in first_clause
        assert '</table></div>\n<p class="summary-note">' in first_clause
        assert "File 2 thay “30 ngày” bằng “60 ngày”." in first_clause
        assert "File 2 đã bỏ cụm “không”." in first_clause
        assert "File 2 đã thêm cụm “phụ phí”." in summary
        assert summary.count("Thay đổi ít rủi ro (1).") == 1
        assert "Lỗi gõ" not in summary

    def test_caps_sections_and_rows_without_removing_detail(self) -> None:
        report = _build_sample_report(include_visual=False)
        base = report.changes[0]
        report.changes = [
            base.model_copy(update={
                "id": f"change-{section}-{row}", "clause_heading": f"Điều tổng hợp {section}",
                "page_original": section, "page_modified": section, "char_offset_original": row,
                "original_text": f"Đoạn {section}/{row}", "tokens": [],
                "risk_level": RiskLevel.CRITICAL if section == 1 and row == 7 else RiskLevel.HIGH,
            })
            for section in range(1, 14)
            for row in range(1, 8)
        ]

        doc = render_html_report(report)
        summary = _html_summary(doc)
        clauses = summary.split('<section class="summary-clause">')[1:]

        assert len(clauses) == 12
        assert all(clause.count('<th scope="row">') == 6 for clause in clauses)
        assert "<strong>Đoạn 1/7</strong>" in clauses[0]
        assert "Đoạn 1/6" not in clauses[0]
        assert "Điều tổng hợp 13" not in summary
        assert "Còn 19 thay đổi — xem phần chi tiết bên dưới." in summary
        assert "Đoạn 13/7" in doc

    def test_section_notes_deduplicate_in_row_order_and_count_distinct_overflow(self) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes = [
            report.changes[0].model_copy(update={
                "id": f"change-{index}", "clause_heading": heading, "char_offset_original": index,
                "original_text": value, "modified_text": "10",
            })
            for index, (heading, value) in enumerate([
                ("Điều 1", "4"), ("Điều 1", "4"), ("Điều 1", "8"), ("Điều 1", "2"),
                ("Điều 1", "7"), ("Điều 1", "3"), ("Điều 2", "4"), ("Điều 2", "4"),
            ])
        ]

        summary = _html_summary(render_html_report(report))
        notes = re.findall(r'<p class="summary-note">(.*?)</p>', summary)

        assert notes == [
            " ".join(f"<bdi>Giá trị đổi từ “{value}” thành “10”.</bdi>" for value in ("4", "8", "2", "7"))
            + " Còn 1 thay đổi tương tự.",
            "<bdi>Giá trị đổi từ “4” thành “10”.</bdi>",
        ]

    @pytest.mark.parametrize(("kind", "original", "modified", "expected"), [
        (ChangeType.REPLACE, " , 4. ", ": 10;", "Giá trị đổi từ “4” thành “10”."),
        (
            ChangeType.REPLACE, "01/04/2026", "2026-05-02",
            "Giá trị đổi từ “01/04/2026” thành “2026-05-02”.",
        ),
        (
            ChangeType.REPLACE, "Employees", "The average",
            "File 2 thay “Employees” bằng “The average”.",
        ),
        (ChangeType.REPLACE, "4", "Group 10", "File 2 thay “4” bằng “Group 10”."),
        (
            ChangeType.REPLACE, " , \nlicences for\tsoftware ; ", ". \nlicences for\u00a0hardware : ",
            "File 2 thay “licences for software” bằng “licences for hardware”.",
        ),
        (ChangeType.INSERT, "", " ; added\n phrase , ", "File 2 đã thêm cụm “added phrase”."),
        (ChangeType.DELETE, " : removed\r\n phrase . ", "", "File 2 đã bỏ cụm “removed phrase”."),
    ])
    def test_note_wording_and_quote_cleanup(
        self, kind: ChangeType, original: str, modified: str, expected: str,
    ) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes = [report.changes[0].model_copy(update={
            "change_type": kind, "original_text": original, "modified_text": modified,
        })]

        summary = _html_summary(render_html_report(report))

        assert f'<p class="summary-note"><bdi>{expected}</bdi></p>' in summary

    @pytest.mark.parametrize(("heading", "expected"), [
        ("3.1.2.  Quyền sử dụng  ", "Điều 3.1.2 — Quyền sử dụng"),
        ("3.1.2 Quyền sử dụng", "Điều 3.1.2 — Quyền sử dụng"),
        ("3.1.2.", "Điều 3.1.2"),
        ("3.1.2", "Điều 3.1.2"),
        ("Điều 3.1.2. Quyền sử dụng", "Điều 3.1.2. Quyền sử dụng"),
        ("PHỤ LỤC A", "PHỤ LỤC A"),
        ("APPENDIX B", "APPENDIX B"),
        ("3.1.2 " + "đ" * 84, "Điều 3.1.2 — " + "đ" * 76 + "…"),
    ])
    def test_formats_numbered_clause_headings(self, heading: str, expected: str) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes = [report.changes[0].model_copy(update={"clause_heading": heading})]

        summary = _html_summary(render_html_report(report))
        headings = re.findall(r"<h3>1\. <bdi>(.*?)</bdi></h3>", summary)

        assert headings == [expected]
        assert len(headings[0]) <= 90

    def test_escapes_heading_excerpts_and_notes(self) -> None:
        report = _build_sample_report(include_visual=False)
        payload = '<script>alert("T3")</script>'
        report.changes = [report.changes[0].model_copy(update={
            "clause_heading": f"3.1.2 {payload}", "original_text": payload, "modified_text": "Mới & đúng",
            "context_before": "<b>Trước ", "context_after": ' sau "<i>"', "tokens": [],
        })]

        summary = _html_summary(render_html_report(report))
        escaped = html.escape(payload)
        parser = _DomAuditParser()
        parser.feed(summary)

        assert "<script>" not in summary and {"script", "b", "i"}.isdisjoint(parser.tags)
        assert f"<h3>1. <bdi>Điều 3.1.2 — {escaped}</bdi></h3>" in summary
        assert f"<strong>{escaped}</strong>" in summary
        assert "&lt;b&gt;Trước " in summary and " sau &quot;&lt;i&gt;&quot;" in summary
        assert f"File 2 thay “{escaped}” bằng “Mới &amp; đúng”." in summary

    @pytest.mark.parametrize(("long_edit", "preview"), [
        ("ỗ" * 150, "ỗ" * 119 + "…"),
        ("the agreement " * 8 + "unlimited", ("the agreement " * 8).rstrip() + "…"),
    ])
    def test_excerpt_length_and_utf8_report_budget(self, long_edit: str, preview: str) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes = [report.changes[0].model_copy(update={
            "context_before": "Bỏ đầu " + "á" * 150 + " sát trước ",
            "context_after": " sát sau " + "đ" * 150 + " Bỏ cuối",
            "original_text": "ký hạn", "modified_text": long_edit,
        })]

        doc = render_html_report(report)
        summary = _html_summary(doc)
        cells = re.findall(r"<td><bdi>(.*?)</bdi></td>", summary)
        excerpts = [html.unescape(re.sub(r"<[^>]+>", "", cell)) for cell in cells]

        assert len(excerpts) == 2 and all(len(excerpt) <= 120 for excerpt in excerpts)
        assert cells[0] == '<span class="ctx">…sát trước </span><strong>ký hạn</strong><span class="ctx"> sát sau…</span>'
        assert cells[1] == preview
        max_bytes = len(doc.encode("utf-8"))
        assert render_html_report(report, max_bytes=max_bytes) == doc
        with pytest.raises(HTMLReportTooLargeError):
            render_html_report(report, max_bytes=max_bytes - 1)

    def test_medium_length_edit_renders_whole_inside_strong_while_context_trims_edge_words(self) -> None:
        report = _build_sample_report(include_visual=False)
        edit_66 = "Bên B đồng ý thanh toán toàn bộ giá trị hợp đồng trong 60 ngày yes"
        assert len(edit_66) == 66
        report.changes = [report.changes[0].model_copy(update={
            "change_type": ChangeType.DELETE,
            "original_text": edit_66,
            "modified_text": "",
            "context_before": "cutword " + "a" * 52,
            "context_after": "b" * 52 + " tailcut",
        })]

        summary = _html_summary(render_html_report(report))
        cells = re.findall(r"<td><bdi>(.*?)</bdi></td>", summary)
        assert f"<strong>{edit_66}</strong>" in cells[0]
        assert cells[1] == (
            f'<span class="ctx">…{"a" * 52}</span>'
            f'<span class="ctx">{"b" * 52}…</span>'
        )

    def test_long_whitespace_free_tokens_clip_with_hard_cut_in_excerpts_and_notes(self) -> None:
        report = _build_sample_report(include_visual=False)
        token_orig = "A" * 70
        token_mod = "B" * 130
        report.changes = [report.changes[0].model_copy(update={
            "original_text": token_orig,
            "modified_text": token_mod,
            "context_before": "X" * 80,
            "context_after": "Y" * 80,
        })]

        summary = _html_summary(render_html_report(report))
        cells = re.findall(r"<td><bdi>(.*?)</bdi></td>", summary)
        assert cells[0] == (
            f'<span class="ctx">…{"X" * 24}</span>'
            f"<strong>{token_orig}</strong>"
            f'<span class="ctx">{"Y" * 24}…</span>'
        )
        assert cells[1] == "B" * 119 + "…"
        assert f'<p class="summary-note"><bdi>File 2 thay “{"A" * 54}…” bằng “{"B" * 54}…”.</bdi></p>' in summary

    @pytest.mark.parametrize(("kind", "original", "modified", "expected"), [
        (ChangeType.REPLACE, ".", ",", "File 2 thay “.” bằng “,”."),
        (ChangeType.REPLACE, " . ; ", " : , ", "File 2 thay “. ;” bằng “: ,”."),
        (ChangeType.DELETE, " ; ", "", "File 2 đã bỏ cụm “;”."),
        (ChangeType.INSERT, "", " : ", "File 2 đã thêm cụm “:”."),
    ])
    def test_punctuation_only_edits_preserve_raw_collapsed_phrase_in_notes(
        self, kind: ChangeType, original: str, modified: str, expected: str,
    ) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes = [report.changes[0].model_copy(update={
            "change_type": kind, "original_text": original, "modified_text": modified,
        })]

        summary = _html_summary(render_html_report(report))
        assert f"<p class=\"summary-note\"><bdi>{expected}</bdi></p>" in summary

    def test_non_numbered_heading_cap_bidi_translation_and_page_removed_label(self) -> None:
        report = _build_sample_report(include_visual=False)
        long_heading = "Điều khoản bảo mật " + "x" * 90
        bidi_heading = "Điều khoản \u202e bí mật <bdi>"
        removed_page = report.changes[2].model_copy(update={
            "id": "removed-page",
            "change_type": ChangeType.PAGE_REMOVED,
            "page_original": 4,
            "page_modified": None,
            "original_text": "Nội dung trang bị xoá.",
            "modified_text": "",
        })
        report.changes = [
            report.changes[0].model_copy(update={"clause_heading": bidi_heading}),
            removed_page,
        ]

        summary = _html_summary(render_html_report(report))
        assert "\u202e" not in summary
        assert "<h3>1. <bdi>Điều khoản ⟨U+202E⟩ bí mật &lt;bdi&gt;</bdi></h3>" in summary
        assert "<h3>2. <bdi>Trang 4</bdi></h3>" in summary
        assert '<tr><th scope="row">Trang bị bỏ</th>' in summary
        assert "File 2 đã bỏ một trang." in summary

        capped = reporter_module._summary_heading(long_heading)
        assert len(capped) == 90
        assert capped == long_heading[:89] + "…"
        assert reporter_module._summary_heading("PHỤ LỤC " + "a" * 79 + "\u202e") == (
            "PHỤ LỤC " + "a" * 79 + "⟨U" + "…"
        )
        # Verify non-numbered heading capping end-to-end inside render_html_report as well.
        report.changes = [report.changes[0].model_copy(update={"clause_heading": "PHỤ LỤC " + "a" * 75 + "\u202e\u202e"})]
        rendered_headings = re.findall(r"<h3>1\. <bdi>(.*?)</bdi></h3>", _html_summary(render_html_report(report)))
        assert rendered_headings == ["PHỤ LỤC " + "a" * 75 + "⟨U+202…"]
        assert len(rendered_headings[0]) == 90

    def test_adjacent_edits_suppress_file2_context_while_distant_edit_keeps_context(self) -> None:
        report = _build_sample_report(include_visual=False)
        deleted = report.changes[1].model_copy(update={
            "id": "adj-delete",
            "clause_heading": "Điều 5",
            "page_original": 1,
            "page_modified": 1,
            "char_offset_original": 100,
            "original_text": "không ",
            "modified_text": "",
            "context_before": "Bên B ",
            "context_after": "được đơn phương huỷ trong 30 ngày",
        })
        nearby_replace = report.changes[0].model_copy(update={
            "id": "adj-replace",
            "clause_heading": "Điều 5",
            "page_original": 1,
            "page_modified": 1,
            "char_offset_original": 129,
            "original_text": "30 ngày",
            "modified_text": "60 ngày",
            "context_before": "Bên B không được đơn phương huỷ trong ",
            "context_after": " kể từ ngày ký.",
        })
        distant_replace = report.changes[0].model_copy(update={
            "id": "distant-replace",
            "clause_heading": "Điều 6",
            "page_original": 1,
            "page_modified": 1,
            "char_offset_original": 400,
            "original_text": "10%",
            "modified_text": "20%",
            "context_before": "Mức phạt là ",
            "context_after": " giá trị hợp đồng.",
        })
        report.changes = [deleted, nearby_replace, distant_replace]

        summary = _html_summary(render_html_report(report))
        cells = re.findall(r"<td><bdi>(.*?)</bdi></td>", summary)
        assert len(cells) == 6
        # Row 1 (adj-delete): File 1 keeps context, File 2 hides File 1 context.
        assert "<strong>không </strong>" in cells[0]
        assert cells[1] == "—"
        # Row 2 (adj-replace): File 1 keeps context, File 2 does not leak "không" from File 1.
        assert "không được đơn phương huỷ trong " in cells[2]
        assert cells[3] == '<span class="ctx">…</span><strong>60 ngày</strong><span class="ctx">…</span>'
        assert "không" not in cells[3]
        # Row 3 (distant-replace): outside CONTEXT_CHARS on same page pair, keeps File 2 context.
        assert cells[5] == (
            '<span class="ctx">Mức phạt là </span>'
            "<strong>20%</strong>"
            '<span class="ctx"> giá trị hợp đồng.</span>'
        )

    @pytest.mark.parametrize("low_count", [0, 2])
    def test_empty_and_low_only_reports(self, low_count: int) -> None:
        report = _build_sample_report(include_visual=False)
        report.anomalies = []
        report.changes = [
            change.model_copy(update={"risk_level": RiskLevel.LOW}) for change in report.changes[:low_count]
        ]

        summary = _html_summary(render_html_report(report))

        assert "<table>" not in summary and 'class="summary-clause"' not in summary
        assert "Còn " not in summary
        if low_count:
            assert summary.count("Thay đổi ít rủi ro (2).") == 1
        else:
            assert "Báo cáo chưa có thay đổi để tóm tắt." in summary


class TestHtmlXssHardening:
    """Adversarial XSS tests verifying every untrusted field and image payload is neutralized."""

    def test_all_untrusted_fields_escape_xss_payloads(self) -> None:
        xss_script = '<script>alert("xss")</script>'
        xss_attr = '"><img src=x onerror=alert(1)>'
        xss_single_quote = "' onmouseover='alert(2)'"
        xss_svg = "<svg/onload=alert('svg')>"
        xss_title_breakout = "</title><script>alert('title')</script>"
        xss_iframe = '<iframe src="javascript:alert(3)"></iframe>'
        malicious_b64 = 'iVBORw0KGgo=" onerror="alert(99)"><script>alert(100)</script>'

        report = ComparisonReport(
            verdict=Verdict.REVIEW_REQUIRED,
            verdict_label=f"CẦN RÀ SOÁT {xss_script}",
            verdict_summary=f"Tóm tắt {xss_attr} và {xss_svg}",
            metadata=ComparisonMetadata(
                compared_at=f"2026-03-15 {xss_single_quote}",
                original_filename=f"contract_{xss_title_breakout}.pdf",
                modified_filename=f"signed_{xss_attr}.pdf",
                original_page_count=1,
                modified_page_count=1,
                page_count_diff=0,
                ocr_mode=OcrMode.AUTO,
                ocr_lang=f"vie+eng{xss_script}",
                ocr_used_pages=[f"page1{xss_svg}"],
                warnings=[f"Warning: {xss_iframe}"],
            ),
            similarity=SimilarityMetrics(
                strict_similarity=99.0,
                normalized_similarity=99.5,
                strict_exact_match=False,
                normalized_exact_match=False,
                original_char_count=100,
                modified_char_count=120,
                total_deleted_chars=10,
                total_inserted_chars=30,
            ),
            risk_summary=RiskSummary(high=1, anomaly_count=1, total_changes=1),
            page_diffs=[
                PageDiffSummary(
                    slot_index=0,
                    page_original=1,
                    page_modified=1,
                    status="modified",
                    strict_similarity=99.0,
                    normalized_similarity=99.5,
                    exact_match=False,
                    change_count=1,
                    deleted_chars=10,
                    inserted_chars=30,
                    extraction_method_original=ExtractionMethod.DIGITAL,
                    extraction_method_modified=ExtractionMethod.DIGITAL,
                    inline_tokens=[
                        DiffToken(op=DiffTokenOp.EQUAL, text=f"Keep {xss_single_quote}"),
                        DiffToken(op=DiffTokenOp.DELETE, text=xss_script),
                        DiffToken(op=DiffTokenOp.INSERT, text=xss_attr),
                    ],
                )
            ],
            changes=[
                DiffChange(
                    id=f'chg-1{xss_attr}',
                    page_original=1,
                    page_modified=1,
                    change_type=ChangeType.REPLACE,
                    original_text=xss_script,
                    modified_text=xss_attr,
                    context_before=xss_svg,
                    context_after=xss_iframe,
                    char_offset_original=0,
                    char_offset_modified=0,
                    deleted_chars=len(xss_script),
                    inserted_chars=len(xss_attr),
                    tokens=[
                        DiffToken(op=DiffTokenOp.DELETE, text=xss_script),
                        DiffToken(op=DiffTokenOp.INSERT, text=xss_attr),
                    ],
                    risk_level=RiskLevel.HIGH,
                    risk_codes=[f"CODE_{xss_single_quote}"],
                    risk_reasons=[f"Lý do: {xss_script} / {xss_attr}"],
                )
            ],
            anomalies=[
                HiddenTextAnomaly(
                    id=f"anom-{xss_single_quote}",
                    document_side="modified",
                    page_num=1,
                    anomaly_type=AnomalyType.BIDI_OVERRIDE,
                    risk_level=RiskLevel.CRITICAL,
                    description=f"Mô tả {xss_svg}",
                    snippet=f"Đoạn ẩn {xss_script} {xss_attr}",
                    codepoints=[f"U+202E{xss_script}"],
                    bbox=(1.0, 2.0, 3.0, 4.0),
                )
            ],
            visual_pages=[
                VisualPageResult(
                    page_original=1,
                    page_modified=1,
                    diff_pixel_ratio=2.5,
                    has_visual_diff=True,
                    size_mismatch=True,
                    width=800,
                    height=1200,
                    original_png_b64=_make_valid_png_b64(),
                    modified_png_b64=base64.b64encode(b"<svg onload=alert(1)></svg>").decode("ascii"),
                    diff_png_b64=malicious_b64,
                )
            ],
        )

        doc = render_html_report(report)

        # Raw dangerous tags/handlers must never appear unescaped in HTML output.
        assert "<script>" not in doc.lower()
        assert "</script>" not in doc.lower()
        assert "<svg" not in doc.lower()
        assert "<iframe" not in doc.lower()
        assert not re.search(r"<[a-zA-Z][^>]*\son[a-z]+\s*=", doc, flags=re.IGNORECASE)
        assert malicious_b64 not in doc

        # Escaped sequences must be present, proving payloads were HTML-escaped rather than dropped.
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in doc
        assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in doc
        assert "&#x27; onmouseover=&#x27;alert(2)&#x27;" in doc
        assert "&lt;svg/onload=alert(&#x27;svg&#x27;)&gt;" in doc
        assert "&lt;/title&gt;&lt;script&gt;alert(&#x27;title&#x27;)&lt;/script&gt;" in doc

        # Parse full HTML DOM and verify zero dangerous tags, event handlers, or bad img srcs.
        parser = _DomAuditParser()
        parser.feed(doc)

        dangerous_tags = {"script", "svg", "iframe", "object", "embed", "applet", "link"}
        assert dangerous_tags.isdisjoint(parser.tags)

        for tag, attrs in parser.attrs_by_tag:
            for attr_name, attr_val in attrs:
                assert not attr_name.startswith("on"), f"Event handler {attr_name} found on <{tag}>"
                if attr_val is not None:
                    assert "javascript:" not in attr_val.lower()
                if tag == "img" and attr_name == "src":
                    assert attr_val is not None
                    assert attr_val.startswith("data:image/png;base64,")
                    assert is_valid_base64_png(attr_val.removeprefix("data:image/png;base64,"))

        # Only the 1 valid PNG (original_png_b64) should render as <img>; the 2 invalid ones are blocked.
        img_count = sum(1 for tag in parser.tags if tag == "img")
        assert img_count == 1
        assert doc.count("Dữ liệu ảnh base64 PNG không hợp lệ") == 2

    def test_no_unescaped_event_handler_in_any_attribute(self) -> None:
        report = _build_sample_report(include_visual=False)
        report.changes[0].original_text = '" onclick="alert(1)" data-x="'
        report.changes[0].tokens = []

        doc = render_html_report(report)
        # Ensure no raw attribute injection like `<tag ... onclick=...>` exists.
        assert not re.search(r"<[a-zA-Z][^>]*\son[a-z]+\s*=", doc, flags=re.IGNORECASE)
        assert "&quot; onclick=&quot;alert(1)&quot; data-x=&quot;" in doc


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return pack(">I", len(payload)) + kind + payload + pack(">I", binascii.crc32(kind + payload))


@pytest.mark.parametrize("kind", [b"acTL", b"fcTL", b"fdAT"])
def test_png_validator_rejects_animation_chunks(kind: bytes) -> None:
    png = base64.b64decode(_make_valid_png_b64())
    animated = png[:33] + _png_chunk(kind, b"") + png[33:]
    assert validate_base64_png(base64.b64encode(animated).decode("ascii")) is None


@pytest.mark.parametrize(
    "pixels",
    [b"", b"\x00" * 65536, None],
    ids=["empty_pixel_data", "oversized_pixel_data", "corrupt_zlib_stream"],
)
def test_png_validator_checks_idat_data_after_container_crc(pixels: bytes | None) -> None:
    import zlib

    png = base64.b64decode(_make_valid_png_b64())
    data = b"not zlib data" if pixels is None else zlib.compress(pixels)
    with_replaced_data = png[:33] + _png_chunk(b"IDAT", data) + png[-12:]
    assert validate_base64_png(base64.b64encode(with_replaced_data).decode("ascii")) is None


def test_html_report_blocks_amplified_output_incrementally_at_byte_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = _build_sample_report(include_visual=False)
    # 14 MiB of '<' is well under 50 MiB JSON, but escapes to 56+ MiB (&lt;) per rendered slot.
    amplified_text = "<" * (14 * 1024 * 1024)
    report.changes[0].original_text = amplified_text
    report.changes[0].tokens = []

    assert len(render_json_report(report).encode("utf-8")) < MAX_HTML_REPORT_BYTES

    build_calls = 0
    real_build = reporter_module._BoundedHtmlBuilder.build

    def spy_build(self) -> str:
        nonlocal build_calls
        build_calls += 1
        return real_build(self)

    monkeypatch.setattr(reporter_module._BoundedHtmlBuilder, "build", spy_build)

    with pytest.raises(HTMLReportTooLargeError) as exc_info:
        render_html_report(report)

    assert isinstance(exc_info.value, PdfSecurityError)
    assert exc_info.value.error_code == "REPORT_TOO_LARGE"
    assert exc_info.value.status_code == 413
    assert build_calls == 0

    # Also verify explicit/monkeypatched cap aborts mid-render before full join.
    small_report = _build_sample_report(include_visual=False)
    small_report.changes[0].original_text = "<" * 20_000
    small_report.changes[0].tokens = []
    monkeypatch.setattr(reporter_module, "MAX_HTML_REPORT_BYTES", 25_000)
    with pytest.raises(HTMLReportTooLargeError) as small_exc:
        render_html_report(small_report)
    assert small_exc.value.error_code == "REPORT_TOO_LARGE"
    assert small_exc.value.status_code == 413
    assert build_calls == 0


class TestDocxHtmlAndJsonReports:
    """Tests for Tier-1 (docx_via_pdf) and Tier-2 (docx_vs_pdf) HTML/JSON reporting."""

    def test_all_anomaly_types_have_vietnamese_labels(self) -> None:
        for anomaly_type in AnomalyType:
            label = reporter_module._ANOMALY_TYPE_LABELS.get(anomaly_type)
            assert label and label.strip(), f"Missing Vietnamese label for {anomaly_type}"

    @pytest.mark.parametrize(
        ("engine", "expected_engine_label"),
        [
            ("ms_word", "Microsoft Word"),
            ("libreoffice", "LibreOffice"),
        ],
    )
    def test_tier1_docx_via_pdf_renders_three_panes_engine_and_word_anomalies(
        self,
        engine: DocxConverterEngine,
        expected_engine_label: str,
    ) -> None:
        valid_png = _make_valid_png_b64((16, 185, 129))
        report = ComparisonReport(
            verdict=Verdict.HIGH_RISK_ALERT,
            verdict_label=Verdict.HIGH_RISK_ALERT.label,
            verdict_summary="Phát hiện chữ ẩn và Track Changes trong tài liệu Word gốc.",
            metadata=ComparisonMetadata(
                compared_at="2026-12-16T10:00:00+07:00",
                original_filename="Hop_dong_goc.docx",
                modified_filename="Hop_dong_tra_ve.pdf",
                original_page_count=2,
                modified_page_count=2,
                page_count_diff=0,
                ocr_mode=OcrMode.AUTO,
                ocr_lang="vie+eng",
                comparison_mode="docx_via_pdf",
                original_format="docx",
                modified_format="pdf",
                docx_mode=DocxMode.AUTO,
                docx_converter_engine=engine,
                checks=ComparisonChecks(
                    visual_status="completed",
                    visual_diff_applicable=True,
                    visual_exact_match=False,
                    page_sizes_match=True,
                    ocr_complete=True,
                    link_inspection_complete=True,
                ),
            ),
            similarity=SimilarityMetrics(
                strict_similarity=99.10,
                normalized_similarity=99.50,
                strict_exact_match=False,
                normalized_exact_match=False,
                original_char_count=800,
                modified_char_count=810,
                total_deleted_chars=5,
                total_inserted_chars=15,
            ),
            risk_summary=RiskSummary(critical=1, high=1, medium=1, anomaly_count=3, total_changes=0),
            page_diffs=[
                PageDiffSummary(
                    slot_index=0,
                    page_original=1,
                    page_modified=1,
                    status="modified",
                    strict_similarity=99.10,
                    normalized_similarity=99.50,
                    exact_match=False,
                    change_count=0,
                    deleted_chars=0,
                    inserted_chars=0,
                    extraction_method_original=ExtractionMethod.DIGITAL,
                    extraction_method_modified=ExtractionMethod.DIGITAL,
                )
            ],
            changes=[],
            anomalies=[
                HiddenTextAnomaly(
                    id="anom-0001",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_VANISHED_TEXT,
                    risk_level=RiskLevel.CRITICAL,
                    description="Phát hiện thuộc tính w:vanish trong Word.",
                    snippet="Điều khoản ẩn tự động gia hạn",
                ),
                HiddenTextAnomaly(
                    id="anom-0002",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_TRACK_CHANGES,
                    risk_level=RiskLevel.HIGH,
                    description="Tài liệu Word còn chứa Track Changes chưa duyệt.",
                    snippet="phí phạt 15%",
                ),
                HiddenTextAnomaly(
                    id="anom-0003",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_HIDDEN_COMMENT,
                    risk_level=RiskLevel.MEDIUM,
                    description="Phát hiện comment nội bộ trong word/comments.xml.",
                    snippet="Ghi chú nội bộ: kiểm tra lại mức phạt",
                ),
            ],
            visual_pages=[
                VisualPageResult(
                    page_original=1,
                    page_modified=1,
                    diff_pixel_ratio=0.425,
                    has_visual_diff=True,
                    size_mismatch=False,
                    width=800,
                    height=1130,
                    diff_boxes=[VisualDiffBox(x0=0.1, y0=0.1, x1=0.4, y1=0.2)],
                    original_png_b64=valid_png,
                    modified_png_b64=valid_png,
                    diff_png_b64=valid_png,
                    pixel_exact_match=False,
                )
            ],
        )

        # JSON lossless round-trip
        restored = ComparisonReport.model_validate_json(render_json_report(report))
        assert restored == report

        doc = render_html_report(report)
        assert "Content-Security-Policy" in doc
        assert "http://" not in doc.lower()
        assert "https://" not in doc.lower()
        assert "@import" not in doc.lower()
        assert "url(" not in doc.lower()

        assert "docx_via_pdf" in doc
        assert expected_engine_label in doc
        assert engine in doc
        assert "2 (từ Word) / 2" in doc
        assert "Word Gốc (.docx)" in doc
        assert "Chữ ẩn trong Word (w:vanish / webHidden)" in doc
        assert "docx_vanished_text" in doc
        assert "Theo dõi chỉnh sửa Word (Track Changes)" in doc
        assert "docx_track_changes" in doc
        assert "Ghi chú ẩn trong Word (Comment)" in doc
        assert "docx_hidden_comment" in doc
        assert "Ảnh phủ khác biệt (Diff Overlay)" in doc
        assert "Word dựng PDF (Original)" in doc
        assert "PDF trả về (Modified)" in doc

        parser = _DomAuditParser()
        parser.feed(doc)
        assert {"script", "link", "iframe", "object", "embed", "svg"}.isdisjoint(parser.tags)
        img_srcs = [
            val
            for tag, attrs in parser.attrs_by_tag
            if tag == "img"
            for name, val in attrs
            if name == "src"
        ]
        assert len(img_srcs) == 3
        for src in img_srcs:
            assert src is not None and src.startswith("data:image/png;base64,")

    def test_tier2_docx_vs_pdf_renders_clean_single_preview_without_overlay(self) -> None:
        valid_png = _make_valid_png_b64((59, 130, 246))
        report = ComparisonReport(
            verdict=Verdict.REVIEW_REQUIRED,
            verdict_label=Verdict.REVIEW_REQUIRED.label,
            verdict_summary="Văn bản khớp 100%, vui lòng xem ảnh PDF trả về để kiểm tra chữ ký/con dấu.",
            metadata=ComparisonMetadata(
                compared_at="2026-12-16T11:00:00+07:00",
                original_filename="Hop_dong_ban_goc.docx",
                modified_filename="Hop_dong_doi_tac_ky.pdf",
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
                    visual_exact_match=None,
                    page_sizes_match=None,
                    ocr_complete=True,
                    link_inspection_complete=True,
                ),
            ),
            similarity=SimilarityMetrics(
                strict_similarity=99.20,
                normalized_similarity=100.0,
                strict_exact_match=False,
                normalized_exact_match=True,
                original_char_count=900,
                modified_char_count=900,
                total_deleted_chars=0,
                total_inserted_chars=0,
            ),
            risk_summary=RiskSummary(low=1, anomaly_count=0, total_changes=1),
            page_diffs=[
                PageDiffSummary(
                    slot_index=0,
                    page_original=None,
                    page_modified=1,
                    status="modified",
                    strict_similarity=99.20,
                    normalized_similarity=100.0,
                    exact_match=False,
                    change_count=1,
                    deleted_chars=2,
                    inserted_chars=2,
                    extraction_method_original=ExtractionMethod.DIGITAL,
                    extraction_method_modified=ExtractionMethod.DIGITAL,
                    inline_tokens=[
                        DiffToken(op=DiffTokenOp.EQUAL, text="Điều 1. "),
                        DiffToken(op=DiffTokenOp.DELETE, text="Bên A"),
                        DiffToken(op=DiffTokenOp.INSERT, text="Bên A "),
                    ],
                )
            ],
            changes=[
                DiffChange(
                    id="chg-0001",
                    page_original=None,
                    page_modified=1,
                    change_type=ChangeType.REPLACE,
                    original_text="Bên A",
                    modified_text="Bên A ",
                    context_before="Điều 1. ",
                    context_after="cam kết thực hiện.",
                    char_offset_original=8,
                    char_offset_modified=8,
                    deleted_chars=5,
                    inserted_chars=6,
                    risk_level=RiskLevel.LOW,
                )
            ],
            anomalies=[],
            visual_pages=[
                VisualPageResult(
                    page_original=None,
                    page_modified=1,
                    diff_pixel_ratio=0.0,
                    has_visual_diff=False,
                    size_mismatch=False,
                    width=826,
                    height=1169,
                    diff_boxes=[],
                    original_png_b64=None,
                    modified_png_b64=valid_png,
                    diff_png_b64=None,
                    pixel_exact_match=None,
                )
            ],
        )

        doc = render_html_report(report)
        assert "docx_vs_pdf" in doc
        assert "Không sử dụng (văn bản thuần)" in doc
        assert "Word (.docx) / 2 trang PDF" in doc
        assert "Trang PDF trả về 1" in doc
        assert "(mới thêm)" not in doc
        assert "Xem trước trang PDF trả về (1)" in doc
        assert "Ảnh xem trước (Preview Only)" in doc
        assert "Ảnh xem trước PDF trả về (Modified)" in doc
        assert "visual-grid-single" in doc
        # Must NOT show diff overlay panes or pixel-diff legend in Tier 2.
        assert "Ảnh phủ khác biệt (Diff Overlay)" not in doc
        assert "Trang gốc (Original)" not in doc
        assert "Word dựng PDF (Original)" not in doc
        assert "Đỏ: Nội dung bị xoá" not in doc
        assert "Pixel khác biệt:" not in doc

        assert "http://" not in doc.lower()
        assert "https://" not in doc.lower()
        parser = _DomAuditParser()
        parser.feed(doc)
        assert {"script", "link", "iframe", "object", "embed", "svg"}.isdisjoint(parser.tags)
        img_srcs = [
            val
            for tag, attrs in parser.attrs_by_tag
            if tag == "img"
            for name, val in attrs
            if name == "src"
        ]
        assert len(img_srcs) == 1
        assert img_srcs[0] == f"data:image/png;base64,{valid_png}"

    def test_tier2_docx_vs_pdf_empty_visual_and_budget_and_invalid_png(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        png = _make_valid_png_b64()
        base_meta = ComparisonMetadata(
            compared_at="2026-12-16T11:30:00Z",
            original_filename="a.docx",
            modified_filename="b.pdf",
            original_page_count=0,
            modified_page_count=2,
            page_count_diff=0,
            ocr_mode=OcrMode.OFF,
            ocr_lang="vie+eng",
            comparison_mode="docx_vs_pdf",
            original_format="docx",
            modified_format="pdf",
            docx_mode=DocxMode.TEXT_ONLY,
        )
        base_sim = SimilarityMetrics(
            strict_similarity=100.0,
            normalized_similarity=100.0,
            strict_exact_match=True,
            normalized_exact_match=True,
            original_char_count=100,
            modified_char_count=100,
            total_deleted_chars=0,
            total_inserted_chars=0,
        )

        empty_report = ComparisonReport(
            verdict=Verdict.REVIEW_REQUIRED,
            verdict_label=Verdict.REVIEW_REQUIRED.label,
            verdict_summary="Không kèm ảnh xem trước.",
            metadata=base_meta,
            similarity=base_sim,
            risk_summary=RiskSummary(),
            page_diffs=[],
            changes=[],
            anomalies=[],
            visual_pages=[],
        )
        empty_doc = render_html_report(empty_report)
        assert "không kèm dữ liệu ảnh xem trước trang PDF trả về" in empty_doc

        # Invalid PNG payload in modified_png_b64 is blocked in Tier 2
        bad_report = empty_report.model_copy(
            update={
                "visual_pages": [
                    VisualPageResult(
                        page_original=None,
                        page_modified=1,
                        diff_pixel_ratio=0.0,
                        has_visual_diff=False,
                        size_mismatch=False,
                        width=4,
                        height=4,
                        modified_png_b64='bad" onerror="alert(1)',
                    )
                ]
            }
        )
        bad_doc = render_html_report(bad_report)
        assert "Dữ liệu ảnh base64 PNG không hợp lệ" in bad_doc
        assert 'onerror="alert(1)' not in bad_doc

        # Budget enforcement in Tier 2
        budget_report = empty_report.model_copy(
            update={
                "visual_pages": [
                    VisualPageResult(
                        page_original=None,
                        page_modified=1,
                        diff_pixel_ratio=0.0,
                        has_visual_diff=False,
                        size_mismatch=False,
                        width=4,
                        height=4,
                        modified_png_b64=png,
                    ),
                    VisualPageResult(
                        page_original=None,
                        page_modified=2,
                        diff_pixel_ratio=0.0,
                        has_visual_diff=False,
                        size_mismatch=False,
                        width=4,
                        height=4,
                        modified_png_b64=png,
                    ),
                ]
            }
        )
        monkeypatch.setattr(reporter_module, "REPORT_IMAGE_MAX_BASE64_BYTES", len(png))
        budget_doc = render_html_report(budget_report)
        assert budget_doc.count("data:image/png;base64,") == 1
        assert "Tải các ảnh còn thiếu theo từng trang qua /api/visual-page" in budget_doc

    def test_docx_fields_and_anomalies_escape_xss_strictly(self) -> None:
        xss_tag = '<script>alert("docx")</script>'
        xss_attr = '"><img src=x onerror=alert(9)>'
        xss_quote = "' onclick='alert(7)'"

        # Use model_construct to simulate untrusted/tampered Literal fields reaching the renderer.
        tampered_meta = ComparisonMetadata.model_construct(
            compared_at=f"2026-12-16 {xss_quote}",
            original_filename=f"evil_{xss_tag}.docx",
            modified_filename=f"signed_{xss_attr}.pdf",
            original_page_count=1,
            modified_page_count=1,
            page_count_diff=0,
            ocr_mode=OcrMode.AUTO,
            ocr_lang="vie+eng",
            ocr_used_pages=[],
            warnings=[],
            checks=ComparisonChecks(),
            incomplete=False,
            comparison_mode=f"docx_via_pdf{xss_tag}",  # type: ignore[arg-type]
            original_format="docx",
            modified_format="pdf",
            docx_mode=DocxMode.AUTO,
            docx_converter_engine=f"libreoffice{xss_attr}",  # type: ignore[arg-type]
        )
        report = ComparisonReport.model_construct(
            verdict=Verdict.HIGH_RISK_ALERT,
            verdict_label=Verdict.HIGH_RISK_ALERT.label,
            verdict_summary="Summary",
            metadata=tampered_meta,
            similarity=SimilarityMetrics(
                strict_similarity=95.0,
                normalized_similarity=95.0,
                strict_exact_match=False,
                normalized_exact_match=False,
                original_char_count=100,
                modified_char_count=100,
                total_deleted_chars=5,
                total_inserted_chars=5,
            ),
            risk_summary=RiskSummary(critical=1, high=1, medium=1, anomaly_count=3, total_changes=0),
            page_diffs=[],
            changes=[],
            anomalies=[
                HiddenTextAnomaly(
                    id=f"anom-1{xss_quote}",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_VANISHED_TEXT,
                    risk_level=RiskLevel.CRITICAL,
                    description=f"Vanish {xss_tag}",
                    snippet=f"Hidden {xss_attr}",
                ),
                HiddenTextAnomaly(
                    id="anom-2",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_TRACK_CHANGES,
                    risk_level=RiskLevel.HIGH,
                    description=f"Track {xss_attr}",
                    snippet=f"Ins {xss_quote}",
                ),
                HiddenTextAnomaly(
                    id="anom-3",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_HIDDEN_COMMENT,
                    risk_level=RiskLevel.MEDIUM,
                    description=f"Comment {xss_quote}",
                    snippet=f"Note {xss_tag}",
                ),
            ],
            visual_pages=[],
        )

        doc = render_html_report(report)
        assert "<script>" not in doc.lower()
        assert "</script>" not in doc.lower()
        assert not re.search(r"<[a-zA-Z][^>]*\son[a-z]+\s*=", doc, flags=re.IGNORECASE)
        assert "&lt;script&gt;alert(&quot;docx&quot;)&lt;/script&gt;" in doc
        assert "&quot;&gt;&lt;img src=x onerror=alert(9)&gt;" in doc
        assert "&#x27; onclick=&#x27;alert(7)&#x27;" in doc

        parser = _DomAuditParser()
        parser.feed(doc)
        assert {"script", "svg", "iframe", "object", "embed", "link"}.isdisjoint(parser.tags)
        for tag, attrs in parser.attrs_by_tag:
            for attr_name, _ in attrs:
                assert not attr_name.startswith("on"), f"Event handler {attr_name} found on <{tag}>"

    @pytest.mark.parametrize("comparison_mode", ["docx_vs_pdf", "docx_via_pdf"])
    def test_docx_report_distinguishes_document_level_word_and_pdf_page_locations(
        self,
        comparison_mode: str,
    ) -> None:
        report = ComparisonReport(
            verdict=Verdict.HIGH_RISK_ALERT,
            verdict_label=Verdict.HIGH_RISK_ALERT.label,
            verdict_summary="Phát hiện bất thường trên cả bản Word gốc và bản PDF trả về.",
            metadata=ComparisonMetadata(
                compared_at="2026-12-16T12:00:00+07:00",
                original_filename="Hop_dong_goc.docx",
                modified_filename="Hop_dong_tra_ve.pdf",
                original_page_count=0 if comparison_mode == "docx_vs_pdf" else 2,
                modified_page_count=2,
                page_count_diff=0,
                ocr_mode=OcrMode.OFF,
                ocr_lang="vie+eng",
                comparison_mode=comparison_mode,  # type: ignore[arg-type]
                original_format="docx",
                modified_format="pdf",
                docx_mode=DocxMode.TEXT_ONLY if comparison_mode == "docx_vs_pdf" else DocxMode.AUTO,
            ),
            similarity=SimilarityMetrics(
                strict_similarity=99.0,
                normalized_similarity=99.5,
                strict_exact_match=False,
                normalized_exact_match=False,
                original_char_count=500,
                modified_char_count=500,
                total_deleted_chars=0,
                total_inserted_chars=0,
            ),
            risk_summary=RiskSummary(critical=2, high=1, anomaly_count=3, total_changes=0),
            page_diffs=[],
            changes=[],
            anomalies=[
                HiddenTextAnomaly(
                    id="anom-docx-1",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_TRACK_CHANGES,
                    risk_level=RiskLevel.HIGH,
                    description="Tài liệu Word còn chứa Track Changes chưa duyệt.",
                    snippet="phí phạt 15%",
                ),
                HiddenTextAnomaly(
                    id="anom-docx-2",
                    document_side="original",
                    page_num=1,
                    anomaly_type=AnomalyType.DOCX_VANISHED_TEXT,
                    risk_level=RiskLevel.CRITICAL,
                    description="Phát hiện chữ ẩn trong Word.",
                    snippet="điều khoản ẩn trong Word",
                ),
                HiddenTextAnomaly(
                    id="anom-pdf-2",
                    document_side="modified",
                    page_num=2,
                    anomaly_type=AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
                    risk_level=RiskLevel.CRITICAL,
                    description="Phát hiện chữ màu trắng trên nền trắng.",
                    snippet="điều khoản ẩn trên PDF",
                ),
            ],
            visual_pages=[],
        )

        doc = render_html_report(report)
        assert "<td>Word Gốc (.docx)</td><td>Văn bản Word</td>" in doc
        assert "<td>Word Gốc (.docx)</td><td>XML Word</td>" in doc
        assert "<td>Word Gốc (.docx)</td><td>Trang 1</td>" not in doc
        assert "<td>PDF Đối chiếu</td><td>Trang 2</td>" in doc

        # Pure PDF vs PDF comparison must keep "Trang X" on original side as well.
        pdf_report = _build_sample_report(include_visual=False)
        pdf_report.anomalies = [
            HiddenTextAnomaly(
                id="anom-orig-pdf",
                document_side="original",
                page_num=1,
                anomaly_type=AnomalyType.TINY_FONT_TEXT,
                risk_level=RiskLevel.HIGH,
                description="Chữ siêu nhỏ 1.5pt trên bản PDF gốc.",
                snippet="chữ siêu nhỏ",
            )
        ]
        pdf_doc = render_html_report(pdf_report)
        assert "<td>PDF Gốc</td><td>Trang 1</td>" in pdf_doc
        assert "XML Word" not in pdf_doc
