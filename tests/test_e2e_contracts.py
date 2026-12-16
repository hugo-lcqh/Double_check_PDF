"""End-to-end contract verification tests across CLI (``pdfcheck``), FastAPI API, and UI contract alignment."""

from __future__ import annotations

from html.parser import HTMLParser
import base64
import inspect
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pdf_checker import __version__
from pdf_checker.api import (
    COMPARE_MAX_DPI,
    CSP_POLICY,
    SECURITY_HEADERS,
    STATIC_DIR,
    ErrorResponse,
    HealthResponse,
    app,
)
from pdf_checker.cli import EXIT_INVALID_INPUT, EXIT_OK, EXIT_THRESHOLD_EXCEEDED
from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonChecks,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffToken,
    DiffTokenOp,
    DocxMode,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageDiffSummary,
    RiskLevel,
    RiskSummary,
    SimilarityMetrics,
    VERDICT_LABELS,
    Verdict,
    VisualPageResult,
    VisualScope,
)
from pdf_checker.security import (
    DOCX_ERROR_STATUS_CODES,
    ERROR_STATUS_CODES,
    MAX_DPI,
    MIN_DPI,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_REALISTIC_VI_EN_CONTRACT_PAGES: tuple[str, ...] = (
    "\n".join(
        [
            "HỢP ĐỒNG DỊCH VỤ PHẦN MỀM SỐ 2026/HĐDV-09",
            "Software Services Agreement No. 2026/HĐDV-09",
            "Bên A (Bên thuê): Công ty TNHH Thương Mại Minh An - MST: 0108123456",
            "Bên B (Nhà cung cấp): Công ty Cổ Phần Giải Pháp Sao Việt - MST: 0312987654",
            "Điều 1. Giá trị hợp đồng và tiến độ thanh toán",
            "Giá trị thanh toán đợt 1 là 10.000.000 VNĐ trong vòng 07 ngày làm việc.",
            "Tổng giá trị hợp đồng trọn gói là 500.000.000 VNĐ (chưa bao gồm VAT).",
            "Thông tin chuyển khoản: STK 19034567890123 tại Ngân hàng Techcombank.",
            "Điều 2. Phạt vi phạm và trách nhiệm bồi thường",
            "Phạt vi phạm nghĩa vụ chậm tiến độ là 10% giá trị phần nghĩa vụ bị vi phạm.",
            "Bên A không chịu trách nhiệm đối với thiệt hại gián tiếp phát sinh ngoài hợp đồng.",
            "Supplier shall not be liable for any indirect or consequential damages.",
        ]
    ),
    "\n".join(
        [
            "Điều 3. Bảo mật thông tin và sở hữu trí tuệ",
            "Các bên cam kết bảo mật tuyệt đối toàn bộ dữ liệu và mã nguồn trong suốt thời hạn hợp đồng.",
            "Điều 4. Giải quyết tranh chấp và hiệu lực",
            "Mọi tranh chấp được giải quyết tại Trung tâm Trọng tài Quốc tế Việt Nam (VIAC).",
            "Hợp đồng có hiệu lực từ ngày 01/04/2026 đến hết ngày 31/03/2027.",
            "Đại diện Bên A                                    Đại diện Bên B",
        ]
    ),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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
        "Expected installed pdfcheck binary; checked: " + ", ".join(str(p) for p in candidates)
    )


def _pdfcheck_cli_prefix() -> list[str]:
    """Return the installed ``pdfcheck`` console script path in the active venv."""
    return [str(_find_pdfcheck_binary())]


def _run_cli_compare(
    orig_path: Path,
    mod_path: Path,
    *extra_args: str,
) -> subprocess.CompletedProcess[str]:
    """Execute ``pdfcheck compare`` end-to-end as a real subprocess."""
    cmd = [*_pdfcheck_cli_prefix(), "compare", str(orig_path), str(mod_path), *extra_args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _assert_security_headers(response: Any) -> None:
    """Assert strict CSP, no-sniff, frame, referrer, and no-store headers on HTTP responses."""
    assert response.headers.get("content-security-policy") == CSP_POLICY
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("referrer-policy") == "no-referrer"
    assert response.headers.get("cache-control") == "no-store"
    for name, expected in SECURITY_HEADERS.items():
        assert response.headers.get(name.lower()) == expected


def _pdf_files(
    orig_bytes: bytes,
    mod_bytes: bytes,
    orig_name: str = "hop_dong_goc.pdf",
    mod_name: str = "hop_dong_tra_ve.pdf",
) -> dict[str, tuple[str, bytes, str]]:
    return {
        "original_file": (orig_name, orig_bytes, "application/pdf"),
        "modified_file": (mod_name, mod_bytes, "application/pdf"),
    }


def _api_compare(
    client: TestClient,
    orig_bytes: bytes,
    mod_bytes: bytes,
    *,
    orig_name: str = "hop_dong_goc.pdf",
    mod_name: str = "hop_dong_tra_ve.pdf",
    ocr_mode: str = "off",
    ocr_lang: str = "vie+eng",
    visual_scope: str = "changed_only",
    visual_dpi: str = "120",
) -> ComparisonReport:
    """Call POST /api/compare, assert 200 + security headers, and validate ComparisonReport."""
    resp = client.post(
        "/api/compare",
        files=_pdf_files(orig_bytes, mod_bytes, orig_name=orig_name, mod_name=mod_name),
        data={
            "ocr_mode": ocr_mode,
            "ocr_lang": ocr_lang,
            "visual_scope": visual_scope,
            "visual_dpi": visual_dpi,
        },
    )
    assert resp.status_code == 200, resp.text
    _assert_security_headers(resp)
    return ComparisonReport.model_validate(resp.json())


def _decode_png_b64(b64_data: str | None) -> Image.Image:
    """Validate base64 PNG magic header and decode with Pillow."""
    assert b64_data is not None and len(b64_data) > 0
    raw = base64.b64decode(b64_data, validate=True)
    assert raw.startswith(PNG_MAGIC)
    img = Image.open(io.BytesIO(raw))
    img.load()
    return img


class _SafeHtmlAuditor(HTMLParser):
    """Parse HTML report DOM to detect executable scripts, inline handlers, or external URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forbidden_findings: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l == "script":
            self.forbidden_findings.append("Found <script> tag")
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
    """Verify exported HTML has zero external network links, zero script execution, and inline CSP."""
    assert html_text.lstrip().startswith("<!DOCTYPE html>")
    assert 'http-equiv="Content-Security-Policy"' in html_text
    assert "<style>" in html_text

    # 100% self-contained: no external HTTP(S) URLs, protocol-relative URLs, or @import
    assert not re.search(r"https?://", html_text, re.IGNORECASE)
    assert not re.search(r"""(?:src|href|url)\s*(?:=|\()\s*['"]?//""", html_text, re.IGNORECASE)
    assert "@import" not in html_text.lower()

    # DOM-level XSS audit: zero <script>, zero on* attributes, zero javascript:/external URLs
    auditor = _SafeHtmlAuditor()
    auditor.feed(html_text)
    auditor.close()
    assert auditor.forbidden_findings == [], f"Unsafe HTML constructs: {auditor.forbidden_findings}"


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. Identical 100% Contract (SAFE_EXACT_MATCH)
# ---------------------------------------------------------------------------


def test_e2e_scenario_1_identical_contract_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Identical contract returns SAFE_EXACT_MATCH, 100.0% strict & normalized, CLI exit 0."""
    orig_bytes = pdf_factory.digital(_REALISTIC_VI_EN_CONTRACT_PAGES)
    same_bytes = pdf_factory.digital(_REALISTIC_VI_EN_CONTRACT_PAGES)

    orig_path = tmp_path / "hop_dong_goc.pdf"
    same_path = tmp_path / "hop_dong_tra_ve.pdf"
    json_out = tmp_path / "out" / "identical.json"
    orig_path.write_bytes(orig_bytes)
    same_path.write_bytes(same_bytes)

    proc = _run_cli_compare(orig_path, same_path, "--output-json", str(json_out))
    assert proc.returncode == EXIT_OK, proc.stderr
    assert "AN TOÀN - KHỚP 100%" in proc.stdout
    assert "SAFE_EXACT_MATCH" in proc.stdout
    assert "100.00%" in proc.stdout

    cli_report = ComparisonReport.model_validate_json(json_out.read_text(encoding="utf-8"))
    assert cli_report.verdict is Verdict.SAFE_EXACT_MATCH
    assert cli_report.verdict_label == VERDICT_LABELS[Verdict.SAFE_EXACT_MATCH]
    assert cli_report.similarity.strict_similarity == 100.0
    assert cli_report.similarity.normalized_similarity == 100.0
    assert cli_report.similarity.strict_exact_match is True
    assert cli_report.similarity.normalized_exact_match is True
    assert cli_report.changes == []
    assert cli_report.anomalies == []

    api_report = _api_compare(
        client,
        orig_bytes,
        same_bytes,
        visual_scope="all",
        visual_dpi="96",
    )
    assert api_report.verdict is Verdict.SAFE_EXACT_MATCH
    assert api_report.similarity.strict_similarity == 100.0
    assert api_report.similarity.normalized_similarity == 100.0
    assert api_report.similarity.strict_exact_match is True
    assert api_report.similarity.normalized_exact_match is True
    assert api_report.changes == []
    assert api_report.anomalies == []
    assert len(api_report.visual_pages) == 2
    assert all(not vp.has_visual_diff for vp in api_report.visual_pages)


# ---------------------------------------------------------------------------
# 2. Single-Char Price & Percentage Tampering (10.000.000 -> 100.000.000, 10% -> 18%)
# ---------------------------------------------------------------------------


def test_e2e_scenario_2_single_char_price_and_percent_tampering_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Single-digit price (10M -> 100M) and percent (10% -> 18%) edits trigger CRITICAL & exit 1."""
    orig_bytes = pdf_factory.digital(_REALISTIC_VI_EN_CONTRACT_PAGES)
    tampered_page_1 = (
        _REALISTIC_VI_EN_CONTRACT_PAGES[0]
        .replace("10.000.000 VNĐ", "100.000.000 VNĐ")
        .replace("10% giá trị", "18% giá trị")
    )
    mod_bytes = pdf_factory.digital((tampered_page_1, _REALISTIC_VI_EN_CONTRACT_PAGES[1]))

    orig_path = tmp_path / "orig.pdf"
    mod_path = tmp_path / "tampered_price.pdf"
    json_out = tmp_path / "price_diff.json"
    orig_path.write_bytes(orig_bytes)
    mod_path.write_bytes(mod_bytes)

    proc = _run_cli_compare(
        orig_path,
        mod_path,
        "--fail-on",
        "critical",
        "--output-json",
        str(json_out),
    )
    assert proc.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "CẢNH BÁO RỦI RO CAO" in proc.stdout

    cli_report = ComparisonReport.model_validate_json(json_out.read_text(encoding="utf-8"))
    api_report = _api_compare(client, orig_bytes, mod_bytes, visual_scope="changed_only", visual_dpi="96")

    for report in (cli_report, api_report):
        assert report.verdict is Verdict.HIGH_RISK_ALERT
        assert report.similarity.strict_exact_match is False
        assert report.similarity.strict_similarity < 100.0
        assert report.risk_summary.critical >= 2
        assert len(report.changes) == 2

        price_chg, pct_chg = report.changes[0], report.changes[1]
        assert price_chg.original_text == ""
        assert price_chg.modified_text == "0"
        reconstructed_before = price_chg.context_before + price_chg.original_text + price_chg.context_after
        reconstructed_after = price_chg.context_before + price_chg.modified_text + price_chg.context_after
        assert "10.000.000 VNĐ" in reconstructed_before
        assert "100.000.000 VNĐ" in reconstructed_after
        assert price_chg.risk_level is RiskLevel.CRITICAL
        assert "FINANCIAL_OR_PERCENT_CHANGED" in price_chg.risk_codes

        assert pct_chg.original_text == "0"
        assert pct_chg.modified_text == "8"
        assert pct_chg.context_before.endswith("1") and pct_chg.context_after.startswith("%")
        assert pct_chg.risk_level is RiskLevel.CRITICAL
        assert "FINANCIAL_OR_PERCENT_CHANGED" in pct_chg.risk_codes

    assert len(api_report.visual_pages) == 1
    assert api_report.visual_pages[0].page_original == 1
    assert api_report.visual_pages[0].has_visual_diff is True
    _decode_png_b64(api_report.visual_pages[0].diff_png_b64).close()


def test_e2e_scenario_2_single_digit_edit_in_massive_contract_never_rounds_to_100(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Even in a >25,000-char contract, 10.000.000 -> 100.000.000 never rounds to 100.0%."""
    filler_lines = [
        f"Khoản {idx}. Hai bên cam kết phối hợp thực hiện đúng quy trình bàn giao tiêu chuẩn."
        for idx in range(1, 32)
    ]
    base_pages: list[str] = [
        "Điều 1. Giá trị thanh toán đợt 1 là 10.000.000 VNĐ theo biên bản nghiệm thu.\n"
        + "\n".join(filler_lines)
    ]
    for page_idx in range(2, 11):
        base_pages.append(
            f"Trang phụ lục tiêu chuẩn {page_idx}.\n"
            + "\n".join(
                f"Mục {page_idx}.{row}. Quy định vận hành và kiểm tra định kỳ tại hiện trường."
                for row in range(1, 32)
            )
        )

    mod_pages = list(base_pages)
    mod_pages[0] = mod_pages[0].replace("10.000.000 VNĐ", "100.000.000 VNĐ")

    orig_bytes = pdf_factory.digital(base_pages)
    mod_bytes = pdf_factory.digital(mod_pages)

    orig_path = tmp_path / "large_orig.pdf"
    mod_path = tmp_path / "large_mod.pdf"
    orig_path.write_bytes(orig_bytes)
    mod_path.write_bytes(mod_bytes)

    proc = _run_cli_compare(orig_path, mod_path, "--ocr", "off", "--quiet")
    assert proc.returncode == EXIT_THRESHOLD_EXCEEDED

    report = _api_compare(client, orig_bytes, mod_bytes, visual_scope="none")
    assert report.similarity.original_char_count > 20_000
    assert report.similarity.strict_exact_match is False
    assert report.similarity.strict_similarity == 99.99
    assert report.similarity.strict_similarity < 100.0
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical == 1
    assert report.changes[0].risk_level is RiskLevel.CRITICAL
    assert "FINANCIAL_OR_PERCENT_CHANGED" in report.changes[0].risk_codes


# ---------------------------------------------------------------------------
# 3. Legal Negation Flips & Obligation/Identity Reversal
# ---------------------------------------------------------------------------


def test_e2e_scenario_3_legal_negation_flips_vi_and_en_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Flipping 'không chịu trách nhiệm' -> 'chịu trách nhiệm' (and EN negation) triggers CRITICAL."""
    orig_bytes = pdf_factory.digital(_REALISTIC_VI_EN_CONTRACT_PAGES)
    flipped_page_1 = (
        _REALISTIC_VI_EN_CONTRACT_PAGES[0]
        .replace(
            "Bên A không chịu trách nhiệm đối với thiệt hại gián tiếp",
            "Bên A chịu trách nhiệm đối với thiệt hại gián tiếp",
        )
        .replace(
            "Supplier shall not be liable for any indirect",
            "Supplier shall be liable for any indirect",
        )
    )
    mod_bytes = pdf_factory.digital((flipped_page_1, _REALISTIC_VI_EN_CONTRACT_PAGES[1]))

    orig_path = tmp_path / "orig_neg.pdf"
    mod_path = tmp_path / "flipped_neg.pdf"
    orig_path.write_bytes(orig_bytes)
    mod_path.write_bytes(mod_bytes)

    proc = _run_cli_compare(orig_path, mod_path, "--fail-on", "critical")
    assert proc.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "CẢNH BÁO RỦI RO CAO" in proc.stdout

    report = _api_compare(client, orig_bytes, mod_bytes, visual_scope="none")
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical >= 2
    assert len(report.changes) == 2
    for chg in report.changes:
        assert chg.risk_level is RiskLevel.CRITICAL
        assert "NEGATION_FLIP" in chg.risk_codes


def test_e2e_scenario_3_bank_and_tax_identity_tampering_critical(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Altering beneficiary bank account STK or MST triggers PARTY_OR_BANK_CHANGED CRITICAL."""
    orig_bytes = pdf_factory.digital(_REALISTIC_VI_EN_CONTRACT_PAGES)
    tampered_page_1 = _REALISTIC_VI_EN_CONTRACT_PAGES[0].replace(
        "STK 19034567890123",
        "STK 19034567890999",
    )
    mod_bytes = pdf_factory.digital((tampered_page_1, _REALISTIC_VI_EN_CONTRACT_PAGES[1]))

    orig_path = tmp_path / "orig_stk.pdf"
    mod_path = tmp_path / "mod_stk.pdf"
    orig_path.write_bytes(orig_bytes)
    mod_path.write_bytes(mod_bytes)

    assert _run_cli_compare(orig_path, mod_path, "--fail-on", "critical", "--quiet").returncode == EXIT_THRESHOLD_EXCEEDED

    report = _api_compare(client, orig_bytes, mod_bytes, visual_scope="none")
    assert report.verdict is Verdict.HIGH_RISK_ALERT
    assert report.risk_summary.critical == 1
    assert report.changes[0].risk_level is RiskLevel.CRITICAL
    assert "PARTY_OR_BANK_CHANGED" in report.changes[0].risk_codes


def test_e2e_scenario_3_party_role_swap_ben_a_to_ben_b_detected(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Swapping 'Bên A' -> 'Bên B' is detected character-for-character and fails default CLI check."""
    orig_bytes = pdf_factory.digital(
        ["Điều 5. Bên A chịu toàn bộ chi phí vận chuyển và bảo hiểm hàng hóa."]
    )
    mod_bytes = pdf_factory.digital(
        ["Điều 5. Bên B chịu toàn bộ chi phí vận chuyển và bảo hiểm hàng hóa."]
    )

    orig_path = tmp_path / "ben_a.pdf"
    mod_path = tmp_path / "ben_b.pdf"
    orig_path.write_bytes(orig_bytes)
    mod_path.write_bytes(mod_bytes)

    proc = _run_cli_compare(orig_path, mod_path, "--quiet")
    assert proc.returncode == EXIT_THRESHOLD_EXCEEDED

    report = _api_compare(client, orig_bytes, mod_bytes, visual_scope="none")
    assert report.similarity.strict_exact_match is False
    assert report.similarity.strict_similarity < 100.0
    assert report.verdict is not Verdict.SAFE_EXACT_MATCH
    assert len(report.changes) == 1
    assert report.changes[0].original_text == "A"
    assert report.changes[0].modified_text == "B"


# ---------------------------------------------------------------------------
# 4. Page Insertion (Appendix) & Middle Page Deletion
# ---------------------------------------------------------------------------


def test_e2e_scenario_4_insert_appendix_and_delete_middle_page_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Inserting an appendix page or removing a middle page produces PAGE_ADDED/PAGE_REMOVED CRITICAL."""
    page_1, page_2 = _REALISTIC_VI_EN_CONTRACT_PAGES
    page_3 = "\n".join(
        [
            "Điều 5. Điều khoản nghiệm thu và bảo hành cuối hợp đồng",
            "Hai bên lập biên bản nghiệm thu chi tiết sau khi hoàn thành từng hạng mục.",
        ]
    )
    appendix_page = "\n".join(
        [
            "PHỤ LỤC BỔ SUNG SỐ 01 - ĐIỀU KHOẢN CHI PHÍ PHÁT SINH",
            "Bên A chịu toàn bộ chi phí phát sinh không giới hạn ngoài phạm vi hợp đồng.",
        ]
    )

    orig_3p = pdf_factory.digital([page_1, page_2, page_3])
    inserted_mid_4p = pdf_factory.digital([page_1, appendix_page, page_2, page_3])
    deleted_mid_2p = pdf_factory.digital([page_1, page_3])

    p_orig = tmp_path / "orig_3p.pdf"
    p_ins = tmp_path / "inserted_mid_4p.pdf"
    p_del = tmp_path / "deleted_mid_2p.pdf"
    p_orig.write_bytes(orig_3p)
    p_ins.write_bytes(inserted_mid_4p)
    p_del.write_bytes(deleted_mid_2p)

    # 4A. Inserted page in middle
    proc_ins = _run_cli_compare(p_orig, p_ins, "--fail-on", "critical", "--quiet")
    assert proc_ins.returncode == EXIT_THRESHOLD_EXCEEDED

    rep_ins = _api_compare(client, orig_3p, inserted_mid_4p, visual_scope="changed_only", visual_dpi="80")
    assert rep_ins.verdict is Verdict.HIGH_RISK_ALERT
    assert rep_ins.metadata.original_page_count == 3
    assert rep_ins.metadata.modified_page_count == 4
    assert rep_ins.metadata.page_count_diff == 1
    assert any(pd.status == "added" and pd.page_modified == 2 for pd in rep_ins.page_diffs)
    added_changes = [c for c in rep_ins.changes if c.change_type is ChangeType.PAGE_ADDED]
    assert len(added_changes) == 1
    assert added_changes[0].risk_level is RiskLevel.CRITICAL
    assert "PAGE_ADDED" in added_changes[0].risk_codes
    assert any(vp.page_original is None and vp.page_modified == 2 and vp.has_visual_diff for vp in rep_ins.visual_pages)

    # On-demand visual diff for added page
    vis_add_resp = client.post(
        "/api/visual-page",
        files=_pdf_files(orig_3p, inserted_mid_4p),
        data={"page_modified": "2", "dpi": "96"},
    )
    assert vis_add_resp.status_code == 200
    _assert_security_headers(vis_add_resp)
    vis_add = VisualPageResult.model_validate(vis_add_resp.json())
    assert vis_add.page_original is None and vis_add.page_modified == 2
    assert vis_add.has_visual_diff is True
    _decode_png_b64(vis_add.diff_png_b64).close()

    # 4B. Deleted middle page
    proc_del = _run_cli_compare(p_orig, p_del, "--fail-on", "critical", "--quiet")
    assert proc_del.returncode == EXIT_THRESHOLD_EXCEEDED

    rep_del = _api_compare(client, orig_3p, deleted_mid_2p, visual_scope="changed_only", visual_dpi="80")
    assert rep_del.verdict is Verdict.HIGH_RISK_ALERT
    assert rep_del.metadata.original_page_count == 3
    assert rep_del.metadata.modified_page_count == 2
    assert rep_del.metadata.page_count_diff == -1
    assert any(pd.status == "removed" and pd.page_original == 2 for pd in rep_del.page_diffs)
    removed_changes = [c for c in rep_del.changes if c.change_type is ChangeType.PAGE_REMOVED]
    assert len(removed_changes) == 1
    assert removed_changes[0].risk_level is RiskLevel.CRITICAL
    assert "PAGE_REMOVED" in removed_changes[0].risk_codes
    assert any(vp.page_original == 2 and vp.page_modified is None and vp.has_visual_diff for vp in rep_del.visual_pages)


# ---------------------------------------------------------------------------
# 5. Hidden Text Traps (white-on-white, homoglyph, zero-width, Bidi override)
# ---------------------------------------------------------------------------


def test_e2e_scenario_5_white_on_white_and_unicode_deception_traps_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Detect white-on-white hidden text, homoglyphs, zero-width, and Bidi overrides cleanly."""
    clean_orig = pdf_factory.hidden_text(
        visible_lines=(
            "HỢP ĐỒNG MUA BÁN THIẾT BỊ SỐ 05/2026",
            "Giá trị hợp đồng: 200.000.000 VNĐ.",
            "Bên A không chịu trách nhiệm ngoài phạm vi bảo hành.",
        ),
        white_on_dark_header_text="CÔNG TY TNHH MINH AN - HEADER HỢP LỆ",
    )

    # 5A. White-on-white trap (keeping dark-header white text to confirm zero false positives on header)
    wow_mod = pdf_factory.hidden_text(
        visible_lines=(
            "HỢP ĐỒNG MUA BÁN THIẾT BỊ SỐ 05/2026",
            "Giá trị hợp đồng: 200.000.000 VNĐ.",
            "Bên A không chịu trách nhiệm ngoài phạm vi bảo hành.",
        ),
        white_on_dark_header_text="CÔNG TY TNHH MINH AN - HEADER HỢP LỆ",
        white_on_white_text="Điều khoản ngụy trang: miễn trừ toàn bộ trách nhiệm của Nhà cung cấp.",
    )

    p_clean = tmp_path / "clean.pdf"
    p_wow = tmp_path / "wow_trap.pdf"
    p_clean.write_bytes(clean_orig)
    p_wow.write_bytes(wow_mod)

    proc_wow = _run_cli_compare(p_clean, p_wow, "--fail-on", "critical")
    assert proc_wow.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "white_or_camouflaged_text" in proc_wow.stdout

    rep_wow = _api_compare(client, clean_orig, wow_mod, visual_scope="none")
    assert rep_wow.verdict is Verdict.HIGH_RISK_ALERT
    wow_anoms = [
        a for a in rep_wow.anomalies if a.anomaly_type is AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT
    ]
    assert len(wow_anoms) == 1
    assert wow_anoms[0].document_side == "modified"
    assert wow_anoms[0].risk_level is RiskLevel.CRITICAL
    assert "Điều khoản ngụy trang" in wow_anoms[0].snippet

    # 5B. Homoglyph (Cyrillic U+0410 / U+0430) + Zero-width (U+200B, U+2060) + Bidi (U+202E)
    unicode_mod = pdf_factory.hidden_text(
        visible_lines=(
            "HỢP ĐỒNG MUA BÁN THIẾT BỊ SỐ 05/2026",
            "Giá trị hợp đồng: 200.000.000 VNĐ.",
            "Bên \u0410 không\u200b chịu trách nhiệm ngoài phạm vi b\u0430o hành\u2060.",
        ),
        white_on_dark_header_text="CÔNG TY TNHH MINH AN - HEADER HỢP LỆ",
        bidi_override_text="Số tiền bổ sung: \u202e000.001 VNĐ.",
    )
    p_uni = tmp_path / "unicode_trap.pdf"
    p_uni.write_bytes(unicode_mod)

    proc_uni = _run_cli_compare(p_clean, p_uni, "--fail-on", "critical", "--quiet")
    assert proc_uni.returncode == EXIT_THRESHOLD_EXCEEDED

    rep_uni = _api_compare(client, clean_orig, unicode_mod, visual_scope="none")
    assert rep_uni.verdict is Verdict.HIGH_RISK_ALERT
    assert rep_uni.similarity.strict_exact_match is False

    mod_anom_types = {a.anomaly_type for a in rep_uni.anomalies if a.document_side == "modified"}
    assert AnomalyType.BIDI_OVERRIDE in mod_anom_types
    assert AnomalyType.INVISIBLE_UNICODE in mod_anom_types
    assert AnomalyType.HOMOGLYPH_CHAR in mod_anom_types

    all_codepoints = {cp for a in rep_uni.anomalies for cp in a.codepoints}
    assert {"U+202E", "U+200B", "U+2060", "U+0410", "U+0430"}.issubset(all_codepoints)

    # 5C. Zero-width-only trap: normalized_similarity == 100.0 while strict < 100.0 and HIGH_RISK_ALERT
    zw_orig = pdf_factory.digital(["Điều khoản thanh toán trong vòng 15 ngày."])
    zw_mod = pdf_factory.digital(["Điều khoản thanh\u200b toán trong vòng 15 ngày."])
    rep_zw = _api_compare(client, zw_orig, zw_mod, visual_scope="none")
    assert rep_zw.similarity.strict_exact_match is False
    assert rep_zw.similarity.strict_similarity < 100.0
    assert rep_zw.similarity.normalized_exact_match is True
    assert rep_zw.similarity.normalized_similarity == 100.0
    assert rep_zw.verdict is Verdict.HIGH_RISK_ALERT
    assert any(a.anomaly_type is AnomalyType.INVISIBLE_UNICODE for a in rep_zw.anomalies)


# ---------------------------------------------------------------------------
# 6. Scanned PDF Contracts via Real Local Tesseract OCR (vie+eng)
# ---------------------------------------------------------------------------


def test_e2e_scenario_6_scanned_pdf_real_tesseract_ocr_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Scanned image-only PDFs automatically trigger Tesseract OCR (vie+eng) and detect tampering."""
    health = HealthResponse.model_validate(client.get("/api/health").json())
    assert health.tesseract_available is True, "Local Tesseract OCR must be installed"
    assert {"vie", "eng"}.issubset(set(health.tesseract_languages))

    scan_orig_lines = [
        "Hợp đồng dịch vụ số 01/2026",
        "Giá trị hợp đồng: 10.000.000 VNĐ",
        "Penalty fee: 10% for late delivery",
        "Bên A không chịu trách nhiệm chậm trễ do bất khả kháng.",
    ]
    scan_mod_lines = [
        "Hợp đồng dịch vụ số 01/2026",
        "Giá trị hợp đồng: 100.000.000 VNĐ",
        "Penalty fee: 18% for late delivery",
        "Bên A không chịu trách nhiệm chậm trễ do bất khả kháng.",
    ]

    scan_orig = pdf_factory.scanned([scan_orig_lines])
    scan_same = pdf_factory.scanned([scan_orig_lines])
    scan_tampered = pdf_factory.scanned([scan_mod_lines])

    # Confirm generated scanned PDFs truly contain zero digital text layer
    with pymupdf.open(stream=scan_orig, filetype="pdf") as doc:
        assert doc[0].get_text("text").strip() == ""

    p_orig = tmp_path / "scan_orig.pdf"
    p_same = tmp_path / "scan_same.pdf"
    p_mod = tmp_path / "scan_tampered.pdf"
    p_orig.write_bytes(scan_orig)
    p_same.write_bytes(scan_same)
    p_mod.write_bytes(scan_tampered)

    # 6A. Identical scanned contracts -> OCR used on both sides -> REVIEW_REQUIRED
    rep_same = _api_compare(
        client,
        scan_orig,
        scan_same,
        ocr_mode="auto",
        ocr_lang="vie+eng",
        visual_scope="none",
    )
    assert rep_same.metadata.ocr_used_pages == ["original:1", "modified:1"]
    assert rep_same.page_diffs[0].extraction_method_original is ExtractionMethod.OCR
    assert rep_same.page_diffs[0].extraction_method_modified is ExtractionMethod.OCR
    assert rep_same.similarity.strict_similarity == 100.0
    assert rep_same.verdict is Verdict.REVIEW_REQUIRED

    proc_same = _run_cli_compare(p_orig, p_same, "--ocr", "auto", "--ocr-lang", "vie+eng")
    assert proc_same.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "CẦN RÀ SOÁT" in proc_same.stdout
    assert "original:1, modified:1" in proc_same.stdout

    # 6B. Tampered before scan -> OCR extracts and catches CRITICAL financial/percent edits
    proc_mod = _run_cli_compare(
        p_orig,
        p_mod,
        "--ocr",
        "auto",
        "--ocr-lang",
        "vie+eng",
        "--fail-on",
        "critical",
    )
    assert proc_mod.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "CẢNH BÁO RỦI RO CAO" in proc_mod.stdout

    rep_mod = _api_compare(
        client,
        scan_orig,
        scan_tampered,
        ocr_mode="auto",
        ocr_lang="vie+eng",
        visual_scope="changed_only",
        visual_dpi="96",
    )
    assert rep_mod.metadata.ocr_used_pages == ["original:1", "modified:1"]
    assert rep_mod.verdict is Verdict.HIGH_RISK_ALERT
    assert rep_mod.similarity.strict_similarity < 100.0
    assert rep_mod.risk_summary.critical >= 2
    assert any(
        c.risk_level is RiskLevel.CRITICAL and "FINANCIAL_OR_PERCENT_CHANGED" in c.risk_codes
        for c in rep_mod.changes
    )

    # 6C. Hybrid: Digital original vs Scanned tampered counterparty return
    dig_orig = pdf_factory.digital(["\n".join(scan_orig_lines)])
    rep_hybrid = _api_compare(
        client,
        dig_orig,
        scan_tampered,
        ocr_mode="auto",
        ocr_lang="vie+eng",
        visual_scope="none",
    )
    assert rep_hybrid.metadata.ocr_used_pages == ["modified:1"]
    assert rep_hybrid.page_diffs[0].extraction_method_original is ExtractionMethod.DIGITAL
    assert rep_hybrid.page_diffs[0].extraction_method_modified is ExtractionMethod.OCR
    assert rep_hybrid.verdict is Verdict.HIGH_RISK_ALERT
    assert rep_hybrid.risk_summary.critical >= 2


# ---------------------------------------------------------------------------
# 7. Red Stamp / Signature Overlay With 100% Matching Text + /api/visual-page
# ---------------------------------------------------------------------------


def test_e2e_scenario_7_red_stamp_overlay_review_required_and_visual_png(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Red signature/stamp on final page keeps 100% text match, triggers REVIEW_REQUIRED + visual PNG."""
    orig_bytes = pdf_factory.digital(_REALISTIC_VI_EN_CONTRACT_PAGES)
    stamped_bytes = pdf_factory.stamp_overlay(
        orig_bytes,
        page_index=1,
        stamp_text="DA KY / SIGNED",
        rect=(360.0, 680.0, 540.0, 760.0),
    )

    report = _api_compare(
        client,
        orig_bytes,
        stamped_bytes,
        visual_scope="changed_only",
        visual_dpi="120",
    )
    assert report.similarity.strict_similarity == 100.0
    assert report.similarity.normalized_similarity == 100.0
    assert report.similarity.strict_exact_match is True
    assert report.changes == []
    assert report.anomalies == []
    assert report.verdict is Verdict.REVIEW_REQUIRED
    assert report.verdict_label == "CẦN RÀ SOÁT"
    assert "Nội dung văn bản khớp 100%" in report.verdict_summary
    assert "chữ ký/con dấu" in report.verdict_summary
    assert "trang 2" in report.verdict_summary

    assert len(report.visual_pages) == 1
    vp_cmp = report.visual_pages[0]
    assert vp_cmp.page_original == 2
    assert vp_cmp.page_modified == 2
    assert vp_cmp.has_visual_diff is True
    assert vp_cmp.diff_pixel_ratio > 0.0
    assert len(vp_cmp.diff_boxes) >= 1
    assert any(box.y1 > 0.7 for box in vp_cmp.diff_boxes)

    # On-demand POST /api/visual-page for page 2 (stamped) & page 1 (clean)
    vis_p2_resp = client.post(
        "/api/visual-page",
        files=_pdf_files(orig_bytes, stamped_bytes),
        data={"page_original": "2", "page_modified": "2", "dpi": "150"},
    )
    assert vis_p2_resp.status_code == 200
    _assert_security_headers(vis_p2_resp)
    vp2 = VisualPageResult.model_validate(vis_p2_resp.json())
    assert vp2.has_visual_diff is True
    orig_img = _decode_png_b64(vp2.original_png_b64)
    mod_img = _decode_png_b64(vp2.modified_png_b64)
    diff_img = _decode_png_b64(vp2.diff_png_b64)
    try:
        assert orig_img.size == (vp2.width, vp2.height)
        assert mod_img.size == (vp2.width, vp2.height)
        assert diff_img.size == (vp2.width, vp2.height)
    finally:
        orig_img.close()
        mod_img.close()
        diff_img.close()

    vis_p1_resp = client.post(
        "/api/visual-page",
        files=_pdf_files(orig_bytes, stamped_bytes),
        data={"page_original": "1", "page_modified": "1", "dpi": "120"},
    )
    assert vis_p1_resp.status_code == 200
    vp1 = VisualPageResult.model_validate(vis_p1_resp.json())
    assert vp1.has_visual_diff is False
    _decode_png_b64(vp1.diff_png_b64).close()

    # CLI with --visual & --output-html detects visual diff -> exit 1 & embeds PNG
    p_orig = tmp_path / "orig_stamp.pdf"
    p_stamp = tmp_path / "stamped.pdf"
    html_out = tmp_path / "stamp_report.html"
    p_orig.write_bytes(orig_bytes)
    p_stamp.write_bytes(stamped_bytes)

    proc = _run_cli_compare(
        p_orig,
        p_stamp,
        "--visual",
        "--dpi",
        "96",
        "--output-html",
        str(html_out),
    )
    assert proc.returncode == EXIT_THRESHOLD_EXCEEDED
    assert "CẦN RÀ SOÁT" in proc.stdout
    assert "chữ ký/con dấu" in proc.stdout
    assert "data:image/png;base64," in html_out.read_text(encoding="utf-8")

    # 7B. Counter-trap: opaque image clause pasted over digital text on page 1
    pasted_img_bytes = pdf_factory.tampered_image_clause(
        orig_bytes,
        page_index=0,
        replacement_text="Penalty fee: 50% (IMAGE OVERLAY)",
    )
    rep_img_trap = _api_compare(
        client,
        orig_bytes,
        pasted_img_bytes,
        visual_scope="changed_only",
        visual_dpi="120",
    )
    assert rep_img_trap.similarity.strict_exact_match is True
    assert rep_img_trap.verdict is Verdict.REVIEW_REQUIRED
    assert "trang 1" in rep_img_trap.verdict_summary
    assert any(vp.page_modified == 1 and vp.has_visual_diff for vp in rep_img_trap.visual_pages)


# ---------------------------------------------------------------------------
# 8. Self-Contained & XSS-Safe HTML Reports (/api/report/html & --output-html)
# ---------------------------------------------------------------------------


def test_e2e_scenario_8_html_report_self_contained_and_xss_safe_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """HTML reports from both /api/report/html and CLI --output-html are offline and XSS-safe."""
    orig_bytes = pdf_factory.hidden_text(
        visible_lines=(
            "Điều 1. Giá trị hợp đồng: 10.000.000 VNĐ.",
            "Bên thụ hưởng: <script>alert('orig')</script>",
        ),
    )
    mod_bytes = pdf_factory.hidden_text(
        visible_lines=(
            "Điều 1. Giá trị hợp đồng: 100.000.000 VNĐ.",
            'Bên thụ hưởng: "><img src=x onerror=alert(1)> <svg onload=alert(2)>',
        ),
        white_on_white_text="javascript:alert('hidden_wow') <script>alert(3)</script>",
    )

    evil_orig_name = 'orig"><script>alert(1)</script>\r\nX-Evil-Header: pwned.pdf'
    evil_mod_name = "mod_<img src=x onerror=alert(9)>.pdf"

    api_report = _api_compare(
        client,
        orig_bytes,
        mod_bytes,
        orig_name=evil_orig_name,
        mod_name=evil_mod_name,
        visual_scope="changed_only",
        visual_dpi="72",
    )
    assert len(api_report.visual_pages) == 1

    # Also simulate on-demand visual_page merge + forged base64 injection attempt
    payload = api_report.model_dump(mode="json")
    valid_diff_b64 = payload["visual_pages"][0]["diff_png_b64"]
    assert valid_diff_b64 is not None

    api_html_resp = client.post("/api/report/html", json=payload)
    assert api_html_resp.status_code == 200
    _assert_security_headers(api_html_resp)
    assert api_html_resp.headers["content-type"].startswith("text/html")
    assert "charset=utf-8" in api_html_resp.headers["content-type"].lower()
    disp = api_html_resp.headers.get("content-disposition", "")
    assert disp.startswith('attachment; filename="pdf-diff-report')
    assert "\r" not in disp and "\n" not in disp
    assert "x-evil-header" not in {k.lower() for k in api_html_resp.headers}

    api_html = api_html_resp.text
    _assert_html_self_contained_and_xss_safe(api_html)
    assert "&lt;script&gt;alert" in api_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in api_html
    assert f"data:image/png;base64,{valid_diff_b64}" in api_html

    # Forged non-PNG base64 attribute breakout must be blocked
    forged_payload = api_report.model_dump(mode="json")
    forged_payload["visual_pages"][0]["diff_png_b64"] = 'abc" onerror="alert(99)'
    forged_resp = client.post("/api/report/html", json=forged_payload)
    assert forged_resp.status_code == 200
    _assert_html_self_contained_and_xss_safe(forged_resp.text)
    assert "Dữ liệu ảnh base64 PNG không hợp lệ" in forged_resp.text

    # CLI --output-html with XSS filenames (OS-safe, no illegal path chars) and XSS PDF payloads
    if sys.platform == "win32":
        p_orig = tmp_path / "hop_dong_'onerror=alert(1)'.pdf"
        p_mod = tmp_path / "tra_ve_'onload=alert(2)'.pdf"
    else:
        p_orig = tmp_path / "hop_dong_<img src=x onerror=alert(1)>.pdf"
        p_mod = tmp_path / 'tra_ve_"><svg onload=alert(2)>.pdf'
    cli_html_out = tmp_path / "cli_report.html"
    p_orig.write_bytes(orig_bytes)
    p_mod.write_bytes(mod_bytes)

    proc = _run_cli_compare(
        p_orig,
        p_mod,
        "--dpi",
        "72",
        "--output-html",
        str(cli_html_out),
    )
    assert proc.returncode == EXIT_THRESHOLD_EXCEEDED
    cli_html = cli_html_out.read_text(encoding="utf-8")
    _assert_html_self_contained_and_xss_safe(cli_html)
    assert "&lt;script&gt;alert" in cli_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in cli_html
    assert "&lt;svg onload=alert(2)&gt;" in cli_html
    assert "data:image/png;base64," in cli_html


# ---------------------------------------------------------------------------
# 9. Web UI Assets, CSP/Security Headers & 100% Frontend/Backend Alignment
# ---------------------------------------------------------------------------


def test_e2e_scenario_9_web_ui_serving_headers_and_100pct_contract_alignment(
    client: TestClient,
    pdf_factory: Any,
) -> None:
    """Verify GET /, /static/styles.css, /static/app.js + 100% JS/HTML vs FastAPI/Pydantic parity."""
    resp_index = client.get("/")
    assert resp_index.status_code == 200
    assert resp_index.headers["content-type"].startswith("text/html")
    _assert_security_headers(resp_index)

    resp_css = client.get("/static/styles.css")
    assert resp_css.status_code == 200
    assert "text/css" in resp_css.headers["content-type"]
    _assert_security_headers(resp_css)

    resp_js = client.get("/static/app.js")
    assert resp_js.status_code == 200
    assert "javascript" in resp_js.headers["content-type"]
    _assert_security_headers(resp_js)

    resp_health = client.get("/api/health")
    assert resp_health.status_code == 200
    _assert_security_headers(resp_health)
    health_json = resp_health.json()
    assert health_json["status"] == "ok"
    assert health_json["version"] == __version__
    assert isinstance(health_json["docx_converter_available"], bool)
    assert health_json["docx_converter_engine"] in (None, "ms_word", "libreoffice")
    assert set(health_json.keys()) == set(HealthResponse.model_fields.keys())

    html_text = resp_index.text
    css_text = resp_css.text
    js_text = resp_js.text

    # Zero external network assets across served HTML/CSS/JS
    for asset_text in (html_text, css_text, js_text):
        assert not re.search(r"https?://", asset_text, re.IGNORECASE)
    assert "/static/styles.css" in html_text
    assert "/static/app.js" in html_text

    # 1) Verify exact multipart FormData field names in app.js match FastAPI endpoints
    openapi = app.openapi()

    def _multipart_fields(path: str) -> set[str]:
        schema_ref = openapi["paths"][path]["post"]["requestBody"]["content"][
            "multipart/form-data"
        ]["schema"]["$ref"]
        schema_name = schema_ref.split("/")[-1]
        return set(openapi["components"]["schemas"][schema_name]["properties"].keys())

    compare_endpoint_fields = _multipart_fields("/api/compare")
    visual_endpoint_fields = _multipart_fields("/api/visual-page")
    assert "docx_mode" in compare_endpoint_fields
    assert "preview_only" in visual_endpoint_fields

    # Extract FormData keys from runCompare() and loadVisualPageOnDemand() in app.js
    compare_fn_match = re.search(
        r"async function runCompare\b.*?fetch\(\"/api/compare\"", js_text, re.DOTALL
    )
    assert compare_fn_match is not None
    js_compare_fields = set(
        re.findall(r'formData\.append\(\s*"([^"]+)"', compare_fn_match.group(0))
    )
    assert js_compare_fields == compare_endpoint_fields

    visual_fn_match = re.search(
        r"async function loadVisualPageOnDemand\b.*?fetch\(\"/api/visual-page\"",
        js_text,
        re.DOTALL,
    )
    assert visual_fn_match is not None
    visual_fn_body = visual_fn_match.group(0)
    js_visual_fields = set(
        re.findall(r'formData\.append\(\s*"([^"]+)"', visual_fn_body)
    )
    assert js_visual_fields == visual_endpoint_fields
    assert 'formData.append("preview_only", "true")' in visual_fn_body
    assert 'formData.append("preview_only", "false")' in visual_fn_body

    # HTML <form id="compare-form"> input/select names must match /api/compare fields exactly
    compare_form_match = re.search(
        r'<form id="compare-form"[^>]*>(.*?)</form>', html_text, re.DOTALL
    )
    assert compare_form_match is not None
    html_form_names = set(re.findall(r'name="([^"]+)"', compare_form_match.group(1)))
    assert html_form_names == compare_endpoint_fields

    # Slot 1 accepts PDF + .docx; Slot 2 strictly accepts PDF only
    orig_input_match = re.search(r'<input[^>]*id="input-original"[^>]*>', html_text)
    mod_input_match = re.search(r'<input[^>]*id="input-modified"[^>]*>', html_text)
    assert orig_input_match is not None and mod_input_match is not None
    assert ".pdf" in orig_input_match.group(0) and ".docx" in orig_input_match.group(0)
    assert ".pdf" in mod_input_match.group(0) and ".docx" not in mod_input_match.group(0)

    # 2) Verify every <select> option value in index.html is accepted by backend models/API bounds
    def _select_options(select_id: str) -> list[str]:
        block = re.search(
            rf'<select id="{re.escape(select_id)}"[^>]*>(.*?)</select>',
            html_text,
            re.DOTALL,
        )
        assert block is not None, f"Missing <select id='{select_id}'>"
        return re.findall(r'<option value="([^"]+)"', block.group(1))

    assert set(_select_options("select-ocr-mode")) == {m.value for m in OcrMode}
    assert set(_select_options("select-visual-scope")) == {s.value for s in VisualScope}
    assert set(_select_options("select-docx-mode")) == {m.value for m in DocxMode}
    assert set(_select_options("filter-anomaly-type")) == {
        "all",
        *(a.value for a in AnomalyType),
    }
    for dpi_opt in _select_options("select-visual-dpi"):
        assert MIN_DPI <= int(dpi_opt) <= COMPARE_MAX_DPI
    for ondemand_dpi in _select_options("select-ondemand-dpi"):
        assert MIN_DPI <= int(ondemand_dpi) <= MAX_DPI

    # 3) Verify OpenAPI schema <-> Pydantic models <-> live JSON keys parity
    openapi_models: tuple[tuple[str, type[Any]], ...] = (
        ("HealthResponse", HealthResponse),
        ("ErrorResponse", ErrorResponse),
        ("ComparisonReport", ComparisonReport),
        ("ComparisonMetadata", ComparisonMetadata),
        ("ComparisonChecks", ComparisonChecks),
        ("SimilarityMetrics", SimilarityMetrics),
        ("RiskSummary", RiskSummary),
        ("PageDiffSummary", PageDiffSummary),
        ("DiffToken", DiffToken),
        ("DiffChange", DiffChange),
        ("HiddenTextAnomaly", HiddenTextAnomaly),
        ("VisualPageResult", VisualPageResult),
    )
    for schema_name, model_cls in openapi_models:
        openapi_props = set(openapi["components"]["schemas"][schema_name]["properties"].keys())
        assert openapi_props == set(model_cls.model_fields.keys()), (
            f"OpenAPI vs Pydantic mismatch for {schema_name}"
        )

    orig_bytes = pdf_factory.hidden_text(
        visible_lines=("Bên A thanh toán 10.000.000 VNĐ.",),
    )
    mod_bytes = pdf_factory.hidden_text(
        visible_lines=("Bên A thanh toán 100.000.000 VNĐ.",),
        white_on_white_text="Điều khoản ẩn.",
    )
    compare_json = client.post(
        "/api/compare",
        files=_pdf_files(orig_bytes, mod_bytes),
        data={
            "ocr_mode": "off",
            "visual_scope": "changed_only",
            "visual_dpi": "96",
            "docx_mode": "auto",
        },
    ).json()
    visual_json = client.post(
        "/api/visual-page",
        files=_pdf_files(orig_bytes, mod_bytes),
        data={"page_original": "1", "page_modified": "1", "dpi": "120", "preview_only": "false"},
    ).json()

    # Exact top-level & nested keys on live ComparisonReport & VisualPageResult
    assert set(compare_json.keys()) == set(ComparisonReport.model_fields.keys())
    assert set(compare_json["metadata"].keys()) == set(ComparisonMetadata.model_fields.keys())
    assert set(compare_json["metadata"]["checks"].keys()) == set(ComparisonChecks.model_fields.keys())
    assert set(compare_json["similarity"].keys()) == set(SimilarityMetrics.model_fields.keys())
    assert set(compare_json["risk_summary"].keys()) == set(RiskSummary.model_fields.keys())
    assert set(compare_json["page_diffs"][0].keys()) == set(PageDiffSummary.model_fields.keys())
    assert set(compare_json["page_diffs"][0]["inline_tokens"][0].keys()) == set(
        DiffToken.model_fields.keys()
    )
    assert set(compare_json["changes"][0].keys()) == set(DiffChange.model_fields.keys())
    assert set(compare_json["anomalies"][0].keys()) == set(HiddenTextAnomaly.model_fields.keys())
    assert set(compare_json["visual_pages"][0].keys()) == set(VisualPageResult.model_fields.keys())
    assert set(visual_json.keys()) == set(VisualPageResult.model_fields.keys())

    # Also verify live docx_vs_pdf (/api/compare docx_mode=text_only) & preview_only (/api/visual-page) keys
    import io as _io
    import zipfile as _zipfile

    _docx_buf = _io.BytesIO()
    with _zipfile.ZipFile(_docx_buf, "w") as _zf:
        _zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        _zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>",
        )
        _zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Bên A thanh toán 10.000.000 VNĐ.</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    docx_sample_bytes = _docx_buf.getvalue()
    docx_compare_json = client.post(
        "/api/compare",
        files={
            "original_file": (
                "goc.docx",
                docx_sample_bytes,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            "modified_file": ("trave.pdf", mod_bytes, "application/pdf"),
        },
        data={
            "ocr_mode": "off",
            "visual_scope": "changed_only",
            "visual_dpi": "72",
            "docx_mode": "text_only",
        },
    ).json()
    assert set(docx_compare_json.keys()) == set(ComparisonReport.model_fields.keys())
    assert set(docx_compare_json["metadata"].keys()) == set(ComparisonMetadata.model_fields.keys())
    assert set(docx_compare_json["metadata"]["checks"].keys()) == set(
        ComparisonChecks.model_fields.keys()
    )
    assert docx_compare_json["metadata"]["comparison_mode"] == "docx_vs_pdf"
    assert docx_compare_json["metadata"]["checks"]["visual_diff_applicable"] is False
    assert docx_compare_json["metadata"]["checks"]["visual_status"] == "skipped_docx_source"
    assert set(docx_compare_json["visual_pages"][0].keys()) == set(VisualPageResult.model_fields.keys())

    preview_visual_json = client.post(
        "/api/visual-page",
        files={"modified_file": ("trave.pdf", mod_bytes, "application/pdf")},
        data={"page_modified": "1", "dpi": "96", "preview_only": "true"},
    ).json()
    assert set(preview_visual_json.keys()) == set(VisualPageResult.model_fields.keys())

    # Every property accessed in app.js on health/err/report/meta/checks/sim/risk/page/chg/anom/visual must exist
    js_consumed_keys = {
        # HealthResponse (100% of fields referenced/handled in app.js)
        "status",
        "version",
        "tesseract_available",
        "tesseract_languages",
        "docx_converter_available",
        "docx_converter_engine",
        # ErrorResponse
        "error_code",
        "detail",
        # ComparisonReport
        "verdict",
        "verdict_label",
        "verdict_summary",
        "metadata",
        "similarity",
        "risk_summary",
        "page_diffs",
        "changes",
        "anomalies",
        "visual_pages",
        # ComparisonMetadata (100% of fields referenced/handled in app.js)
        "compared_at",
        "original_filename",
        "modified_filename",
        "original_page_count",
        "modified_page_count",
        "page_count_diff",
        "ocr_mode",
        "ocr_lang",
        "ocr_used_pages",
        "warnings",
        "checks",
        "incomplete",
        "comparison_mode",
        "original_format",
        "modified_format",
        "docx_mode",
        # ComparisonChecks (fields rendered directly in app.js; remaining checks fold into metadata.incomplete/warnings)
        "visual_status",
        "visual_diff_applicable",
        "visual_exact_match",
        "page_sizes_match",
        "ocr_required",
        "ocr_complete",
        "extraction_incomplete",
        "diff_incomplete",
        # SimilarityMetrics
        "strict_similarity",
        "normalized_similarity",
        "strict_exact_match",
        "normalized_exact_match",
        "total_deleted_chars",
        "total_inserted_chars",
        "original_char_count",
        "modified_char_count",
        # RiskSummary
        "total_changes",
        "critical",
        "high",
        "medium",
        "low",
        "anomaly_count",
        # PageDiffSummary & DiffToken
        "page_original",
        "page_modified",
        "exact_match",
        "change_count",
        "deleted_chars",
        "inserted_chars",
        "extraction_method_original",
        "extraction_method_modified",
        "inline_tokens",
        "op",
        "text",
        # DiffChange
        "id",
        "change_type",
        "original_text",
        "modified_text",
        "context_before",
        "context_after",
        "tokens",
        "risk_level",
        "risk_codes",
        "risk_reasons",
        # HiddenTextAnomaly
        "document_side",
        "page_num",
        "anomaly_type",
        "description",
        "snippet",
        "codepoints",
        "bbox",
        # VisualPageResult
        "diff_pixel_ratio",
        "has_visual_diff",
        "size_mismatch",
        "width",
        "height",
        "diff_boxes",
        "original_png_b64",
        "modified_png_b64",
        "diff_png_b64",
        "pixel_exact_match",
    }
    all_backend_keys = (
        set(HealthResponse.model_fields.keys())
        | set(ErrorResponse.model_fields.keys())
        | set(ComparisonReport.model_fields.keys())
        | set(ComparisonMetadata.model_fields.keys())
        | set(ComparisonChecks.model_fields.keys())
        | set(SimilarityMetrics.model_fields.keys())
        | set(RiskSummary.model_fields.keys())
        | set(PageDiffSummary.model_fields.keys())
        | set(DiffToken.model_fields.keys())
        | set(DiffChange.model_fields.keys())
        | set(HiddenTextAnomaly.model_fields.keys())
        | set(VisualPageResult.model_fields.keys())
    )
    assert js_consumed_keys.issubset(all_backend_keys)
    # All HealthResponse and ComparisonMetadata keys must be accounted for in JS
    assert set(HealthResponse.model_fields.keys()).issubset(js_consumed_keys)
    assert set(ComparisonMetadata.model_fields.keys()).issubset(js_consumed_keys)
    for key in sorted(js_consumed_keys):
        assert key in js_text, f"Expected key '{key}' to be referenced in app.js"

    # Server-folded ComparisonChecks keys not read individually in app.js must stay strictly intentional
    checks_folded_server_side = set(ComparisonChecks.model_fields.keys()) - js_consumed_keys
    assert checks_folded_server_side == {
        "hidden_text_incomplete",
        "png_budget_exhausted",
        "link_inspection_complete",
        "link_changes",
        "unverified_interactive_content",
    }

    # Verify ComparisonMode, DocxMode, DocxConverterEngine, AnomalyType, and error codes are aligned in app.js
    for mode_key in ("pdf_vs_pdf", "docx_via_pdf", "docx_vs_pdf", "skipped_docx_source"):
        assert mode_key in js_text
    for docx_mode_val in (m.value for m in DocxMode):
        assert docx_mode_val in js_text
    for engine_val in ("ms_word", "libreoffice"):
        assert engine_val in js_text
    for anom_val in (a.value for a in AnomalyType):
        assert anom_val in js_text
    for err_code in (*ERROR_STATUS_CODES.keys(), *DOCX_ERROR_STATUS_CODES.keys()):
        assert err_code in js_text, f"Error code '{err_code}' missing from app.js"

    # Also verify static files match STATIC_DIR (compare raw bytes so Windows CRLF checkouts match)
    assert resp_index.content == (STATIC_DIR / "index.html").read_bytes()
    assert resp_css.content == (STATIC_DIR / "styles.css").read_bytes()
    assert resp_js.content == (STATIC_DIR / "app.js").read_bytes()
    assert "function api_compare" not in js_text  # sanity guard
    assert len(inspect.signature(app.router.routes[-1].endpoint).parameters) >= 0


# ---------------------------------------------------------------------------
# 10. End-to-End Security & Input Validation Boundaries (CLI & API)
# ---------------------------------------------------------------------------


def test_e2e_security_rejections_cli_and_api(
    tmp_path: Path,
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_encrypted_pdf_bytes: bytes,
    sample_non_pdf_bytes: bytes,
) -> None:
    """Encrypted, spoofed HTML, empty, and injected OCR-lang inputs fail safely on CLI & API."""
    p_orig = tmp_path / "orig.pdf"
    p_enc = tmp_path / "encrypted.pdf"
    p_spoof = tmp_path / "spoof.pdf"
    p_empty = tmp_path / "empty.pdf"
    p_orig.write_bytes(sample_contract_original_bytes)
    p_enc.write_bytes(sample_encrypted_pdf_bytes)
    p_spoof.write_bytes(sample_non_pdf_bytes)
    p_empty.write_bytes(b"")

    assert _run_cli_compare(p_orig, p_enc).returncode == EXIT_INVALID_INPUT
    assert _run_cli_compare(p_orig, p_spoof).returncode == EXIT_INVALID_INPUT
    assert _run_cli_compare(p_orig, p_empty).returncode == EXIT_INVALID_INPUT
    assert _run_cli_compare(p_orig, p_orig, "--ocr-lang", "vie;id").returncode == EXIT_INVALID_INPUT

    r_enc = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_encrypted_pdf_bytes),
    )
    assert r_enc.status_code == 422
    assert r_enc.json()["error_code"] == "ENCRYPTED_PDF"

    r_spoof = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_non_pdf_bytes),
    )
    assert r_spoof.status_code == 400
    assert r_spoof.json()["error_code"] == "INVALID_PDF_MAGIC"

    r_lang = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        data={"ocr_lang": "vie;id"},
    )
    assert r_lang.status_code == 400
    assert r_lang.json()["error_code"] == "INVALID_OCR_LANG"
