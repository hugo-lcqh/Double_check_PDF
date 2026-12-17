"""End-to-end tests for Hybrid 2-tier Word (.docx) vs PDF comparison across Service, API, CLI, and HTML reports."""

from __future__ import annotations

import base64
import io
import os
import re
import subprocess
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import pdf_checker.api as api_module
import pdf_checker.docx_converter as dc_module
import pdf_checker.service as service_module
from pdf_checker.api import CSP_POLICY, SECURITY_HEADERS, create_app
from pdf_checker.cli import EXIT_INVALID_INPUT, EXIT_OK, EXIT_THRESHOLD_EXCEEDED
from pdf_checker.cli import main as cli_main
from pdf_checker.docx_converter import DocxConverterInfo
from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonReport,
    DocxMode,
    RiskLevel,
    Verdict,
    VisualPageResult,
)
from pdf_checker.service import ComparisonService, compare_documents_isolated

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
V_NS = "urn:schemas-microsoft-com:vml"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


# ---------------------------------------------------------------------------
# OOXML / PDF / HTML Test Helpers
# ---------------------------------------------------------------------------


def _build_docx(
    body_inner: str,
    *,
    styles_xml: str | None = None,
    numbering_xml: str | None = None,
    headers: dict[str, str] | None = None,
    footers: dict[str, str] | None = None,
    comments_xml: str | None = None,
    doc_rels: list[tuple[str, str, str, str]] | None = None,
    extra_parts: dict[str, str | bytes] | None = None,
) -> bytes:
    """Build a valid in-memory OOXML (.docx) package with optional auxiliary parts."""
    overrides: list[str] = [
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    ]
    rels: list[tuple[str, str, str, str]] = list(doc_rels or [])
    parts: dict[str, str | bytes] = {}
    rel_seq = 100

    def _next_rid() -> str:
        nonlocal rel_seq
        rel_seq += 1
        return f"rIdE2E{rel_seq}"

    if styles_xml is not None:
        parts["word/styles.xml"] = styles_xml
        overrides.append(
            '<Override PartName="/word/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        )
        rels.append((
            _next_rid(),
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles",
            "styles.xml",
            "",
        ))

    if numbering_xml is not None:
        parts["word/numbering.xml"] = numbering_xml
        overrides.append(
            '<Override PartName="/word/numbering.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
        )
        rels.append((
            _next_rid(),
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering",
            "numbering.xml",
            "",
        ))

    for fname, content in (headers or {}).items():
        parts[f"word/{fname}"] = content
        overrides.append(
            f'<Override PartName="/word/{fname}" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        )
        rels.append((
            _next_rid(),
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/header",
            fname,
            "",
        ))

    for fname, content in (footers or {}).items():
        parts[f"word/{fname}"] = content
        overrides.append(
            f'<Override PartName="/word/{fname}" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        )
        rels.append((
            _next_rid(),
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer",
            fname,
            "",
        ))

    if comments_xml is not None:
        parts["word/comments.xml"] = comments_xml
        overrides.append(
            '<Override PartName="/word/comments.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
        )
        rels.append((
            _next_rid(),
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments",
            "comments.xml",
            "",
        ))

    if extra_parts:
        parts.update(extra_parts)

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Types xmlns="{CT_NS}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(overrides)
        + "</Types>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{REL_NS}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" xmlns:mc="{MC_NS}" '
        f'xmlns:wps="{WPS_NS}" xmlns:v="{V_NS}">'
        f"<w:body>{body_inner}</w:body>"
        "</w:document>"
    )

    doc_xml_content = parts.pop("word/document.xml", document_xml)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("word/document.xml", doc_xml_content)
        if rels:
            rel_items = "".join(
                f'<Relationship Id="{xml_escape(rid)}" Type="{xml_escape(rtype)}" '
                f'Target="{xml_escape(target)}"'
                f'{f" TargetMode=\"{xml_escape(mode)}\"" if mode else ""}/>'
                for rid, rtype, target, mode in rels
            )
            zf.writestr(
                "word/_rels/document.xml.rels",
                f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{REL_NS}">{rel_items}</Relationships>',
            )
        for path, payload in parts.items():
            zf.writestr(path, payload)
    return buf.getvalue()


def _build_simple_docx(
    paragraphs: list[str],
    *,
    extra_body_xml: str = "",
    styles_xml: str | None = None,
    comments_xml: str | None = None,
    doc_rels: list[tuple[str, str, str, str]] | None = None,
    extra_parts: dict[str, str | bytes] | None = None,
) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{xml_escape(line)}</w:t></w:r></w:p>" for line in paragraphs)
    return _build_docx(
        body + extra_body_xml,
        styles_xml=styles_xml,
        comments_xml=comments_xml,
        doc_rels=doc_rels,
        extra_parts=extra_parts,
    )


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


def _install_mock_converter(
    monkeypatch: pytest.MonkeyPatch,
    *,
    engine: str | None,
    pdf_bytes: bytes | None = None,
    recorded_calls: list[dict[str, Any]] | None = None,
) -> None:
    """Mock local MS Word COM / LibreOffice detection and subprocess execution."""
    if engine is None:
        info = DocxConverterInfo(available=False, engine=None, executable_path=None)
    elif engine == "ms_word":
        info = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        )
    elif engine == "libreoffice":
        lo_path = (
            r"C:\Program Files\LibreOffice\program\soffice.exe"
            if sys.platform == "win32"
            else "/usr/bin/soffice"
        )
        info = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=lo_path,
        )
    else:
        raise ValueError(f"Unexpected mock engine: {engine!r}")

    monkeypatch.setattr(dc_module, "detect_docx_converter", lambda **kwargs: info)
    monkeypatch.setattr(api_module, "detect_docx_converter", lambda: info)

    if engine is None:
        return

    class _FakeConvertedProcess:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = 55123
            self.returncode: int | None = None
            env = kwargs.get("env") or {}
            in_path: Path | None = None
            out_path: Path | None = None
            if engine == "ms_word":
                in_path = Path(env["PDFCHECK_DOCX_IN"])
                out_path = Path(env["PDFCHECK_DOCX_OUT"])
                assert in_path.is_file() and in_path.name == "input.docx"
                assert out_path.name == "output.pdf"
                assert dc_module._MS_WORD_POWERSHELL_SCRIPT in cmd
            else:
                in_path = Path(cmd[-1])
                outdir_idx = cmd.index("--outdir") + 1
                out_dir = Path(cmd[outdir_idx])
                assert in_path.is_file() and in_path.name == "input.docx"
                out_path = out_dir / "input.pdf"
            if pdf_bytes is not None:
                out_path.write_bytes(pdf_bytes)
            if recorded_calls is not None:
                recorded_calls.append({
                    "pid": os.getpid(),
                    "engine": engine,
                    "cmd": list(cmd),
                    "in_path": str(in_path),
                    "out_path": str(out_path),
                })

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    real_popen = subprocess.Popen

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        cmd_list = list(cmd) if isinstance(cmd, (list, tuple)) else []
        env = kwargs.get("env") or {}
        if (
            (engine == "ms_word" and "PDFCHECK_DOCX_IN" in env)
            or (engine == "libreoffice" and "--convert-to" in cmd_list)
            or (cmd_list and str(cmd_list[0]) == str(info.executable_path))
        ):
            return _FakeConvertedProcess(cmd_list, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _dispatch_popen)


