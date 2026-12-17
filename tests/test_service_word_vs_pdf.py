"""Unit and integration tests for Hybrid 2-tier Word (.docx) vs PDF service orchestration."""

from __future__ import annotations

import io
import multiprocessing
import os
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import pymupdf
import pytest

import pdf_checker.extractor as extractor_module
import pdf_checker.reporter as reporter_module
import pdf_checker.service as service_module
from pdf_checker.cli import format_terminal_summary
from pdf_checker.docx_converter import DocxConversionResult
from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonReport,
    DocxMode,
    ExtractionMethod,
    OcrMode,
    RiskLevel,
    Verdict,
    VisualScope,
)
from pdf_checker.security import OLE2_MAGIC, PdfSecurityError
from pdf_checker.service import (
    ComparisonService,
    compare_documents_isolated,
    compare_files_isolated,
    render_visual_page_isolated,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

_DEFAULT_CONTENT_TYPES = f"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="{CT_NS}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml"
            ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>
"""

_DEFAULT_ROOT_RELS = f"""<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="{REL_NS}">
  <Relationship Id="rId1"
                Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
                Target="word/document.xml"/>
</Relationships>
"""


def _build_docx_from_body(
    body_xml: str,
    *,
    doc_rels: list[tuple[str, str, str, str]] | None = None,
    extra_parts: dict[str, str | bytes] | None = None,
    content_types: str | None = None,
) -> bytes:
    """Build a minimal valid in-memory OOXML (.docx) archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types or _DEFAULT_CONTENT_TYPES)
        zf.writestr("_rels/.rels", _DEFAULT_ROOT_RELS)
        document_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
            f"<w:body>{body_xml}</w:body>"
            "</w:document>"
        )
        zf.writestr("word/document.xml", document_xml)
        if doc_rels:
            rel_xml = "".join(
                f'<Relationship Id="{rid}" Type="{rtype}" Target="{xml_escape(target)}"'
                f'{f" TargetMode=\"{mode}\"" if mode else ""}/>'
                for rid, rtype, target, mode in doc_rels
            )
            zf.writestr(
                "word/_rels/document.xml.rels",
                f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{REL_NS}">{rel_xml}</Relationships>',
            )
        if extra_parts:
            for path, payload in extra_parts.items():
                zf.writestr(path, payload)
    return buf.getvalue()


def _build_simple_docx(
    paragraphs: list[str],
    *,
    extra_body_xml: str = "",
    doc_rels: list[tuple[str, str, str, str]] | None = None,
    extra_parts: dict[str, str | bytes] | None = None,
) -> bytes:
    body = "".join(
        f"<w:p><w:r><w:t>{xml_escape(line)}</w:t></w:r></w:p>"
        for line in paragraphs
    )
    return _build_docx_from_body(body + extra_body_xml, doc_rels=doc_rels, extra_parts=extra_parts)


def _add_uri_link_to_pdf(pdf_bytes: bytes, uri: str, page_index: int = 0) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        doc[page_index].insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(50, 50, 220, 75),
                "uri": uri,
            }
        )
        return doc.tobytes()


class _CloseTrackingDocument:
    """Proxy around pymupdf.Document recording close() calls."""

    def __init__(self, wrapped: Any, close_log: list[str], label: str) -> None:
        self._wrapped = wrapped
        self._close_log = close_log
        self._label = label

    def close(self) -> None:
        self._close_log.append(self._label)
        self._wrapped.close()

    def __getitem__(self, index: int) -> Any:
        return self._wrapped[index]

    def __len__(self) -> int:
        return len(self._wrapped)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


# ---------------------------------------------------------------------------
# Trust-boundary & format routing tests
# ---------------------------------------------------------------------------


class TestWordTrustBoundaryAndSideRules:
    def test_rejects_macro_legacy_doc_encrypted_and_swapped_side_before_conversion(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sample_contract_original_bytes: bytes,
    ) -> None:
        converter_called = False

        def fail_if_called(*args: Any, **kwargs: Any) -> Any:
            nonlocal converter_called
            converter_called = True
            raise AssertionError("Converter must never run for invalid/unsafe inputs.")

        monkeypatch.setattr(service_module, "convert_docx_to_pdf", fail_if_called)

        svc = ComparisonService()
        clean_docx = _build_simple_docx(["Điều 1. Nội dung hợp đồng."])

        # 1. Macro-enabled .docm (vbaProject.bin) -> 422 MACRO_ENABLED_DOCX
        macro_docx = _build_simple_docx(
            ["Macro doc"],
            extra_parts={"word/vbaProject.bin": b"fake-vba-bytes"},
        )
        with pytest.raises(PdfSecurityError) as exc_macro:
            svc.compare_bytes(macro_docx, sample_contract_original_bytes, orig_name="contract.docm")
        assert exc_macro.value.error_code == "MACRO_ENABLED_DOCX"
        assert exc_macro.value.status_code == 422

        # 2. Legacy .doc (OLE2 + WordDocument marker) -> 400 UNSUPPORTED_DOC_FORMAT
        legacy_doc = OLE2_MAGIC + b"\x00" * 32 + "WordDocument".encode("utf-16-le")
        with pytest.raises(PdfSecurityError) as exc_doc:
            svc.compare_bytes(legacy_doc, sample_contract_original_bytes, orig_name="old.doc")
        assert exc_doc.value.error_code == "UNSUPPORTED_DOC_FORMAT"
        assert exc_doc.value.status_code == 400

        # 3. Encrypted OLE2 .docx -> 422 ENCRYPTED_DOCX
        encrypted_docx = OLE2_MAGIC + b"\x00" * 32 + "EncryptedPackage".encode("utf-16-le")
        with pytest.raises(PdfSecurityError) as exc_enc:
            svc.compare_bytes(encrypted_docx, sample_contract_original_bytes, orig_name="locked.docx")
        assert exc_enc.value.error_code == "ENCRYPTED_DOCX"
        assert exc_enc.value.status_code == 422

        # 4. .docx uploaded to modified slot -> 400 MODIFIED_MUST_BE_PDF
        with pytest.raises(PdfSecurityError) as exc_side:
            svc.compare_bytes(
                sample_contract_original_bytes,
                clean_docx,
                orig_name="orig.pdf",
                mod_name="wrong_side.docx",
            )
        assert exc_side.value.error_code == "MODIFIED_MUST_BE_PDF"
        assert exc_side.value.status_code == 400

        # 5. XXE payload inside .docx XML -> rejected in Phase 1 before converter runs
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, mode="w") as zf:
            zf.writestr("[Content_Types].xml", _DEFAULT_CONTENT_TYPES)
            zf.writestr("_rels/.rels", _DEFAULT_ROOT_RELS)
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>',
            )
        with pytest.raises(PdfSecurityError) as exc_xxe:
            svc.compare_bytes(xxe_buf.getvalue(), sample_contract_original_bytes, orig_name="xxe.docx")
        assert exc_xxe.value.error_code == "CORRUPT_DOCX"
        assert converter_called is False


# ---------------------------------------------------------------------------
# Tier 1 (docx_via_pdf) tests
# ---------------------------------------------------------------------------


