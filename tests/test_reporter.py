"""Unit tests for XSS-safe HTML report generation and UTF-8 JSON serialization."""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
from html.parser import HTMLParser
from struct import pack

import pytest
from PIL import Image

import pdf_checker.reporter as reporter_module
from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageDiffSummary,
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


@pytest.mark.parametrize("pixels", [b"", b"\x00" * 65536, None])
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