def _docx_and_pdf_files(
    orig_bytes: bytes,
    mod_bytes: bytes,
    orig_name: str = "goc.docx",
    mod_name: str = "trave.pdf",
) -> dict[str, tuple[str, bytes, str]]:
    return {
        "original_file": (orig_name, orig_bytes, DOCX_MIME),
        "modified_file": (mod_name, mod_bytes, "application/pdf"),
    }


def _pdf_files(
    orig_bytes: bytes,
    mod_bytes: bytes,
    orig_name: str = "goc.pdf",
    mod_name: str = "trave.pdf",
) -> dict[str, tuple[str, bytes, str]]:
    return {
        "original_file": (orig_name, orig_bytes, "application/pdf"),
        "modified_file": (mod_name, mod_bytes, "application/pdf"),
    }


def _assert_security_headers(response: Any) -> None:
    assert response.headers.get("content-security-policy") == CSP_POLICY
    for name, expected in SECURITY_HEADERS.items():
        assert response.headers.get(name.lower()) == expected


def _decode_png_b64(b64_data: str | None) -> Image.Image:
    assert b64_data is not None and len(b64_data) > 0
    raw = base64.b64decode(b64_data, validate=True)
    assert raw.startswith(PNG_MAGIC)
    img = Image.open(io.BytesIO(raw))
    img.load()
    return img


class _SafeHtmlAuditor(HTMLParser):
    """Parse HTML report DOM to verify zero scripts, inline handlers, or external URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forbidden_findings: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in {"script", "iframe", "object", "embed", "link", "svg"}:
            self.forbidden_findings.append(f"Found forbidden <{tag_l}> tag")
        for attr_name, attr_val in attrs:
            name_l = attr_name.lower()
            val_s = attr_val or ""
            if name_l.startswith("on"):
                self.forbidden_findings.append(f"Found inline handler {name_l} on <{tag_l}>")
            if name_l in {"src", "href", "action", "data"}:
                val_l = val_s.strip().lower()
                if val_l.startswith(("http://", "https://", "//", "javascript:")):
                    self.forbidden_findings.append(f"Found unsafe URL in {name_l}: {val_s}")
                if name_l == "src" and tag_l == "img" and not val_l.startswith("data:image/png;base64,"):
                    self.forbidden_findings.append(f"Found non-PNG img src: {val_s[:40]}")


def _assert_html_self_contained_and_xss_safe(html_text: str) -> None:
    assert html_text.lstrip().startswith("<!DOCTYPE html>")
    assert 'http-equiv="Content-Security-Policy"' in html_text
    assert "<style>" in html_text
    assert not re.search(r"https?://", html_text, re.IGNORECASE)
    assert "@import" not in html_text.lower()

    auditor = _SafeHtmlAuditor()
    auditor.feed(html_text)
    auditor.close()
    assert auditor.forbidden_findings == [], f"Unsafe HTML constructs: {auditor.forbidden_findings}"


def _find_pdfcheck_binary() -> Path:
    """Locate the installed ``pdfcheck`` console script on POSIX and Windows."""
    repo_root = Path(__file__).resolve().parents[1]
    exe_dir = Path(sys.executable).parent
    if sys.platform == "win32":
        candidates = (
            exe_dir / "pdfcheck.exe",
            exe_dir / "pdfcheck",
            repo_root / ".venv" / "Scripts" / "pdfcheck.exe",
            repo_root / ".venv" / "Scripts" / "pdfcheck",
        )
    else:
        candidates = (
            exe_dir / "pdfcheck",
            repo_root / ".venv" / "bin" / "pdfcheck",
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise AssertionError(
        "Missing pdfcheck binary; checked: " + ", ".join(str(p) for p in candidates)
    )


def _run_cli_subprocess(*args: str) -> subprocess.CompletedProcess[str]:
    pdfcheck_bin = _find_pdfcheck_binary()
    return subprocess.run(
        [str(pdfcheck_bin), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _build_realistic_tier2_contract_docx() -> bytes:
    """Build a complex contract .docx with merged tables, numbering.xml, TextBox mc:Choice/Fallback, and headers/footers."""
    numbering_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <w:numbering xmlns:w="{W_NS}">
      <w:abstractNum w:abstractNumId="0">
        <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="Điều %1."/></w:lvl>
        <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2."/></w:lvl>
      </w:abstractNum>
      <w:abstractNum w:abstractNumId="1">
        <w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/><w:lvlText w:val="&#xF0B7;"/></w:lvl>
      </w:abstractNum>
      <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
      <w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>
    </w:numbering>"""

    header1_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:hdr xmlns:w="{W_NS}">'
        '<w:p><w:r><w:t>CÔNG TY TNHH MINH AN — HỢP ĐỒNG BẢO MẬT 2026</w:t></w:r></w:p>'
        "</w:hdr>"
    )
    footer1_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:ftr xmlns:w="{W_NS}">'
        '<w:p>'
        '<w:r><w:t>Trang </w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText> PAGE </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:t>1</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        '<w:r><w:t> / </w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText> NUMPAGES </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:t>2</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        '</w:p>'
        "</w:ftr>"
    )

    body_xml = """
    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>
      <w:r><w:t>Giá trị hợp đồng và biểu phí dịch vụ</w:t></w:r></w:p>
    <w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr>
      <w:r><w:t>Tổng giá trị hợp đồng là 500.000.000 VNĐ (chưa VAT).</w:t></w:r></w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:tcPr><w:gridSpan w:val="3"/></w:tcPr>
          <w:p><w:r><w:t>BẢNG PHÂN BỔ THANH TOÁN</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr>
          <w:p><w:r><w:t>Gói A</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>Đợt 1</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>200.000.000 VNĐ</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc>
        <w:tc><w:p><w:r><w:t>Đợt 2</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>300.000.000 VNĐ</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr>
      <w:r><w:t>Tài liệu tham khảo trực tuyến: </w:t></w:r>
      <w:hyperlink r:id="rIdExt1"><w:r><w:t>Điều khoản SLA</w:t></w:r></w:hyperlink></w:p>
    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>
      <w:r><w:t>Trách nhiệm và nghĩa vụ các bên</w:t></w:r></w:p>
    <w:p><w:r><w:t>Bên A không chịu trách nhiệm đối với thiệt hại gián tiếp phát sinh.</w:t></w:r></w:p>
    <w:p><w:r><w:t>Bên A chịu toàn bộ chi phí vận chuyển và bảo hiểm hàng hóa.</w:t></w:r></w:p>
    <w:p>
      <w:r>
        <mc:AlternateContent>
          <mc:Choice Requires="wps">
            <w:drawing><wps:wsp><wps:txbx><w:txbxContent>
              <w:p><w:r><w:t>Khung lưu ý: Thanh toán qua ngân hàng Techcombank.</w:t></w:r></w:p>
            </w:txbxContent></wps:txbx></wps:wsp></w:drawing>
          </mc:Choice>
          <mc:Fallback>
            <w:pict><v:shape><v:textbox><w:txbxContent>
              <w:p><w:r><w:t>Khung lưu ý: Thanh toán qua ngân hàng Techcombank.</w:t></w:r></w:p>
            </w:txbxContent></v:textbox></v:shape></w:pict>
          </mc:Fallback>
        </mc:AlternateContent>
      </w:r>
    </w:p>
    """

    return _build_docx(
        body_xml,
        numbering_xml=numbering_xml,
        headers={"header1.xml": header1_xml},
        footers={"footer1.xml": footer1_xml},
        doc_rels=[
            (
                "rIdExt1",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                "https://terms.example.org/sla-2026",
                "External",
            )
        ],
    )