class TestTier1DocxViaPdf:
    def test_tier1_exact_match_achieves_safe_exact_match_and_stamp_triggers_review(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sample_contract_original_bytes: bytes,
        sample_contract_stamped_bytes: bytes,
    ) -> None:
        docx_bytes = _build_simple_docx(["Hợp đồng dịch vụ số 01/2026"])

        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=sample_contract_original_bytes,
            ),
        )

        svc = ComparisonService()
        report = svc.compare_bytes(
            docx_bytes,
            sample_contract_original_bytes,
            orig_name="hop_dong.docx",
            mod_name="hop_dong_ky.pdf",
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=96,
        )
        assert report.verdict is Verdict.SAFE_EXACT_MATCH
        assert report.metadata.comparison_mode == "docx_via_pdf"
        assert report.metadata.original_format == "docx"
        assert report.metadata.modified_format == "pdf"
        assert report.metadata.docx_mode is DocxMode.AUTO
        assert report.metadata.docx_converter_engine == "libreoffice"
        assert report.metadata.original_page_count == 2
        assert report.metadata.modified_page_count == 2
        assert report.metadata.page_count_diff == 0
        assert report.metadata.checks.visual_diff_applicable is True
        assert report.metadata.checks.visual_status == "completed"
        assert report.metadata.checks.visual_exact_match is True
        assert report.metadata.incomplete is False

        # Visual-only stamp on page 2 -> REVIEW_REQUIRED with 3-pane visual diff
        stamped_report = svc.compare_bytes(
            docx_bytes,
            sample_contract_stamped_bytes,
            orig_name="hop_dong.docx",
            mod_name="hop_dong_dong_dau.pdf",
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=96,
        )
        assert stamped_report.metadata.comparison_mode == "docx_via_pdf"
        assert stamped_report.verdict is Verdict.REVIEW_REQUIRED
        assert stamped_report.similarity.strict_exact_match is True
        assert len(stamped_report.visual_pages) == 1
        vp = stamped_report.visual_pages[0]
        assert vp.page_original == 2
        assert vp.page_modified == 2
        assert vp.has_visual_diff is True
        assert vp.original_png_b64 is not None
        assert vp.modified_png_b64 is not None
        assert vp.diff_png_b64 is not None

    def test_tier1_preserves_docx_xml_and_pdf_anomalies_warnings_and_links(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_hidden_text_pdf: Any,
        make_digital_pdf: Any,
    ) -> None:
        # 1. Preserve both the XML and PDF evidence for white text, along with the Word-only findings.
        white_clause = "Secret hidden white clause"
        body_xml = (
            "<w:p><w:r><w:t>Điều 1. Nội dung hợp đồng chuẩn mực.</w:t></w:r></w:p>"
            f'<w:p><w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>{white_clause}</w:t></w:r></w:p>'
            "<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Vanished secret fee 50%</w:t></w:r></w:p>"
            '<w:p><w:ins w:id="1" w:author="Alice"><w:r><w:t>Inserted clause</w:t></w:r></w:ins></w:p>'
        )
        comments_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:comments xmlns:w="{W_NS}">'
            '<w:comment w:id="0" w:author="Bob" w:date="2026-03-01">'
            "<w:p><w:r><w:t>Internal review note</w:t></w:r></w:p>"
            "</w:comment></w:comments>"
        )
        docx_bytes = _build_docx_from_body(
            body_xml,
            extra_parts={"word/comments.xml": comments_xml},
        )
        converted_pdf = make_hidden_text_pdf(
            visible_lines=["Điều 1. Nội dung hợp đồng chuẩn mực."],
            white_on_white_text=white_clause,
        )
        clean_mod_pdf = make_digital_pdf(["Điều 1. Nội dung hợp đồng chuẩn mực."])

        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="ms_word",
                pdf_bytes=converted_pdf,
            ),
        )

        svc = ComparisonService()
        report = svc.compare_bytes(
            docx_bytes,
            clean_mod_pdf,
            orig_name="anomalies.docx",
            mod_name="returned.pdf",
            visual_scope=VisualScope.NONE,
        )
        assert report.metadata.comparison_mode == "docx_via_pdf"
        assert report.metadata.docx_converter_engine == "ms_word"
        assert report.verdict is Verdict.HIGH_RISK_ALERT

        orig_white = [
            a
            for a in report.anomalies
            if a.document_side == "original"
            and a.anomaly_type is AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
        ]
        assert [(a.page_num, a.bbox is not None) for a in orig_white] == [(1, True), (None, False)]

        types_found = {a.anomaly_type for a in report.anomalies}
        assert AnomalyType.DOCX_VANISHED_TEXT in types_found
        assert AnomalyType.DOCX_TRACK_CHANGES in types_found
        assert AnomalyType.DOCX_HIDDEN_COMMENT in types_found

        # Sequential unique IDs
        ids = [a.id for a in report.anomalies]
        assert ids == [f"anom-{idx:04d}" for idx in range(1, len(ids) + 1)]

        # 2. External link dropped during conversion is STILL caught from .docx XML!
        linked_docx = _build_simple_docx(
            ["Điều 1. Xem phụ lục trực tuyến."],
            extra_body_xml='<w:p><w:hyperlink r:id="rIdLink"><w:r><w:t>Phụ lục</w:t></w:r></w:hyperlink></w:p>',
            doc_rels=[
                (
                    "rIdLink",
                    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                    "https://example.org/official-terms",
                    "External",
                )
            ],
        )
        no_link_pdf = make_digital_pdf(["Điều 1. Xem phụ lục trực tuyến.\nPhụ lục"])
        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=no_link_pdf,
            ),
        )
        link_report = svc.compare_bytes(
            linked_docx,
            no_link_pdf,
            orig_name="linked.docx",
            mod_name="unlinked.pdf",
            visual_dpi=72,
        )
        assert link_report.verdict is Verdict.HIGH_RISK_ALERT
        assert any("https://example.org/official-terms" in item for item in link_report.metadata.checks.link_changes)

        # Matching link across .docx, converted PDF, and modified PDF -> SAFE_EXACT_MATCH
        linked_pdf = _add_uri_link_to_pdf(no_link_pdf, "https://example.org/official-terms")
        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=linked_pdf,
            ),
        )
        matched_link_report = svc.compare_bytes(
            linked_docx,
            linked_pdf,
            orig_name="linked.docx",
            mod_name="linked.pdf",
            visual_dpi=72,
        )
        assert matched_link_report.metadata.checks.link_changes == []
        assert matched_link_report.verdict is Verdict.SAFE_EXACT_MATCH

        # 3. Interactive content from .docx XML (e.g. INCLUDETEXT external field) is blocked from Phase-2
        #    conversion (SSRF/DDE protection) and still prevents SAFE_EXACT_MATCH even if Phase 3 is called directly.
        interactive_docx = _build_docx_from_body(
            "<w:p><w:r><w:t>Điều 1. Nội dung hợp đồng chuẩn mực.</w:t></w:r></w:p>"
            '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:instrText> INCLUDETEXT "https://evil.example/clause.docx" </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        )
        docx_res = svc.inspect_docx_bytes(interactive_docx, orig_name="interactive.docx")
        direct_t1_report = svc.compare_hybrid_with_converted_pdf(
            docx_res,
            clean_mod_pdf,
            clean_mod_pdf,
            orig_name="interactive.docx",
            mod_name="returned.pdf",
            visual_dpi=72,
            converter_engine="libreoffice",
        )
        assert direct_t1_report.metadata.comparison_mode == "docx_via_pdf"
        assert direct_t1_report.metadata.checks.unverified_interactive_content
        assert direct_t1_report.metadata.incomplete is True
        assert direct_t1_report.verdict is Verdict.REVIEW_REQUIRED

    def test_tier1_font_drift_guard_avoids_false_page_removed_and_catches_real_additions(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
    ) -> None:
        p1 = "Điều 1. Giá trị hợp đồng là 500.000.000 VNĐ thanh toán trong 15 ngày."
        p2 = "Điều 2. Mức phạt vi phạm là 8% giá trị nghĩa vụ bị vi phạm."
        p3 = "Điều 3. Hai bên cam kết bảo mật tuyệt đối toàn bộ tài liệu hợp đồng."
        docx_bytes = _build_simple_docx([p1, p2, p3])

        # Converted PDF reflowed onto 3 pages (with repeated header/page numbers) vs modified PDF on 2 pages.
        converted_3p = make_digital_pdf(
            [
                f"HỢP ĐỒNG MẪU\n{p1}\nTrang 1/3",
                f"HỢP ĐỒNG MẪU\n{p2}\nTrang 2/3",
                f"HỢP ĐỒNG MẪU\n{p3}\nTrang 3/3",
            ]
        )
        modified_2p = make_digital_pdf(
            [
                f"HỢP ĐỒNG MẪU\n{p1}\n{p2}\nTrang 1/2",
                f"HỢP ĐỒNG MẪU\n{p3}\nTrang 2/2",
            ]
        )

        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=converted_3p,
            ),
        )

        svc = ComparisonService()
        drift_report = svc.compare_bytes(
            docx_bytes,
            modified_2p,
            orig_name="contract.docx",
            mod_name="partner.pdf",
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=72,
        )
        assert drift_report.metadata.comparison_mode == "docx_via_pdf"
        assert drift_report.metadata.original_page_count == 3
        assert drift_report.metadata.modified_page_count == 2
        assert drift_report.metadata.page_count_diff == -1
        assert drift_report.verdict is Verdict.REVIEW_REQUIRED
        assert "khác bộ font" in drift_report.verdict_summary
        assert not any(
            c.change_type in {ChangeType.PAGE_ADDED, ChangeType.PAGE_REMOVED}
            for c in drift_report.changes
        )
        # Still keeps real visual pages covering all 3 slots!
        assert len(drift_report.visual_pages) == 3
        assert drift_report.visual_pages[0].original_png_b64 is not None
        assert drift_report.visual_pages[0].modified_png_b64 is not None
        assert drift_report.visual_pages[2].page_original == 3
        assert drift_report.visual_pages[2].page_modified is None
        assert drift_report.visual_pages[2].original_png_b64 is not None

        # Font drift + critical financial tampering -> STILL HIGH_RISK_ALERT (without false PAGE_REMOVED)
        tampered_2p = make_digital_pdf(
            [
                f"HỢP ĐỒNG MẪU\n{p1.replace('500.000.000', '900.000.000')}\n{p2}\nTrang 1/2",
                f"HỢP ĐỒNG MẪU\n{p3}\nTrang 2/2",
            ]
        )
        drift_tampered = svc.compare_bytes(
            docx_bytes,
            tampered_2p,
            orig_name="contract.docx",
            mod_name="tampered.pdf",
            visual_scope=VisualScope.NONE,
        )
        assert drift_tampered.verdict is Verdict.HIGH_RISK_ALERT
        assert any("FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes for c in drift_tampered.changes)
        assert not any(c.change_type is ChangeType.PAGE_REMOVED for c in drift_tampered.changes)

        # Genuine added page with substantial new content -> Font Drift Guard must NOT hide PAGE_ADDED
        converted_2p = modified_2p
        modified_3p_added = make_digital_pdf(
            [
                f"HỢP ĐỒNG MẪU\n{p1}\n{p2}\nTrang 1/3",
                f"HỢP ĐỒNG MẪU\n{p3}\nTrang 2/3",
                "HỢP ĐỒNG MẪU\nPhụ lục bổ sung: Bên B có toàn quyền đơn phương tự động gia hạn hợp đồng thêm 05 năm không cần thông báo.\nTrang 3/3",
            ]
        )
        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=converted_2p,
            ),
        )
        added_report = svc.compare_bytes(
            docx_bytes,
            modified_3p_added,
            orig_name="contract.docx",
            mod_name="added_page.pdf",
            visual_scope=VisualScope.NONE,
        )
        assert added_report.verdict is Verdict.HIGH_RISK_ALERT
        assert any(c.change_type is ChangeType.PAGE_ADDED for c in added_report.changes)

    def test_tier1_falls_back_to_tier2_when_converted_pdf_is_corrupt_and_closes_handles(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
        sample_corrupt_pdf_bytes: bytes,
    ) -> None:
        docx_bytes = _build_simple_docx(["Điều 1. Nội dung hợp đồng."])
        mod_pdf = make_digital_pdf(["Điều 1. Nội dung hợp đồng."])

        real_open = service_module.open_pdf_safely
        close_log: list[str] = []

        def tracking_open(data: bytes, **kwargs: Any) -> _CloseTrackingDocument:
            doc = real_open(data, **kwargs)
            return _CloseTrackingDocument(doc, close_log, str(kwargs.get("filename", "doc")))

        monkeypatch.setattr(service_module, "open_pdf_safely", tracking_open)
        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=sample_corrupt_pdf_bytes,
            ),
        )

        svc = ComparisonService()
        report = svc.compare_bytes(
            docx_bytes,
            mod_pdf,
            orig_name="source.docx",
            mod_name="returned.pdf",
            visual_scope=VisualScope.NONE,
        )
        assert report.metadata.comparison_mode == "docx_vs_pdf"
        assert report.metadata.checks.visual_diff_applicable is False
        assert report.metadata.checks.visual_status == "skipped_docx_source"
        assert report.verdict is Verdict.REVIEW_REQUIRED
        assert any("tự động chuyển sang chế độ đối chiếu văn bản thuần" in w for w in report.metadata.warnings)
        # Both the initial mod_pdf handle and the Tier-2 fallback mod_pdf handle were closed cleanly.
        assert close_log == ["returned.pdf", "returned.pdf"]


