"""Integration and security tests for the FastAPI local server (src/pdf_checker/api.py)."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import multiprocessing
import os
import random
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import unquote

if sys.platform != "win32":
    import resource

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from starlette import formparsers

from pdf_checker import __version__
from pdf_checker import api as api_module
from pdf_checker.api import (
    CSP_POLICY,
    SECURITY_HEADERS,
    STATIC_DIR,
    app,
    create_app,
    read_upload_limited,
    resolve_static_dir,
)
from pdf_checker import security as security_module
from pdf_checker.docx_converter import DocxConversionResult, DocxConverterInfo
from pdf_checker.models import ComparisonReport, VisualPageResult
from pdf_checker.security import MAX_MULTIPART_OVERHEAD, OLE2_MAGIC, PdfSecurityError
from pdf_checker.service import ComparisonService


def _assert_security_headers(response: Any) -> None:
    """Assert strict CSP and privacy/security headers are present on every HTTP response."""
    assert response.headers.get("content-security-policy") == CSP_POLICY
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("referrer-policy") == "no-referrer"
    assert response.headers.get("cache-control") == "no-store"
    for header_name, expected_value in SECURITY_HEADERS.items():
        assert response.headers.get(header_name.lower()) == expected_value


def _pdf_files(
    orig_bytes: bytes,
    mod_bytes: bytes,
    orig_name: str = "original.pdf",
    mod_name: str = "modified.pdf",
) -> dict[str, tuple[str, bytes, str]]:
    return {
        "original_file": (orig_name, orig_bytes, "application/pdf"),
        "modified_file": (mod_name, mod_bytes, "application/pdf"),
    }


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# Health, Static Assets, and Index Serving
# ---------------------------------------------------------------------------


def test_health_endpoint_and_security_headers(client: TestClient) -> None:
    resp = client.get("/api/health")
    assert resp.status_code == 200
    _assert_security_headers(resp)

    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert isinstance(body["tesseract_available"], bool)
    assert isinstance(body["tesseract_languages"], list)
    assert all(isinstance(lang, str) for lang in body["tesseract_languages"])
    assert isinstance(body["docx_converter_available"], bool)
    assert body["docx_converter_engine"] in (None, "ms_word", "libreoffice")


def test_index_and_static_serving_when_assets_exist(tmp_path: Path) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        "<!doctype html><html><body><h1>Double Check PDF</h1></body></html>",
        encoding="utf-8",
    )
    (static_dir / "app.js").write_text("console.log('local');\n", encoding="utf-8")

    local_app = create_app(static_dir=static_dir)
    with TestClient(local_app) as test_client:
        index_resp = test_client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers["content-type"]
        assert "Double Check PDF" in index_resp.text
        _assert_security_headers(index_resp)

        js_resp = test_client.get("/static/app.js")
        assert js_resp.status_code == 200
        assert "console.log('local');" in js_resp.text
        _assert_security_headers(js_resp)

        missing_resp = test_client.get("/static/does-not-exist.js")
        assert missing_resp.status_code == 404
        _assert_security_headers(missing_resp)


def test_index_and_static_graceful_when_static_dir_missing(tmp_path: Path) -> None:
    missing_static = tmp_path / "not_created_yet"
    local_app = create_app(static_dir=missing_static)
    with TestClient(local_app) as test_client:
        index_resp = test_client.get("/")
        assert index_resp.status_code == 404
        assert index_resp.json()["error_code"] == "UI_NOT_FOUND"
        _assert_security_headers(index_resp)

        static_resp = test_client.get("/static/styles.css")
        assert static_resp.status_code == 404
        _assert_security_headers(static_resp)


def test_external_cdn_docs_disabled(client: TestClient) -> None:
    docs_resp = client.get("/docs")
    assert docs_resp.status_code == 404
    _assert_security_headers(docs_resp)

    redoc_resp = client.get("/redoc")
    assert redoc_resp.status_code == 404
    _assert_security_headers(redoc_resp)


# ---------------------------------------------------------------------------
# POST /api/compare — Valid Comparisons
# ---------------------------------------------------------------------------


def test_compare_identical_contracts_safe_exact_match(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_contract_identical_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(
            sample_contract_original_bytes,
            sample_contract_identical_bytes,
            orig_name="hop_dong_goc.pdf",
            mod_name="hop_dong_ky.pdf",
        ),
        data={
            "ocr_mode": "off",
            "ocr_lang": "vie+eng",
            "visual_scope": "changed_only",
            "visual_dpi": "100",
        },
    )
    assert resp.status_code == 200
    _assert_security_headers(resp)

    report = ComparisonReport.model_validate(resp.json())
    assert report.verdict.value == "SAFE_EXACT_MATCH"
    assert report.similarity.strict_similarity == 100.0
    assert report.similarity.normalized_similarity == 100.0
    assert report.similarity.strict_exact_match is True
    assert report.changes == []
    assert report.anomalies == []
    assert report.metadata.original_filename == "hop_dong_goc.pdf"
    assert report.metadata.modified_filename == "hop_dong_ky.pdf"
    assert report.metadata.original_page_count == 2
    assert report.metadata.modified_page_count == 2


def test_compare_tampered_price_high_risk_and_visual_scope(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
        ),
        data={
            "ocr_mode": "off",
            "ocr_lang": "vie+eng",
            "visual_scope": "changed_only",
            "visual_dpi": "96",
        },
    )
    assert resp.status_code == 200
    _assert_security_headers(resp)

    report = ComparisonReport.model_validate(resp.json())
    assert report.verdict.value == "HIGH_RISK_ALERT"
    assert report.similarity.strict_exact_match is False
    assert report.similarity.strict_similarity < 100.0
    assert report.risk_summary.critical >= 1
    assert len(report.changes) >= 1
    # Page 1 changed so changed_only should include visual diff with PNG payloads
    assert len(report.visual_pages) == 1
    vp = report.visual_pages[0]
    assert vp.page_original == 1
    assert vp.page_modified == 1
    assert vp.has_visual_diff is True
    assert vp.diff_png_b64 is not None
    assert base64.b64decode(vp.diff_png_b64).startswith(b"\x89PNG\r\n\x1a\n")

    # visual_scope=none returns no visual pages
    resp_none = client.post(
        "/api/compare",
        files=_pdf_files(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
        ),
        data={"ocr_mode": "off", "visual_scope": "none"},
    )
    assert resp_none.status_code == 200
    assert resp_none.json()["visual_pages"] == []

    # visual_scope=all renders all 2 pages
    resp_all = client.post(
        "/api/compare",
        files=_pdf_files(
            sample_contract_original_bytes,
            sample_contract_price_tampered_bytes,
        ),
        data={"ocr_mode": "off", "visual_scope": "all", "visual_dpi": "72"},
    )
    assert resp_all.status_code == 200
    assert len(resp_all.json()["visual_pages"]) == 2


def test_compare_stamp_overlay_review_required(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_contract_stamped_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_stamped_bytes),
        data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "96"},
    )
    assert resp.status_code == 200
    _assert_security_headers(resp)

    report = ComparisonReport.model_validate(resp.json())
    assert report.similarity.strict_exact_match is True
    assert report.verdict.value == "REVIEW_REQUIRED"
    assert any(vp.page_modified == 2 and vp.has_visual_diff for vp in report.visual_pages)


def test_compare_hidden_text_detected_and_filename_sanitized(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_hidden_text_pdf_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(
            sample_contract_original_bytes,
            sample_hidden_text_pdf_bytes,
            orig_name="../../etc/passwd\x00orig.pdf",
            mod_name="C:\\Windows\\System32\\signed.pdf",
        ),
        data={"ocr_mode": "off", "visual_scope": "none"},
    )
    assert resp.status_code == 200
    _assert_security_headers(resp)

    report = ComparisonReport.model_validate(resp.json())
    assert report.verdict.value == "HIGH_RISK_ALERT"
    assert len(report.anomalies) >= 3
    assert "/" not in report.metadata.original_filename
    assert "\\" not in report.metadata.original_filename
    assert ".." not in report.metadata.original_filename
    assert report.metadata.modified_filename == "signed.pdf"


# ---------------------------------------------------------------------------
# POST /api/compare — Error Status Codes (400 / 413 / 422) & Streaming Limits
# ---------------------------------------------------------------------------


def test_compare_rejects_empty_file_400(
    client: TestClient,
    sample_contract_original_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(b"", sample_contract_original_bytes),
    )
    assert resp.status_code == 400
    _assert_security_headers(resp)
    body = resp.json()
    assert body["error_code"] == "EMPTY_FILE"
    assert isinstance(body["detail"], str) and body["detail"]


def test_compare_rejects_non_pdf_magic_400(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_non_pdf_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_non_pdf_bytes),
    )
    assert resp.status_code == 400
    _assert_security_headers(resp)
    assert resp.json()["error_code"] == "INVALID_PDF_MAGIC"


def test_compare_rejects_corrupt_and_zero_page_pdf_400(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_corrupt_pdf_bytes: bytes,
    sample_zero_page_pdf_bytes: bytes,
) -> None:
    resp_corrupt = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_corrupt_pdf_bytes),
    )
    assert resp_corrupt.status_code == 400
    _assert_security_headers(resp_corrupt)
    assert resp_corrupt.json()["error_code"] == "CORRUPT_PDF"

    resp_zero = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_zero_page_pdf_bytes),
    )
    assert resp_zero.status_code == 400
    _assert_security_headers(resp_zero)
    assert resp_zero.json()["error_code"] == "CORRUPT_PDF"


def test_compare_rejects_invalid_ocr_lang_injection_400(
    client: TestClient,
    sample_contract_original_bytes: bytes,
) -> None:
    for bad_lang in ("vie;rm -rf /", "--psm 6", "vie+eng+fra+deu+spa+ita", "../etc/passwd"):
        resp = client.post(
            "/api/compare",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
            data={"ocr_mode": "off", "ocr_lang": bad_lang},
        )
        assert resp.status_code == 400
        _assert_security_headers(resp)
        assert resp.json()["error_code"] == "INVALID_OCR_LANG"


def test_compare_rejects_encrypted_pdf_422(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_encrypted_pdf_bytes: bytes,
) -> None:
    resp = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_encrypted_pdf_bytes),
    )
    assert resp.status_code == 422
    _assert_security_headers(resp)
    assert resp.json()["error_code"] == "ENCRYPTED_PDF"


def test_compare_rejects_oversized_upload_413(
    sample_contract_original_bytes: bytes,
) -> None:
    tiny_app = create_app(max_upload_bytes=256)
    with TestClient(tiny_app) as tiny_client:
        resp = tiny_client.post(
            "/api/compare",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        )
        assert resp.status_code == 413
        _assert_security_headers(resp)
        assert resp.json()["error_code"] == "FILE_TOO_LARGE"


def test_compare_rejects_too_many_pages_413(make_multipage_pdf: Any) -> None:
    four_page_pdf = make_multipage_pdf(4)
    limited_app = create_app(service=ComparisonService(max_pages=2))
    with TestClient(limited_app) as limited_client:
        resp = limited_client.post(
            "/api/compare",
            files=_pdf_files(four_page_pdf, four_page_pdf),
            data={"ocr_mode": "off", "visual_scope": "none"},
        )
        assert resp.status_code == 413
        _assert_security_headers(resp)
        assert resp.json()["error_code"] == "TOO_MANY_PAGES"


def test_compare_rejects_invalid_form_params_422(
    client: TestClient,
    sample_contract_original_bytes: bytes,
) -> None:
    # Invalid ocr_mode
    resp_ocr = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        data={"ocr_mode": "invalid_mode"},
    )
    assert resp_ocr.status_code == 422
    _assert_security_headers(resp_ocr)
    assert resp_ocr.json()["error_code"] == "VALIDATION_ERROR"

    # Invalid visual_scope
    resp_scope = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        data={"visual_scope": "everything"},
    )
    assert resp_scope.status_code == 422
    assert resp_scope.json()["error_code"] == "VALIDATION_ERROR"

    # Out-of-range visual_dpi (> 200 or < 72)
    for bad_dpi in ("50", "250"):
        resp_dpi = client.post(
            "/api/compare",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
            data={"visual_dpi": bad_dpi},
        )
        assert resp_dpi.status_code == 422
        assert resp_dpi.json()["error_code"] == "VALIDATION_ERROR"

    # Missing required modified_file
    resp_missing = client.post(
        "/api/compare",
        files={"original_file": ("orig.pdf", sample_contract_original_bytes, "application/pdf")},
    )
    assert resp_missing.status_code == 422
    assert resp_missing.json()["error_code"] == "VALIDATION_ERROR"


def test_read_upload_limited_aborts_streaming_early() -> None:
    import asyncio

    class _ChunkedUpload:
        filename = "huge.pdf"

        def __init__(self) -> None:
            self.reads = 0

        async def read(self, size: int = -1) -> bytes:
            self.reads += 1
            return b"%PDF-" + (b"A" * (max(size, 65_536) - 5))

    upload = _ChunkedUpload()
    with pytest.raises(PdfSecurityError) as exc_info:
        asyncio.run(read_upload_limited(upload, max_bytes=100_000))  # type: ignore[arg-type]

    assert exc_info.value.error_code == "FILE_TOO_LARGE"
    assert exc_info.value.status_code == 413
    # Aborts on the 2nd 64 KiB chunk (131,072 > 100,000) rather than reading unbounded data.
    assert upload.reads == 2


# ---------------------------------------------------------------------------
# POST /api/visual-page — On-Demand Single-Page Visual Diff
# ---------------------------------------------------------------------------


def test_visual_page_matched_and_stamped_pages(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_contract_stamped_bytes: bytes,
) -> None:
    # Page 1 is identical
    resp_p1 = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_stamped_bytes),
        data={"page_original": "1", "page_modified": "1", "dpi": "96"},
    )
    assert resp_p1.status_code == 200
    _assert_security_headers(resp_p1)
    p1 = VisualPageResult.model_validate(resp_p1.json())
    assert p1.page_original == 1
    assert p1.page_modified == 1
    assert p1.pixel_exact_match is True
    assert p1.has_visual_diff is False
    assert p1.original_png_b64 is not None
    assert p1.modified_png_b64 is not None
    assert p1.diff_png_b64 is not None

    # Page 2 has red signature/stamp overlay
    resp_p2 = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_stamped_bytes),
        data={"page_original": "2", "page_modified": "2", "dpi": "120"},
    )
    assert resp_p2.status_code == 200
    _assert_security_headers(resp_p2)
    p2 = VisualPageResult.model_validate(resp_p2.json())
    assert p2.pixel_exact_match is False
    assert p2.has_visual_diff is True
    assert p2.diff_pixel_ratio > 0.0
    assert len(p2.diff_boxes) >= 1
    assert base64.b64decode(p2.diff_png_b64 or "").startswith(b"\x89PNG\r\n\x1a\n")


def test_visual_page_reports_rgb_difference_below_overlay_threshold(client: TestClient) -> None:
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        area = pymupdf.Rect(10, 10, 50, 50)
        page.draw_rect(area, color=None, fill=(1, 0, 0))
        original = doc.tobytes()
        page.draw_rect(area, color=None, fill=(0, 130 / 255, 0))
        modified = doc.tobytes()

    response = client.post(
        "/api/visual-page",
        files=_pdf_files(original, modified),
        data={"page_original": "1", "page_modified": "1", "dpi": "72"},
    )
    assert response.status_code == 200
    page_result = VisualPageResult.model_validate(response.json())
    assert page_result.diff_pixel_ratio == 0
    assert page_result.pixel_exact_match is False
    assert page_result.has_visual_diff is True


def test_visual_page_supports_added_and_removed_single_sided_pages(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_contract_page_added_bytes: bytes,
) -> None:
    # Added page 3 (page_original omitted / empty)
    resp_added = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_page_added_bytes),
        data={"page_original": "", "page_modified": "3", "dpi": "96"},
    )
    assert resp_added.status_code == 200
    _assert_security_headers(resp_added)
    added = VisualPageResult.model_validate(resp_added.json())
    assert added.page_original is None
    assert added.page_modified == 3
    assert added.pixel_exact_match is None
    assert added.has_visual_diff is True
    assert added.diff_png_b64 is not None

    # Removed page 2 (page_modified omitted)
    resp_removed = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_page_added_bytes),
        data={"page_original": "2", "dpi": "96"},
    )
    assert resp_removed.status_code == 200
    removed = VisualPageResult.model_validate(resp_removed.json())
    assert removed.page_original == 2
    assert removed.page_modified is None
    assert removed.has_visual_diff is True


def test_visual_page_error_codes(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_non_pdf_bytes: bytes,
    sample_encrypted_pdf_bytes: bytes,
) -> None:
    # Neither page provided -> 400 INVALID_PAGE_NUMBER
    resp_neither = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        data={"dpi": "120"},
    )
    assert resp_neither.status_code == 400
    _assert_security_headers(resp_neither)
    assert resp_neither.json()["error_code"] == "INVALID_PAGE_NUMBER"

    # Non-integer / zero / out-of-range page number -> 400 INVALID_PAGE_NUMBER
    for bad_page in ("abc", "0", "-2", "99"):
        resp_bad_page = client.post(
            "/api/visual-page",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
            data={"page_original": bad_page, "page_modified": "1"},
        )
        assert resp_bad_page.status_code == 400
        assert resp_bad_page.json()["error_code"] == "INVALID_PAGE_NUMBER"

    # Non-PDF magic -> 400 INVALID_PDF_MAGIC
    resp_magic = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_non_pdf_bytes, sample_contract_original_bytes),
        data={"page_original": "1", "page_modified": "1"},
    )
    assert resp_magic.status_code == 400
    assert resp_magic.json()["error_code"] == "INVALID_PDF_MAGIC"

    # Encrypted PDF -> 422 ENCRYPTED_PDF
    resp_enc = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_encrypted_pdf_bytes),
        data={"page_original": "1", "page_modified": "1"},
    )
    assert resp_enc.status_code == 422
    assert resp_enc.json()["error_code"] == "ENCRYPTED_PDF"

    # Out-of-range dpi -> 422 VALIDATION_ERROR
    resp_dpi = client.post(
        "/api/visual-page",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        data={"page_original": "1", "page_modified": "1", "dpi": "300"},
    )
    assert resp_dpi.status_code == 422
    assert resp_dpi.json()["error_code"] == "VALIDATION_ERROR"

    # Oversized upload -> 413 FILE_TOO_LARGE
    tiny_app = create_app(max_upload_bytes=256)
    with TestClient(tiny_app) as tiny_client:
        resp_big = tiny_client.post(
            "/api/visual-page",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
            data={"page_original": "1", "page_modified": "1"},
        )
        assert resp_big.status_code == 413
        _assert_security_headers(resp_big)
        assert resp_big.json()["error_code"] == "FILE_TOO_LARGE"


# ---------------------------------------------------------------------------
# POST /api/report/html — Attachment Download, Size Guard, and XSS Safety
# ---------------------------------------------------------------------------


def test_report_html_download_and_xss_safety(
    client: TestClient,
    make_digital_pdf: Any,
) -> None:
    xss_orig_pdf = make_digital_pdf(
        [
            "Điều 1. Bên A thanh toán 100.000.000 VNĐ cho <script>alert('orig')</script>.",
        ]
    )
    xss_mod_pdf = make_digital_pdf(
        [
            'Điều 1. Bên A thanh toán 999.000.000 VNĐ cho "><img src=x onerror=alert(1)> <script>alert(2)</script>.',
        ]
    )

    compare_resp = client.post(
        "/api/compare",
        files=_pdf_files(
            xss_orig_pdf,
            xss_mod_pdf,
            orig_name='contract"><script>alert(1)</script>\r\nX-Injected: evil.pdf',
            mod_name="signed_<svg onload=alert(1)>.pdf",
        ),
        data={"ocr_mode": "off", "visual_scope": "changed_only", "visual_dpi": "72"},
    )
    assert compare_resp.status_code == 200
    report_payload = compare_resp.json()

    # Inject a forged non-PNG / attribute-breakout base64 string into visual_pages
    assert len(report_payload["visual_pages"]) == 1
    report_payload["visual_pages"][0]["diff_png_b64"] = 'abc" onerror="alert(99)'

    html_resp = client.post("/api/report/html", json=report_payload)
    assert html_resp.status_code == 200
    _assert_security_headers(html_resp)
    assert html_resp.headers["content-type"].startswith("text/html")
    assert "charset=utf-8" in html_resp.headers["content-type"].lower()

    # Content-Disposition must be safe ASCII attachment without header injection
    content_disp = html_resp.headers.get("content-disposition", "")
    assert content_disp.startswith('attachment; filename="pdf-diff-report')
    assert content_disp.endswith('.html"')
    assert "\r" not in content_disp and "\n" not in content_disp
    assert "x-injected" not in {k.lower() for k in html_resp.headers.keys()}

    body = html_resp.text
    # No unescaped XSS payloads anywhere in generated HTML
    assert "<script>" not in body.lower()
    assert "<img src=x onerror=" not in body.lower()
    assert 'onerror="alert(99)' not in body.lower()
    assert "<svg onload=" not in body.lower()
    # Escaped literal text is preserved for forensic auditability
    assert "&lt;script&gt;alert" in body
    # Self-contained offline CSP meta tag is present
    assert 'http-equiv="Content-Security-Policy"' in body


def test_report_html_validation_and_size_limit(
    client: TestClient,
    sample_contract_original_bytes: bytes,
) -> None:
    # Empty body -> 400 EMPTY_FILE
    resp_empty = client.post(
        "/api/report/html",
        content=b"",
        headers={"Content-Type": "application/json"},
    )
    assert resp_empty.status_code == 400
    _assert_security_headers(resp_empty)
    assert resp_empty.json()["error_code"] == "EMPTY_FILE"

    # Malformed JSON -> 422 VALIDATION_ERROR
    resp_malformed = client.post(
        "/api/report/html",
        content=b"{not-valid-json",
        headers={"Content-Type": "application/json"},
    )
    assert resp_malformed.status_code == 422
    _assert_security_headers(resp_malformed)
    assert resp_malformed.json()["error_code"] == "VALIDATION_ERROR"

    # Schema-invalid JSON -> 422 VALIDATION_ERROR
    resp_invalid = client.post("/api/report/html", json={"unexpected": True})
    assert resp_invalid.status_code == 422
    _assert_security_headers(resp_invalid)
    assert resp_invalid.json()["error_code"] == "VALIDATION_ERROR"

    # Oversized JSON payload -> 413 FILE_TOO_LARGE
    compare_resp = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_original_bytes),
        data={"ocr_mode": "off", "visual_scope": "none"},
    )
    assert compare_resp.status_code == 200
    raw_report = compare_resp.content

    small_report_app = create_app(max_report_bytes=128)
    with TestClient(small_report_app) as small_client:
        resp_big = small_client.post(
            "/api/report/html",
            content=raw_report,
            headers={"Content-Type": "application/json"},
        )
        assert resp_big.status_code == 413
        _assert_security_headers(resp_big)
        assert resp_big.json()["error_code"] == "FILE_TOO_LARGE"


@pytest.mark.parametrize(
    ("original_format", "side", "kind", "bbox", "page_num", "status"),
    [
        ("docx", "original", "tiny_font_text", [50, 100, 70, 110], None, 422),
        ("docx", "original", "off_page_text", [50, 100, 70, 110], None, 422),
        ("docx", "original", "off_page_text", None, None, 422),
        ("docx", "original", "invisible_render_mode", None, None, 422),
        ("pdf", "original", "invisible_unicode", None, None, 422),
        ("docx", "modified", "invisible_unicode", None, None, 422),
        ("docx", "original", "docx_hidden_comment", None, 0, 422),
        ("docx", "original", "docx_hidden_comment", None, -1, 422),
        ("docx", "original", "tiny_font_text", None, None, 200),
        ("docx", "original", "docx_hidden_comment", None, None, 200),
        ("docx", "original", "tiny_font_text", [50, 100, 70, 110], 2, 200),
    ],
)
def test_report_html_validates_anomaly_page_location(
    client: TestClient,
    make_digital_pdf: Any,
    original_format: str,
    side: str,
    kind: str,
    bbox: list[int] | None,
    page_num: int | None,
    status: int,
) -> None:
    pdf_bytes = make_digital_pdf(["Contract terms", "Appendix"])
    report = ComparisonService().compare_pdfs(pdf_bytes, pdf_bytes, ocr_mode="off", visual_scope="none")
    payload = report.model_dump(mode="json")
    if original_format == "docx":
        payload["metadata"].update(original_format="docx", comparison_mode="docx_via_pdf")
    payload["anomalies"] = [{
        "id": "anom-0001", "document_side": side, "page_num": page_num, "anomaly_type": kind,
        "risk_level": "high", "description": "Finding", "snippet": "Contract terms", "bbox": bbox,
    }]

    response = client.post("/api/report/html", json=payload)

    assert response.status_code == status
    if status == 422:
        assert response.json()["error_code"] == "VALIDATION_ERROR"
    else:
        location = "XML Word" if page_num is None else f"Trang {page_num}"
        assert f"<td>Word Gốc (.docx)</td><td>{location}</td>" in response.text


def test_report_html_rejects_html_amplification_exceeding_output_cap_413(
    client: TestClient,
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
) -> None:
    compare_resp = client.post(
        "/api/compare",
        files=_pdf_files(sample_contract_original_bytes, sample_contract_price_tampered_bytes),
        data={"ocr_mode": "off", "visual_scope": "none"},
    )
    assert compare_resp.status_code == 200
    payload = compare_resp.json()
    assert len(payload["changes"]) >= 1

    # Valid JSON well below 50 MiB, but '<' expands 4x to '&lt;' (> 50 MiB HTML).
    payload["changes"][0]["original_text"] = "<" * (14 * 1024 * 1024)
    payload["changes"][0]["tokens"] = []
    raw_json = json.dumps(payload).encode("utf-8")
    assert len(raw_json) < api_module.MAX_REPORT_BODY_BYTES

    resp = client.post(
        "/api/report/html",
        content=raw_json,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    _assert_security_headers(resp)
    body = resp.json()
    assert body["error_code"] == "REPORT_TOO_LARGE"
    assert isinstance(body["detail"], str) and body["detail"]
    assert "traceback" not in resp.text.lower()


_REAL_COMPARE = ComparisonService.compare_pdfs
_REAL_RENDER = ComparisonService.render_visual_page


def _assert_worker_memory_limit_active() -> None:
    """Assert the spawned PDF worker has a kernel-enforced memory limit active."""
    if sys.platform == "win32":
        job_handle = security_module._WORKER_JOB_HANDLE
        assert job_handle is not None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.IsProcessInJob.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int32),
        ]
        kernel32.IsProcessInJob.restype = ctypes.c_int32
        in_job = ctypes.c_int32(0)
        ok = kernel32.IsProcessInJob(
            kernel32.GetCurrentProcess(),
            ctypes.c_void_p(job_handle),
            ctypes.byref(in_job),
        )
        assert ok != 0 and in_job.value != 0
        return

    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    assert soft == hard and soft < resource.RLIM_INFINITY


def _assert_process_exited(pid: int) -> None:
    """Cross-platform check asserting that a worker PID is no longer running."""
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int32

    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, 0, pid)
    if not handle:
        return
    try:
        exit_code = ctypes.c_uint32(0)
        assert kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) != 0
        assert exit_code.value != still_active
    finally:
        kernel32.CloseHandle(handle)


def _compare_in_spawned_child(service: ComparisonService, **kwargs: Any) -> ComparisonReport:
    assert os.getppid() == service.parent_pid
    assert multiprocessing.get_start_method() == "spawn"
    _assert_worker_memory_limit_active()
    return _REAL_COMPARE(service, **kwargs)


def _render_in_spawned_child(service: ComparisonService, **kwargs: Any) -> VisualPageResult:
    assert os.getppid() == service.parent_pid
    assert multiprocessing.get_start_method() == "spawn"
    _assert_worker_memory_limit_active()
    return _REAL_RENDER(service, **kwargs)


def test_pdf_calls_use_spawned_processes(
    monkeypatch: pytest.MonkeyPatch, sample_contract_original_bytes: bytes,
) -> None:
    service = ComparisonService()
    service.parent_pid = os.getpid()
    monkeypatch.setattr(ComparisonService, "compare_pdfs", _compare_in_spawned_child)
    monkeypatch.setattr(ComparisonService, "render_visual_page", _render_in_spawned_child)

    with TestClient(create_app(service=service)) as test_client:
        files = _pdf_files(sample_contract_original_bytes, sample_contract_original_bytes)
        response = test_client.post(
            "/api/compare", files=files, data={"ocr_mode": "off", "visual_scope": "none"},
        )
        assert response.status_code == 200
        assert response.json()["similarity"]["strict_exact_match"] is True
        response = test_client.post(
            "/api/visual-page", files=files, data={"page_original": "1", "page_modified": "1", "dpi": "72"},
        )
        assert response.status_code == 200
        assert response.json()["has_visual_diff"] is False
        assert not multiprocessing.active_children()


def _crash_pdf_worker(service: ComparisonService, **kwargs: Any) -> None:
    os._exit(7)


def _block_pdf_worker(service: ComparisonService, **kwargs: Any) -> None:
    with open(service.worker_marker, "w", encoding="ascii") as marker:
        marker.write(str(os.getpid()))
    time.sleep(30)


@pytest.mark.parametrize(
    ("method", "status", "code"),
    [(_crash_pdf_worker, 500, "PDF_WORKER_ERROR"), (_block_pdf_worker, 504, "PDF_TIMEOUT")],
)
def test_pdf_worker_failure_reaped_and_next_request_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sample_contract_original_bytes: bytes,
    method: Any, status: int, code: str,
) -> None:
    service = ComparisonService()
    marker = tmp_path / "worker-pid"
    service.worker_marker = str(marker)
    files = _pdf_files(sample_contract_original_bytes, sample_contract_original_bytes)
    form = {"ocr_mode": "off", "visual_scope": "none"}
    with TestClient(create_app(service=service)) as test_client:
        with monkeypatch.context() as patch:
            patch.setattr(ComparisonService, "compare_pdfs", method)
            patch.setattr(api_module, "PDF_WORKER_TIMEOUT_SECONDS", 3)
            response = test_client.post("/api/compare", files=files, data=form)
        assert response.status_code == status
        assert response.json() == {
            "detail": "PDF processing failed." if status == 500 else "PDF processing timed out.",
            "error_code": code,
        }
        _assert_security_headers(response)
        if status == 504:
            worker_pid = int(marker.read_text(encoding="ascii"))
            _assert_process_exited(worker_pid)
        assert not multiprocessing.active_children()
        assert test_client.post("/api/compare", files=files, data=form).status_code == 200


def test_unexpected_500_has_security_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_health() -> None:
        raise RuntimeError("error at /private/path")

    monkeypatch.setattr(api_module, "check_tesseract_availability", fail_health)
    with TestClient(create_app(), raise_server_exceptions=False) as test_client:
        response = test_client.get("/api/health")
    assert response.status_code == 500
    assert "/private/path" not in response.text
    _assert_security_headers(response)


def _post_asgi(
    test_app: Any, headers: list[tuple[bytes, bytes]], messages: list[dict[str, Any]],
) -> tuple[int, dict[str, str], int]:
    received = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal received
        assert received < len(messages), "Request read beyond the expected rejection point"
        message = messages[received]
        received += 1
        return message

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(test_app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/api/compare",
        "root_path": "", "query_string": b"", "headers": headers,
    }, receive, send))
    assert sent[0]["type"] == "http.response.start"
    return sent[0]["status"], json.loads(sent[-1]["body"]), received


def _forbid_spooling(*args: Any, **kwargs: Any) -> Any:
    pytest.fail("Starlette attempted to spool a PDF upload")


@pytest.mark.parametrize("length_mode", ["declared", "chunked", "underreported"])
def test_body_limit_precedes_multipart_parser(
    monkeypatch: pytest.MonkeyPatch, length_mode: str,
) -> None:
    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", _forbid_spooling)
    max_upload = 1024
    limit = 2 * max_upload + MAX_MULTIPART_OVERHEAD
    headers = [(b"host", b"testserver"), (b"content-type", b"multipart/form-data; boundary=test")]
    messages = [
        {"type": "http.request", "body": b"--test\r\n", "more_body": True},
        {"type": "http.request", "body": b"\x00" * limit, "more_body": True},
    ]
    if length_mode == "declared":
        headers.append((b"content-length", str(limit + 1).encode("ascii")))
        messages = []
    elif length_mode == "underreported":
        headers.append((b"content-length", b"42"))
    status, body, received = _post_asgi(create_app(max_upload_bytes=max_upload), headers, messages)
    assert (status, body["error_code"], received) == (413, "FILE_TOO_LARGE", len(messages))


def test_pdf_larger_than_spool_threshold_stays_in_memory(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, sample_contract_original_bytes: bytes,
) -> None:
    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", _forbid_spooling)
    with pymupdf.open(stream=sample_contract_original_bytes) as document:
        document.embfile_add("attachment.bin", random.Random(0).randbytes(1024 * 1024))
        pdf = document.tobytes()
    assert len(pdf) > 1024 * 1024
    response = client.post(
        "/api/compare", files=_pdf_files(pdf, pdf), data={"ocr_mode": "off", "visual_scope": "none"},
    )
    assert response.status_code == 200
    assert response.json()["similarity"]["strict_exact_match"] is True


@pytest.mark.parametrize(("headers", "status", "code"), [
    ([(b"host", b"localhost.invalid")], 400, "INVALID_HOST"),
    ([(b"host", b"localhost"), (b"host", b"testserver")], 400, "INVALID_HOST"),
    ([(b"host", b"testserver"), (b"origin", b"http://localhost")], 403, "INVALID_ORIGIN"),
    ([(b"host", b"testserver"), (b"origin", b"http://testserver:3000")], 403, "INVALID_ORIGIN"),
    ([(b"host", b"testserver"), (b"origin", b"null")], 403, "INVALID_ORIGIN"),
    ([(b"host", b"testserver"), (b"sec-fetch-site", b"cross-site")], 403, "INVALID_ORIGIN"),
])
def test_invalid_host_or_origin_is_rejected_before_body(
    headers: list[tuple[bytes, bytes]], status: int, code: str,
) -> None:
    actual, body, received = _post_asgi(create_app(), headers, [])
    assert (actual, body["error_code"], received) == (status, code, 0)


@pytest.mark.parametrize("origin", ["http://localhost", "http://127.0.0.1:8765", "http://[::1]:8765"])
def test_loopback_same_origin_post_reaches_body_validation(origin: str) -> None:
    with TestClient(create_app(), base_url=origin) as test_client:
        response = test_client.post("/api/report/html", headers={"Origin": origin}, json={})
    assert response.status_code == 422
    _assert_security_headers(response)


def test_report_json_item_limit_and_fixed_validation_response(client: TestClient) -> None:
    response = client.post("/api/report/html", json={"unknown": [0] * 250_001})
    assert response.status_code == 413
    assert response.json()["error_code"] == "FILE_TOO_LARGE"
    _assert_security_headers(response)

    invalid = client.post("/api/report/html", json={"verdict": "invalid" * 10_000})
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid report JSON.", "error_code": "VALIDATION_ERROR"}


def test_slow_uploads_time_out_without_holding_pdf_worker_slots(
    monkeypatch: pytest.MonkeyPatch, sample_contract_original_bytes: bytes,
) -> None:
    monkeypatch.setattr(api_module, "BODY_TIMEOUT_SECONDS", 0.5)

    async def exercise() -> None:
        test_app = create_app()
        transport = httpx.ASGITransport(app=test_app)
        worker_count = api_module.MAX_PDF_WORKERS
        ready = [asyncio.Event() for _ in range(worker_count)]
        uploads_blocked = asyncio.Event()

        async def slow_body(started: asyncio.Event):
            started.set()
            yield b"--test\r\n"
            await uploads_blocked.wait()

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            slow = [
                asyncio.create_task(client.post(
                    "/api/compare", content=slow_body(started),
                    headers={"Content-Type": "multipart/form-data; boundary=test"},
                ))
                for started in ready
            ]
            try:
                await asyncio.wait_for(asyncio.gather(*(started.wait() for started in ready)), 2.0)
                data = sample_contract_original_bytes
                fast = await client.post(
                    "/api/compare", files=_pdf_files(data, data),
                    data={"ocr_mode": "off", "visual_scope": "none"},
                )
                assert fast.status_code == 200
            finally:
                replies = await asyncio.gather(*slow)
            for response in replies:
                assert response.status_code == 408
                assert response.json()["error_code"] == "BODY_TIMEOUT"
                _assert_security_headers(response)

    asyncio.run(exercise())


# ---------------------------------------------------------------------------
# Frozen Bundle Static Dir Resolution & Dynamic Loopback Port Allowlist
# ---------------------------------------------------------------------------


def test_resolve_static_dir_source_tree_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    expected = Path(api_module.__file__).resolve().parent / "static"
    assert resolve_static_dir() == expected
    assert STATIC_DIR == expected


def test_resolve_static_dir_frozen_priority_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    meipass_dir = root / "_internal"
    exe_dir = root / "bundle"
    exe_dir.mkdir(parents=True)
    fake_exe = exe_dir / "DoubleCheckPDF.exe"
    fake_exe.write_bytes(b"")

    meipass_pkg_static = meipass_dir / "pdf_checker" / "static"
    meipass_root_static = meipass_dir / "static"
    exe_pkg_static = exe_dir / "pdf_checker" / "static"
    exe_root_static = exe_dir / "static"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    # 1. No frozen static directories exist -> falls back to source-tree static dir.
    source_static = Path(api_module.__file__).resolve().parent / "static"
    assert resolve_static_dir() == source_static

    # 2. exe_dir/static takes precedence over source-tree fallback.
    exe_root_static.mkdir(parents=True)
    (exe_root_static / "index.html").write_text("<html>exe-root</html>", encoding="utf-8")
    assert resolve_static_dir() == exe_root_static

    # 3. exe_dir/pdf_checker/static takes precedence over exe_dir/static.
    exe_pkg_static.mkdir(parents=True)
    (exe_pkg_static / "index.html").write_text("<html>exe-pkg</html>", encoding="utf-8")
    assert resolve_static_dir() == exe_pkg_static

    # 4. _MEIPASS/static takes precedence over exe_dir paths.
    meipass_root_static.mkdir(parents=True)
    (meipass_root_static / "index.html").write_text("<html>meipass-root</html>", encoding="utf-8")
    assert resolve_static_dir() == meipass_root_static

    # 5. _MEIPASS/pdf_checker/static has highest priority and serves via FastAPI.
    meipass_pkg_static.mkdir(parents=True)
    (meipass_pkg_static / "index.html").write_text("<html>meipass-pkg</html>", encoding="utf-8")
    (meipass_pkg_static / "app.js").write_text("// frozen bundle\n", encoding="utf-8")
    resolved = resolve_static_dir()
    assert resolved == meipass_pkg_static

    with TestClient(create_app(static_dir=resolved)) as test_client:
        index_resp = test_client.get("/")
        assert index_resp.status_code == 200
        assert "meipass-pkg" in index_resp.text
        _assert_security_headers(index_resp)

        asset_resp = test_client.get("/static/app.js")
        assert asset_resp.status_code == 200
        assert "frozen bundle" in asset_resp.text
        _assert_security_headers(asset_resp)


def test_resolve_static_dir_frozen_without_meipass_uses_exe_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    exe_dir = (tmp_path / "portable").resolve()
    exe_dir.mkdir(parents=True)
    fake_exe = exe_dir / "DoubleCheckPDF.exe"
    fake_exe.write_bytes(b"")
    exe_static = exe_dir / "pdf_checker" / "static"
    exe_static.mkdir(parents=True)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    assert resolve_static_dir() == exe_static


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:49152",
        "http://localhost:51234",
        "http://[::1]:51234",
    ],
)
def test_dynamic_non_8000_loopback_ports_allow_health_compare_and_report(
    origin: str,
    sample_contract_original_bytes: bytes,
    sample_contract_identical_bytes: bytes,
) -> None:
    with TestClient(create_app(), base_url=origin) as test_client:
        health_resp = test_client.get("/api/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"
        _assert_security_headers(health_resp)

        compare_resp = test_client.post(
            "/api/compare",
            headers={"Origin": origin},
            files=_pdf_files(sample_contract_original_bytes, sample_contract_identical_bytes),
            data={"ocr_mode": "off", "visual_scope": "none"},
        )
        assert compare_resp.status_code == 200
        _assert_security_headers(compare_resp)
        report_payload = compare_resp.json()
        report = ComparisonReport.model_validate(report_payload)
        assert report.similarity.strict_exact_match is True

        report_resp = test_client.post(
            "/api/report/html",
            headers={"Origin": origin},
            json=report_payload,
        )
        assert report_resp.status_code == 200
        assert report_resp.headers["content-type"].startswith("text/html")
        _assert_security_headers(report_resp)


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ([(b"host", b"127.0.0.1:0")], 400, "INVALID_HOST"),
        ([(b"host", b"127.0.0.1:65536")], 400, "INVALID_HOST"),
        (
            [(b"host", b"127.0.0.1:49152"), (b"origin", b"http://127.0.0.1:8000")],
            403,
            "INVALID_ORIGIN",
        ),
        (
            [(b"host", b"localhost:51234"), (b"origin", b"http://127.0.0.1:51234")],
            403,
            "INVALID_ORIGIN",
        ),
    ],
)
def test_dynamic_port_host_and_origin_mismatches_rejected(
    headers: list[tuple[bytes, bytes]], status: int, code: str,
) -> None:
    actual, body, received = _post_asgi(create_app(), headers, [])
    assert (actual, body["error_code"], received) == (status, code, 0)


# ---------------------------------------------------------------------------
# Word (.docx) vs PDF — Hybrid 2-Tier REST API Tests
# ---------------------------------------------------------------------------


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"


def _build_test_docx(
    paragraphs: list[str],
    *,
    extra_body_xml: str = "",
    extra_parts: dict[str, str | bytes] | None = None,
    raw_document_xml: str | None = None,
) -> bytes:
    import io
    import zipfile
    from xml.sax.saxutils import escape as xml_escape

    content_types = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Types xmlns="{_CT_NS}">'
        f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/word/document.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        f"</Types>"
    )
    root_rels = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{_REL_NS}">'
        f'<Relationship Id="rId1" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        f'Target="word/document.xml"/>'
        f"</Relationships>"
    )
    body = "".join(f"<w:p><w:r><w:t>{xml_escape(p)}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = raw_document_xml or (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">'
        f"<w:body>{body}{extra_body_xml}</w:body>"
        f"</w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", doc_xml)
        if extra_parts:
            for member_name, payload in extra_parts.items():
                zf.writestr(member_name, payload)
    return buf.getvalue()


def _docx_and_pdf_files(
    orig_bytes: bytes,
    mod_bytes: bytes,
    orig_name: str = "hop_dong_goc.docx",
    mod_name: str = "hop_dong_tra_ve.pdf",
) -> dict[str, tuple[str, bytes, str]]:
    return {
        "original_file": (orig_name, orig_bytes, _DOCX_MIME),
        "modified_file": (mod_name, mod_bytes, "application/pdf"),
    }


def test_health_reports_docx_converter_without_spawning_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess as stdlib_subprocess

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("detect_docx_converter() in GET /api/health must not spawn subprocesses")

    # 1. Verify the real detect_docx_converter() path in /api/health never spawns Word/LibreOffice.
    monkeypatch.setattr(api_module, "check_tesseract_availability", lambda: (False, []))
    monkeypatch.setattr(stdlib_subprocess, "Popen", _forbid_spawn)
    monkeypatch.setattr(stdlib_subprocess, "run", _forbid_spawn)

    with TestClient(create_app()) as test_client:
        resp_real = test_client.get("/api/health")
    assert resp_real.status_code == 200
    _assert_security_headers(resp_real)
    real_body = resp_real.json()
    assert isinstance(real_body["docx_converter_available"], bool)
    assert real_body["docx_converter_engine"] in (None, "ms_word", "libreoffice")

    # 2. Verify explicit available (ms_word) and unavailable payloads.
    monkeypatch.setattr(
        api_module,
        "detect_docx_converter",
        lambda: DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        ),
    )
    with TestClient(create_app()) as test_client:
        resp = test_client.get("/api/health")
    assert resp.status_code == 200
    _assert_security_headers(resp)
    body = resp.json()
    assert body["docx_converter_available"] is True
    assert body["docx_converter_engine"] == "ms_word"

    monkeypatch.setattr(
        api_module,
        "detect_docx_converter",
        lambda: DocxConverterInfo(available=False, engine=None, executable_path=None),
    )
    with TestClient(create_app()) as test_client:
        resp_none = test_client.get("/api/health")
    assert resp_none.status_code == 200
    body_none = resp_none.json()
    assert body_none["docx_converter_available"] is False
    assert body_none["docx_converter_engine"] is None


def test_compare_docx_tier1_hybrid_runs_converter_outside_worker_and_safe_exact_match(
    monkeypatch: pytest.MonkeyPatch,
    make_digital_pdf: Any,
) -> None:
    lines = [
        "HỢP ĐỒNG CUNG CẤP DỊCH VỤ SỐ 01/2026",
        "Tổng giá trị hợp đồng là 500.000.000 VNĐ.",
    ]
    docx_bytes = _build_test_docx(lines)
    pdf_bytes = make_digital_pdf(["\n".join(lines)])

    parent_pid = os.getpid()
    converter_pids: list[int] = []

    def fake_convert(data: bytes, **kwargs: Any) -> DocxConversionResult:
        converter_pids.append(os.getpid())
        assert kwargs.get("skip_preflight") is True
        assert kwargs.get("cancel_event") is not None
        return DocxConversionResult(
            success=True,
            engine="libreoffice",
            pdf_bytes=pdf_bytes,
        )

    monkeypatch.setattr(api_module, "convert_docx_to_pdf", fake_convert)

    with TestClient(create_app()) as test_client:
        resp = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, pdf_bytes),
            data={
                "ocr_mode": "off",
                "ocr_lang": "vie+eng",
                "visual_scope": "changed_only",
                "visual_dpi": "96",
                "docx_mode": "auto",
            },
        )
    assert resp.status_code == 200, resp.text
    _assert_security_headers(resp)
    # Converter MUST run in parent process (outside 1 GiB PdfWorker RLIMIT_AS).
    assert converter_pids == [parent_pid]

    report = ComparisonReport.model_validate(resp.json())
    assert report.verdict.value == "SAFE_EXACT_MATCH"
    assert report.metadata.comparison_mode == "docx_via_pdf"
    assert report.metadata.original_format == "docx"
    assert report.metadata.modified_format == "pdf"
    assert report.metadata.docx_mode.value == "auto"
    assert report.metadata.docx_converter_engine == "libreoffice"
    assert report.metadata.checks.visual_diff_applicable is True
    assert report.metadata.checks.visual_status == "completed"


def test_compare_docx_tier2_text_only_and_auto_fallback(
    monkeypatch: pytest.MonkeyPatch,
    make_digital_pdf: Any,
) -> None:
    lines = [
        "HỢP ĐỒNG DỊCH VỤ PHẦN MỀM",
        "Tổng giá trị hợp đồng là 500.000.000 VNĐ.",
    ]
    docx_bytes = _build_test_docx(lines)
    matching_pdf = make_digital_pdf(["\n".join(lines)])
    tampered_pdf = make_digital_pdf(["\n".join([lines[0], "Tổng giá trị hợp đồng là 750.000.000 VNĐ."])])

    convert_calls: list[int] = []

    def fail_if_called(*args: Any, **kwargs: Any) -> DocxConversionResult:
        convert_calls.append(1)
        return DocxConversionResult(
            success=False,
            engine=None,
            warning="Không tìm thấy Word/LibreOffice; tự động lùi về văn bản thuần.",
            error_code="DOCX_CONVERTER_UNAVAILABLE",
        )

    monkeypatch.setattr(api_module, "convert_docx_to_pdf", fail_if_called)

    with TestClient(create_app()) as test_client:
        # 1. Explicit docx_mode=text_only never invokes converter
        resp_text = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, matching_pdf),
            data={
                "ocr_mode": "off",
                "visual_scope": "changed_only",
                "visual_dpi": "72",
                "docx_mode": "text_only",
            },
        )
        assert resp_text.status_code == 200, resp_text.text
        _assert_security_headers(resp_text)
        assert convert_calls == []

        report_text = ComparisonReport.model_validate(resp_text.json())
        assert report_text.verdict.value == "REVIEW_REQUIRED"
        assert report_text.metadata.comparison_mode == "docx_vs_pdf"
        assert report_text.metadata.docx_mode.value == "text_only"
        assert report_text.metadata.docx_converter_engine is None
        assert report_text.metadata.original_page_count == 0
        assert report_text.metadata.page_count_diff == 0
        assert report_text.metadata.checks.visual_diff_applicable is False
        assert report_text.metadata.checks.visual_status == "skipped_docx_source"
        assert len(report_text.visual_pages) == 1
        assert report_text.visual_pages[0].original_png_b64 is None
        assert report_text.visual_pages[0].diff_png_b64 is None
        assert report_text.visual_pages[0].modified_png_b64 is not None
        assert base64.b64decode(report_text.visual_pages[0].modified_png_b64).startswith(b"\x89PNG\r\n\x1a\n")

        # 2. docx_mode=auto gracefully falls back to Tier 2 when converter unavailable
        resp_fb = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, tampered_pdf),
            data={
                "ocr_mode": "off",
                "visual_scope": "none",
                "docx_mode": "auto",
            },
        )
        assert resp_fb.status_code == 200, resp_fb.text
        assert len(convert_calls) == 1
        report_fb = ComparisonReport.model_validate(resp_fb.json())
        assert report_fb.verdict.value == "HIGH_RISK_ALERT"
        assert report_fb.metadata.comparison_mode == "docx_vs_pdf"
        assert report_fb.risk_summary.critical >= 1
        assert any("lùi về văn bản thuần" in w for w in report_fb.metadata.warnings)

        # 3. Invalid docx_mode -> 422 VALIDATION_ERROR
        resp_invalid = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, matching_pdf),
            data={"docx_mode": "invalid_docx_mode"},
        )
        assert resp_invalid.status_code == 422
        assert resp_invalid.json()["error_code"] == "VALIDATION_ERROR"


def test_compare_docx_security_and_error_status_codes(
    monkeypatch: pytest.MonkeyPatch,
    sample_contract_original_bytes: bytes,
) -> None:
    def _forbid_convert(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Converter must never be called for rejected DOCX payloads")

    monkeypatch.setattr(api_module, "convert_docx_to_pdf", _forbid_convert)

    valid_docx = _build_test_docx(["Hợp đồng thử nghiệm."])
    legacy_doc = OLE2_MAGIC + b"\x00" * 32 + "WordDocument".encode("utf-16-le") + b"\x00" * 32
    encrypted_docx = OLE2_MAGIC + b"\x00" * 32 + "EncryptedPackage".encode("utf-16-le") + b"\x00" * 32
    macro_docx = _build_test_docx(["Macro doc"], extra_parts={"word/vbaProject.bin": b"VBA_STUB"})
    xxe_docx = _build_test_docx(
        [],
        raw_document_xml=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            f'<w:document xmlns:w="{_W_NS}"><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>'
        ),
    )
    # ZIP bomb: single highly compressible member exceeding 100:1 compression ratio (>64 KiB)
    zip_bomb_docx = _build_test_docx(["Normal"], extra_parts={"word/padding.xml": b"A" * (2 * 1024 * 1024)})

    with TestClient(create_app()) as test_client:
        # 1. Legacy .doc -> 400 UNSUPPORTED_DOC_FORMAT
        r_doc = test_client.post(
            "/api/compare",
            files={
                "original_file": ("legacy.doc", legacy_doc, "application/msword"),
                "modified_file": ("mod.pdf", sample_contract_original_bytes, "application/pdf"),
            },
        )
        assert r_doc.status_code == 400
        _assert_security_headers(r_doc)
        assert r_doc.json()["error_code"] == "UNSUPPORTED_DOC_FORMAT"

        # 2. Macro .docm / vbaProject.bin -> 422 MACRO_ENABLED_DOCX
        r_docm = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(macro_docx, sample_contract_original_bytes, orig_name="evil.docm"),
        )
        assert r_docm.status_code == 422
        _assert_security_headers(r_docm)
        assert r_docm.json()["error_code"] == "MACRO_ENABLED_DOCX"

        r_vba = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(macro_docx, sample_contract_original_bytes, orig_name="disguised.docx"),
        )
        assert r_vba.status_code == 422
        assert r_vba.json()["error_code"] == "MACRO_ENABLED_DOCX"

        # 3. Encrypted OLE2 .docx -> 422 ENCRYPTED_DOCX
        r_enc = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(encrypted_docx, sample_contract_original_bytes, orig_name="locked.docx"),
        )
        assert r_enc.status_code == 422
        _assert_security_headers(r_enc)
        assert r_enc.json()["error_code"] == "ENCRYPTED_DOCX"

        # 4. Invalid magic with .docx extension -> 400 INVALID_DOCX_MAGIC
        r_magic = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(b"not a zip file", sample_contract_original_bytes, orig_name="fake.docx"),
        )
        assert r_magic.status_code == 400
        assert r_magic.json()["error_code"] == "INVALID_DOCX_MAGIC"

        # 5. XXE inside Phase 1 PdfWorker -> 400 CORRUPT_DOCX (never reaches converter)
        r_xxe = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(xxe_docx, sample_contract_original_bytes, orig_name="xxe.docx"),
        )
        assert r_xxe.status_code == 400
        assert r_xxe.json()["error_code"] == "CORRUPT_DOCX"

        # 6. ZIP bomb inside Phase 1 PdfWorker -> 413 DOCX_RESOURCE_LIMIT (never reaches converter)
        r_bomb = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(zip_bomb_docx, sample_contract_original_bytes, orig_name="bomb.docx"),
        )
        assert r_bomb.status_code == 413
        assert r_bomb.json()["error_code"] == "DOCX_RESOURCE_LIMIT"

        # 7. .docx or .doc sent to modified_file -> 400 MODIFIED_MUST_BE_PDF
        r_mod_docx = test_client.post(
            "/api/compare",
            files={
                "original_file": ("orig.pdf", sample_contract_original_bytes, "application/pdf"),
                "modified_file": ("wrong_side.docx", valid_docx, _DOCX_MIME),
            },
        )
        assert r_mod_docx.status_code == 400
        _assert_security_headers(r_mod_docx)
        assert r_mod_docx.json()["error_code"] == "MODIFIED_MUST_BE_PDF"

        r_mod_doc = test_client.post(
            "/api/compare",
            files={
                "original_file": ("orig.pdf", sample_contract_original_bytes, "application/pdf"),
                "modified_file": ("wrong_side.doc", legacy_doc, "application/msword"),
            },
        )
        assert r_mod_doc.status_code == 400
        assert r_mod_doc.json()["error_code"] == "MODIFIED_MUST_BE_PDF"


def test_compare_docx_phase2_disconnect_cancels_converter(
    monkeypatch: pytest.MonkeyPatch,
    sample_contract_original_bytes: bytes,
) -> None:
    import threading

    started = threading.Event()
    cancelled = threading.Event()

    def slow_convert(data: bytes, **kwargs: Any) -> DocxConversionResult:
        cancel_event = kwargs["cancel_event"]
        started.set()
        if cancel_event.wait(timeout=5.0):
            cancelled.set()
        return DocxConversionResult(success=False, engine="libreoffice", error_code="DOCX_CONVERSION_CANCELLED")

    monkeypatch.setattr(api_module, "convert_docx_to_pdf", slow_convert)

    docx_bytes = _build_test_docx(["Cancel test."])
    boundary = b"----testboundary123"
    body = (
        b"--" + boundary + b'\r\nContent-Disposition: form-data; name="original_file"; filename="a.docx"\r\n'
        b"Content-Type: " + _DOCX_MIME.encode("ascii") + b"\r\n\r\n" + docx_bytes + b"\r\n"
        b"--" + boundary + b'\r\nContent-Disposition: form-data; name="modified_file"; filename="b.pdf"\r\n'
        b"Content-Type: application/pdf\r\n\r\n" + sample_contract_original_bytes + b"\r\n"
        b"--" + boundary + b'\r\nContent-Disposition: form-data; name="ocr_mode"\r\n\r\noff\r\n'
        b"--" + boundary + b"--\r\n"
    )

    test_app = create_app()

    async def exercise() -> None:
        sent_body = False
        sent_messages: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            # Wait until converter starts, then simulate client disconnect.
            while not started.is_set():
                await asyncio.sleep(0.02)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent_messages.append(message)

        await test_app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/compare",
                "root_path": "",
                "query_string": b"",
                "headers": [
                    (b"host", b"testserver"),
                    (b"content-type", b"multipart/form-data; boundary=" + boundary),
                ],
            },
            receive,
            send,
        )

    asyncio.run(exercise())
    assert started.is_set()
    assert cancelled.is_set()
    # Slots must be released cleanly after disconnect so a subsequent request works.
    assert test_app.state.pdf_slots.acquire(blocking=False)
    test_app.state.pdf_slots.release()


def test_visual_page_docx_preview_only_and_tier1_conversion(
    monkeypatch: pytest.MonkeyPatch,
    sample_contract_original_bytes: bytes,
    sample_contract_stamped_bytes: bytes,
) -> None:
    docx_bytes = _build_test_docx(["Hợp đồng dịch vụ."])

    # 1. preview_only=true with docx original (no page_original) -> clean PDF preview, no converter called
    def _forbid_convert(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Converter must not run in preview_only mode")

    monkeypatch.setattr(api_module, "convert_docx_to_pdf", _forbid_convert)

    with TestClient(create_app()) as test_client:
        resp_prev = test_client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_bytes, sample_contract_stamped_bytes),
            data={"page_modified": "2", "dpi": "96", "preview_only": "true"},
        )
        assert resp_prev.status_code == 200, resp_prev.text
        _assert_security_headers(resp_prev)
        vp = VisualPageResult.model_validate(resp_prev.json())
        assert vp.page_original is None
        assert vp.page_modified == 2
        assert vp.has_visual_diff is False
        assert vp.original_png_b64 is None
        assert vp.diff_png_b64 is None
        assert vp.modified_png_b64 is not None
        assert base64.b64decode(vp.modified_png_b64).startswith(b"\x89PNG\r\n\x1a\n")

        # 2. preview_only=true with only modified_file uploaded (original_file omitted)
        resp_mod_only = test_client.post(
            "/api/visual-page",
            files={"modified_file": ("signed.pdf", sample_contract_stamped_bytes, "application/pdf")},
            data={"page_modified": "1", "dpi": "72", "preview_only": "true"},
        )
        assert resp_mod_only.status_code == 200
        vp_only = VisualPageResult.model_validate(resp_mod_only.json())
        assert vp_only.page_modified == 1
        assert vp_only.original_png_b64 is None
        assert vp_only.modified_png_b64 is not None

        # 3. preview_only=true + page_original on docx -> 400 VISUAL_DIFF_UNSUPPORTED_FOR_DOCX
        resp_prev_orig = test_client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_bytes, sample_contract_stamped_bytes),
            data={"page_original": "1", "page_modified": "1", "preview_only": "true"},
        )
        assert resp_prev_orig.status_code == 400
        assert resp_prev_orig.json()["error_code"] == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"

        # 4. preview_only=true + page_original on PDF -> 400 INVALID_PAGE_NUMBER
        resp_pdf_prev_orig = test_client.post(
            "/api/visual-page",
            files=_pdf_files(sample_contract_original_bytes, sample_contract_stamped_bytes),
            data={"page_original": "1", "page_modified": "1", "preview_only": "true"},
        )
        assert resp_pdf_prev_orig.status_code == 400
        assert resp_pdf_prev_orig.json()["error_code"] == "INVALID_PAGE_NUMBER"

        # 5. modified_file=.docx -> 400 MODIFIED_MUST_BE_PDF
        resp_mod_docx = test_client.post(
            "/api/visual-page",
            files={
                "original_file": ("orig.pdf", sample_contract_original_bytes, "application/pdf"),
                "modified_file": ("bad.docx", docx_bytes, _DOCX_MIME),
            },
            data={"page_original": "1", "page_modified": "1"},
        )
        assert resp_mod_docx.status_code == 400
        assert resp_mod_docx.json()["error_code"] == "MODIFIED_MUST_BE_PDF"

    # 6. page_original specified on docx when converter unavailable -> 400 VISUAL_DIFF_UNSUPPORTED_FOR_DOCX
    monkeypatch.setattr(
        api_module,
        "convert_docx_to_pdf",
        lambda *a, **kw: DocxConversionResult(success=False, engine=None, warning="No converter."),
    )
    with TestClient(create_app()) as test_client:
        resp_unavail = test_client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_bytes, sample_contract_stamped_bytes),
            data={"page_original": "1", "page_modified": "1", "dpi": "96"},
        )
        assert resp_unavail.status_code == 400
        assert resp_unavail.json()["error_code"] == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"

    # 7. page_original specified on docx when converter succeeds -> 200 full 3-pane visual diff
    monkeypatch.setattr(
        api_module,
        "convert_docx_to_pdf",
        lambda *a, **kw: DocxConversionResult(
            success=True,
            engine="libreoffice",
            pdf_bytes=sample_contract_original_bytes,
        ),
    )
    with TestClient(create_app()) as test_client:
        resp_tier1 = test_client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(docx_bytes, sample_contract_stamped_bytes),
            data={"page_original": "2", "page_modified": "2", "dpi": "96"},
        )
        assert resp_tier1.status_code == 200, resp_tier1.text
        vp_tier1 = VisualPageResult.model_validate(resp_tier1.json())
        assert vp_tier1.page_original == 2
        assert vp_tier1.page_modified == 2
        assert vp_tier1.has_visual_diff is True
        assert vp_tier1.original_png_b64 is not None
        assert vp_tier1.modified_png_b64 is not None
        assert vp_tier1.diff_png_b64 is not None


def test_report_html_download_filename_strips_docx_extension(
    make_digital_pdf: Any,
) -> None:
    docx_bytes = _build_test_docx(["Điều 1. Nội dung hợp đồng."])
    pdf_bytes = make_digital_pdf(["Điều 1. Nội dung hợp đồng."])

    with TestClient(create_app()) as test_client:
        compare_resp = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, pdf_bytes, orig_name="HopDong_2026.DOCX"),
            data={"ocr_mode": "off", "visual_scope": "none", "docx_mode": "text_only"},
        )
        assert compare_resp.status_code == 200
        html_resp = test_client.post("/api/report/html", json=compare_resp.json())

    assert html_resp.status_code == 200
    _assert_security_headers(html_resp)
    content_disp = html_resp.headers.get("content-disposition", "")
    assert content_disp == 'attachment; filename="pdf-diff-report-HopDong_2026.html"'
    assert ".docx" not in content_disp.lower()


def test_report_html_download_filename_vietnamese_nfd_and_rfc5987(
    make_digital_pdf: Any,
) -> None:
    docx_bytes = _build_test_docx(["Điều 1. Nội dung hợp đồng dịch vụ."])
    pdf_bytes = make_digital_pdf(["Điều 1. Nội dung hợp đồng dịch vụ."])
    nfc_name = "2. Hợp đồng dịch vụ tổ chức sự kiện và tham quan YEP Miền Bắc 2.docx"
    nfd_name = unicodedata.normalize("NFD", nfc_name)
    assert unicodedata.is_normalized("NFD", nfd_name)
    assert not unicodedata.is_normalized("NFC", nfd_name)

    with TestClient(create_app()) as test_client:
        compare_resp = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(docx_bytes, pdf_bytes, orig_name=nfd_name),
            data={"ocr_mode": "off", "visual_scope": "none", "docx_mode": "text_only"},
        )
        assert compare_resp.status_code == 200
        payload = compare_resp.json()
        # Explicitly keep NFD in JSON payload to test /api/report/html normalization directly.
        payload["metadata"]["original_filename"] = nfd_name
        html_resp = test_client.post("/api/report/html", json=payload)

        assert html_resp.status_code == 200
        _assert_security_headers(html_resp)
        content_disp = html_resp.headers.get("content-disposition", "")
        assert content_disp.isascii()
        assert "\r" not in content_disp and "\n" not in content_disp
        assert "Ho_p_o_ng" not in content_disp
        assert ".docx" not in content_disp.lower()
        assert (
            'attachment; filename="pdf-diff-report-2_Hop_dong_dich_vu_to_chuc_su_kien_va_tham_quan_YEP_Mien_Bac_2.html"; '
            "filename*=UTF-8''"
        ) in content_disp

        encoded_utf8 = content_disp.split("filename*=UTF-8''", 1)[1]
        decoded_utf8 = unquote(encoded_utf8, encoding="utf-8")
        assert unicodedata.is_normalized("NFC", decoded_utf8)
        assert (
            decoded_utf8
            == "pdf-diff-report-2. Hợp đồng dịch vụ tổ chức sự kiện và tham quan YEP Miền Bắc 2.html"
        )

        # Header injection, quotes, and RLO bidi control chars in Vietnamese filename must be neutralized.
        payload["metadata"]["original_filename"] = (
            'Điều khoản ĐẶC BIỆT "báo cáo"\r\nX-Injected: evil\u202e.docx'
        )
        inj_resp = test_client.post("/api/report/html", json=payload)
        assert inj_resp.status_code == 200
        inj_disp = inj_resp.headers.get("content-disposition", "")
        assert inj_disp.isascii()
        assert "\r" not in inj_disp and "\n" not in inj_disp
        assert "x-injected" not in {k.lower() for k in inj_resp.headers.keys()}
        assert 'filename="pdf-diff-report-Dieu_khoan_DAC_BIET_bao_cao_X-Injected_evil.html"' in inj_disp
        assert "; filename*=UTF-8''" in inj_disp
        decoded_inj = unquote(inj_disp.split("filename*=UTF-8''", 1)[1], encoding="utf-8")
        assert decoded_inj.startswith("pdf-diff-report-Điều khoản ĐẶC BIỆT")
        for forbidden in ('"', ";", ":", "\r", "\n", "\u202e", "/", "\\"):
            assert forbidden not in decoded_inj


def _build_unsafe_docx_payload(vector: str) -> bytes:
    """Build realistic OOXML payloads triggering Phase-1 unsafe-conversion security flags."""
    if vector == "attached_template":
        doc_rels = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{_REL_NS}">'
            f'<Relationship Id="rIdSettings" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" '
            f'Target="settings.xml"/>'
            f"</Relationships>"
        )
        settings_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:settings xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">'
            f'<w:attachedTemplate r:id="rIdTpl"/>'
            f"</w:settings>"
        )
        settings_rels = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{_REL_NS}">'
            f'<Relationship Id="rIdTpl" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate" '
            f'Target="file://attacker.invalid/share/evil.dotm" TargetMode="External"/>'
            f"</Relationships>"
        )
        return _build_test_docx(
            ["Hợp đồng kiểm tra bảo mật."],
            extra_parts={
                "word/_rels/document.xml.rels": doc_rels,
                "word/settings.xml": settings_xml,
                "word/_rels/settings.xml.rels": settings_rels,
            },
        )
    if vector == "ddeauto":
        dde_xml = (
            '<w:p>'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:instrText>DDEAUTO c:\\windows\\system32\\cmd.exe "/k calc"</w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            "</w:p>"
        )
        return _build_test_docx(["Hợp đồng kiểm tra bảo mật."], extra_body_xml=dde_xml)
    if vector == "altchunk":
        doc_rels = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{_REL_NS}">'
            f'<Relationship Id="rIdChunk" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/aFChunk" '
            f'Target="chunk.html"/>'
            f"</Relationships>"
        )
        return _build_test_docx(
            ["Hợp đồng kiểm tra bảo mật."],
            extra_body_xml='<w:altChunk r:id="rIdChunk"/>',
            extra_parts={
                "word/_rels/document.xml.rels": doc_rels,
                "word/chunk.html": "<html><body>Embedded HTML chunk</body></html>",
            },
        )
    raise ValueError(f"Unknown vector: {vector}")


@pytest.mark.parametrize(
    ("vector", "expected_keyword"),
    [
        ("attached_template", "attachedTemplate"),
        ("ddeauto", "DDEAUTO"),
        ("altchunk", "altChunk"),
    ],
)
def test_api_blocks_phase2_conversion_for_unsafe_docx_constructs(
    vector: str,
    expected_keyword: str,
    monkeypatch: pytest.MonkeyPatch,
    make_digital_pdf: Any,
) -> None:
    unsafe_docx = _build_unsafe_docx_payload(vector)
    pdf_bytes = make_digital_pdf(["Hợp đồng kiểm tra bảo mật."])

    def _forbid_convert(*args: Any, **kwargs: Any) -> Any:
        pytest.fail(f"convert_docx_to_pdf MUST NOT be called for unsafe DOCX vector '{vector}'")

    monkeypatch.setattr(api_module, "convert_docx_to_pdf", _forbid_convert)

    with TestClient(create_app()) as test_client:
        # 1. POST /api/compare with docx_mode=auto skips Phase 2 and falls back to Tier-2 docx_vs_pdf.
        resp_cmp = test_client.post(
            "/api/compare",
            files=_docx_and_pdf_files(unsafe_docx, pdf_bytes, orig_name=f"{vector}.docx"),
            data={
                "ocr_mode": "off",
                "visual_scope": "none",
                "docx_mode": "auto",
            },
        )
        assert resp_cmp.status_code == 200, resp_cmp.text
        _assert_security_headers(resp_cmp)
        report = ComparisonReport.model_validate(resp_cmp.json())
        assert report.metadata.comparison_mode == "docx_vs_pdf"
        assert report.metadata.docx_converter_engine is None
        assert report.verdict.value == "REVIEW_REQUIRED"
        assert any(
            "lý do bảo mật" in w and expected_keyword.lower() in w.lower()
            for w in report.metadata.warnings
        ), f"Expected security block warning for {vector}, got: {report.metadata.warnings}"

        # 2. POST /api/visual-page with preview_only=false rejects conversion with 400 VISUAL_DIFF_UNSUPPORTED_FOR_DOCX.
        resp_vis = test_client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(unsafe_docx, pdf_bytes, orig_name=f"{vector}.docx"),
            data={
                "page_original": "1",
                "page_modified": "1",
                "dpi": "96",
                "preview_only": "false",
            },
        )
        assert resp_vis.status_code == 400, resp_vis.text
        _assert_security_headers(resp_vis)
        body_vis = resp_vis.json()
        assert body_vis["error_code"] == "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"
        assert "preview_only=true" in body_vis["detail"]
        assert expected_keyword.lower() in body_vis["detail"].lower()

        # 3. POST /api/visual-page with preview_only=true still renders modified PDF safely without converter.
        resp_prev = test_client.post(
            "/api/visual-page",
            files=_docx_and_pdf_files(unsafe_docx, pdf_bytes, orig_name=f"{vector}.docx"),
            data={
                "page_modified": "1",
                "dpi": "72",
                "preview_only": "true",
            },
        )
        assert resp_prev.status_code == 200, resp_prev.text
        vp = VisualPageResult.model_validate(resp_prev.json())
        assert vp.page_original is None
        assert vp.page_modified == 1
        assert vp.modified_png_b64 is not None
