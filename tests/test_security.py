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