# ---------------------------------------------------------------------------
# Tier 2 (docx_vs_pdf) tests
# ---------------------------------------------------------------------------


class TestTier2DocxVsPdf:
    def test_text_only_mode_skips_converter_produces_clean_previews_and_blocks_safe_exact_match(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
    ) -> None:
        def fail_if_called(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("convert_docx_to_pdf must NOT be called when docx_mode='text_only'.")

        monkeypatch.setattr(service_module, "convert_docx_to_pdf", fail_if_called)

        lines = [
            "HỢP ĐỒNG CUNG CẤP DỊCH VỤ SỐ 01/2026",
            "Tổng giá trị hợp đồng là 500.000.000 VNĐ.",
            "Các bên cam kết bảo mật tuyệt đối tài liệu.",
        ]
        docx_bytes = _build_simple_docx(lines)
        mod_pdf = make_digital_pdf(
            [
                "\n".join(lines[:2]),
                lines[2],
            ]
        )

        svc = ComparisonService()
        report = svc.compare_bytes(
            docx_bytes,
            mod_pdf,
            orig_name="contract.docx",
            mod_name="signed.pdf",
            docx_mode=DocxMode.TEXT_ONLY,
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=72,
        )
        assert report.metadata.comparison_mode == "docx_vs_pdf"
        assert report.metadata.original_format == "docx"
        assert report.metadata.modified_format == "pdf"
        assert report.metadata.docx_mode is DocxMode.TEXT_ONLY
        assert report.metadata.docx_converter_engine is None
        assert report.metadata.original_page_count == 0
        assert report.metadata.modified_page_count == 2
        assert report.metadata.page_count_diff == 0
        assert report.metadata.checks.visual_diff_applicable is False
        assert report.metadata.checks.visual_status == "skipped_docx_source"
        assert report.metadata.checks.visual_exact_match is None
        assert report.metadata.checks.page_sizes_match is None
        assert report.metadata.incomplete is False
        assert report.similarity.normalized_exact_match is True
        # Tier 2 NEVER grants SAFE_EXACT_MATCH
        assert report.verdict is Verdict.REVIEW_REQUIRED
        assert any("text_only" in w for w in report.metadata.warnings)
        assert not any(
            c.change_type in {ChangeType.PAGE_ADDED, ChangeType.PAGE_REMOVED}
            for c in report.changes
        )

        # Clean previews for modified PDF pages (no fake white/green overlay)
        assert len(report.visual_pages) == 2
        for idx, vp in enumerate(report.visual_pages, start=1):
            assert vp.page_original is None
            assert vp.page_modified == idx
            assert vp.original_png_b64 is None
            assert vp.diff_png_b64 is None
            assert vp.modified_png_b64 is not None
            assert vp.has_visual_diff is False
            assert vp.diff_pixel_ratio == 0.0

    @pytest.mark.parametrize(
        ("error_code", "warning_text"),
        [
            (
                "DOCX_CONVERTER_UNAVAILABLE",
                "Không tìm thấy Microsoft Word hoặc LibreOffice trên máy; hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần.",
            ),
            (
                "DOCX_CONVERSION_TIMEOUT",
                "Chuyển đổi Word→PDF (libreoffice) vượt quá thời gian chờ (45s); hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần.",
            ),
        ],
    )
    def test_auto_mode_falls_back_gracefully_on_missing_or_failed_converter(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
        error_code: str,
        warning_text: str,
    ) -> None:
        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=False,
                engine=None if error_code == "DOCX_CONVERTER_UNAVAILABLE" else "libreoffice",
                pdf_bytes=None,
                warning=warning_text,
                error_code=error_code,
            ),
        )

        docx_bytes = _build_simple_docx(
            [
                "Điều 1. Tổng giá trị hợp đồng là 500.000.000 VNĐ.",
                "Điều 2. Thời hạn thanh toán là 15 ngày.",
            ]
        )
        tampered_pdf = make_digital_pdf(
            [
                "Điều 1. Tổng giá trị hợp đồng là 580.000.000 VNĐ.\nĐiều 2. Thời hạn thanh toán là 15 ngày."
            ]
        )

        svc = ComparisonService()
        report = svc.compare_bytes(
            docx_bytes,
            tampered_pdf,
            orig_name="orig.docx",
            mod_name="tampered.pdf",
            docx_mode=DocxMode.AUTO,
            visual_scope=VisualScope.NONE,
        )
        assert report.metadata.comparison_mode == "docx_vs_pdf"
        assert report.metadata.docx_converter_engine is None
        assert report.metadata.checks.visual_diff_applicable is False
        assert report.metadata.checks.visual_status == "skipped_docx_source"
        assert warning_text in report.metadata.warnings
        assert report.visual_pages == []
        assert report.verdict is Verdict.HIGH_RISK_ALERT
        assert any("FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes for c in report.changes)
        assert all(c.page_modified == 1 for c in report.changes)

    def test_tier2_external_uri_link_mismatch_triggers_high_risk_alert(
        self,
        make_digital_pdf: Any,
    ) -> None:
        docx_bytes = _build_simple_docx(
            ["Điều 1. Quy định chung."],
            extra_body_xml='<w:p><w:hyperlink r:id="rId1"><w:r><w:t>Trang chủ</w:t></w:r></w:hyperlink></w:p>',
            doc_rels=[
                (
                    "rId1",
                    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                    "https://trusted.example.com/terms",
                    "External",
                )
            ],
        )
        base_pdf = make_digital_pdf(["Điều 1. Quy định chung.\nTrang chủ"])
        evil_pdf = _add_uri_link_to_pdf(base_pdf, "https://phishing.example.net/terms")

        svc = ComparisonService()
        report = svc.compare_bytes(
            docx_bytes,
            evil_pdf,
            orig_name="orig.docx",
            mod_name="evil.pdf",
            docx_mode="text_only",
            visual_scope=VisualScope.NONE,
        )
        assert report.verdict is Verdict.HIGH_RISK_ALERT
        assert len(report.metadata.checks.link_changes) == 2
        assert any("trusted.example.com" in item for item in report.metadata.checks.link_changes)
        assert any("phishing.example.net" in item for item in report.metadata.checks.link_changes)

    def test_tier2_preview_respects_report_image_budget(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
    ) -> None:
        docx_bytes = _build_simple_docx(["Trang nội dung hợp đồng số 1."])
        pdf_3p = make_digital_pdf(["Trang nội dung hợp đồng số 1."] * 3)

        svc = ComparisonService()
        baseline = svc.compare_bytes(
            docx_bytes,
            pdf_3p,
            orig_name="orig.docx",
            mod_name="mod.pdf",
            docx_mode="text_only",
            visual_dpi=72,
        )
        assert len(baseline.visual_pages) == 3
        first_bytes = len(baseline.visual_pages[0].modified_png_b64 or "")
        assert first_bytes > 0

        monkeypatch.setattr(reporter_module, "REPORT_IMAGE_MAX_BASE64_BYTES", first_bytes + 1)
        limited = svc.compare_bytes(
            docx_bytes,
            pdf_3p,
            orig_name="orig.docx",
            mod_name="mod.pdf",
            docx_mode="text_only",
            visual_dpi=72,
        )
        assert len(limited.visual_pages) == 3
        assert limited.visual_pages[0].modified_png_b64 is not None
        assert limited.visual_pages[1].modified_png_b64 is None
        assert limited.visual_pages[2].modified_png_b64 is None
        assert limited.metadata.checks.png_budget_exhausted is True
        assert any("/api/visual-page" in w for w in limited.metadata.warnings)


# ---------------------------------------------------------------------------
# On-demand render_visual_page tests for both tiers
# ---------------------------------------------------------------------------


class TestRenderVisualPageForDocx:
    def test_preview_only_renders_clean_pdf_preview_and_rejects_page_original_on_docx(
        self,
        sample_contract_original_bytes: bytes,
    ) -> None:
        docx_bytes = _build_simple_docx(["Hợp đồng gốc dạng Word."])
        svc = ComparisonService()

        # 1. preview_only=True with .docx original and page_original=None -> clean preview
        preview = svc.render_visual_page(
            docx_bytes,
            sample_contract_original_bytes,
            page_original=None,
            page_modified=2,
            dpi=72,
            orig_name="contract.docx",
            mod_name="signed.pdf",
            preview_only=True,
        )
        assert preview.page_original is None
        assert preview.page_modified == 2
        assert preview.original_png_b64 is None
        assert preview.diff_png_b64 is None
        assert preview.modified_png_b64 is not None
        assert preview.has_visual_diff is False

        # 2. preview_only=True without re-uploading original_file -> also works
        preview_no_orig = svc.render_visual_page(
            None,
            sample_contract_original_bytes,
            page_original=None,
            page_modified=1,
            dpi=72,
            preview_only=True,
        )
        assert preview_no_orig.page_modified == 1
        assert preview_no_orig.modified_png_b64 is not None

        # 3. Requesting page_original on raw .docx -> 400 VISUAL_DIFF_UNSUPPORTED_FOR_DOCX
        with pytest.raises(PdfSecurityError) as exc_unsupported:
            svc.render_visual_page(
                docx_bytes,
                sample_contract_original_bytes,
                page_original=1,
                page_modified=1,
                dpi=72,
                orig_name="contract.docx",
                mod_name="signed.pdf",
            )
        assert exc_unsupported.value.error_code == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"
        assert exc_unsupported.value.status_code == 400

        # 4. Byte budget cap still enforced in preview_only mode
        old_cap = service_module.MAX_VISUAL_PAGE_BASE64_BYTES
        try:
            service_module.MAX_VISUAL_PAGE_BASE64_BYTES = 8
            with pytest.raises(PdfSecurityError) as exc_cap:
                svc.render_visual_page(
                    docx_bytes,
                    sample_contract_original_bytes,
                    page_original=None,
                    page_modified=1,
                    dpi=72,
                    preview_only=True,
                )
            assert exc_cap.value.status_code == 413
        finally:
            service_module.MAX_VISUAL_PAGE_BASE64_BYTES = old_cap


# ---------------------------------------------------------------------------
# 3-Phase Isolated Orchestration tests (PdfWorker + converter outside RLIMIT_AS)
# ---------------------------------------------------------------------------


class TestThreePhaseIsolatedOrchestration:
    def test_compare_documents_isolated_runs_converter_in_parent_outside_pdf_worker(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sample_contract_original_bytes: bytes,
        tmp_path: Path,
    ) -> None:
        parent_pid = os.getpid()
        converter_pids: list[int] = []
        docx_bytes = _build_simple_docx(["Hợp đồng gốc"])

        def parent_converter(*args: Any, **kwargs: Any) -> DocxConversionResult:
            converter_pids.append(os.getpid())
            assert kwargs.get("skip_preflight") is True
            return DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=sample_contract_original_bytes,
            )

        monkeypatch.setattr(service_module, "convert_docx_to_pdf", parent_converter)

        svc = ComparisonService()

        # Tier 1 via compare_documents_isolated
        report = compare_documents_isolated(
            svc,
            docx_bytes,
            sample_contract_original_bytes,
            orig_name="contract.docx",
            mod_name="signed.pdf",
            ocr_mode=service_module.OcrMode.OFF,
            visual_dpi=72,
        )
        assert converter_pids == [parent_pid]
        assert report.metadata.comparison_mode == "docx_via_pdf"
        assert report.metadata.docx_converter_engine == "libreoffice"
        assert report.verdict is Verdict.SAFE_EXACT_MATCH

        # Tier 2 (text_only) via compare_files_isolated (skips converter completely)
        docx_path = tmp_path / "source.docx"
        pdf_path = tmp_path / "returned.pdf"
        docx_path.write_bytes(docx_bytes)
        pdf_path.write_bytes(sample_contract_original_bytes)

        converter_pids.clear()
        report_t2 = compare_files_isolated(
            svc,
            docx_path,
            pdf_path,
            ocr_mode=service_module.OcrMode.OFF,
            visual_dpi=72,
            docx_mode=DocxMode.TEXT_ONLY,
        )
        assert converter_pids == []
        assert report_t2.metadata.comparison_mode == "docx_vs_pdf"
        assert report_t2.metadata.checks.visual_status == "skipped_docx_source"
        assert report_t2.verdict is Verdict.HIGH_RISK_ALERT

        # Direct compare_files with .docx works with docx_mode='text_only'
        report_files_direct = svc.compare_files(
            docx_path,
            pdf_path,
            ocr_mode=service_module.OcrMode.OFF,
            visual_scope=VisualScope.NONE,
            docx_mode=DocxMode.TEXT_ONLY,
        )
        assert report_files_direct.metadata.comparison_mode == "docx_vs_pdf"
        assert report_files_direct.metadata.original_filename == "source.docx"

        # pdf_vs_pdf via compare_documents_isolated stays 100% intact
        pdf_report = compare_documents_isolated(
            svc,
            sample_contract_original_bytes,
            sample_contract_original_bytes,
            orig_name="a.pdf",
            mod_name="b.pdf",
            ocr_mode=service_module.OcrMode.OFF,
            visual_dpi=72,
        )
        assert converter_pids == []
        assert pdf_report.metadata.comparison_mode == "pdf_vs_pdf"
        assert pdf_report.verdict is Verdict.SAFE_EXACT_MATCH

        # On-demand render_visual_page_isolated for Tier 2 (preview_only=True, no converter needed)
        vis_t2 = render_visual_page_isolated(
            svc,
            docx_bytes,
            sample_contract_original_bytes,
            page_original=None,
            page_modified=2,
            dpi=72,
            orig_name="contract.docx",
            mod_name="signed.pdf",
            preview_only=True,
        )
        assert converter_pids == []
        assert vis_t2.page_original is None
        assert vis_t2.page_modified == 2
        assert vis_t2.modified_png_b64 is not None
        assert vis_t2.diff_png_b64 is None

        # On-demand render_visual_page_isolated for Tier 1 (.docx + page_original=1)
        vis_t1 = render_visual_page_isolated(
            svc,
            docx_bytes,
            sample_contract_original_bytes,
            page_original=1,
            page_modified=1,
            dpi=72,
            orig_name="contract.docx",
            mod_name="signed.pdf",
        )
        assert converter_pids == [parent_pid]
        assert vis_t1.page_original == 1
        assert vis_t1.page_modified == 1
        assert vis_t1.original_png_b64 is not None
        assert vis_t1.modified_png_b64 is not None
        assert vis_t1.diff_png_b64 is not None

        # On-demand render_visual_page_isolated raises VISUAL_DIFF_UNSUPPORTED_FOR_DOCX when converter fails
        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=False,
                engine=None,
                pdf_bytes=None,
                warning="Không tìm thấy bộ chuyển đổi.",
                error_code="DOCX_CONVERTER_UNAVAILABLE",
            ),
        )
        with pytest.raises(PdfSecurityError) as exc_unavail:
            render_visual_page_isolated(
                svc,
                docx_bytes,
                sample_contract_original_bytes,
                page_original=1,
                page_modified=1,
                dpi=72,
                orig_name="contract.docx",
                mod_name="signed.pdf",
            )
        assert exc_unavail.value.error_code == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"
        assert exc_unavail.value.status_code == 400

        # Ensure no orphaned worker children remain
        assert not multiprocessing.active_children()


