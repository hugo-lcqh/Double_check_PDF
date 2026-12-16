"""Unit tests for pdf_checker.security validators and shared PDF fixture builders."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pymupdf
import pytest
from fastapi import UploadFile
from PIL import Image

from pdf_checker import security
from pdf_checker.security import (
    DEFAULT_FILENAME,
    ERROR_STATUS_CODES,
    MAX_DPI,
    MAX_FILENAME_LENGTH,
    MAX_RENDER_AXIS_PX,
    MIN_DPI,
    UPLOAD_CHUNK_SIZE,
    PdfSecurityError,
    clamp_render_dpi,
    compute_render_scale,
    load_max_file_size_bytes,
    load_max_pages,
    open_pdf_safely,
    read_upload_stream_limited,
    sanitize_filename,
    validate_ocr_lang,
    validate_page_number,
    validate_pdf_bytes,
)


class _CountingAsyncUpload:
    """Mock async upload stream that counts chunk reads to prove streaming early-abort."""

    def __init__(self, chunks: list[bytes], filename: str | None = "contract.pdf") -> None:
        self._chunks = list(chunks)
        self.filename = filename
        self.read_calls = 0
        self.requested_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        self.requested_sizes.append(size)
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def test_error_status_codes_and_exception_hierarchy() -> None:
    expected = {
        "EMPTY_FILE": 400,
        "FILE_TOO_LARGE": 413,
        "INVALID_PDF_MAGIC": 400,
        "CORRUPT_PDF": 400,
        "ENCRYPTED_PDF": 422,
        "TOO_MANY_PAGES": 413,
        "TEXT_LIMIT_EXCEEDED": 413,
        "PDF_RESOURCE_LIMIT": 413,
        "INVALID_OCR_LANG": 400,
        "INVALID_PAGE_NUMBER": 400,
    }
    assert ERROR_STATUS_CODES == expected

    for code, status in expected.items():
        err = PdfSecurityError(f"msg for {code}", error_code=code)
        assert isinstance(err, ValueError)
        assert err.error_code == code
        assert err.status_code == status
        assert str(err) == f"msg for {code}"

    override = PdfSecurityError("custom", error_code="CORRUPT_PDF", status_code=418)
    assert override.status_code == 418


def test_env_limit_loaders_clamp_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PDFCHECK_MAX_FILE_MB", raising=False)
    monkeypatch.delenv("PDFCHECK_MAX_PAGES", raising=False)
    assert load_max_file_size_bytes() == 50 * 1024 * 1024
    assert load_max_pages() == 200

    monkeypatch.setenv("PDFCHECK_MAX_FILE_MB", "0")
    monkeypatch.setenv("PDFCHECK_MAX_PAGES", "-10")
    assert load_max_file_size_bytes() == 1 * 1024 * 1024
    assert load_max_pages() == 1

    monkeypatch.setenv("PDFCHECK_MAX_FILE_MB", "999")
    monkeypatch.setenv("PDFCHECK_MAX_PAGES", "9999")
    assert load_max_file_size_bytes() == 200 * 1024 * 1024
    assert load_max_pages() == 500

    monkeypatch.setenv("PDFCHECK_MAX_FILE_MB", "not-a-number")
    monkeypatch.setenv("PDFCHECK_MAX_PAGES", "abc")
    assert load_max_file_size_bytes() == 50 * 1024 * 1024
    assert load_max_pages() == 200


def test_validate_pdf_bytes_accepts_valid_pdf(sample_contract_original_bytes: bytes) -> None:
    result = validate_pdf_bytes(sample_contract_original_bytes, filename="hop_dong.pdf")
    assert result == sample_contract_original_bytes
    assert result.startswith(b"%PDF-")

    # Also accepts bytearray input and normalizes to bytes
    as_bytes = validate_pdf_bytes(bytearray(sample_contract_original_bytes))
    assert isinstance(as_bytes, bytes)


def test_validate_pdf_bytes_rejects_empty_oversized_and_invalid_magic(
    sample_contract_original_bytes: bytes,
    sample_non_pdf_bytes: bytes,
) -> None:
    with pytest.raises(PdfSecurityError) as exc_empty:
        validate_pdf_bytes(b"", filename="empty.pdf")
    assert exc_empty.value.error_code == "EMPTY_FILE"
    assert exc_empty.value.status_code == 400

    with pytest.raises(PdfSecurityError) as exc_large:
        validate_pdf_bytes(sample_contract_original_bytes, max_bytes=128)
    assert exc_large.value.error_code == "FILE_TOO_LARGE"
    assert exc_large.value.status_code == 413

    spoofed_payloads = [
        sample_non_pdf_bytes,
        b"PK\x03\x04zip-archive-spoof",
        b"\x89PNG\r\n\x1a\nfake-png",
        b" %PDF-1.7\nleading-space-polyglot",
        b"<html>%PDF-1.7</html>",
    ]
    for payload in spoofed_payloads:
        with pytest.raises(PdfSecurityError) as exc_magic:
            validate_pdf_bytes(payload, filename="spoof.pdf")
        assert exc_magic.value.error_code == "INVALID_PDF_MAGIC"
        assert exc_magic.value.status_code == 400

    with pytest.raises(PdfSecurityError) as exc_type:
        validate_pdf_bytes("not-bytes")  # type: ignore[arg-type]
    assert exc_type.value.error_code == "CORRUPT_PDF"


def test_read_upload_stream_limited_reads_chunks_and_aborts_early() -> None:
    # 1. Valid multi-chunk stream
    chunk1 = b"%PDF-1.7\n" + (b"a" * 100)
    chunk2 = b"b" * 100
    valid_upload = _CountingAsyncUpload([chunk1, chunk2], filename="valid.pdf")
    data = asyncio.run(read_upload_stream_limited(valid_upload, max_bytes=500))
    assert data == chunk1 + chunk2
    assert all(sz == UPLOAD_CHUNK_SIZE for sz in valid_upload.requested_sizes)

    # 2. Oversized stream aborts immediately on chunk 2 without reading chunks 3..10
    huge_chunks = [b"x" * UPLOAD_CHUNK_SIZE for _ in range(10)]
    oversized_upload = _CountingAsyncUpload(huge_chunks, filename="bomb.pdf")
    with pytest.raises(PdfSecurityError) as exc_large:
        asyncio.run(read_upload_stream_limited(oversized_upload, max_bytes=UPLOAD_CHUNK_SIZE + 10))
    assert exc_large.value.error_code == "FILE_TOO_LARGE"
    assert exc_large.value.status_code == 413
    assert oversized_upload.read_calls == 2

    # 3. Empty stream rejected with EMPTY_FILE
    empty_upload = _CountingAsyncUpload([], filename="empty.pdf")
    with pytest.raises(PdfSecurityError) as exc_empty:
        asyncio.run(read_upload_stream_limited(empty_upload, max_bytes=1024))
    assert exc_empty.value.error_code == "EMPTY_FILE"
    assert exc_empty.value.status_code == 400

    # 4. Real FastAPI UploadFile integration
    real_upload = UploadFile(file=io.BytesIO(b"%PDF-1.7\nbody"), filename="real.pdf")
    read_back = asyncio.run(read_upload_stream_limited(real_upload, max_bytes=1024))
    assert read_back == b"%PDF-1.7\nbody"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, DEFAULT_FILENAME),
        ("", DEFAULT_FILENAME),
        ("   ", DEFAULT_FILENAME),
        ("..", DEFAULT_FILENAME),
        ("...", DEFAULT_FILENAME),
        ("../../..", DEFAULT_FILENAME),
        ("\x00\x01\x1f\x7f", DEFAULT_FILENAME),
        ("contract_2026.pdf", "contract_2026.pdf"),
        ("Hợp_đồng_dịch_vụ_2026.pdf", "Hợp_đồng_dịch_vụ_2026.pdf"),
        ("../../etc/passwd", "passwd"),
        ("..\\..\\Windows\\System32\\cmd.exe", "cmd.exe"),
        ("C:\\Users\\victim\\Desktop\\secret.pdf", "secret.pdf"),
        ("dir1/dir2\\dir3/final.pdf", "final.pdf"),
        (".hidden_contract.pdf", "hidden_contract.pdf"),
        ("...triple_dot.pdf", "triple_dot.pdf"),
        ("bad\x00name\r\n\t\x1f\x7f.pdf", "badname.pdf"),
    ],
)
def test_sanitize_filename_strips_traversal_and_control_chars(
    raw: str | None,
    expected: str,
) -> None:
    sanitized = sanitize_filename(raw)
    assert sanitized == expected
    assert "/" not in sanitized
    assert "\\" not in sanitized
    assert "\x00" not in sanitized
    assert all(ord(ch) >= 0x20 and ord(ch) != 0x7F for ch in sanitized)
    assert not sanitized.startswith(".")


def test_sanitize_filename_caps_length_preserving_extension() -> None:
    long_name = ("a" * 250) + ".pdf"
    sanitized = sanitize_filename(long_name)
    assert len(sanitized) <= MAX_FILENAME_LENGTH
    assert sanitized.endswith(".pdf")

    long_no_ext = "x" * 300
    sanitized_no_ext = sanitize_filename(long_no_ext)
    assert len(sanitized_no_ext) == MAX_FILENAME_LENGTH


def test_sanitize_filename_normalizes_nfd_vietnamese_to_nfc() -> None:
    import unicodedata

    nfc_docx = "2. Hợp đồng dịch vụ tổ chức sự kiện và tham quan YEP Miền Bắc 2.docx"
    nfd_docx = unicodedata.normalize("NFD", nfc_docx)
    assert not unicodedata.is_normalized("NFC", nfd_docx)
    assert unicodedata.is_normalized("NFD", nfd_docx)

    sanitized = sanitize_filename(nfd_docx)
    assert sanitized == nfc_docx
    assert unicodedata.is_normalized("NFC", sanitized)

    # Traversal prefix + NFD basename -> clean NFC basename
    sanitized_path = sanitize_filename(f"/Users/reviewer/data test/{nfd_docx}")
    assert sanitized_path == nfc_docx
    assert unicodedata.is_normalized("NFC", sanitized_path)

    # Filename that fits within MAX_FILENAME_LENGTH in NFC (~174 chars) but exceeds it in NFD (>300 code points)
    nfc_near_limit = ("ợ" * (MAX_FILENAME_LENGTH - 4)) + ".pdf"
    nfd_near_limit = unicodedata.normalize("NFD", nfc_near_limit)
    assert len(nfc_near_limit) == MAX_FILENAME_LENGTH
    assert len(nfd_near_limit) > MAX_FILENAME_LENGTH
    assert sanitize_filename(nfd_near_limit) == nfc_near_limit


def test_sanitize_filename_strips_c1_controls_and_unicode_format_chars() -> None:
    import unicodedata

    # C1 control characters (U+0080..U+009F, e.g. NEL \x85, CSI \x9b) and
    # Unicode Cf format characters (Bidi override U+202E, zero-width U+200B, BOM U+FEFF).
    spoofed = "hop\x85_dong\x9b_\u202efdp.exe\u200b\ufeff.pdf"
    sanitized = sanitize_filename(spoofed)
    assert sanitized == "hop_dong_fdp.exe.pdf"
    assert all(unicodedata.category(ch) not in {"Cc", "Cf"} for ch in sanitized)
    assert "\x85" not in sanitized
    assert "\x9b" not in sanitized
    assert "\u202e" not in sanitized
    assert "\u200b" not in sanitized

    # Filename composed solely of C1 control and Cf characters falls back to default.
    assert sanitize_filename("\x85\x9b\u202e\u200b\u2066") == DEFAULT_FILENAME


@pytest.mark.parametrize("lang", ["eng", "vie", "vie+eng", "vie+eng+fra+deu+spa"])
def test_validate_ocr_lang_accepts_valid_allowlist(lang: str) -> None:
    assert validate_ocr_lang(lang) == lang


@pytest.mark.parametrize(
    "bad_lang",
    [
        "",
        "en",
        "viet",
        "ENG",
        "vie+ENG",
        "vie+",
        "+eng",
        "vie++eng",
        "vie eng",
        " vie+eng ",
        "eng\n",
        "vie+eng\n--tessdata-dir /etc",
        "--psm 6",
        "-l eng",
        "eng;rm -rf /",
        "eng|whoami",
        "vie+eng+fra+deu+spa+jpn",
        "123",
    ],
)
def test_validate_ocr_lang_rejects_invalid_and_flag_injection(bad_lang: str) -> None:
    with pytest.raises(PdfSecurityError) as exc:
        validate_ocr_lang(bad_lang)
    assert exc.value.error_code == "INVALID_OCR_LANG"
    assert exc.value.status_code == 400


def test_validate_page_number() -> None:
    assert validate_page_number(1, 5) == 1
    assert validate_page_number(5, 5) == 5
    assert validate_page_number(None, 5, allow_none=True) is None

    for bad in (0, -1, 6, None, True, "1"):
        with pytest.raises(PdfSecurityError) as exc:
            validate_page_number(bad, 5)  # type: ignore[arg-type]
        assert exc.value.error_code == "INVALID_PAGE_NUMBER"
        assert exc.value.status_code == 400


def test_clamp_render_dpi_caps_dpi_and_pixel_bomb(make_oversized_page_pdf) -> None:
    # Normal A4 page (595 x 842 pt)
    assert clamp_render_dpi(30, 595.0, 842.0) == float(MIN_DPI)
    assert clamp_render_dpi(120, 595.0, 842.0) == 120.0
    assert clamp_render_dpi(200, 595.0, 842.0) == 200.0
    assert clamp_render_dpi(600, 595.0, 842.0) == float(MAX_DPI)

    # Zero/negative dimensions safely return clamped DPI without ZeroDivisionError
    assert clamp_render_dpi(150, 0.0, 0.0) == 150.0

    # Extreme pixel-bomb page dimensions must never exceed MAX_RENDER_AXIS_PX (3000 px)
    for w, h in [
        (12_000.0, 12_000.0),
        (9_999.7, 12_345.3),
        (50_000.0, 500.0),
        (14_400.0, 842.0),
    ]:
        eff_dpi = clamp_render_dpi(250, w, h)
        scale = compute_render_scale(250, w, h)
        assert eff_dpi / 72.0 == pytest.approx(scale)
        assert max(w, h) * scale <= MAX_RENDER_AXIS_PX

    # Verify with an actual PyMuPDF pixmap render of an oversized page PDF
    bomb_bytes = make_oversized_page_pdf(page_width=12_000.0, page_height=12_000.0)
    with open_pdf_safely(bomb_bytes) as doc:
        page = doc[0]
        scale = compute_render_scale(250, page.rect.width, page.rect.height)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        assert max(pix.width, pix.height) <= MAX_RENDER_AXIS_PX
        assert max(pix.width, pix.height) >= MAX_RENDER_AXIS_PX - 1


def test_open_pdf_safely_accepts_valid_and_rejects_bad_documents(
    sample_contract_original_bytes: bytes,
    sample_encrypted_pdf_bytes: bytes,
    sample_corrupt_pdf_bytes: bytes,
    sample_non_pdf_bytes: bytes,
    sample_zero_page_pdf_bytes: bytes,
    make_multipage_pdf,
) -> None:
    with open_pdf_safely(sample_contract_original_bytes) as doc:
        assert doc.page_count == 2

    with pytest.raises(PdfSecurityError) as exc_empty:
        open_pdf_safely(b"")
    assert exc_empty.value.error_code == "EMPTY_FILE"
    assert exc_empty.value.status_code == 400

    with pytest.raises(PdfSecurityError) as exc_magic:
        open_pdf_safely(sample_non_pdf_bytes)
    assert exc_magic.value.error_code == "INVALID_PDF_MAGIC"
    assert exc_magic.value.status_code == 400

    with pytest.raises(PdfSecurityError) as exc_size:
        open_pdf_safely(sample_contract_original_bytes, max_bytes=64)
    assert exc_size.value.error_code == "FILE_TOO_LARGE"
    assert exc_size.value.status_code == 413

    with pytest.raises(PdfSecurityError) as exc_corrupt:
        open_pdf_safely(sample_corrupt_pdf_bytes)
    assert exc_corrupt.value.error_code == "CORRUPT_PDF"
    assert exc_corrupt.value.status_code == 400

    with pytest.raises(PdfSecurityError) as exc_zero:
        open_pdf_safely(sample_zero_page_pdf_bytes)
    assert exc_zero.value.error_code == "CORRUPT_PDF"
    assert exc_zero.value.status_code == 400

    with pytest.raises(PdfSecurityError) as exc_enc:
        open_pdf_safely(sample_encrypted_pdf_bytes)
    assert exc_enc.value.error_code == "ENCRYPTED_PDF"
    assert exc_enc.value.status_code == 422

    five_page_bytes = make_multipage_pdf(5)
    with pytest.raises(PdfSecurityError) as exc_pages:
        open_pdf_safely(five_page_bytes, max_pages=3)
    assert exc_pages.value.error_code == "TOO_MANY_PAGES"
    assert exc_pages.value.status_code == 413


def test_open_pdf_safely_closes_handle_on_validation_failure(
    monkeypatch: pytest.MonkeyPatch,
    sample_encrypted_pdf_bytes: bytes,
    make_multipage_pdf,
) -> None:
    four_page_bytes = make_multipage_pdf(4)
    closed_handles: list[bool] = []
    real_open = pymupdf.open

    class _SpyDoc:
        def __init__(self, inner: pymupdf.Document) -> None:
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        @property
        def needs_pass(self) -> int:
            return self._inner.needs_pass

        @property
        def page_count(self) -> int:
            return self._inner.page_count

        def close(self) -> None:
            closed_handles.append(True)
            self._inner.close()

    def _spy_open(*args, **kwargs):
        return _SpyDoc(real_open(*args, **kwargs))

    monkeypatch.setattr(security.pymupdf, "open", _spy_open)

    with pytest.raises(PdfSecurityError) as exc_enc:
        open_pdf_safely(sample_encrypted_pdf_bytes)
    assert exc_enc.value.error_code == "ENCRYPTED_PDF"

    with pytest.raises(PdfSecurityError) as exc_pages:
        open_pdf_safely(four_page_bytes, max_pages=2)
    assert exc_pages.value.error_code == "TOO_MANY_PAGES"

    assert len(closed_handles) == 2


def test_shared_conftest_fixtures_produce_reusable_pdfs(
    tmp_path: Path,
    pdf_factory,
    sample_contract_original_bytes: bytes,
    sample_contract_price_tampered_bytes: bytes,
    sample_contract_negation_flipped_bytes: bytes,
    sample_contract_page_added_bytes: bytes,
    sample_contract_stamped_bytes: bytes,
    sample_scanned_contract_bytes: bytes,
    sample_hidden_text_pdf_bytes: bytes,
) -> None:
    # Digital contract fixtures
    with open_pdf_safely(sample_contract_original_bytes) as doc:
        assert doc.page_count == 2
        text_p1 = doc[0].get_text("text", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
        assert "500.000.000 VNĐ" in text_p1
        assert "Bên B không được đơn phương chấm dứt" in text_p1

    with open_pdf_safely(sample_contract_price_tampered_bytes) as doc:
        text_p1 = doc[0].get_text("text", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
        assert "580.000.000 VNĐ" in text_p1
        assert "18% giá trị" in text_p1

    with open_pdf_safely(sample_contract_negation_flipped_bytes) as doc:
        text_p1 = doc[0].get_text("text", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
        assert "Bên B được đơn phương chấm dứt" in text_p1

    with open_pdf_safely(sample_contract_page_added_bytes) as doc:
        assert doc.page_count == 3

    # Visual stamp overlay leaves text untouched while embedding an image
    with open_pdf_safely(sample_contract_stamped_bytes) as doc:
        assert len(doc[1].get_images(full=True)) == 1

    # Scanned PDF has 0 digital text and 1 embedded page image
    with open_pdf_safely(sample_scanned_contract_bytes) as doc:
        assert doc.page_count == 1
        assert doc[0].get_text("text").strip() == ""
        assert len(doc[0].get_images(full=True)) == 1

    # Hidden text PDF preserves invisible Unicode, Bidi, homoglyphs, off-page & Tr 3 traces
    with open_pdf_safely(sample_hidden_text_pdf_bytes) as doc:
        page = doc[0]
        full_text = page.get_text(
            "text",
            clip=pymupdf.INFINITE_RECT(),
            flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
        )
        assert "\u200b" in full_text
        assert "\u202e" in full_text
        assert "\u0430\u0435\u043e" in full_text
        assert "Hidden clause outside page bounds." in full_text
        assert any(tr["type"] == 3 for tr in page.get_texttrace())

    # Factory can also write directly to tmp_path
    out_file = tmp_path / "tampered.pdf"
    tampered = pdf_factory.tampered_image_clause(sample_contract_original_bytes, dest=out_file)
    assert out_file.is_file()
    assert out_file.read_bytes() == tampered


def _multipart_part(name: str, data: bytes, *, file: bool = False) -> bytes:
    disposition = f'Content-Disposition: form-data; name="{name}"'
    if file:
        disposition += '; filename="contract.pdf"'
    return b"--test\r\n" + disposition.encode("ascii") + b"\r\n\r\n" + data + b"\r\n"


@pytest.mark.parametrize(
    ("parts", "status"),
    [
        ([_multipart_part("original_file", b"x" * 17, file=True)], 413),
        ([_multipart_part("note", b"x" * (security.MAX_FORM_FIELD_BYTES + 1))], 413),
        ([_multipart_part("note", b"x")] * (security.MAX_FORM_FIELDS + 1), 413),
        ([_multipart_part("original_file", b"pdf", file=True)] * (security.MAX_FORM_FILES + 1), 413),
        ([_multipart_part("note", b"data").replace(
            b"\r\n\r\n", b"\r\n" + (b"X-Extra: " + b"x" * 3000 + b"\r\n") * 3 + b"\r\n",
        )], 413),
    ],
)
def test_multipart_enforces_independent_in_memory_limits(parts: list[bytes], status: int) -> None:
    async def stream():
        for part in parts:
            yield part
        yield b"--test--\r\n"

    async def parse() -> None:
        async with security.read_multipart_in_memory(stream(), {b"boundary": b"test"}, 16):
            pytest.fail("An oversized multipart body parsed successfully")

    with pytest.raises(PdfSecurityError) as exc:
        asyncio.run(parse())
    assert exc.value.status_code == status


def test_multipart_closes_partial_buffers_on_disconnect_or_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import ClientDisconnect

    buffers: list[io.BytesIO] = []

    class TrackedBytesIO(io.BytesIO):
        def __init__(self) -> None:
            super().__init__()
            buffers.append(self)

    monkeypatch.setattr(security, "BytesIO", TrackedBytesIO)

    async def parse(disconnect: bool) -> None:
        async def stream():
            data = _multipart_part("original_file", b"%PDF-1.7", file=True)
            for byte in data:
                yield bytes([byte])
            if disconnect:
                raise ClientDisconnect()

        async with security.read_multipart_in_memory(stream(), {b"boundary": b"test"}, 16):
            pytest.fail("An incomplete multipart body parsed successfully")

    with pytest.raises(ClientDisconnect):
        asyncio.run(parse(disconnect=True))
    with pytest.raises(PdfSecurityError, match="Invalid multipart form data"):
        asyncio.run(parse(disconnect=False))
    assert len(buffers) == 2
    assert all(buffer.closed for buffer in buffers)


def test_report_json_structure_ignores_delimiters_inside_escaped_strings() -> None:
    import json

    quoted = '",[]{}:\\' * security.MAX_REPORT_JSON_ITEMS
    security.check_report_json_structure(json.dumps({"quoted": quoted}).encode())
    with pytest.raises(PdfSecurityError) as exc:
        security.check_report_json_structure(b"[" * 33 + b"0" + b"]" * 33)
    assert exc.value.status_code == 413


@pytest.mark.parametrize("limit_name", ["MAX_PDF_OBJECTS", "MAX_PDF_DECODED_BYTES"])
def test_pdf_preflight_applies_document_wide_budgets(
    monkeypatch: pytest.MonkeyPatch, limit_name: str,
) -> None:
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page()
            page.insert_text((15, 30), "Ordinary contract content")
            xref = page.get_contents()[0]
            doc.update_stream(xref, doc.xref_stream(xref) + b"% " + b"annotation " * 50)
        data = doc.tobytes(deflate=True)
    with open_pdf_safely(data) as valid:
        assert valid.page_count == 2

    monkeypatch.setattr(security, limit_name, 800 if limit_name == "MAX_PDF_DECODED_BYTES" else 3)
    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(data)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


@pytest.mark.parametrize("image_format", ["JPEG", "PNG"])
@pytest.mark.parametrize("limit_name", ["MAX_PDF_STREAM_BYTES", "MAX_PDF_DECODED_BYTES"])
def test_pdf_preflight_counts_decoded_image_frames(
    monkeypatch: pytest.MonkeyPatch, image_format: str, limit_name: str,
) -> None:
    width, height = 128, 96
    frame_bytes = width * height * 3
    with pymupdf.open() as doc:
        page = doc.new_page()
        for index, color in enumerate(("blue", "green")):
            with Image.new("RGB", (width, height), color) as image, io.BytesIO() as buf:
                image.save(buf, format=image_format)
                xref = page.insert_image(pymupdf.Rect(0, index * height, width, (index + 1) * height), stream=buf.getvalue())
            if index == 0:
                one_frame = doc.tobytes(deflate=True)
        two_frames = doc.tobytes(deflate=True)

    with open_pdf_safely(two_frames) as valid:
        assert len(valid.xref_stream_raw(xref)) < frame_bytes // 4

    if limit_name == "MAX_PDF_DECODED_BYTES":
        monkeypatch.setattr(security, limit_name, frame_bytes * 3 // 2)
        with open_pdf_safely(one_frame) as valid:
            assert valid.page_count == 1
    else:
        monkeypatch.setattr(security, limit_name, frame_bytes - 1)

    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(two_frames)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


def test_pdf_preflight_allows_multipage_200dpi_scanned_jpeg_exceeding_128mb_total_rgb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 15 pages of A4 200 DPI RGB JPEG (1654x2338 * 3 = 11.06 MiB/page; 15 pages = 165.96 MiB > 128 MiB).
    width, height = 1654, 2338
    page_count = 15
    frame_bytes = width * height * 3
    total_rgb_bytes = frame_bytes * page_count
    assert total_rgb_bytes > security.MAX_PDF_DECODED_BYTES
    assert total_rgb_bytes < security.MAX_PDF_TOTAL_IMAGE_DECODED_BYTES

    image_xrefs: set[int] = set()
    with pymupdf.open() as doc:
        for index in range(page_count):
            page = doc.new_page(width=595, height=842)
            # Distinct well-separated RGB fill per page so JPEG quantization yields 15 independent Image XObjects.
            color = (20 + index * 15, 240 - index * 12, 30 + index * 14)
            with Image.new("RGB", (width, height), color) as img, io.BytesIO() as buf:
                img.save(buf, format="JPEG", quality=75)
                xref = page.insert_image(page.rect, stream=buf.getvalue())
                image_xrefs.add(xref)
        scanned_pdf = doc.tobytes(deflate=True)

    assert len(image_xrefs) == page_count
    assert len(scanned_pdf) < 5 * 1024 * 1024

    # Accepted under default limits because per-image (11 MiB <= 32 MiB), per-page (11 MiB <= 128 MiB),
    # and document total image frames (166 MiB <= 1 GiB) are all within budget.
    with open_pdf_safely(scanned_pdf) as valid:
        assert valid.page_count == page_count

    # Document-wide total image cap still blocks multi-page image bombs exceeding MAX_PDF_TOTAL_IMAGE_DECODED_BYTES.
    monkeypatch.setattr(security, "MAX_PDF_TOTAL_IMAGE_DECODED_BYTES", total_rgb_bytes - 1)
    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(scanned_pdf)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


def test_pdf_preflight_enforces_per_page_form_and_unreferenced_image_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    width, height = 128, 96
    frame_bytes = width * height * 3

    def _jpeg_bytes(color: tuple[int, int, int]) -> bytes:
        with Image.new("RGB", (width, height), color) as img, io.BytesIO() as buf:
            img.save(buf, format="JPEG")
            return buf.getvalue()

    # 1. Three images spread across 3 separate pages (1 per page) vs 3 images crammed onto 1 page.
    with pymupdf.open() as doc_multi:
        for i in range(3):
            page = doc_multi.new_page()
            page.insert_image(pymupdf.Rect(0, 0, width, height), stream=_jpeg_bytes((20 + i * 60, 80, 140)))
        three_pages_pdf = doc_multi.tobytes(deflate=True)

    with pymupdf.open() as doc_one:
        page = doc_one.new_page()
        for i in range(3):
            page.insert_image(
                pymupdf.Rect(0, i * height, width, (i + 1) * height),
                stream=_jpeg_bytes((20 + i * 60, 80, 140)),
            )
        one_page_bomb_pdf = doc_one.tobytes(deflate=True)

    monkeypatch.setattr(security, "MAX_PDF_PAGE_IMAGE_DECODED_BYTES", frame_bytes * 2)
    with open_pdf_safely(three_pages_pdf) as valid:
        assert valid.page_count == 3

    with pytest.raises(PdfSecurityError) as err_page_bomb:
        open_pdf_safely(one_page_bomb_pdf)
    assert err_page_bomb.value.error_code == "PDF_RESOURCE_LIMIT"

    # 2. Images hidden inside a Form XObject referenced by a single page count toward that page's budget.
    with pymupdf.open() as doc_form:
        page = doc_form.new_page()
        img_refs: list[str] = []
        for i in range(3):
            ixref = doc_form.get_new_xref()
            jpeg = _jpeg_bytes((10 + i * 50, 120, 40))
            doc_form.update_object(
                ixref,
                f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                "/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode >>",
            )
            doc_form.update_stream(ixref, jpeg, compress=False)
            img_refs.append(f"/Im{i} {ixref} 0 R")
        fxref = doc_form.get_new_xref()
        doc_form.update_object(
            fxref,
            "<< /Type /XObject /Subtype /Form /BBox [0 0 128 96] "
            f"/Resources << /XObject << {' '.join(img_refs)} >> >> >>",
        )
        doc_form.update_stream(fxref, b"/Im0 Do /Im1 Do /Im2 Do")
        doc_form.xref_set_key(page.xref, "Resources", f"<< /XObject << /F0 {fxref} 0 R >> >>")
        cxref = doc_form.get_new_xref()
        doc_form.update_object(cxref, "<< >>")
        doc_form.update_stream(cxref, b"/F0 Do")
        doc_form.xref_set_key(page.xref, "Contents", f"{cxref} 0 R")
        form_bomb_pdf = doc_form.tobytes(deflate=False)

    with pytest.raises(PdfSecurityError) as err_form_bomb:
        open_pdf_safely(form_bomb_pdf)
    assert err_form_bomb.value.error_code == "PDF_RESOURCE_LIMIT"

    # 3. Unreferenced orphaned Image XObjects cannot bypass the per-page budget.
    with pymupdf.open() as doc_orphan:
        doc_orphan.new_page()
        for i in range(3):
            ixref = doc_orphan.get_new_xref()
            doc_orphan.update_object(
                ixref,
                f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                "/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode >>",
            )
            doc_orphan.update_stream(ixref, _jpeg_bytes((i * 70, 50, 200)), compress=False)
        orphan_bomb_pdf = doc_orphan.tobytes(deflate=False)

    with pytest.raises(PdfSecurityError) as err_orphan:
        open_pdf_safely(orphan_bomb_pdf)
    assert err_orphan.value.error_code == "PDF_RESOURCE_LIMIT"


@pytest.mark.parametrize(
    "filters_spec",
    [
        "[/FlateDecode /FlateDecode]",
        "[/LZWDecode /FlateDecode]",
        "[/FlateDecode /RunLengthDecode]",
        "[/FlateDecode /ASCII85Decode]",
        "[/RunLengthDecode /ASCIIHexDecode]",
    ],
)
def test_pdf_preflight_blocks_nested_or_early_expanding_stream_filters(filters_spec: str) -> None:
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((15, 30), "Contract")
        xref = page.get_contents()[0]
        doc.xref_set_key(xref, "Filter", filters_spec)
        data = doc.tobytes()

    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(data)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


def test_pdf_preflight_allows_non_expanding_filters_before_single_expanding_filter() -> None:
    import zlib

    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((15, 30), "Contract")
        xref = page.get_contents()[0]
        compressed = zlib.compress(doc.xref_stream(xref))
        hex_encoded = compressed.hex().encode("ascii") + b">"
        doc.update_stream(xref, hex_encoded, compress=False)
        doc.xref_set_key(xref, "Filter", "[/ASCIIHexDecode /FlateDecode]")
        data = doc.tobytes(deflate=False)

    with open_pdf_safely(data) as valid:
        assert valid.page_count == 1
        assert "Contract" in valid[0].get_text()


def _inline_image_pdf(*streams: bytes, form: bool = False) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        contents = []
        for stream in streams:
            xref = doc.get_new_xref()
            doc.update_object(xref, "<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] >>" if form else "<< >>")
            doc.update_stream(xref, stream)
            contents.append(f"{xref} 0 R")
        if form:
            resources = " ".join(f"/Form{i} {ref}" for i, ref in enumerate(contents))
            doc.xref_set_key(page.xref, "Resources", f"<< /XObject << {resources} >> >>")
            xref = doc.get_new_xref()
            doc.update_object(xref, "<< >>")
            doc.update_stream(xref, b" ".join(f"/Form{i} Do".encode() for i in range(len(contents))))
            doc.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
        else:
            doc.xref_set_key(page.xref, "Contents", f"[{' '.join(contents)}]")
        return doc.tobytes(deflate=True, use_objstms=1)


@pytest.mark.parametrize("form", [False, True])
@pytest.mark.parametrize(
    "header",
    [
        b"/W 8 /H 8 /BPC 8 /CS /RGB",
        b"/W 1 /H 1 /BPC 8 /CS /G /F [/Fl /RL]",
        b"/W 1 /H 1 /BPC 8 /CS /G /F [/Fl /AHx]",
        b"/Width 1 /Height 1 /BitsPerComponent 8 /ColorSpace /Unknown",
        b"/W 1 /H 1 /CS /G",
    ],
)
def test_pdf_preflight_rejects_inline_images_outside_verified_limits(
    monkeypatch: pytest.MonkeyPatch, header: bytes, form: bool,
) -> None:
    monkeypatch.setattr(security, "MAX_PDF_IMAGE_PIXELS", 32)
    data = _inline_image_pdf(b"q BI " + header + b" ID \xff EI Q", form=form)
    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(data)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


@pytest.mark.parametrize("form", [False, True])
def test_pdf_preflight_allows_verified_small_inline_images(form: bool) -> None:
    import zlib

    raw_image = b"BI /W 4 /H 1 /BPC 8 /CS /G ID  EI  EI"
    filtered_image = (
        b"BI /Width 3 /Height 2 /BitsPerComponent 8 /ColorSpace /DeviceRGB "
        b"/Filter [/ASCIIHexDecode /FlateDecode] ID "
        + zlib.compress(b"\x40" * 18).hex().encode("ascii") + b"> EI"
    )
    mask = b"BI /W 2 /H 2 /IM true ID \x00\xc0 EI"
    stream = b"q % BI ignored in a comment\n(BI ignored in a string) /BI " + b" ".join(
        (raw_image, filtered_image, mask),
    ) + b" Q"
    data = _inline_image_pdf(stream, form=form)
    with open_pdf_safely(data) as valid:
        assert valid.page_count == 1
        images = valid[0].get_image_info()
        assert [(image["width"], image["height"]) for image in images] == [(4, 1), (3, 2), (2, 2)]


def test_pdf_preflight_validates_inline_image_across_page_contents_entries() -> None:
    data = _inline_image_pdf(b"q BI /W 1 /H 1 /BPC 8 /CS /G", b"ID \xff EI Q")
    with open_pdf_safely(data) as valid:
        assert len(valid[0].get_image_info()) == 1


def test_pdf_preflight_rejects_inline_image_without_end_marker() -> None:
    data = _inline_image_pdf(b"q BI /W 1 /H 1 /BPC 8 /CS /G ID \xff")
    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(data)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


@pytest.mark.parametrize("limit_name", ["MAX_PDF_STREAM_BYTES", "MAX_PDF_DECODED_BYTES"])
def test_pdf_preflight_charges_inline_frames_to_stream_and_document_budgets(
    monkeypatch: pytest.MonkeyPatch, limit_name: str,
) -> None:
    import zlib

    image = (
        b"BI /W 16 /H 16 /BPC 8 /CS /G /F /Fl ID "
        + zlib.compress(b"\x40" * 256) + b" EI"
    )
    monkeypatch.setattr(security, limit_name, 400 if limit_name == "MAX_PDF_STREAM_BYTES" else 600)
    with open_pdf_safely(_inline_image_pdf(image)) as valid:
        assert valid.page_count == 1
    streams = (image + b" " + image,) if limit_name == "MAX_PDF_STREAM_BYTES" else (image, image)
    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(_inline_image_pdf(*streams))
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


@pytest.mark.parametrize(
    ("bpc", "filter_name", "expected_channels"),
    [
        (8, "/FlateDecode", 4),
        (1, "/DCTDecode", 4),
        (1, "/JPXDecode", 4),
        (1, "/FlateDecode", 1),
    ],
)
def test_image_frame_cost_respects_imagemask_iso_rules(
    monkeypatch: pytest.MonkeyPatch,
    bpc: int,
    filter_name: str,
    expected_channels: int,
) -> None:
    width, height = 100, 100
    expected_cost = width * height * expected_channels

    with pymupdf.open() as doc:
        doc.new_page()
        xref = doc.get_new_xref()
        doc.update_object(
            xref,
            f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
            f"/BitsPerComponent {bpc} /ColorSpace /DeviceCMYK /ImageMask true >>",
        )
        doc.update_stream(xref, b"\x00" * 16, compress=False)
        doc.xref_set_key(xref, "Filter", filter_name)
        data = doc.tobytes(deflate=False)

    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", expected_cost)
    with open_pdf_safely(data) as valid:
        assert valid.page_count == 1

    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", expected_cost - 1)
    with pytest.raises(PdfSecurityError) as error:
        open_pdf_safely(data)
    assert error.value.error_code == "PDF_RESOURCE_LIMIT"


def _pattern_inline_pdf(stream: bytes) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        pat_xref = doc.get_new_xref()
        doc.update_object(
            pat_xref,
            "<< /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 "
            "/BBox [0 0 10 10] /XStep 10 /YStep 10 >>",
        )
        doc.update_stream(pat_xref, stream)
        res_xref = doc.get_new_xref()
        doc.update_object(res_xref, f"<< /Pattern << /P1 {pat_xref} 0 R >> >>")
        c_xref = doc.get_new_xref()
        doc.update_object(c_xref, "<< >>")
        doc.update_stream(c_xref, b"/Pattern cs /P1 scn 0 0 20 20 re f")
        doc.xref_set_key(page.xref, "Resources", f"{res_xref} 0 R")
        doc.xref_set_key(page.xref, "Contents", f"{c_xref} 0 R")
        return doc.tobytes(deflate=True, use_objstms=1)


def _type3_charprocs_inline_pdf(stream: bytes) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        cp_xref = doc.get_new_xref()
        doc.update_object(cp_xref, "<< >>")
        doc.update_stream(cp_xref, b"1000 0 0 0 1000 1000 d1 " + stream)
        f3_xref = doc.get_new_xref()
        doc.update_object(
            f3_xref,
            "<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1000 1000] "
            "/FontMatrix [0.001 0 0 0.001 0 0] "
            f"/CharProcs << /a {cp_xref} 0 R >> "
            "/Encoding << /Type /Encoding /Differences [97 /a] >> "
            "/FirstChar 97 /LastChar 97 /Widths [1000] >>",
        )
        res_xref = doc.get_new_xref()
        doc.update_object(res_xref, f"<< /Font << /F3 {f3_xref} 0 R >> >>")
        c_xref = doc.get_new_xref()
        doc.update_object(c_xref, "<< >>")
        doc.update_stream(c_xref, b"BT /F3 12 Tf 10 20 Td (a) Tj ET")
        doc.xref_set_key(page.xref, "Resources", f"{res_xref} 0 R")
        doc.xref_set_key(page.xref, "Contents", f"{c_xref} 0 R")
        return doc.tobytes(deflate=True, use_objstms=1)


def _ap_inline_pdf(stream: bytes, *, subdict: bool = False) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        ap_xref = doc.get_new_xref()
        doc.update_object(ap_xref, "<< /BBox [0 0 20 20] >>")
        doc.update_stream(ap_xref, stream)
        annot_xref = doc.get_new_xref()
        ap_entry = f"<< /On {ap_xref} 0 R >>" if subdict else f"{ap_xref} 0 R"
        doc.update_object(
            annot_xref,
            f"<< /Type /Annot /Subtype /Widget /Rect [10 10 30 30] /AP << /N {ap_entry} >> >>",
        )
        doc.xref_set_key(page.xref, "Annots", f"[{annot_xref} 0 R]")
        return doc.tobytes(deflate=True, use_objstms=1)


@pytest.mark.parametrize("kind", ["pattern", "type3", "ap_stream", "ap_subdict"])
def test_pdf_preflight_blocks_oversized_inline_images_in_graphic_streams(
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    import zlib

    # Valid small inline image passes in each graphic stream type.
    small = b"q BI /W 2 /H 2 /BPC 8 /CS /G ID \x00\xff\xff\x00 EI Q"
    # Oversized inline image (16x16 RGB = 768 bytes decoded) compressed to tiny bytes.
    oversized = (
        b"q BI /W 16 /H 16 /BPC 8 /CS /RGB /F /Fl ID "
        + zlib.compress(b"\x10" * 768)
        + b" EI Q"
    )
    builders = {
        "pattern": _pattern_inline_pdf,
        "type3": _type3_charprocs_inline_pdf,
        "ap_stream": lambda s: _ap_inline_pdf(s, subdict=False),
        "ap_subdict": lambda s: _ap_inline_pdf(s, subdict=True),
    }
    builder = builders[kind]

    with open_pdf_safely(builder(small)) as valid:
        assert valid.page_count == 1

    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", 700)
    with pytest.raises(PdfSecurityError) as err_stream:
        open_pdf_safely(builder(oversized))
    assert err_stream.value.error_code == "PDF_RESOURCE_LIMIT"

    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", 32 * 1024 * 1024)
    monkeypatch.setattr(security, "MAX_PDF_IMAGE_PIXELS", 64)
    with pytest.raises(PdfSecurityError) as err_pixels:
        open_pdf_safely(builder(oversized))
    assert err_pixels.value.error_code == "PDF_RESOURCE_LIMIT"


def test_pdf_preflight_allows_valid_inline_jpeg_and_enforces_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    buf = io.BytesIO()
    Image.new("RGB", (16, 12), (200, 40, 20)).save(buf, format="JPEG")
    jpeg = buf.getvalue()
    # Embed a fake ' EI ' inside a JPEG COM marker to verify parser respects JPEG boundaries.
    com = b" EI fake end EI "
    jpeg_with_com = jpeg[:2] + b"\xff\xfe" + (len(com) + 2).to_bytes(2, "big") + com + jpeg[2:]
    frame_cost = 16 * 12 * 3  # 576 bytes

    for stream in (
        b"q 16 0 0 12 0 0 cm BI /W 16 /H 12 /BPC 8 /CS /RGB /F /DCT ID " + jpeg_with_com + b" EI Q",
        b"q 16 0 0 12 0 0 cm BI /W 16 /H 12 /CS /RGB /F /DCT ID " + jpeg + b" EI Q",
        b"q 16 0 0 12 0 0 cm BI /W 16 /H 12 /BPC 8 /CS /RGB /F [/AHx /DCT] ID "
        + jpeg.hex().encode("ascii") + b"> EI Q",
        b"q 16 0 0 12 0 0 cm BI /W 16 /H 12 /BPC 8 /CS /RGB /F [/A85 /DCT] ID "
        + base64.a85encode(jpeg, adobe=False) + b"~> EI Q",
    ):
        with open_pdf_safely(_inline_image_pdf(stream)) as valid:
            assert valid.page_count == 1
            info = valid[0].get_image_info()
            assert len(info) == 1
            assert (info[0]["width"], info[0]["height"]) == (16, 12)

    # Budget check matches xref image formula (frame_cost = width * height * channels).
    valid_stream = b"q BI /W 16 /H 12 /BPC 8 /CS /RGB /F /DCT ID " + jpeg + b" EI Q"
    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", frame_cost + len(valid_stream))
    with open_pdf_safely(_inline_image_pdf(valid_stream)) as within_budget:
        assert within_budget.page_count == 1

    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", frame_cost - 1)
    with pytest.raises(PdfSecurityError) as err_budget:
        open_pdf_safely(_inline_image_pdf(valid_stream))
    assert err_budget.value.error_code == "PDF_RESOURCE_LIMIT"

    # Reject expanding filter stacked before DCTDecode, mismatched SOF geometry, and unsupported codecs.
    monkeypatch.setattr(security, "MAX_PDF_STREAM_BYTES", 32 * 1024 * 1024)
    for bad_stream in (
        b"q BI /W 16 /H 12 /BPC 8 /CS /RGB /F [/Fl /DCT] ID " + jpeg + b" EI Q",
        b"q BI /W 1 /H 1 /BPC 8 /CS /G /F /DCT ID " + jpeg + b" EI Q",
        b"q BI /W 16 /H 12 /BPC 8 /CS /G /F /CCF ID \x00\x00 EI Q",
        b"q BI /W 16 /H 12 /BPC 8 /CS /RGB /F /JPXDecode ID \x00\x00 EI Q",
    ):
        with pytest.raises(PdfSecurityError) as err_bad:
            open_pdf_safely(_inline_image_pdf(bad_stream))
        assert err_bad.value.error_code == "PDF_RESOURCE_LIMIT"


def test_pdf_preflight_inline_ahx_dct_avoids_quadratic_copy_dos_and_enforces_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    buf_small = io.BytesIO()
    Image.new("L", (1, 1), 128).save(buf_small, format="JPEG")
    small_hex = buf_small.getvalue().hex().encode("ascii")
    unit = b"q BI /W 1 /H 1 /BPC 8 /CS /G /F [/AHx /DCT] ID " + small_hex + b"> EI Q\n"
    many_images_pdf = _inline_image_pdf(unit * 4_000)

    t0 = time.perf_counter()
    with open_pdf_safely(many_images_pdf) as valid:
        elapsed = time.perf_counter() - t0
        assert valid.page_count == 1
    assert elapsed < 1.0, f"Preflight of 4,000 inline /AHx+/DCT images took {elapsed:.3f}s (>= 1.0s)"

    # Inline /AHx+/DCT JPEG exceeding pixel/SOF limits is still rejected with PDF_RESOURCE_LIMIT.
    buf_big = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf_big, format="JPEG")
    big_hex = buf_big.getvalue().hex().encode("ascii")
    oversized_stream = b"q BI /W 32 /H 32 /BPC 8 /CS /RGB /F [/AHx /DCT] ID " + big_hex + b"> EI Q"
    mismatched_sof_stream = b"q BI /W 1 /H 1 /BPC 8 /CS /G /F [/AHx /DCT] ID " + big_hex + b"> EI Q"

    with pytest.raises(PdfSecurityError) as err_mismatch:
        open_pdf_safely(_inline_image_pdf(mismatched_sof_stream))
    assert err_mismatch.value.error_code == "PDF_RESOURCE_LIMIT"

    monkeypatch.setattr(security, "MAX_PDF_IMAGE_PIXELS", 256)
    with pytest.raises(PdfSecurityError) as err_pixels:
        open_pdf_safely(_inline_image_pdf(oversized_stream))
    assert err_pixels.value.error_code == "PDF_RESOURCE_LIMIT"


class _FakeWin32Func:
    def __init__(self, impl) -> None:
        self._impl = impl
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._impl(*args)


class _FakeKernel32:
    """In-memory mock of Win32 kernel32 Job Object APIs for macOS/Linux unit tests."""

    def __init__(
        self,
        *,
        job_handle: int | None = 0x0000_0001_2345_6789,
        process_handle: int = 0xFFFF_FFFF_FFFF_FFFF,
        set_info_ok: bool | list[bool] = True,
        assign_ok: bool = True,
        last_error_box: list[int] | None = None,
    ) -> None:
        self.job_handle = job_handle
        self.process_handle = process_handle
        self._set_info_results = (
            list(set_info_ok) if isinstance(set_info_ok, list) else [set_info_ok]
        )
        self.assign_ok = assign_ok
        self.last_error_box = last_error_box if last_error_box is not None else [0]
        self.create_calls: list[tuple[object, object]] = []
        self.set_info_calls: list[dict[str, int]] = []
        self.assign_calls: list[tuple[int, int]] = []
        self.close_calls: list[int] = []

        self.CreateJobObjectW = _FakeWin32Func(self._create_job_object)
        self.SetInformationJobObject = _FakeWin32Func(self._set_information_job_object)
        self.AssignProcessToJobObject = _FakeWin32Func(self._assign_process_to_job_object)
        self.GetCurrentProcess = _FakeWin32Func(self._get_current_process)
        self.CloseHandle = _FakeWin32Func(self._close_handle)

    def _create_job_object(self, security_attrs, name) -> int | None:
        self.create_calls.append((security_attrs, name))
        return self.job_handle

    def _set_information_job_object(self, job: int, info_class: int, info_ptr, info_size: int) -> int:
        import ctypes

        info = ctypes.cast(
            info_ptr,
            ctypes.POINTER(security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION),
        ).contents
        self.set_info_calls.append({
            "job": int(job),
            "info_class": int(info_class),
            "info_size": int(info_size),
            "limit_flags": int(info.BasicLimitInformation.LimitFlags),
            "process_memory_limit": int(info.ProcessMemoryLimit),
        })
        ok = self._set_info_results.pop(0) if len(self._set_info_results) > 1 else self._set_info_results[0]
        return 1 if ok else 0

    def _assign_process_to_job_object(self, job: int, process: int) -> int:
        self.assign_calls.append((int(job), int(process)))
        return 1 if self.assign_ok else 0

    def _get_current_process(self) -> int:
        return self.process_handle

    def _close_handle(self, handle: int) -> int:
        self.close_calls.append(int(handle))
        # Simulate Win32 CloseHandle succeeding and overwriting thread LastError.
        self.last_error_box[0] = 0
        return 1


def test_security_module_does_not_import_resource_at_top_level() -> None:
    import ast
    import subprocess
    import sys

    source_path = Path(security.__file__).resolve()
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert all(alias.name != "resource" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "resource"

    # Fresh interpreter import with 'resource' unavailable and platform='win32'.
    # Pre-import stdlib 'shutil' before spoofing sys.platform so macOS Python does not
    # try to load Windows-only C extension '_winapi' while pymupdf imports tarfile/shutil.
    src_root = str(source_path.parent.parent)
    probe = (
        "import sys; "
        f"sys.path.insert(0, {src_root!r}); "
        "sys.modules['resource'] = None; "
        "import shutil; "
        "sys.platform = 'win32'; "
        "import pdf_checker.security as sec; "
        "assert sys.modules.get('resource') is None; "
        "assert callable(sec.limit_pdf_worker_memory)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_windows_job_object_struct_layout_and_constants() -> None:
    import ctypes

    assert security._JOB_OBJECT_LIMIT_PROCESS_MEMORY == 0x00000100
    assert security._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x00002000
    assert (
        security._JOB_OBJECT_LIMIT_PROCESS_MEMORY | security._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ) == 0x00002100
    assert security._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS == 9

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(security._JOBOBJECT_BASIC_LIMIT_INFORMATION) == 64
        assert ctypes.sizeof(security._IO_COUNTERS) == 48
        assert ctypes.sizeof(security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.LimitFlags.offset == 16
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.MinimumWorkingSetSize.offset == 24
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.MaximumWorkingSetSize.offset == 32
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.ActiveProcessLimit.offset == 40
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.Affinity.offset == 48
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.PriorityClass.offset == 56
        assert security._JOBOBJECT_BASIC_LIMIT_INFORMATION.SchedulingClass.offset == 60
        assert security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION.IoInfo.offset == 64
        assert security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION.ProcessMemoryLimit.offset == 112
        assert security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION.JobMemoryLimit.offset == 120
        assert security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION.PeakProcessMemoryUsed.offset == 128
        assert security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION.PeakJobMemoryUsed.offset == 136


def test_load_win32_kernel32_configures_explicit_64bit_signatures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    fake = _FakeKernel32()
    windll_calls: list[tuple[str, bool]] = []

    def _fake_windll(name: str, *, use_last_error: bool = False):
        windll_calls.append((name, use_last_error))
        return fake

    monkeypatch.setattr(ctypes, "WinDLL", _fake_windll, raising=False)
    loaded = security._load_win32_kernel32()

    assert loaded is fake
    assert windll_calls == [("kernel32", True)]
    assert fake.CreateJobObjectW.argtypes == [ctypes.c_void_p, ctypes.c_void_p]
    assert fake.CreateJobObjectW.restype is ctypes.c_void_p
    assert fake.SetInformationJobObject.argtypes == [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    assert fake.SetInformationJobObject.restype is ctypes.c_int32
    assert fake.AssignProcessToJobObject.argtypes == [ctypes.c_void_p, ctypes.c_void_p]
    assert fake.AssignProcessToJobObject.restype is ctypes.c_int32
    assert fake.GetCurrentProcess.argtypes == []
    assert fake.GetCurrentProcess.restype is ctypes.c_void_p
    assert fake.CloseHandle.argtypes == [ctypes.c_void_p]
    assert fake.CloseHandle.restype is ctypes.c_int32


def test_limit_pdf_worker_memory_windows_creates_and_retains_job_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import sys

    fake = _FakeKernel32(job_handle=0x0000_0001_2345_6789, process_handle=0xFFFF_FFFF_FFFF_FFFF)
    monkeypatch.setattr(security, "_WORKER_JOB_HANDLE", None)
    monkeypatch.setattr(security, "_load_win32_kernel32", lambda: fake)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "resource", None)

    security.limit_pdf_worker_memory()

    assert security._WORKER_JOB_HANDLE == 0x0000_0001_2345_6789
    assert fake.create_calls == [(None, None)]
    assert fake.assign_calls == [(0x0000_0001_2345_6789, 0xFFFF_FFFF_FFFF_FFFF)]
    assert fake.close_calls == []
    assert fake.set_info_calls == [{
        "job": 0x0000_0001_2345_6789,
        "info_class": 9,
        "info_size": ctypes.sizeof(security._JOBOBJECT_EXTENDED_LIMIT_INFORMATION),
        "limit_flags": 0x00002100,
        "process_memory_limit": security.PDF_WORKER_MEMORY_BYTES,
    }]

    # Updating an already-assigned process updates limits in place without closing the handle.
    updated_limit = 512 * 1024 * 1024
    handle = security._apply_windows_job_limit(updated_limit, kernel32=fake)
    assert handle == 0x0000_0001_2345_6789
    assert len(fake.create_calls) == 1
    assert len(fake.assign_calls) == 1
    assert fake.close_calls == []
    assert len(fake.set_info_calls) == 2
    assert fake.set_info_calls[1]["job"] == 0x0000_0001_2345_6789
    assert fake.set_info_calls[1]["limit_flags"] == 0x00002100
    assert fake.set_info_calls[1]["process_memory_limit"] == updated_limit


def test_apply_windows_job_limit_closes_handle_on_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    # 1. CreateJobObjectW fails: raises OSError with Win32 error, never calls CloseHandle.
    err_box = [5]
    monkeypatch.setattr(ctypes, "get_last_error", lambda: err_box[0], raising=False)
    monkeypatch.setattr(security, "_WORKER_JOB_HANDLE", None)
    fake_create_fail = _FakeKernel32(job_handle=0, last_error_box=err_box)
    with pytest.raises(OSError, match="CreateJobObjectW failed") as exc_create:
        security._apply_windows_job_limit(kernel32=fake_create_fail)
    assert exc_create.value.errno == 5
    assert fake_create_fail.close_calls == []
    assert security._WORKER_JOB_HANDLE is None

    # 2. SetInformationJobObject fails: captures error BEFORE CloseHandle resets it.
    err_box[0] = 87
    fake_set_fail = _FakeKernel32(
        job_handle=0xCAFE_BABE_0001,
        set_info_ok=False,
        last_error_box=err_box,
    )
    with pytest.raises(OSError, match="SetInformationJobObject failed") as exc_set:
        security._apply_windows_job_limit(kernel32=fake_set_fail)
    assert exc_set.value.errno == 87
    assert fake_set_fail.close_calls == [0xCAFE_BABE_0001]
    assert fake_set_fail.assign_calls == []
    assert security._WORKER_JOB_HANDLE is None

    # 3. AssignProcessToJobObject fails: captures error BEFORE CloseHandle resets it.
    err_box[0] = 5
    fake_assign_fail = _FakeKernel32(
        job_handle=0xCAFE_BABE_0002,
        assign_ok=False,
        last_error_box=err_box,
    )
    with pytest.raises(OSError, match="AssignProcessToJobObject failed") as exc_assign:
        security._apply_windows_job_limit(kernel32=fake_assign_fail)
    assert exc_assign.value.errno == 5
    assert fake_assign_fail.close_calls == [0xCAFE_BABE_0002]
    assert security._WORKER_JOB_HANDLE is None

    # 4. Updating an existing active job fails: must NOT close the live KILL_ON_JOB_CLOSE handle.
    err_box[0] = 87
    monkeypatch.setattr(security, "_WORKER_JOB_HANDLE", 0xCAFE_BABE_0003)
    fake_update_fail = _FakeKernel32(set_info_ok=False, last_error_box=err_box)
    with pytest.raises(OSError, match="SetInformationJobObject failed") as exc_update:
        security._apply_windows_job_limit(kernel32=fake_update_fail)
    assert exc_update.value.errno == 87
    assert fake_update_fail.close_calls == []
    assert security._WORKER_JOB_HANDLE == 0xCAFE_BABE_0003

    # 5. Non-positive or boolean limit_bytes is rejected before invoking kernel32.
    monkeypatch.setattr(security, "_WORKER_JOB_HANDLE", None)
    for bad_limit in (0, -1024, True):
        with pytest.raises(ValueError):
            security._apply_windows_job_limit(bad_limit, kernel32=fake_create_fail)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("platform_name", "darwin_vsize", "existing_rlimit", "expected_limit"),
    [
        ("darwin", 2 * 1024**3, (-1, -1), security.PDF_WORKER_MEMORY_BYTES + 2 * 1024**3),
        ("darwin", 2 * 1024**3, (512 * 1024**2, -1), 512 * 1024**2),
        ("linux", 2 * 1024**3, (-1, -1), security.PDF_WORKER_MEMORY_BYTES),
        ("linux", 2 * 1024**3, (-1, 256 * 1024**2), 256 * 1024**2),
    ],
)
def test_limit_pdf_worker_memory_preserves_unix_rlimit_behavior(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    darwin_vsize: int,
    existing_rlimit: tuple[int, int],
    expected_limit: int,
) -> None:
    import sys
    import types

    darwin_calls = 0

    def _fake_darwin_virtual_size() -> int:
        nonlocal darwin_calls
        darwin_calls += 1
        return darwin_vsize

    setrlimit_calls: list[tuple[int, tuple[int, int]]] = []
    fake_resource = types.SimpleNamespace(
        RLIMIT_AS=9,
        RLIM_INFINITY=-1,
        getrlimit=lambda kind: existing_rlimit,
        setrlimit=lambda kind, limits: setrlimit_calls.append((kind, limits)),
    )

    monkeypatch.setattr(sys, "platform", platform_name)
    monkeypatch.setattr(security, "_darwin_virtual_size", _fake_darwin_virtual_size)
    monkeypatch.setitem(sys.modules, "resource", fake_resource)

    security.limit_pdf_worker_memory()

    assert setrlimit_calls == [(9, (expected_limit, expected_limit))]
    assert darwin_calls == (1 if platform_name == "darwin" else 0)


# ---------------------------------------------------------------------------
# DOCX / OOXML trust-boundary security tests
# ---------------------------------------------------------------------------

_MINIMAL_CONTENT_TYPES = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    b'<Default Extension="xml" ContentType="application/xml"/>'
    b'<Override PartName="/word/document.xml" '
    b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    b"</Types>"
)

_MINIMAL_DOCUMENT_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    b"<w:body><w:p><w:r><w:t>H\xe1\xbb\xa3p \xc4\x91\xe1\xbb\x93ng m\xe1\xba\xabu</w:t></w:r></w:p></w:body>"
    b"</w:document>"
)


def _build_zip_bytes(
    entries: list[tuple[str | object, bytes]],
    *,
    compression: int | None = None,
) -> bytes:
    import zipfile

    comp = zipfile.ZIP_DEFLATED if compression is None else compression
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=comp) as zf:
        for name_or_info, content in entries:
            if isinstance(name_or_info, zipfile.ZipInfo):
                zf.writestr(name_or_info, content)
            else:
                zf.writestr(str(name_or_info), content)
    return buf.getvalue()


def _build_minimal_docx(
    extra_entries: list[tuple[str | object, bytes]] | None = None,
    *,
    content_types: bytes | None = _MINIMAL_CONTENT_TYPES,
    document_xml: bytes | None = _MINIMAL_DOCUMENT_XML,
    compression: int | None = None,
) -> bytes:
    entries: list[tuple[str | object, bytes]] = []
    if content_types is not None:
        entries.append(("[Content_Types].xml", content_types))
    if document_xml is not None:
        entries.append(("word/document.xml", document_xml))
    if extra_entries:
        entries.extend(extra_entries)
    return _build_zip_bytes(entries, compression=compression)


def test_docx_error_status_codes_and_max_form_fields() -> None:
    expected_docx = {
        "INVALID_DOCX_MAGIC": 400,
        "CORRUPT_DOCX": 400,
        "UNSUPPORTED_DOC_FORMAT": 400,
        "MODIFIED_MUST_BE_PDF": 400,
        "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX": 400,
        "ENCRYPTED_DOCX": 422,
        "MACRO_ENABLED_DOCX": 422,
        "DOCX_RESOURCE_LIMIT": 413,
        "DOCX_CONVERSION_FAILED": 500,
    }
    assert security.DOCX_ERROR_STATUS_CODES == expected_docx
    assert len(ERROR_STATUS_CODES) == 10
    assert security.MAX_FORM_FIELDS == 6

    for code, expected_status in expected_docx.items():
        assert security.get_error_status_code(code) == expected_status
        err = PdfSecurityError(f"err {code}", error_code=code)
        assert err.status_code == expected_status

    assert security.get_error_status_code("UNKNOWN_CODE", default=418) == 418

    # Multipart accepts 6 form fields + 2 files (e.g. ocr_mode, ocr_lang, visual_scope, visual_dpi, docx_mode, extra).
    async def _parse_six_fields() -> int:
        parts = [
            _multipart_part("original_file", b"%PDF-1.7", file=True),
            _multipart_part("modified_file", b"%PDF-1.7", file=True),
            _multipart_part("ocr_mode", b"auto"),
            _multipart_part("ocr_lang", b"vie+eng"),
            _multipart_part("visual_scope", b"changed_only"),
            _multipart_part("visual_dpi", b"120"),
            _multipart_part("docx_mode", b"auto"),
            _multipart_part("extra_opt", b"1"),
        ]

        async def stream():
            for part in parts:
                yield part
            yield b"--test--\r\n"

        async with security.read_multipart_in_memory(stream(), {b"boundary": b"test"}, 64) as form:
            return len(form.multi_items())

    assert asyncio.run(_parse_six_fields()) == 8


def test_detect_document_format_handles_pdf_docx_ole2_macro_and_spoof(
    sample_contract_original_bytes: bytes,
) -> None:
    valid_docx = _build_minimal_docx()

    # 1. Valid PDF on both sides
    assert security.detect_document_format(sample_contract_original_bytes, "a.pdf", side="original") == "pdf"
    assert security.detect_document_format(sample_contract_original_bytes, "b.pdf", side="modified") == "pdf"

    # 2. Valid DOCX on original (normal .docx and renamed .pdf)
    assert security.detect_document_format(valid_docx, "contract.docx", side="original") == "docx"
    assert security.detect_document_format(valid_docx, "renamed.pdf", side="original") == "docx"

    # 3. Valid DOCX on modified -> MODIFIED_MUST_BE_PDF (400)
    with pytest.raises(PdfSecurityError) as exc_mod_docx:
        security.detect_document_format(valid_docx, "contract.docx", side="modified")
    assert exc_mod_docx.value.error_code == "MODIFIED_MUST_BE_PDF"
    assert exc_mod_docx.value.status_code == 400

    # 4. Encrypted OLE2 .docx -> ENCRYPTED_DOCX (422) on original, MODIFIED_MUST_BE_PDF (400) on modified
    ole2_encrypted_utf16 = security.OLE2_MAGIC + b"\x00" * 32 + "EncryptedPackage".encode("utf-16-le")
    ole2_encinfo_utf16 = security.OLE2_MAGIC + b"\x00" * 32 + "EncryptionInfo".encode("utf-16-le")
    ole2_ext_only = security.OLE2_MAGIC + b"\x00" * 64
    for payload, fname in [
        (ole2_encrypted_utf16, "secret.docx"),
        (ole2_encrypted_utf16, "secret.bin"),
        (ole2_encinfo_utf16, "secret.docx"),
        (ole2_ext_only, "secret.docx"),
    ]:
        with pytest.raises(PdfSecurityError) as exc_enc:
            security.detect_document_format(payload, fname, side="original")
        assert exc_enc.value.error_code == "ENCRYPTED_DOCX"
        assert exc_enc.value.status_code == 422

    with pytest.raises(PdfSecurityError) as exc_mod_enc:
        security.detect_document_format(ole2_encrypted_utf16, "secret.docx", side="modified")
    assert exc_mod_enc.value.error_code == "MODIFIED_MUST_BE_PDF"
    assert exc_mod_enc.value.status_code == 400

    # 5. Legacy .doc -> UNSUPPORTED_DOC_FORMAT (400) with Save As .docx guidance on original
    ole2_doc_utf16 = security.OLE2_MAGIC + b"\x00" * 32 + "WordDocument".encode("utf-16-le")
    ole2_doc_ext = security.OLE2_MAGIC + b"\x00" * 64
    for payload, fname in [
        (ole2_doc_utf16, "legacy.doc"),
        (ole2_doc_utf16, "legacy.bin"),
        (ole2_doc_ext, "legacy.doc"),
    ]:
        with pytest.raises(PdfSecurityError) as exc_doc:
            security.detect_document_format(payload, fname, side="original")
        assert exc_doc.value.error_code == "UNSUPPORTED_DOC_FORMAT"
        assert exc_doc.value.status_code == 400
        assert "Save As" in exc_doc.value.message
        assert ".docx" in exc_doc.value.message

    with pytest.raises(PdfSecurityError) as exc_mod_doc:
        security.detect_document_format(ole2_doc_utf16, "legacy.doc", side="modified")
    assert exc_mod_doc.value.error_code == "MODIFIED_MUST_BE_PDF"
    assert exc_mod_doc.value.status_code == 400

    # 6. Macro .docm / vbaProject.bin / vbaData.xml -> MACRO_ENABLED_DOCX (422)
    docm_vba = _build_minimal_docx(extra_entries=[("word/vbaProject.bin", b"VBA")])
    docm_vbadata = _build_minimal_docx(extra_entries=[("word/vbaData.xml", b"<vbaData/>")])
    for payload, fname in [
        (valid_docx, "macro.docm"),
        (docm_vba, "sneaky.docx"),
        (docm_vbadata, "sneaky.docx"),
    ]:
        with pytest.raises(PdfSecurityError) as exc_macro:
            security.detect_document_format(payload, fname, side="original")
        assert exc_macro.value.error_code == "MACRO_ENABLED_DOCX"
        assert exc_macro.value.status_code == 422

    # 7. Spoofed .pdf files MUST keep INVALID_PDF_MAGIC (400) on both sides
    non_ooxml_zip = _build_zip_bytes([("hello.txt", b"just a zip")])
    for spoof in (
        b"PK\x03\x04zip-archive-spoof",
        non_ooxml_zip,
        b"plain text not a pdf",
        security.OLE2_MAGIC + b"\x00" * 64,
    ):
        for side in ("original", "modified"):
            with pytest.raises(PdfSecurityError) as exc_spoof:
                security.detect_document_format(spoof, "spoof.pdf", side=side)  # type: ignore[arg-type]
            assert exc_spoof.value.error_code == "INVALID_PDF_MAGIC"
            assert exc_spoof.value.status_code == 400

    # 8. Plain text with .docx extension -> INVALID_DOCX_MAGIC (400)
    with pytest.raises(PdfSecurityError) as exc_bad_docx:
        security.detect_document_format(b"not a zip", "fake.docx", side="original")
    assert exc_bad_docx.value.error_code == "INVALID_DOCX_MAGIC"
    assert exc_bad_docx.value.status_code == 400

    # 9. Empty, oversized, and invalid side
    with pytest.raises(PdfSecurityError) as exc_empty:
        security.detect_document_format(b"", "empty.docx", side="original")
    assert exc_empty.value.error_code == "EMPTY_FILE"

    with pytest.raises(PdfSecurityError) as exc_big:
        security.detect_document_format(valid_docx, "big.docx", side="original", max_bytes=16)
    assert exc_big.value.error_code == "FILE_TOO_LARGE"
    assert exc_big.value.status_code == 413

    with pytest.raises(ValueError):
        security.detect_document_format(valid_docx, "a.docx", side="other")  # type: ignore[arg-type]


def test_validate_docx_bytes_checks_magic_size_ole2_and_macro() -> None:
    valid_docx = _build_minimal_docx()
    assert security.validate_docx_bytes(valid_docx, "ok.docx") == valid_docx
    assert isinstance(security.validate_docx_bytes(bytearray(valid_docx), "ok.docx"), bytes)

    with pytest.raises(PdfSecurityError) as exc_empty:
        security.validate_docx_bytes(b"", "empty.docx")
    assert exc_empty.value.error_code == "EMPTY_FILE"

    with pytest.raises(PdfSecurityError) as exc_big:
        security.validate_docx_bytes(valid_docx, "big.docx", max_bytes=32)
    assert exc_big.value.error_code == "FILE_TOO_LARGE"
    assert exc_big.value.status_code == 413

    with pytest.raises(PdfSecurityError) as exc_type:
        security.validate_docx_bytes("not-bytes")  # type: ignore[arg-type]
    assert exc_type.value.error_code == "CORRUPT_DOCX"

    with pytest.raises(PdfSecurityError) as exc_magic:
        security.validate_docx_bytes(b"%PDF-1.7\nnot docx", "a.docx")
    assert exc_magic.value.error_code == "INVALID_DOCX_MAGIC"

    with pytest.raises(PdfSecurityError) as exc_docm:
        security.validate_docx_bytes(valid_docx, "macro.docm")
    assert exc_docm.value.error_code == "MACRO_ENABLED_DOCX"
    assert exc_docm.value.status_code == 422

    ole2_enc = security.OLE2_MAGIC + "EncryptedPackage".encode("utf-16-le")
    with pytest.raises(PdfSecurityError) as exc_enc:
        security.validate_docx_bytes(ole2_enc, "locked.docx")
    assert exc_enc.value.error_code == "ENCRYPTED_DOCX"
    assert exc_enc.value.status_code == 422

    ole2_doc = security.OLE2_MAGIC + "WordDocument".encode("utf-16-le")
    with pytest.raises(PdfSecurityError) as exc_doc:
        security.validate_docx_bytes(ole2_doc, "old.doc")
    assert exc_doc.value.error_code == "UNSUPPORTED_DOC_FORMAT"
    assert exc_doc.value.status_code == 400
    assert "Save As" in exc_doc.value.message


def test_open_docx_zip_safely_accepts_valid_and_rels_target() -> None:
    valid_docx = _build_minimal_docx()
    with security.open_docx_zip_safely(valid_docx, "contract.docx") as zf:
        assert "word/document.xml" in zf.namelist()

    # Alternate main document resolved via _rels/.rels officeDocument relationship
    rels_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" '
        b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        b'Target="/word/main_doc.xml"/>'
        b"</Relationships>"
    )
    alt_docx = _build_minimal_docx(
        document_xml=None,
        extra_entries=[
            ("_rels/.rels", rels_xml),
            ("word/main_doc.xml", _MINIMAL_DOCUMENT_XML),
        ],
    )
    with security.open_docx_zip_safely(alt_docx, "alt.docx") as zf:
        assert "word/main_doc.xml" in zf.namelist()


def test_open_docx_zip_safely_rejects_zip_bombs_and_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import zipfile

    # 1. Entry count exceeded
    monkeypatch.setattr(security, "MAX_DOCX_ENTRIES", 5)
    many_entries = _build_minimal_docx(
        extra_entries=[(f"word/part{i}.xml", b"<x/>") for i in range(5)],
    )
    with pytest.raises(PdfSecurityError) as exc_entries:
        security.open_docx_zip_safely(many_entries, "many.docx")
    assert exc_entries.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_entries.value.status_code == 413
    monkeypatch.setattr(security, "MAX_DOCX_ENTRIES", 2_000)

    # 2. Single member exceeds MAX_DOCX_MEMBER_BYTES
    monkeypatch.setattr(security, "MAX_DOCX_MEMBER_BYTES", 2048)
    big_member = _build_minimal_docx(
        extra_entries=[("word/media/blob.bin", b"A" * 4096)],
        compression=zipfile.ZIP_STORED,
    )
    with pytest.raises(PdfSecurityError) as exc_member:
        security.open_docx_zip_safely(big_member, "member_bomb.docx")
    assert exc_member.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_member.value.status_code == 413

    # 3. Total uncompressed across members exceeds MAX_DOCX_UNCOMPRESSED_BYTES
    monkeypatch.setattr(security, "MAX_DOCX_MEMBER_BYTES", 4096)
    monkeypatch.setattr(security, "MAX_DOCX_UNCOMPRESSED_BYTES", 6000)
    total_bomb = _build_minimal_docx(
        extra_entries=[
            ("word/media/a.bin", b"A" * 3000),
            ("word/media/b.bin", b"B" * 3500),
        ],
        compression=zipfile.ZIP_STORED,
    )
    with pytest.raises(PdfSecurityError) as exc_total:
        security.open_docx_zip_safely(total_bomb, "total_bomb.docx")
    assert exc_total.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_total.value.status_code == 413

    # Restore limits and test compression ratio > 100:1 when size > 65_536
    monkeypatch.setattr(security, "MAX_DOCX_MEMBER_BYTES", 16 * 1024 * 1024)
    monkeypatch.setattr(security, "MAX_DOCX_UNCOMPRESSED_BYTES", 64 * 1024 * 1024)
    ratio_bomb = _build_minimal_docx(
        extra_entries=[("word/media/zeros.bin", b"\x00" * (200 * 1024))],
        compression=zipfile.ZIP_DEFLATED,
    )
    with pytest.raises(PdfSecurityError) as exc_ratio:
        security.open_docx_zip_safely(ratio_bomb, "ratio_bomb.docx")
    assert exc_ratio.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_ratio.value.status_code == 413

    # Small member <= DOCX_COMPRESSION_RATIO_MIN_BYTES is exempt from ratio check
    small_compressible = _build_minimal_docx(
        extra_entries=[("word/media/small_zeros.bin", b"\x00" * 32_768)],
        compression=zipfile.ZIP_DEFLATED,
    )
    with security.open_docx_zip_safely(small_compressible, "ok_small.docx") as zf:
        assert "word/media/small_zeros.bin" in zf.namelist()


@pytest.mark.parametrize(
    "bad_path",
    [
        "../evil.xml",
        "word/../../etc/passwd",
        "/etc/passwd",
        "word\\document2.xml",
        "C:/Windows/evil.xml",
        "./word/extra.xml",
    ],
)
def test_open_docx_zip_safely_rejects_path_traversal(bad_path: str) -> None:
    import zipfile

    info = zipfile.ZipInfo()
    info.filename = bad_path
    malicious = _build_minimal_docx(extra_entries=[(info, b"<x/>")])
    with pytest.raises(PdfSecurityError) as exc:
        security.open_docx_zip_safely(malicious, "traversal.docx")
    assert exc.value.error_code == "CORRUPT_DOCX"
    assert exc.value.status_code == 400


def test_open_docx_zip_safely_rejects_null_byte_in_raw_zip_member_name() -> None:
    base = _build_minimal_docx(extra_entries=[("word/partX.xml", b"<x/>")])
    # Inject a literal NUL byte into both local and central directory filename fields.
    null_zip = base.replace(b"word/partX.xml", b"word/part\x00.xml")
    with pytest.raises(PdfSecurityError) as exc:
        security.open_docx_zip_safely(null_zip, "null_member.docx")
    assert exc.value.error_code == "CORRUPT_DOCX"
    assert exc.value.status_code == 400


def test_open_docx_zip_safely_rejects_symlink_duplicate_encrypted_macro_and_xxe() -> None:
    import stat
    import zipfile

    # 1. Symlink entry
    link_info = zipfile.ZipInfo("word/link.xml")
    link_info.create_system = 3
    link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
    symlink_docx = _build_minimal_docx(extra_entries=[(link_info, b"/etc/passwd")])
    with pytest.raises(PdfSecurityError) as exc_link:
        security.open_docx_zip_safely(symlink_docx, "symlink.docx")
    assert exc_link.value.error_code == "CORRUPT_DOCX"
    assert exc_link.value.status_code == 400

    # 2. Duplicate entries (exact and case-colliding)
    for dup_name in ("word/document.xml", "word/Document.xml"):
        dup_docx = _build_minimal_docx(extra_entries=[(dup_name, _MINIMAL_DOCUMENT_XML)])
        with pytest.raises(PdfSecurityError) as exc_dup:
            security.open_docx_zip_safely(dup_docx, "dup.docx")
        assert exc_dup.value.error_code == "CORRUPT_DOCX"
        assert exc_dup.value.status_code == 400

    # 3. Encrypted ZIP entry flag bit (patch central directory flag_bits |= 0x1)
    raw_extra_docx = bytearray(_build_minimal_docx(extra_entries=[("word/extra.xml", b"<x/>")]))
    cd_marker = b"PK\x01\x02"
    cd_pos = raw_extra_docx.rfind(cd_marker)
    assert cd_pos != -1
    raw_extra_docx[cd_pos + 8] |= 0x01
    with pytest.raises(PdfSecurityError) as exc_enc:
        security.open_docx_zip_safely(bytes(raw_extra_docx), "enc_entry.docx")
    assert exc_enc.value.error_code == "ENCRYPTED_DOCX"
    assert exc_enc.value.status_code == 422

    # 4. Macro via vbaProject.bin, vbaData.xml, and macroEnabled Content-Type
    macro_ct = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Override PartName="/word/document.xml" '
        b'ContentType="application/vnd.ms-word.document.macroEnabled.main+xml"/>'
        b"</Types>"
    )
    for macro_bytes in (
        _build_minimal_docx(extra_entries=[("word/vbaProject.bin", b"VBA")]),
        _build_minimal_docx(extra_entries=[("word/vbaData.xml", b"<vbaData/>")]),
        _build_minimal_docx(content_types=macro_ct),
    ):
        with pytest.raises(PdfSecurityError) as exc_macro:
            security.open_docx_zip_safely(macro_bytes, "macro.docx")
        assert exc_macro.value.error_code == "MACRO_ENABLED_DOCX"
        assert exc_macro.value.status_code == 422

    # 5. Missing required OOXML parts
    missing_ct = _build_minimal_docx(content_types=None)
    missing_doc = _build_minimal_docx(document_xml=None)
    for broken in (missing_ct, missing_doc, b"PK\x03\x04truncated-zip"):
        with pytest.raises(PdfSecurityError) as exc_broken:
            security.open_docx_zip_safely(broken, "broken.docx")
        assert exc_broken.value.error_code == "CORRUPT_DOCX"
        assert exc_broken.value.status_code == 400

    # 6. XXE / DTD in XML parts rejected by open_docx_zip_safely
    xxe_doc = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<w:document>&xxe;</w:document>"
    )
    xxe_in_doc = _build_minimal_docx(document_xml=xxe_doc)
    xxe_in_header = _build_minimal_docx(extra_entries=[("word/header1.xml", xxe_doc)])
    for xxe_bytes in (xxe_in_doc, xxe_in_header):
        with pytest.raises(PdfSecurityError) as exc_xxe:
            security.open_docx_zip_safely(xxe_bytes, "xxe.docx")
        assert exc_xxe.value.error_code == "CORRUPT_DOCX"
        assert exc_xxe.value.status_code == 400


def test_open_docx_zip_safely_closes_handle_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import zipfile

    closed: list[bool] = []
    real_zipfile = zipfile.ZipFile

    class _SpyZipFile(real_zipfile):
        def close(self) -> None:
            closed.append(True)
            super().close()

    monkeypatch.setattr(security.zipfile, "ZipFile", _SpyZipFile)
    bad_docx = _build_minimal_docx(document_xml=None)
    with pytest.raises(PdfSecurityError) as exc:
        security.open_docx_zip_safely(bad_docx, "bad.docx")
    assert exc.value.error_code == "CORRUPT_DOCX"
    assert len(closed) >= 1


def test_read_docx_zip_member_limited_enforces_streaming_size_budget_and_spoofed_ratio() -> None:
    import zipfile
    from pdf_checker.models import WorkBudget

    payload_a = b"X" * 100_000
    payload_b = b"Y" * 50_000
    archive = _build_zip_bytes(
        [("a.bin", payload_a), ("b.bin", payload_b)],
        compression=zipfile.ZIP_STORED,
    )
    with zipfile.ZipFile(io.BytesIO(archive), "r") as zf:
        # 1. Valid multi-chunk streaming read deducts from shared WorkBudget
        budget = WorkBudget(120_000)
        read_a = security.read_docx_zip_member_limited(zf, zf.getinfo("a.bin"), budget=budget)
        assert read_a == payload_a
        assert budget.remaining == 20_000

        # 2. Reading second member exhausts shared WorkBudget
        with pytest.raises(PdfSecurityError) as exc_budget:
            security.read_docx_zip_member_limited(zf, zf.getinfo("b.bin"), budget=budget)
        assert exc_budget.value.error_code == "DOCX_RESOURCE_LIMIT"
        assert exc_budget.value.status_code == 413

        # 3. Per-member limit enforced
        with pytest.raises(PdfSecurityError) as exc_member:
            security.read_docx_zip_member_limited(zf, "a.bin", max_member_bytes=50_000)
        assert exc_member.value.error_code == "DOCX_RESOURCE_LIMIT"
        assert exc_member.value.status_code == 413

    # 4. Deflated member exceeding 100:1 compression ratio rejected immediately
    bomb_zip = _build_zip_bytes([("bomb.xml", b"\x00" * (200 * 1024))], compression=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(io.BytesIO(bomb_zip), "r") as zf:
        info = zf.getinfo("bomb.xml")
        with pytest.raises(PdfSecurityError) as exc_ratio:
            security.read_docx_zip_member_limited(zf, info, budget=WorkBudget(10 * 1024 * 1024))
        assert exc_ratio.value.error_code == "DOCX_RESOURCE_LIMIT"
        assert exc_ratio.value.status_code == 413

        # Spoofed central directory file_size mismatches CRC and is rejected as CORRUPT_DOCX
        info.file_size = 10
        with pytest.raises(PdfSecurityError) as exc_crc:
            security.read_docx_zip_member_limited(zf, info, budget=WorkBudget(10 * 1024 * 1024))
        assert exc_crc.value.error_code == "CORRUPT_DOCX"
        assert exc_crc.value.status_code == 400

    # 5. Streaming guard aborts early when actual stream yields more bytes than header claims
    class _StreamingSpoofZip:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks
            self.reads = 0

        def open(self, _info, _mode="r"):
            outer = self

            class _Stream:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self, _size=-1) -> bytes:
                    outer.reads += 1
                    return outer._chunks.pop(0) if outer._chunks else b""

            return _Stream()

    spoof_info = zipfile.ZipInfo("word/spoof.xml")
    spoof_info.file_size = 100  # Claims tiny size in header
    spoof_info.compress_size = 500  # 500 * 100 = 50_000 max allowed once > 65_536

    # Exceeds actual compression ratio on chunk 2 (131_072 > 65_536 and > 50_000)
    fake_ratio_zf = _StreamingSpoofZip([b"A" * security.UPLOAD_CHUNK_SIZE for _ in range(10)])
    with pytest.raises(PdfSecurityError) as exc_stream_ratio:
        security.read_docx_zip_member_limited(
            fake_ratio_zf,  # type: ignore[arg-type]
            spoof_info,
            budget=WorkBudget(10 * 1024 * 1024),
        )
    assert exc_stream_ratio.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_stream_ratio.value.status_code == 413
    assert fake_ratio_zf.reads == 2

    # Exceeds max_member_bytes on chunk 1
    fake_size_zf = _StreamingSpoofZip([b"B" * security.UPLOAD_CHUNK_SIZE for _ in range(5)])
    with pytest.raises(PdfSecurityError) as exc_stream_size:
        security.read_docx_zip_member_limited(
            fake_size_zf,  # type: ignore[arg-type]
            spoof_info,
            max_member_bytes=1024,
        )
    assert exc_stream_size.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_stream_size.value.status_code == 413
    assert fake_size_zf.reads == 1


def test_parse_ooxml_xml_safely_handles_boms_blocks_dtd_and_bounds_depth_and_nodes() -> None:
    import codecs
    from pdf_checker.models import WorkBudget

    sample = '<?xml version="1.0" encoding="UTF-8"?><root><child>Xin chào</child></root>'

    # 1. Valid encodings & BOMs
    for raw in (
        sample.encode("utf-8"),
        codecs.BOM_UTF8 + sample.encode("utf-8"),
        codecs.BOM_UTF16_LE + sample.encode("utf-16-le"),
        codecs.BOM_UTF16_BE + sample.encode("utf-16-be"),
        sample.encode("utf-16-le"),
        sample.encode("utf-16-be"),
    ):
        root = security.parse_ooxml_xml_safely(raw, part_name="word/document.xml")
        assert root.tag == "root"
        assert root[0].text == "Xin chào"

    # 2. Blocks <!DOCTYPE and <!ENTITY across case variants and UTF-16 encodings
    dtd_xml = '<?xml version="1.0"?><!DOCTYPE root [<!ENTITY a "1">]><root/>'
    entity_only = '<?xml version="1.0"?><!entity x "y"><root/>'
    for bad_raw in (
        dtd_xml.encode("utf-8"),
        entity_only.encode("utf-8"),
        codecs.BOM_UTF8 + dtd_xml.encode("utf-8"),
        codecs.BOM_UTF16_LE + dtd_xml.encode("utf-16-le"),
        codecs.BOM_UTF16_BE + dtd_xml.encode("utf-16-be"),
        b"",
        b"<unclosed>",
    ):
        with pytest.raises(PdfSecurityError) as exc:
            security.parse_ooxml_xml_safely(bad_raw, part_name="word/document.xml")
        assert exc.value.error_code == "CORRUPT_DOCX"
        assert exc.value.status_code == 400

    # 3. Enforces DOCX_MAX_XML_DEPTH (256 allowed, 257 rejected)
    depth_ok = ("<a>" * security.DOCX_MAX_XML_DEPTH + "</a>" * security.DOCX_MAX_XML_DEPTH).encode("utf-8")
    parsed_ok = security.parse_ooxml_xml_safely(depth_ok, part_name="deep_ok.xml")
    assert parsed_ok.tag == "a"

    depth_too_deep = (
        "<a>" * (security.DOCX_MAX_XML_DEPTH + 1) + "</a>" * (security.DOCX_MAX_XML_DEPTH + 1)
    ).encode("utf-8")
    with pytest.raises(PdfSecurityError) as exc_depth:
        security.parse_ooxml_xml_safely(depth_too_deep, part_name="too_deep.xml")
    assert exc_depth.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_depth.value.status_code == 413

    # 4. Enforces node_budget
    six_nodes = b"<root><a/><b/><c/><d/><e/></root>"
    assert security.parse_ooxml_xml_safely(six_nodes, node_budget=WorkBudget(6)).tag == "root"
    with pytest.raises(PdfSecurityError) as exc_nodes:
        security.parse_ooxml_xml_safely(six_nodes, node_budget=WorkBudget(5))
    assert exc_nodes.value.error_code == "DOCX_RESOURCE_LIMIT"
    assert exc_nodes.value.status_code == 413


def test_bomless_utf16_leading_whitespace_dtd_bypass_and_vml_preflight() -> None:
    from pdf_checker.models import WorkBudget

    # 1. Valid BOMless UTF-16-LE/BE XML with leading whitespace still parses cleanly.
    valid_ws_xml = " \t\n<root><child>Xin chào</child></root>"
    for enc in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
        parsed = security.parse_ooxml_xml_safely(valid_ws_xml.encode(enc), part_name="word/document.xml")
        assert parsed.tag == "root"
        assert parsed[0].text == "Xin chào"

    # 2. Exact PoC: BOMless UTF-16-LE/BE with leading whitespace + DOCTYPE / Billion Laughs / Parameter Entity.
    attack_templates = [
        '<!DOCTYPE a [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><a>&xxe;</a>',
        '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;"><!ENTITY lol3 "&lol2;&lol2;">]><lolz>&lol3;</lolz>',
        '<!DOCTYPE a [<!ENTITY % pe SYSTEM "file:///etc/passwd">%pe;]><a/>',
    ]
    for prefix in (" ", "\t", "\n", "\r\n"):
        for template in attack_templates:
            xml_str = prefix + template
            for enc in ("utf-16-le", "utf-16-be"):
                raw = xml_str.encode(enc)

                # Blocked by parse_ooxml_xml_safely
                with pytest.raises(PdfSecurityError) as exc_parse:
                    security.parse_ooxml_xml_safely(raw, part_name="word/document.xml")
                assert exc_parse.value.error_code == "CORRUPT_DOCX"
                assert exc_parse.value.status_code == 400

                # Blocked directly at C libexpat layer even when raw bytes bypass text decoder/regex
                with pytest.raises(PdfSecurityError) as exc_expat:
                    security._parse_xml_with_safe_expat(raw, "word/document.xml", WorkBudget(1000))
                assert exc_expat.value.error_code == "CORRUPT_DOCX"
                assert exc_expat.value.status_code == 400

                # Blocked by open_docx_zip_safely preflight
                evil_docx = _build_minimal_docx(document_xml=raw)
                with pytest.raises(PdfSecurityError) as exc_zip:
                    security.open_docx_zip_safely(evil_docx, "utf16_bypass.docx")
                assert exc_zip.value.error_code == "CORRUPT_DOCX"
                assert exc_zip.value.status_code == 400

    # 3. Any residual NUL character after decoding is rejected immediately.
    for nul_payload in (b"<root>\x00</root>", b"a\x00<!DOCTYPE x><x/>"):
        with pytest.raises(PdfSecurityError) as exc_nul:
            security.parse_ooxml_xml_safely(nul_payload, part_name="word/document.xml")
        assert exc_nul.value.error_code == "CORRUPT_DOCX"
        assert exc_nul.value.status_code == 400

    # 4. VML parts (word/drawings/vmlDrawing1.vml) are preflighted via safe Expat parser.
    valid_vml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<xml xmlns:v="urn:schemas-microsoft-com:vml"><v:shape id="s1"/></xml>'
    )
    ok_vml_docx = _build_minimal_docx(extra_entries=[("word/drawings/vmlDrawing1.vml", valid_vml)])
    with security.open_docx_zip_safely(ok_vml_docx, "ok_vml.docx") as zf:
        assert "word/drawings/vmlDrawing1.vml" in zf.namelist()

    vml_xxe_utf8 = (
        b'<!DOCTYPE vml [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<xml xmlns:v="urn:schemas-microsoft-com:vml">&xxe;</xml>'
    )
    vml_xxe_utf16 = (
        ' <!DOCTYPE vml [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<xml xmlns:v="urn:schemas-microsoft-com:vml">&xxe;</xml>'
    ).encode("utf-16-le")
    for bad_vml in (vml_xxe_utf8, vml_xxe_utf16):
        bad_vml_docx = _build_minimal_docx(extra_entries=[("word/drawings/vmlDrawing1.vml", bad_vml)])
        with pytest.raises(PdfSecurityError) as exc_vml:
            security.open_docx_zip_safely(bad_vml_docx, "bad_vml.docx")
        assert exc_vml.value.error_code == "CORRUPT_DOCX"
        assert exc_vml.value.status_code == 400