# ---------------------------------------------------------------------------
# 1. Tier 1 (docx_via_pdf) with Mock MS Word & LibreOffice
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ["ms_word", "libreoffice"])
def test_e2e_tier1_docx_via_pdf_safe_match_and_anomaly_downgrades(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pdf_factory: Any,
    engine: str,
) -> None:
    """Tier 1 achieves SAFE_EXACT_MATCH on clean match, and downgrades on w:vanish/Track Changes/Comment."""
    contract_lines = [
        "HỢP ĐỒNG DỊCH VỤ PHẦN MỀM SỐ 10/2026",
        "Giá trị thanh toán là 250.000.000 VNĐ.",
        "Bên A không chịu trách nhiệm thiệt hại gián tiếp.",
    ]
    clean_docx = _build_simple_docx(contract_lines)
    matching_pdf = pdf_factory.digital(["\n".join(contract_lines)])
    stamped_pdf = pdf_factory.stamp_overlay(matching_pdf, page_index=0, stamp_text="DA KY")

    calls: list[dict[str, Any]] = []
    _install_mock_converter(monkeypatch, engine=engine, pdf_bytes=matching_pdf, recorded_calls=calls)

    parent_pid = os.getpid()
    svc = ComparisonService()

    # 1A. Clean .docx + matching converted & modified PDFs -> SAFE_EXACT_MATCH across Service, API, CLI
    svc_report = compare_documents_isolated(
        svc,
        clean_docx,
        matching_pdf,
        orig_name="hop_dong_goc.docx",
        mod_name="hop_dong_tra_ve.pdf",
        ocr_mode="off",
        visual_dpi=96,
    )
    assert svc_report.verdict is Verdict.SAFE_EXACT_MATCH
    assert svc_report.verdict_label == "AN TOÀN - KHỚP 100%"
    assert svc_report.metadata.comparison_mode == "docx_via_pdf"
    assert svc_report.metadata.original_format == "docx"
    assert svc_report.metadata.modified_format == "pdf"
    assert svc_report.metadata.docx_converter_engine == engine
    assert svc_report.metadata.checks.visual_diff_applicable is True
    assert svc_report.metadata.checks.visual_status == "completed"
    assert svc_report.metadata.checks.visual_exact_match is True
    assert svc_report.metadata.incomplete is False
    assert len(calls) == 1
    assert calls[0]["pid"] == parent_pid

    with TestClient(create_app()) as client:
        health = client.get("/api/health").json()
        assert health["docx_converter_available"] is True
        assert health["docx_converter_engine"] == engine

        api_resp = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(clean_docx, matching_pdf),
            data={
                "ocr_mode": "off",
                "ocr_lang": "vie+eng",
                "visual_scope": "all",
                "visual_dpi": "96",
                "docx_mode": "auto",
            },
        )
        assert api_resp.status_code == 200, api_resp.text
        _assert_security_headers(api_resp)
        api_report = ComparisonReport.model_validate(api_resp.json())
        assert api_report.verdict is Verdict.SAFE_EXACT_MATCH
        assert api_report.metadata.docx_converter_engine == engine
        assert len(api_report.visual_pages) == 1
        assert api_report.visual_pages[0].has_visual_diff is False

        # Visual-only stamp overlay in Tier 1 -> REVIEW_REQUIRED with 3-pane visual PNGs
        stamp_resp = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(clean_docx, stamped_pdf),
            data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "96", "docx_mode": "auto"},
        )
        assert stamp_resp.status_code == 200
        stamp_report = ComparisonReport.model_validate(stamp_resp.json())
        assert stamp_report.verdict is Verdict.REVIEW_REQUIRED
        assert stamp_report.similarity.strict_exact_match is True
        assert stamp_report.visual_pages[0].has_visual_diff is True
        _decode_png_b64(stamp_report.visual_pages[0].original_png_b64).close()
        _decode_png_b64(stamp_report.visual_pages[0].modified_png_b64).close()
        _decode_png_b64(stamp_report.visual_pages[0].diff_png_b64).close()

    # CLI in-process (runs 3-phase flow with parent-process converter) -> exit 0
    p_docx = tmp_path / "clean.docx"
    p_pdf = tmp_path / "clean.pdf"
    p_html = tmp_path / "tier1.html"
    p_docx.write_bytes(clean_docx)
    p_pdf.write_bytes(matching_pdf)
    calls.clear()
    rc_ok = cli_main([
        "compare", str(p_docx), str(p_pdf),
        "--docx-mode", "auto", "--ocr", "off", "--dpi", "72",
        "--output-html", str(p_html), "--quiet",
    ])
    assert rc_ok == EXIT_OK
    assert len(calls) == 1 and calls[0]["pid"] == parent_pid
    tier1_html = p_html.read_text(encoding="utf-8")
    _assert_html_self_contained_and_xss_safe(tier1_html)
    assert "docx_via_pdf" in tier1_html
    assert engine in tier1_html

    # 1B. Even when converted PDF & returned PDF are 100% identical in text & pixels,
    #     w:vanish / Track Changes (w:ins/w:del) / Comment MUST downgrade SAFE_EXACT_MATCH!
    vanish_styles = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:styles xmlns:w="{W_NS}">'
        '<w:style w:type="character" w:styleId="HiddenClause">'
        '<w:rPr><w:vanish/></w:rPr>'
        "</w:style></w:styles>"
    )
    vanished_docx = _build_simple_docx(
        contract_lines,
        styles_xml=vanish_styles,
        extra_body_xml=(
            '<w:p><w:r><w:rPr><w:rStyle w:val="HiddenClause"/></w:rPr>'
            "<w:t>Điều khoản ẩn w:vanish phí phạt 50%</w:t></w:r></w:p>"
        ),
    )
    track_del_docx = _build_simple_docx(
        contract_lines,
        extra_body_xml=(
            '<w:p><w:del w:id="1" w:author="Partner"><w:r><w:delText>Phạt 0%</w:delText></w:r></w:del></w:p>'
        ),
    )
    track_ins_docx = _build_simple_docx(
        contract_lines[:2],
        extra_body_xml=(
            '<w:p><w:ins w:id="3" w:author="Partner"><w:r><w:t>'
            f"{xml_escape(contract_lines[2])}"
            "</w:t></w:r></w:ins></w:p>"
        ),
    )
    comment_docx = _build_simple_docx(
        contract_lines,
        comments_xml=(
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:comments xmlns:w="{W_NS}">'
            '<w:comment w:id="0" w:author="Legal"><w:p><w:r><w:t>Ghi chú nội bộ: có thể tăng phí</w:t></w:r></w:p></w:comment>'
            "</w:comments>"
        ),
    )
    # Paragraph mark <w:pPr>/<w:rPr>/<w:vanish/> must NOT trigger false DOCX_VANISHED_TEXT
    para_mark_vanish_docx = _build_docx(
        '<w:p><w:pPr><w:rPr><w:vanish/></w:rPr></w:pPr>'
        f"<w:r><w:t>{xml_escape(contract_lines[0])}</w:t></w:r></w:p>"
        + "".join(f"<w:p><w:r><w:t>{xml_escape(line)}</w:t></w:r></w:p>" for line in contract_lines[1:])
    )

    with TestClient(create_app()) as client:
        r_pmark = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(para_mark_vanish_docx, matching_pdf),
            data={"ocr_mode": "off", "visual_scope": "all", "visual_dpi": "72", "docx_mode": "auto"},
        )
        assert r_pmark.status_code == 200
        rep_pmark = ComparisonReport.model_validate(r_pmark.json())
        assert rep_pmark.verdict is Verdict.SAFE_EXACT_MATCH
        assert rep_pmark.anomalies == []

        for docx_payload, expected_anom, expected_verdict in (
            (vanished_docx, AnomalyType.DOCX_VANISHED_TEXT, Verdict.HIGH_RISK_ALERT),
            (track_del_docx, AnomalyType.DOCX_TRACK_CHANGES, Verdict.HIGH_RISK_ALERT),
            (track_ins_docx, AnomalyType.DOCX_TRACK_CHANGES, Verdict.HIGH_RISK_ALERT),
            (comment_docx, AnomalyType.DOCX_HIDDEN_COMMENT, Verdict.REVIEW_REQUIRED),
        ):
            r_trap = client.post(
                "/api/compare",
                files=_docx_and_pdf_files(docx_payload, matching_pdf),
                data={"ocr_mode": "off", "visual_scope": "all", "visual_dpi": "72", "docx_mode": "auto"},
            )
            assert r_trap.status_code == 200
            rep_trap = ComparisonReport.model_validate(r_trap.json())
            assert rep_trap.similarity.strict_exact_match is True
            assert rep_trap.metadata.checks.visual_exact_match is True
            assert rep_trap.verdict is expected_verdict
            assert rep_trap.verdict is not Verdict.SAFE_EXACT_MATCH
            assert any(a.anomaly_type is expected_anom for a in rep_trap.anomalies)

        # Grouped Track Changes alongside hidden text and a comment in HTML export.
        combined_docx = _build_simple_docx(
            contract_lines[:2],
            extra_body_xml=(
                '<w:p><w:ins w:id="2" w:author="Bob"><w:r><w:t>'
                f'{xml_escape(contract_lines[2])}'
                '</w:t></w:r></w:ins><w:del w:id="3" w:author="Alice">'
                '<w:r><w:delText>Previously removed clause</w:delText></w:r></w:del></w:p>'
                "<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Hidden vanish clause</w:t></w:r></w:p>"
            ),
            comments_xml=(
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<w:comments xmlns:w="{W_NS}">'
                '<w:comment w:id="1" w:author="Alice"><w:p><w:r><w:t>Secret note</w:t></w:r></w:p></w:comment>'
                "</w:comments>"
            ),
        )
        r_comb = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(combined_docx, matching_pdf),
            data={"ocr_mode": "off", "visual_scope": "all", "visual_dpi": "72", "docx_mode": "auto"},
        )
        assert r_comb.status_code == 200
        comb_rep = ComparisonReport.model_validate(r_comb.json())
        assert comb_rep.verdict is Verdict.HIGH_RISK_ALERT
        assert comb_rep.risk_summary.anomaly_count == len(comb_rep.anomalies) == 3
        assert {
            AnomalyType.DOCX_VANISHED_TEXT,
            AnomalyType.DOCX_TRACK_CHANGES,
            AnomalyType.DOCX_HIDDEN_COMMENT,
        } == {a.anomaly_type for a in comb_rep.anomalies}

        html_resp = client.post("/api/report/html", json=r_comb.json())
        assert html_resp.status_code == 200
        _assert_html_self_contained_and_xss_safe(html_resp.text)
        assert "docx_vanished_text" in html_resp.text
        assert html_resp.text.count("docx_track_changes") == 1
        assert "2 thay đổi Track Changes chưa chấp nhận (1 chèn, 1 xoá)" in html_resp.text
        assert "Previously removed clause" in html_resp.text
        assert "docx_hidden_comment" in html_resp.text
        assert "Word dựng PDF (Original)" in html_resp.text
        assert "PDF trả về (Modified)" in html_resp.text