# ---------------------------------------------------------------------------
# Security gate tests: block Phase-2 Word/LibreOffice conversion on unsafe DOCX
# ---------------------------------------------------------------------------


def _build_attached_template_docx(clause_text: str) -> bytes:
    """Build a .docx referencing an external attachedTemplate (SMB/HTTP SSRF/Net-NTLMv2 trigger)."""
    settings_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:settings xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
        '<w:attachedTemplate r:id="rIdTpl1"/>'
        "</w:settings>"
    )
    settings_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{REL_NS}">'
        '<Relationship Id="rIdTpl1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate" '
        'Target="http://169.254.169.254/template.dotm" TargetMode="External"/>'
        "</Relationships>"
    )
    return _build_simple_docx(
        [clause_text],
        doc_rels=[
            (
                "rIdSettings",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings",
                "settings.xml",
                "",
            )
        ],
        extra_parts={
            "word/settings.xml": settings_xml,
            "word/_rels/settings.xml.rels": settings_rels,
        },
    )


def _build_ddeauto_docx(clause_text: str) -> bytes:
    """Build a .docx containing a DDEAUTO dynamic field."""
    return _build_docx_from_body(
        f"<w:p><w:r><w:t>{xml_escape(clause_text)}</w:t></w:r></w:p>"
        '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText> DDEAUTO c:\\\\windows\\\\system32\\\\cmd.exe "/k calc.exe" </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
    )


