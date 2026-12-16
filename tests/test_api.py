"""Integration and security tests for the FastAPI local server (src/pdf_checker/api.py)."""

from __future__ import annotations

import asyncio
import base64
import json
import multiprocessing
import os
import random
import resource
import time
from pathlib import Path
from typing import Any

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
    app,
    create_app,
    read_upload_limited,
)
from pdf_checker.models import ComparisonReport, VisualPageResult
from pdf_checker.security import MAX_MULTIPART_OVERHEAD, PdfSecurityError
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


def _compare_in_spawned_child(service: ComparisonService, **kwargs: Any) -> ComparisonReport:
    assert os.getppid() == service.parent_pid
    assert multiprocessing.get_start_method() == "spawn"
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    assert soft == hard and soft < resource.RLIM_INFINITY
    return _REAL_COMPARE(service, **kwargs)


def _render_in_spawned_child(service: ComparisonService, **kwargs: Any) -> VisualPageResult:
    assert os.getppid() == service.parent_pid
    assert multiprocessing.get_start_method() == "spawn"
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    assert soft == hard and soft < resource.RLIM_INFINITY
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
            with pytest.raises(ProcessLookupError):
                os.kill(worker_pid, 0)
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