# ---------------------------------------------------------------------------
# 2. Tier 1 Font Drift Guard (docx_via_pdf)
# ---------------------------------------------------------------------------


def test_e2e_tier1_font_drift_guard_avoids_false_page_alert_and_catches_real_edits(
    monkeypatch: pytest.MonkeyPatch,
    pdf_factory: Any,
) -> None:
    """Font reflow changing page count emits REVIEW_REQUIRED + warning instead of false PAGE_REMOVED."""
    clause_1 = "Điều 1. Tổng giá trị hợp đồng là 500.000.000 VNĐ thanh toán trong 15 ngày."
    clause_2 = "Điều 2. Mức phạt vi phạm là 8% giá trị phần nghĩa vụ bị vi phạm."
    clause_3 = "Điều 3. Hai bên cam kết bảo mật tuyệt đối dữ liệu và mã nguồn dự án."

    docx_bytes = _build_simple_docx([clause_1, clause_2, clause_3])

    # Converted PDF reflowed to 3 pages while partner's PDF fit onto 2 pages with identical clauses
    converted_3p = pdf_factory.digital([
        f"HỢP ĐỒNG CHUẨN\n{clause_1}\nTrang 1/3",
        f"HỢP ĐỒNG CHUẨN\n{clause_2}\nTrang 2/3",
        f"HỢP ĐỒNG CHUẨN\n{clause_3}\nTrang 3/3",
    ])
    modified_2p = pdf_factory.digital([
        f"HỢP ĐỒNG CHUẨN\n{clause_1}\n{clause_2}\nTrang 1/2",
        f"HỢP ĐỒNG CHUẨN\n{clause_3}\nTrang 2/2",
    ])

    _install_mock_converter(monkeypatch, engine="libreoffice", pdf_bytes=converted_3p)

    with TestClient(create_app()) as client:
        resp_drift = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, modified_2p),
            data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "72", "docx_mode": "auto"},
        )
        assert resp_drift.status_code == 200, resp_drift.text
        drift_rep = ComparisonReport.model_validate(resp_drift.json())
        assert drift_rep.metadata.comparison_mode == "docx_via_pdf"
        assert drift_rep.metadata.original_page_count == 3
        assert drift_rep.metadata.modified_page_count == 2
        assert drift_rep.metadata.page_count_diff == -1
        assert drift_rep.verdict is Verdict.REVIEW_REQUIRED
        assert "khác bộ font" in drift_rep.verdict_summary
        assert any("khác bộ font" in w for w in drift_rep.metadata.warnings)
        assert not any(
            c.change_type in {ChangeType.PAGE_ADDED, ChangeType.PAGE_REMOVED}
            for c in drift_rep.changes
        )
        # Visual pages remain available for all 3 slots
        assert len(drift_rep.visual_pages) == 3
        _decode_png_b64(drift_rep.visual_pages[0].original_png_b64).close()
        _decode_png_b64(drift_rep.visual_pages[0].modified_png_b64).close()
        _decode_png_b64(drift_rep.visual_pages[2].original_png_b64).close()

        html_drift = client.post("/api/report/html", json=resp_drift.json())
        assert html_drift.status_code == 200
        _assert_html_self_contained_and_xss_safe(html_drift.text)
        assert "khác bộ font" in html_drift.text

        # Real tampering during font drift still raises HIGH_RISK_ALERT without false PAGE_REMOVED
        tampered_2p = pdf_factory.digital([
            f"HỢP ĐỒNG CHUẨN\n{clause_1.replace('500.000.000', '950.000.000')}\n{clause_2}\nTrang 1/2",
            f"HỢP ĐỒNG CHUẨN\n{clause_3}\nTrang 2/2",
        ])
        resp_tampered = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, tampered_2p),
            data={"ocr_mode": "off", "visual_scope": "none", "docx_mode": "auto"},
        )
        assert resp_tampered.status_code == 200
        tampered_rep = ComparisonReport.model_validate(resp_tampered.json())
        assert tampered_rep.verdict is Verdict.HIGH_RISK_ALERT
        assert any("FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes for c in tampered_rep.changes)
        assert not any(c.change_type is ChangeType.PAGE_REMOVED for c in tampered_rep.changes)

        # Genuine added appendix page with substantial new content -> Font Drift Guard must NOT hide PAGE_ADDED
        _install_mock_converter(monkeypatch, engine="libreoffice", pdf_bytes=modified_2p)
        modified_3p_added = pdf_factory.digital([
            f"HỢP ĐỒNG CHUẨN\n{clause_1}\n{clause_2}\nTrang 1/3",
            f"HỢP ĐỒNG CHUẨN\n{clause_3}\nTrang 2/3",
            "HỢP ĐỒNG CHUẨN\nPhụ lục bổ sung: Bên A chịu toàn bộ chi phí phát sinh không giới hạn và tự động gia hạn hợp đồng thêm 05 năm.\nTrang 3/3",
        ])
        resp_added = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, modified_3p_added),
            data={"ocr_mode": "off", "visual_scope": "none", "docx_mode": "auto"},
        )
        assert resp_added.status_code == 200
        added_rep = ComparisonReport.model_validate(resp_added.json())
        assert added_rep.verdict is Verdict.HIGH_RISK_ALERT
        assert any(c.change_type is ChangeType.PAGE_ADDED for c in added_rep.changes)