def _build_includetext_docx(clause_text: str) -> bytes:
    """Build a .docx containing an INCLUDETEXT external field."""
    return _build_docx_from_body(
        f"<w:p><w:r><w:t>{xml_escape(clause_text)}</w:t></w:r></w:p>"
        '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText> INCLUDETEXT "file:///etc/passwd" </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
    )


def _build_altchunk_docx(clause_text: str) -> bytes:
    """Build a .docx containing both aFChunk relationship and <w:altChunk> element."""
    return _build_docx_from_body(
        f"<w:p><w:r><w:t>{xml_escape(clause_text)}</w:t></w:r></w:p>"
        '<w:altChunk r:id="rIdChunk1"/>',
        doc_rels=[
            (
                "rIdChunk1",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/aFChunk",
                "chunk.html",
                "",
            )
        ],
        extra_parts={"word/chunk.html": "<html><body>external chunk</body></html>"},
    )


class TestUnsafeDocxConversionSecurityGate:
    """Verify Phase-2 Word/LibreOffice conversion is strictly blocked on unsafe DOCX files."""

    @pytest.mark.parametrize(
        ("label", "builder", "expected_reason_hint"),
        [
            ("attachedTemplate", _build_attached_template_docx, "attachedTemplate"),
            ("DDEAUTO", _build_ddeauto_docx, "DDEAUTO"),
            ("INCLUDETEXT", _build_includetext_docx, "INCLUDETEXT"),
            ("altChunk_aFChunk", _build_altchunk_docx, "altChunk"),
        ],
    )
    def test_compare_bytes_blocks_converter_and_falls_back_to_tier2_with_security_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
        label: str,
        builder: Any,
        expected_reason_hint: str,
    ) -> None:
        def fail_converter(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"convert_docx_to_pdf MUST NOT be called for unsafe DOCX ({label}).")

        monkeypatch.setattr(service_module, "convert_docx_to_pdf", fail_converter)

        clause = "Điều 1. Tổng giá trị hợp đồng là 500.000.000 VNĐ thanh toán trong 15 ngày."
        unsafe_docx = builder(clause)
        matching_pdf = make_digital_pdf([clause])
        tampered_pdf = make_digital_pdf([clause.replace("500.000.000", "900.000.000")])

        svc = ComparisonService()

        # 1. Matching text -> blocked from converter, clean Tier-2 fallback with security warning
        report_match = svc.compare_bytes(
            unsafe_docx,
            matching_pdf,
            orig_name=f"{label}.docx",
            mod_name="matching.pdf",
            docx_mode=DocxMode.AUTO,
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=72,
        )
        assert report_match.metadata.comparison_mode == "docx_vs_pdf"
        assert report_match.metadata.docx_converter_engine is None
        assert report_match.metadata.checks.visual_diff_applicable is False
        assert report_match.metadata.checks.visual_status == "skipped_docx_source"
        assert report_match.similarity.normalized_exact_match is True
        assert report_match.verdict is Verdict.REVIEW_REQUIRED
        security_warnings = [w for w in report_match.metadata.warnings if "Cảnh báo bảo mật" in w]
        assert security_warnings, f"Expected Vietnamese security warning for {label}"
        assert "SSRF" in security_warnings[0]
        assert expected_reason_hint.lower() in security_warnings[0].lower()

        # 2. Tampered financial text -> still catches CRITICAL risk while converter stays blocked
        report_tampered = svc.compare_bytes(
            unsafe_docx,
            tampered_pdf,
            orig_name=f"{label}.docx",
            mod_name="tampered.pdf",
            docx_mode=DocxMode.AUTO,
            visual_scope=VisualScope.NONE,
        )
        assert report_tampered.metadata.comparison_mode == "docx_vs_pdf"
        assert report_tampered.verdict is Verdict.HIGH_RISK_ALERT
        assert any("FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes for c in report_tampered.changes)
        assert any("Cảnh báo bảo mật" in w for w in report_tampered.metadata.warnings)

    @pytest.mark.parametrize(
        ("label", "builder"),
        [
            ("attachedTemplate", _build_attached_template_docx),
            ("DDEAUTO", _build_ddeauto_docx),
            ("altChunk_aFChunk", _build_altchunk_docx),
        ],
    )
    def test_isolated_helpers_and_visual_page_never_invoke_converter_on_unsafe_docx(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
        tmp_path: Path,
        label: str,
        builder: Any,
    ) -> None:
        def fail_converter(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"convert_docx_to_pdf MUST NOT be called in isolated flow ({label}).")

        monkeypatch.setattr(service_module, "convert_docx_to_pdf", fail_converter)

        clause = "Điều 1. Tổng giá trị hợp đồng là 500.000.000 VNĐ."
        unsafe_docx = builder(clause)
        tampered_pdf = make_digital_pdf([clause.replace("500.000.000", "750.000.000")])

        svc = ComparisonService()

        # 1. compare_documents_isolated -> falls back cleanly to docx_vs_pdf without calling converter
        iso_report = compare_documents_isolated(
            svc,
            unsafe_docx,
            tampered_pdf,
            orig_name=f"{label}.docx",
            mod_name="tampered.pdf",
            ocr_mode=service_module.OcrMode.OFF,
            visual_scope=VisualScope.NONE,
            docx_mode=DocxMode.AUTO,
        )
        assert iso_report.metadata.comparison_mode == "docx_vs_pdf"
        assert iso_report.metadata.docx_converter_engine is None
        assert iso_report.verdict is Verdict.HIGH_RISK_ALERT
        assert any("Cảnh báo bảo mật" in w for w in iso_report.metadata.warnings)

        # 2. compare_files_isolated -> same protection via file path entry point
        docx_file = tmp_path / f"{label}.docx"
        pdf_file = tmp_path / "tampered.pdf"
        docx_file.write_bytes(unsafe_docx)
        pdf_file.write_bytes(tampered_pdf)

        file_report = compare_files_isolated(
            svc,
            docx_file,
            pdf_file,
            ocr_mode=service_module.OcrMode.OFF,
            visual_scope=VisualScope.NONE,
            docx_mode=DocxMode.AUTO,
        )
        assert file_report.metadata.comparison_mode == "docx_vs_pdf"
        assert any("Cảnh báo bảo mật" in w for w in file_report.metadata.warnings)

        # 3. render_visual_page & render_visual_page_isolated with page_original=1 -> 400 VISUAL_DIFF_UNSUPPORTED_FOR_DOCX
        with pytest.raises(PdfSecurityError) as exc_direct:
            svc.render_visual_page(
                unsafe_docx,
                tampered_pdf,
                page_original=1,
                page_modified=1,
                dpi=72,
                orig_name=f"{label}.docx",
                mod_name="tampered.pdf",
            )
        assert exc_direct.value.error_code == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"
        assert exc_direct.value.status_code == 400

        with pytest.raises(PdfSecurityError) as exc_iso_vis:
            render_visual_page_isolated(
                svc,
                unsafe_docx,
                tampered_pdf,
                page_original=1,
                page_modified=1,
                dpi=72,
                orig_name=f"{label}.docx",
                mod_name="tampered.pdf",
            )
        assert exc_iso_vis.value.error_code == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"
        assert exc_iso_vis.value.status_code == 400
        assert "Cảnh báo bảo mật" in exc_iso_vis.value.message

        # 4. preview_only=True still safely renders the returned PDF page without invoking converter
        preview = render_visual_page_isolated(
            svc,
            unsafe_docx,
            tampered_pdf,
            page_original=None,
            page_modified=1,
            dpi=72,
            orig_name=f"{label}.docx",
            mod_name="tampered.pdf",
            preview_only=True,
        )
        assert preview.page_original is None
        assert preview.page_modified == 1
        assert preview.modified_png_b64 is not None
        assert preview.diff_png_b64 is None

        assert not multiprocessing.active_children()


def test_hybrid_keeps_matching_tiny_text_in_word_body_comment_and_pdf_page(make_digital_pdf: Any) -> None:
    tiny_text = "Tiny contract terms"
    tiny_paragraph = f'<w:p><w:r><w:rPr><w:sz w:val="3"/></w:rPr><w:t>{tiny_text}</w:t></w:r></w:p>'
    docx_bytes = _build_simple_docx(
        ["Contract terms", "Appendix"],
        extra_body_xml=tiny_paragraph,
        extra_parts={"word/comments.xml": (
            f'<w:comments xmlns:w="{W_NS}"><w:comment w:id="0">'
            f"{tiny_paragraph}</w:comment></w:comments>"
        )},
    )
    returned_pdf = make_digital_pdf(["Contract terms", "Appendix"])
    with pymupdf.open(stream=returned_pdf, filetype="pdf") as pdf:
        pdf[1].insert_text((50, 160), tiny_text, fontsize=1.5)
        rendered_pdf = pdf.tobytes()

    service = ComparisonService()
    report = service.compare_hybrid_with_converted_pdf(
        service.inspect_docx_bytes(docx_bytes), rendered_pdf, returned_pdf,
        converter_engine="ms_word", ocr_mode=OcrMode.OFF, visual_scope=VisualScope.NONE,
    )
    assert report.metadata.comparison_mode == "docx_via_pdf"
    assert [(a.anomaly_type, a.page_num) for a in report.anomalies] == [
        (AnomalyType.TINY_FONT_TEXT, 2),
        (AnomalyType.TINY_FONT_TEXT, None),
        (AnomalyType.TINY_FONT_TEXT, None),
        (AnomalyType.DOCX_HIDDEN_COMMENT, None),
    ]
    assert all(a.document_side == "original" and a.snippet == tiny_text for a in report.anomalies)
    assert report.risk_summary.anomaly_count == 4


@pytest.mark.parametrize("mode", [DocxMode.AUTO, DocxMode.TEXT_ONLY])
def test_word_anomalies_keep_document_locations_alongside_pdf_page_findings(
    mode: DocxMode, make_digital_pdf: Any,
) -> None:
    docx_bytes = _build_simple_docx(
        ["Contract terms", "Appendix"],
        extra_body_xml='<w:p><w:del w:id="1"><w:r><w:delText>Deleted terms</w:delText></w:r></w:del></w:p>',
        extra_parts={"word/comments.xml": (
            f'<w:comments xmlns:w="{W_NS}"><w:comment w:id="0">'
            "<w:p><w:r><w:t>Review\u200b note</w:t></w:r></w:p>"
            "</w:comment></w:comments>"
        )},
    )
    with pymupdf.open(stream=make_digital_pdf(["Contract terms", "Appendix"]), filetype="pdf") as pdf:
        pdf[1].insert_text((50, 160), "Tiny PDF terms", fontsize=1.5)
        rendered_pdf = pdf.tobytes()

    service = ComparisonService()
    options = dict(ocr_mode=OcrMode.OFF, visual_scope=VisualScope.NONE, docx_mode=mode)
    if mode is DocxMode.AUTO:
        report = service.compare_hybrid_with_converted_pdf(
            service.inspect_docx_bytes(docx_bytes), rendered_pdf, rendered_pdf,
            converter_engine="ms_word", **options,
        )
        assert report.metadata.comparison_mode == "docx_via_pdf"
        assert report.page_diffs[0].exact_match
    else:
        report = service.compare_bytes(docx_bytes, rendered_pdf, orig_name="contract.docx", **options)
        assert report.metadata.comparison_mode == "docx_vs_pdf"

    document_types = {
        AnomalyType.DOCX_HIDDEN_COMMENT, AnomalyType.DOCX_TRACK_CHANGES, AnomalyType.INVISIBLE_UNICODE,
    }
    parsed = ComparisonReport.model_validate_json(report.model_dump_json())
    assert {(a.anomaly_type, a.page_num) for a in parsed.anomalies if a.anomaly_type in document_types} == {
        (anomaly_type, None) for anomaly_type in document_types
    }
    tiny_findings = [
        (a.document_side, a.page_num) for a in parsed.anomalies if a.anomaly_type is AnomalyType.TINY_FONT_TEXT
    ]
    assert tiny_findings == ([("original", 2), ("modified", 2)] if mode is DocxMode.AUTO else [("modified", 2)])
    assert parsed.risk_summary.anomaly_count == len(document_types) + len(tiny_findings)
    html = reporter_module.render_html_report(report)
    assert "<td>Word Gốc (.docx)</td><td>XML Word</td>" in html
    assert "<td>PDF Đối chiếu</td><td>Trang 2</td>" in html
    if mode is DocxMode.AUTO:
        assert "<td>Word Gốc (.docx)</td><td>Trang 2</td>" in html
    terminal = format_terminal_summary(report)
    assert "(original, Word .docx, docx_hidden_comment)" in terminal
    assert "(modified, trang 2, tiny_font_text)" in terminal


# ---------------------------------------------------------------------------
# BUG-H4 & BUG-M4 integration tests for Word (.docx) vs PDF service flows
# ---------------------------------------------------------------------------


class TestBugH4AndBugM4WordFlows:
    def test_hybrid_identical_pdfs_alert_on_paragraph_mark_moves(self, make_digital_pdf: Any) -> None:
        clause = "Terms remain exactly the same."
        docx_bytes = _build_docx_from_body(
            '<w:p><w:pPr><w:rPr><w:moveFrom w:id="1" w:author="Reviewer"/></w:rPr></w:pPr></w:p>'
            '<w:p><w:pPr><w:rPr><w:moveTo w:id="2" w:author="Reviewer"/></w:rPr></w:pPr></w:p>'
            f"<w:p><w:r><w:t>{clause}</w:t></w:r></w:p>"
        )
        pdf_bytes = make_digital_pdf([clause])
        service = ComparisonService()

        report = service.compare_hybrid_with_converted_pdf(
            service.inspect_docx_bytes(docx_bytes),
            pdf_bytes,
            pdf_bytes,
            orig_name="paragraph_moves.docx",
            mod_name="returned.pdf",
            ocr_mode=OcrMode.OFF,
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=72,
        )

        assert report.metadata.comparison_mode == "docx_via_pdf"
        assert report.metadata.checks.hidden_text_incomplete is False
        assert report.verdict is Verdict.HIGH_RISK_ALERT
        assert report.risk_summary.anomaly_count == 1
        anomaly, = report.anomalies
        assert anomaly.anomaly_type is AnomalyType.DOCX_TRACK_CHANGES
        assert anomaly.risk_level is RiskLevel.HIGH
        assert "2 thay đổi Track Changes chưa chấp nhận (1 chèn, 1 xoá)" in anomaly.description
        assert "Reviewer" in anomaly.description
        assert anomaly.snippet == ""

    def test_docx_over_200_track_changes_group_in_both_tiers_and_exports(
        self,
        make_digital_pdf: Any,
    ) -> None:
        ins_xml = "".join(
            f'<w:p><w:ins w:id="{idx}" w:author="Reviewer"><w:r><w:t>Mục chèn {idx}.</w:t></w:r></w:ins></w:p>'
            for idx in range(1, 121)
        )
        del_xml = "".join(
            f'<w:p><w:del w:id="{idx}" w:author="Reviewer"><w:r><w:delText>Mục xóa {idx}.</w:delText></w:r></w:del></w:p>'
            for idx in range(121, 231)
        )
        docx_bytes = _build_docx_from_body(
            '<w:p><w:pPr><w:rPr><w:del w:id="231" w:author="Other reviewer" '
            'w:date="2026-12-17T08:00:00Z"/></w:rPr></w:pPr></w:p>' + ins_xml + del_xml
        )
        matching_lines = [f"Mục chèn {idx}." for idx in range(1, 121)]
        matching_pdf = make_digital_pdf([
            "\n".join(matching_lines[start:start + 24]) for start in range(0, len(matching_lines), 24)
        ])

        svc = ComparisonService()

        # Tier 2 (docx_vs_pdf / compare_docx_text_only)
        report_t2 = svc.compare_bytes(
            docx_bytes,
            matching_pdf,
            orig_name="many_revisions.docx",
            mod_name="returned.pdf",
            docx_mode=DocxMode.TEXT_ONLY,
            ocr_mode=OcrMode.OFF,
            visual_scope=VisualScope.NONE,
        )
        assert report_t2.metadata.comparison_mode == "docx_vs_pdf"

        # Tier 1 (docx_via_pdf / compare_hybrid_with_converted_pdf)
        report_t1 = svc.compare_hybrid_with_converted_pdf(
            svc.inspect_docx_bytes(docx_bytes),
            matching_pdf,
            matching_pdf,
            orig_name="many_revisions.docx",
            mod_name="returned.pdf",
            ocr_mode=OcrMode.OFF,
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=72,
        )
        assert report_t1.metadata.comparison_mode == "docx_via_pdf"

        for report in (report_t1, report_t2):
            parsed = ComparisonReport.model_validate_json(reporter_module.render_json_report(report))
            assert parsed.risk_summary.anomaly_count == 1
            assert parsed.metadata.checks.hidden_text_incomplete is False
            assert parsed.verdict is Verdict.HIGH_RISK_ALERT
            assert "1 dấu hiệu văn bản ẩn/đánh lừa rủi ro cao" in parsed.verdict_summary
            anomaly, = parsed.anomalies
            assert anomaly.id == "anom-0001"
            assert anomaly.anomaly_type is AnomalyType.DOCX_TRACK_CHANGES
            assert anomaly.risk_level is RiskLevel.HIGH
            assert "231 thay đổi Track Changes chưa chấp nhận (120 chèn, 111 xoá)" in anomaly.description
            assert "Other reviewer" in anomaly.description and "2026-12-17T08:00:00Z" in anomaly.description
            assert anomaly.snippet == "Mục chèn 1. · Mục chèn 2. · Mục chèn 3."

            rendered_html = reporter_module.render_html_report(report)
            assert "Chữ ẩn &amp; ký tự lạ (1)" in rendered_html
            assert rendered_html.count(anomaly.description) == 1
            assert rendered_html.count(anomaly.snippet) == 1
            assert "w:pPr/w:rPr/w:del" not in rendered_html

    def test_docx_result_hidden_text_incomplete_propagates_directly_to_both_tiers(
        self,
        make_digital_pdf: Any,
    ) -> None:
        clause = "Điều 1. Hợp đồng chuẩn mực."
        clean_docx = _build_simple_docx([clause])
        clean_pdf = make_digital_pdf([clause])

        svc = ComparisonService()
        base_result = svc.inspect_docx_bytes(clean_docx, orig_name="clean.docx")
        assert base_result.hidden_text_incomplete is False

        # Wrap a DocxExtractionResult-like object whose hidden_text_incomplete is True
        # while the underlying PDFs themselves have hidden_text_incomplete=False.
        class _IncompleteDocxResultProxy:
            def __init__(self, wrapped: Any) -> None:
                self._wrapped = wrapped
                self.document = wrapped.document
                self.anomalies = wrapped.anomalies
                self.has_page_number_field = wrapped.has_page_number_field
                self.external_links = wrapped.external_links
                self.hidden_text_incomplete = True

        incomplete_proxy = _IncompleteDocxResultProxy(base_result)

        report_t1 = svc.compare_hybrid_with_converted_pdf(
            incomplete_proxy,  # type: ignore[arg-type]
            clean_pdf,
            clean_pdf,
            orig_name="clean.docx",
            mod_name="clean.pdf",
            ocr_mode=OcrMode.OFF,
            visual_scope=VisualScope.CHANGED_ONLY,
            visual_dpi=72,
            converter_engine="libreoffice",
        )
        assert report_t1.metadata.checks.hidden_text_incomplete is True
        assert report_t1.metadata.checks.incomplete is True
        assert report_t1.metadata.incomplete is True
        assert report_t1.verdict is Verdict.REVIEW_REQUIRED

        report_t2 = svc.compare_docx_text_only(
            incomplete_proxy,  # type: ignore[arg-type]
            clean_pdf,
            orig_name="clean.docx",
            mod_name="clean.pdf",
            ocr_mode=OcrMode.OFF,
            visual_scope=VisualScope.NONE,
            docx_mode=DocxMode.TEXT_ONLY,
        )
        assert report_t2.metadata.checks.hidden_text_incomplete is True
        assert report_t2.metadata.checks.incomplete is True
        assert report_t2.metadata.incomplete is True
        assert report_t2.verdict is Verdict.REVIEW_REQUIRED

    def test_tier1_ocr_lost_links_downgraded_to_review_required_not_high_risk(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_digital_pdf: Any,
        sample_scanned_contract_bytes: bytes,
    ) -> None:
        clause = "Điều 1. Xem phụ lục trực tuyến.\nPhụ lục"
        linked_docx = _build_simple_docx(
            ["Điều 1. Xem phụ lục trực tuyến."],
            extra_body_xml='<w:p><w:hyperlink r:id="rIdLink"><w:r><w:t>Phụ lục</w:t></w:r></w:hyperlink></w:p>',
            doc_rels=[
                (
                    "rIdLink",
                    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                    "https://example.org/official-terms",
                    "External",
                )
            ],
        )
        converted_pdf = _add_uri_link_to_pdf(
            make_digital_pdf([clause]),
            "https://example.org/official-terms",
        )

        monkeypatch.setattr(
            service_module,
            "convert_docx_to_pdf",
            lambda *args, **kwargs: DocxConversionResult(
                success=True,
                engine="libreoffice",
                pdf_bytes=converted_pdf,
            ),
        )
        monkeypatch.setattr(
            extractor_module,
            "_run_page_ocr",
            lambda page, ocr_lang, ocr_dpi: clause,
        )

        svc = ComparisonService()
        report = svc.compare_bytes(
            linked_docx,
            sample_scanned_contract_bytes,
            orig_name="linked.docx",
            mod_name="scanned_signed.pdf",
            ocr_mode=OcrMode.AUTO,
            ocr_lang="eng",
            visual_scope=VisualScope.NONE,
            docx_mode=DocxMode.AUTO,
        )
        assert report.metadata.comparison_mode == "docx_via_pdf"
        assert report.page_diffs[0].extraction_method_original is ExtractionMethod.DIGITAL
        assert report.page_diffs[0].extraction_method_modified is ExtractionMethod.OCR
        assert report.metadata.checks.link_changes == []
        assert report.verdict is Verdict.REVIEW_REQUIRED
        assert "mất 1 liên kết PDF trên trang scan OCR" in report.verdict_summary
        assert any("scan OCR" in w for w in report.metadata.warnings)