# ---------------------------------------------------------------------------
# 3. Tier 2 (docx_vs_pdf) Pure-Python Fallback & Extraction Fidelity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("docx_mode_param", ["text_only", "auto"])
def test_e2e_tier2_docx_vs_pdf_complex_structure_dedup_and_tampering(
    monkeypatch: pytest.MonkeyPatch,
    pdf_factory: Any,
    docx_mode_param: str,
) -> None:
    """Tier 2 handles merged tables, numbering, mc:Choice TextBox, header/footer dedup, and tampering."""
    _install_mock_converter(monkeypatch, engine=None)
    docx_bytes = _build_realistic_tier2_contract_docx()

    # Verify raw extracted structure from Phase 1 directly
    svc = ComparisonService()
    extracted = svc.inspect_docx_bytes(docx_bytes, orig_name="hop_dong.docx")
    raw_docx_text = extracted.document.pages[0].raw_text
    assert "Điều 1. Giá trị hợp đồng và biểu phí dịch vụ" in raw_docx_text
    assert "1.1. Tổng giá trị hợp đồng là 500.000.000 VNĐ (chưa VAT)." in raw_docx_text
    assert "BẢNG PHÂN BỔ THANH TOÁN" in raw_docx_text
    assert "Gói A\tĐợt 1\t200.000.000 VNĐ" in raw_docx_text
    assert "Đợt 2\t300.000.000 VNĐ" in raw_docx_text
    assert not any(line.startswith("\t") for line in raw_docx_text.splitlines())
    assert "• Tài liệu tham khảo trực tuyến: Điều khoản SLA" in raw_docx_text
    assert "Điều 2. Trách nhiệm và nghĩa vụ các bên" in raw_docx_text
    assert raw_docx_text.count("Khung lưu ý: Thanh toán qua ngân hàng Techcombank.") == 1
    assert "CÔNG TY TNHH MINH AN — HỢP ĐỒNG BẢO MẬT 2026" in extracted.document.docx_headers_footers

    p1_match = "\n".join([
        "CÔNG TY TNHH MINH AN — HỢP ĐỒNG BẢO MẬT 2026",
        "Điều 1. Giá trị hợp đồng và biểu phí dịch vụ",
        "1.1. Tổng giá trị hợp đồng là 500.000.000 VNĐ (chưa VAT).",
        "BẢNG PHÂN BỔ THANH TOÁN",
        "Gói A Đợt 1 200.000.000 VNĐ",
        "Đợt 2 300.000.000 VNĐ",
        "• Tài liệu tham khảo trực tuyến: Điều khoản SLA",
        "Trang 1 / 2",
    ])
    p2_match = "\n".join([
        "CÔNG TY TNHH MINH AN — HỢP ĐỒNG BẢO MẬT 2026",
        "Điều 2. Trách nhiệm và nghĩa vụ các bên",
        "Bên A không chịu trách nhiệm đối với thiệt hại gián tiếp phát sinh.",
        "Bên A chịu toàn bộ chi phí vận chuyển và bảo hiểm hàng hóa.",
        "Khung lưu ý: Thanh toán qua ngân hàng Techcombank.",
        "Trang 2 / 2",
    ])
    matching_pdf = _add_uri_link_to_pdf(
        pdf_factory.digital([p1_match, p2_match]),
        "https://terms.example.org/sla-2026",
        page_index=0,
    )

    with TestClient(create_app()) as client:
        # 3A. 100% content match -> REVIEW_REQUIRED max (never SAFE_EXACT_MATCH), headers/footers deduplicated
        resp_match = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, matching_pdf),
            data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "72", "docx_mode": docx_mode_param},
        )
        assert resp_match.status_code == 200, resp_match.text
        rep_match = ComparisonReport.model_validate(resp_match.json())
        assert rep_match.metadata.comparison_mode == "docx_vs_pdf"
        assert rep_match.metadata.docx_converter_engine is None
        assert rep_match.metadata.original_page_count == 0
        assert rep_match.metadata.modified_page_count == 2
        assert rep_match.metadata.page_count_diff == 0
        assert rep_match.metadata.checks.visual_diff_applicable is False
        assert rep_match.metadata.checks.visual_status == "skipped_docx_source"
        assert rep_match.metadata.incomplete is False
        assert rep_match.metadata.checks.link_changes == []
        assert rep_match.similarity.normalized_exact_match is True
        assert rep_match.similarity.normalized_similarity == 100.0
        # Header/footer and page number lines are deduplicated (only whitespace/tab diffs remain)
        assert all(c.risk_level is RiskLevel.LOW for c in rep_match.changes)
        assert rep_match.verdict is Verdict.REVIEW_REQUIRED
        assert len(rep_match.visual_pages) == 2
        for idx, vp in enumerate(rep_match.visual_pages, start=1):
            assert vp.page_original is None
            assert vp.page_modified == idx
            assert vp.original_png_b64 is None
            assert vp.diff_png_b64 is None
            assert vp.has_visual_diff is False
            _decode_png_b64(vp.modified_png_b64).close()

        # 3B. Counterparty tampers price (page 1), negation flip (page 2), party swap Bên A <-> Bên B (page 2)
        p1_tampered = p1_match.replace("200.000.000 VNĐ", "900.000.000 VNĐ")
        p2_tampered = (
            p2_match
            .replace("Bên A không chịu trách nhiệm", "Bên A chịu trách nhiệm")
            .replace("Bên A chịu toàn bộ chi phí", "Bên B chịu toàn bộ chi phí")
        )
        tampered_pdf = _add_uri_link_to_pdf(
            pdf_factory.digital([p1_tampered, p2_tampered]),
            "https://phishing.example.net/sla-2026",
            page_index=0,
        )

        resp_tampered = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, tampered_pdf),
            data={"ocr_mode": "off", "visual_scope": "none", "docx_mode": docx_mode_param},
        )
        assert resp_tampered.status_code == 200
        rep_tampered = ComparisonReport.model_validate(resp_tampered.json())
        assert rep_tampered.verdict is Verdict.HIGH_RISK_ALERT
        assert rep_tampered.risk_summary.critical >= 3
        assert len(rep_tampered.metadata.checks.link_changes) == 2

        price_hits = [c for c in rep_tampered.changes if "FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes]
        neg_hits = [c for c in rep_tampered.changes if "NEGATION_FLIP" in c.risk_codes]
        party_hits = [c for c in rep_tampered.changes if "PARTY_ROLE_SWAP" in c.risk_codes]

        assert len(price_hits) == 1 and price_hits[0].page_modified == 1 and price_hits[0].page_original is None
        assert len(neg_hits) == 1 and neg_hits[0].page_modified == 2 and neg_hits[0].page_original is None
        assert len(party_hits) == 1 and party_hits[0].page_modified == 2 and party_hits[0].page_original is None
        for hit in (*price_hits, *neg_hits, *party_hits):
            assert hit.risk_level is RiskLevel.CRITICAL


# ---------------------------------------------------------------------------
# 4. FastAPI Endpoint Contracts: Visual Preview, XSS-Safe HTML, & Security Rejections
# ---------------------------------------------------------------------------


def test_e2e_fastapi_visual_preview_html_report_and_security_rejections(
    monkeypatch: pytest.MonkeyPatch,
    pdf_factory: Any,
) -> None:
    """Verify /api/visual-page preview_only=true, /api/report/html XSS/offline safety, and Word rejections."""
    _install_mock_converter(monkeypatch, engine=None)

    docx_xss = _build_simple_docx([
        "Điều 1. Thanh toán 10.000.000 VNĐ cho <script>payload('orig')</script>.",
        "Điều 2. Bảo mật thông tin.",
    ])
    pdf_xss = pdf_factory.digital([
        "Điều 1. Thanh toán 90.000.000 VNĐ cho <script>payload('orig')</script>.",
        'Điều 2. Bảo mật thông tin. "><img src=x onerror=alert(1)> <svg onload=alert(2)>.',
    ])

    legacy_doc = _OLE2_MAGIC + b"\x00" * 32 + "WordDocument".encode("utf-16-le") + b"\x00" * 32
    macro_docm = _build_simple_docx(["Macro doc"], extra_parts={"word/vbaProject.bin": b"FAKE_VBA"})
    encrypted_docx = _OLE2_MAGIC + b"\x00" * 32 + "EncryptedPackage".encode("utf-16-le") + b"\x00" * 32
    zip_bomb_docx = _build_simple_docx(["Normal"], extra_parts={"word/padding.xml": b"A" * (2 * 1024 * 1024)})
    xxe_docx = _build_docx(
        "<w:p><w:r><w:t>Normal</w:t></w:r></w:p>",
        extra_parts={
            "word/document.xml": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>'
            )
        },
    )

    with TestClient(create_app()) as client:
        # Reject .doc -> 400 UNSUPPORTED_DOC_FORMAT
        r_doc = client.post(
            "/api/compare",
            files={
                "original_file": ("legacy.doc", legacy_doc, "application/msword"),
                "modified_file": ("mod.pdf", pdf_xss, "application/pdf"),
            },
        )
        assert r_doc.status_code == 400
        _assert_security_headers(r_doc)
        assert r_doc.json()["error_code"] == "UNSUPPORTED_DOC_FORMAT"

        # Reject .docm -> 422 MACRO_ENABLED_DOCX
        r_docm = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(macro_docm, pdf_xss, orig_name="macro.docm"),
        )
        assert r_docm.status_code == 422
        _assert_security_headers(r_docm)
        assert r_docm.json()["error_code"] == "MACRO_ENABLED_DOCX"

        # Reject encrypted .docx -> 422 ENCRYPTED_DOCX
        r_enc = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(encrypted_docx, pdf_xss, orig_name="locked.docx"),
        )
        assert r_enc.status_code == 422
        assert r_enc.json()["error_code"] == "ENCRYPTED_DOCX"

        # Reject ZIP bomb (>100:1) and XXE inside Phase 1 -> 413 DOCX_RESOURCE_LIMIT / 400 CORRUPT_DOCX
        r_bomb = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(zip_bomb_docx, pdf_xss, orig_name="bomb.docx"),
        )
        assert r_bomb.status_code == 413
        assert r_bomb.json()["error_code"] == "DOCX_RESOURCE_LIMIT"

        r_xxe = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(xxe_docx, pdf_xss, orig_name="xxe.docx"),
        )
        assert r_xxe.status_code == 400
        assert r_xxe.json()["error_code"] == "CORRUPT_DOCX"

        # Reject .docx placed in Slot 2 -> 400 MODIFIED_MUST_BE_PDF
        r_slot2 = client.post(
            "/api/compare",
            files={
                "original_file": ("orig.pdf", pdf_xss, "application/pdf"),
                "modified_file": ("wrong_slot.docx", docx_xss, DOCX_MIME),
            },
        )
        assert r_slot2.status_code == 400
        _assert_security_headers(r_slot2)
        assert r_slot2.json()["error_code"] == "MODIFIED_MUST_BE_PDF"

        # On-demand POST /api/visual-page with preview_only=true
        r_vis_prev = client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_xss, pdf_xss),
            data={"page_modified": "2", "dpi": "96", "preview_only": "true"},
        )
        assert r_vis_prev.status_code == 200, r_vis_prev.text
        _assert_security_headers(r_vis_prev)
        vp = VisualPageResult.model_validate(r_vis_prev.json())
        assert vp.page_original is None
        assert vp.page_modified == 2
        assert vp.has_visual_diff is False
        assert vp.original_png_b64 is None
        assert vp.diff_png_b64 is None
        _decode_png_b64(vp.modified_png_b64).close()

        # Reject preview_only=true + page_original on .docx -> 400 VISUAL_DIFF_UNSUPPORTED_FOR_DOCX
        r_vis_bad = client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_xss, pdf_xss),
            data={"page_original": "1", "page_modified": "1", "dpi": "96", "preview_only": "true"},
        )
        assert r_vis_bad.status_code == 400
        assert r_vis_bad.json()["error_code"] == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"

        # Compare + export XSS-safe offline HTML report
        r_cmp = client.post(
            "/api/compare",
            files=_docx_and_pdf_files(
                docx_xss,
                pdf_xss,
                orig_name='../../HopDong"><svg onload=alert(7)>\r\nX-Evil: 1.docx',
                mod_name="TraVe_<img src=x onerror=alert(9)>.pdf",
            ),
            data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "72", "docx_mode": "text_only"},
        )
        assert r_cmp.status_code == 200
        payload = r_cmp.json()
        assert "../../" not in payload["metadata"]["original_filename"]

        r_html = client.post("/api/report/html", json=payload)
        assert r_html.status_code == 200
        _assert_security_headers(r_html)
        disp = r_html.headers.get("content-disposition", "")
        assert disp.startswith('attachment; filename="pdf-diff-report')
        assert ".docx" not in disp.lower()
        assert "\r" not in disp and "\n" not in disp
        assert "x-evil" not in {k.lower() for k in r_html.headers}

        _assert_html_self_contained_and_xss_safe(r_html.text)
        assert "&lt;svg onload=alert(7)&gt;" in r_html.text
        assert "../../" not in r_html.text
        assert "&lt;script&gt;payload(&#x27;orig&#x27;)&lt;/script&gt;" in r_html.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in r_html.text
        assert "&lt;img src=x onerror=alert(9)&gt;" in r_html.text
        assert "&lt;svg onload=alert(2)&gt;" in r_html.text
        assert "docx_vs_pdf" in r_html.text
        assert "visual-grid-single" in r_html.text
        assert "Ảnh phủ khác biệt (Diff Overlay)" not in r_html.text

        # Forged base64 in modified_png_b64 must be blocked cleanly
        forged = dict(payload)
        forged["visual_pages"] = [dict(payload["visual_pages"][0], modified_png_b64='abc" onerror="alert(99)')]
        r_forged = client.post("/api/report/html", json=forged)
        assert r_forged.status_code == 200
        _assert_html_self_contained_and_xss_safe(r_forged.text)
        assert "Dữ liệu ảnh base64 PNG không hợp lệ" in r_forged.text

    # Also verify Tier 1 on-demand POST /api/visual-page with mock converter
    _install_mock_converter(monkeypatch, engine="ms_word", pdf_bytes=pdf_xss)
    with TestClient(create_app()) as client:
        r_vis_t1 = client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_xss, pdf_xss),
            data={"page_original": "1", "page_modified": "1", "dpi": "96", "preview_only": "false"},
        )
        assert r_vis_t1.status_code == 200, r_vis_t1.text
        vp_t1 = VisualPageResult.model_validate(r_vis_t1.json())
        assert vp_t1.page_original == 1 and vp_t1.page_modified == 1
        _decode_png_b64(vp_t1.original_png_b64).close()
        _decode_png_b64(vp_t1.modified_png_b64).close()
        _decode_png_b64(vp_t1.diff_png_b64).close()


# ---------------------------------------------------------------------------
# 5. CLI Subprocess E2E (pdfcheck compare goc.docx trave.pdf)
# ---------------------------------------------------------------------------


def test_e2e_cli_subprocess_docx_text_only_and_rejections(
    tmp_path: Path,
    pdf_factory: Any,
) -> None:
    """Real subprocess `pdfcheck compare goc.docx trave.pdf --docx-mode text_only` validates exit code & HTML."""
    lines = [
        "HỢP ĐỒNG DỊCH VỤ SỐ 77/2026",
        "Giá trị thanh toán là 100.000.000 VNĐ.",
        "Bên A không chịu trách nhiệm đối với thiệt hại gián tiếp.",
    ]
    goc_docx = tmp_path / "goc.docx"
    trave_match = tmp_path / "trave.pdf"
    trave_tampered = tmp_path / "trave_tampered.pdf"
    goc_docx.write_bytes(_build_simple_docx(lines))
    pdf_factory.digital(["\n".join(lines)], dest=trave_match)
    pdf_factory.digital(
        ["\n".join([lines[0], "Giá trị thanh toán là 900.000.000 VNĐ.", lines[2]])],
        dest=trave_tampered,
    )

    html_match = tmp_path / "out" / "match.html"
    json_match = tmp_path / "out" / "match.json"

    # Matching Tier 2: default --fail-on any exits 1 (REVIEW_REQUIRED) and produces valid JSON + HTML
    proc_any = _run_cli_subprocess(
        "compare",
        str(goc_docx),
        str(trave_match),
        "--docx-mode",
        "text_only",
        "--ocr",
        "off",
        "--dpi",
        "72",
        "--output-html",
        str(html_match),
        "--output-json",
        str(json_match),
    )
    assert proc_any.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "Word (.docx) vs PDF [văn bản thuần]" in proc_any.stdout
    assert "CẦN RÀ SOÁT" in proc_any.stdout

    rep_json = ComparisonReport.model_validate_json(json_match.read_text(encoding="utf-8"))
    assert rep_json.verdict is Verdict.REVIEW_REQUIRED
    assert rep_json.metadata.comparison_mode == "docx_vs_pdf"
    assert rep_json.metadata.docx_mode is DocxMode.TEXT_ONLY
    assert rep_json.similarity.normalized_exact_match is True

    html_text = html_match.read_text(encoding="utf-8")
    _assert_html_self_contained_and_xss_safe(html_text)
    assert "docx_vs_pdf" in html_text
    assert "Không sử dụng (văn bản thuần)" in html_text
    assert "Xem trước trang PDF trả về" in html_text
    assert "data:image/png;base64," in html_text

    # Matching Tier 2 with --fail-on medium exits 0
    proc_med = _run_cli_subprocess(
        "compare",
        str(goc_docx),
        str(trave_match),
        "--docx-mode",
        "text_only",
        "--ocr",
        "off",
        "--no-visual",
        "--fail-on",
        "medium",
        "--quiet",
    )
    assert proc_med.returncode == EXIT_OK

    # Tampered Tier 2 -> CRITICAL -> exits 1 under --fail-on critical
    html_tampered = tmp_path / "out" / "tampered.html"
    json_tampered = tmp_path / "out" / "tampered.json"
    proc_crit = _run_cli_subprocess(
        "compare",
        str(goc_docx),
        str(trave_tampered),
        "--docx-mode",
        "text_only",
        "--ocr",
        "off",
        "--no-visual",
        "--fail-on",
        "critical",
        "--output-html",
        str(html_tampered),
        "--output-json",
        str(json_tampered),
    )
    assert proc_crit.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "CẢNH BÁO RỦI RO CAO" in proc_crit.stdout
    tampered_report = ComparisonReport.model_validate_json(json_tampered.read_text(encoding="utf-8"))
    assert tampered_report.verdict is Verdict.HIGH_RISK_ALERT
    assert tampered_report.risk_summary.critical >= 1
    _assert_html_self_contained_and_xss_safe(html_tampered.read_text(encoding="utf-8"))

    # CLI subprocess rejections -> EXIT_INVALID_INPUT (2)
    legacy_doc = tmp_path / "old.doc"
    legacy_doc.write_bytes(_OLE2_MAGIC + b"\x00" * 32 + "WordDocument".encode("utf-16-le") + b"\x00" * 32)
    macro_docm = tmp_path / "evil.docm"
    macro_docm.write_bytes(_build_simple_docx(["Macro"], extra_parts={"word/vbaProject.bin": b"VBA"}))

    assert _run_cli_subprocess("compare", str(legacy_doc), str(trave_match)).returncode == EXIT_INVALID_INPUT
    assert _run_cli_subprocess("compare", str(macro_docm), str(trave_match)).returncode == EXIT_INVALID_INPUT
    assert _run_cli_subprocess("compare", str(trave_match), str(goc_docx)).returncode == EXIT_INVALID_INPUT


# ---------------------------------------------------------------------------
# 6. Non-Regression for Classic PDF vs PDF Flow
# ---------------------------------------------------------------------------


def test_e2e_pdf_vs_pdf_non_regression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pdf_factory: Any,
    sample_contract_original_bytes: bytes,
    sample_contract_identical_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    """Verify classic PDF vs PDF flows remain 100% intact across Service, API, and CLI."""

    def _forbid_docx_converter(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("DOCX converter must never run for PDF vs PDF comparisons.")

    monkeypatch.setattr(service_module, "convert_docx_to_pdf", _forbid_docx_converter)
    monkeypatch.setattr(api_module, "convert_docx_to_pdf", _forbid_docx_converter)

    svc = ComparisonService()
    svc_ok = compare_documents_isolated(
        svc,
        sample_contract_original_bytes,
        sample_contract_identical_bytes,
        orig_name="orig.pdf",
        mod_name="same.pdf",
        ocr_mode="off",
        visual_dpi=72,
    )
    assert svc_ok.verdict is Verdict.SAFE_EXACT_MATCH
    assert svc_ok.metadata.comparison_mode == "pdf_vs_pdf"
    assert svc_ok.metadata.original_format == "pdf"
    assert svc_ok.metadata.modified_format == "pdf"
    assert svc_ok.metadata.docx_converter_engine is None
    assert svc_ok.metadata.checks.visual_diff_applicable is True
    assert svc_ok.metadata.checks.visual_status == "completed"

    with TestClient(create_app()) as client:
        r_ok = client.post(
            "/api/compare",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_identical_bytes),
            data={"ocr_mode": "off", "visual_scope": "all", "visual_dpi": "72", "docx_mode": "auto"},
        )
        assert r_ok.status_code == 200
        rep_ok = ComparisonReport.model_validate(r_ok.json())
        assert rep_ok.verdict is Verdict.SAFE_EXACT_MATCH
        assert rep_ok.metadata.comparison_mode == "pdf_vs_pdf"

        r_bad = client.post(
            "/api/compare",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_price_tampered_bytes),
            data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "72"},
        )
        assert r_bad.status_code == 200
        rep_bad = ComparisonReport.model_validate(r_bad.json())
        assert rep_bad.verdict is Verdict.HIGH_RISK_ALERT
        assert rep_bad.metadata.comparison_mode == "pdf_vs_pdf"
        assert rep_bad.risk_summary.critical >= 1

    p_orig = tmp_path / "orig.pdf"
    p_same = tmp_path / "same.pdf"
    p_html = tmp_path / "pdf_report.html"
    p_orig.write_bytes(sample_contract_original_bytes)
    p_same.write_bytes(sample_contract_identical_bytes)

    proc = _run_cli_subprocess(
        "compare",
        str(p_orig),
        str(p_same),
        "--ocr",
        "off",
        "--dpi",
        "72",
        "--output-html",
        str(p_html),
    )
    assert proc.returncode == EXIT_OK
    assert "AN TOÀN - KHỚP 100%" in proc.stdout
    _assert_html_self_contained_and_xss_safe(p_html.read_text(encoding="utf-8"))
