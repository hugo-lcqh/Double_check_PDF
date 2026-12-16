"""Trust-boundary security validators, resource limits, and safe PDF opener."""

from __future__ import annotations

import codecs
import ctypes
import math
import os
import re
import stat
import sys
import unicodedata
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
import zipfile
import zlib
from bisect import bisect_right
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager
from io import BytesIO
from pathlib import PurePosixPath, PureWindowsPath
from struct import Struct
from typing import TYPE_CHECKING, Any, Protocol

import pymupdf
from starlette.datastructures import FormData, Headers, UploadFile

if TYPE_CHECKING:
    from pdf_checker.models import DocumentFormat, DocumentSide, WorkBudget

try:
    from python_multipart.exceptions import MultipartParseError
    from python_multipart.multipart import MultipartParser, parse_options_header
except ImportError:  # python-multipart 0.0.12 used the original package name.
    from multipart.exceptions import MultipartParseError
    from multipart.multipart import MultipartParser, parse_options_header

PDF_MAGIC: bytes = b"%PDF-"
DOCX_MAGIC: bytes = b"PK\x03\x04"
OLE2_MAGIC: bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
UPLOAD_CHUNK_SIZE: int = 65_536
MAX_FILENAME_LENGTH: int = 180
MAX_OCR_LANG_SEGMENTS: int = 5
DEFAULT_FILENAME: str = "document.pdf"
DEFAULT_DOCX_FILENAME: str = "document.docx"

MAX_OCR_PAGES: int = 50
MAX_RENDER_AXIS_PX: int = 3000
MAX_CHARS_PER_PAGE: int = 500_000
MAX_TOTAL_CHARS: int = 10_000_000
MAX_PDF_OBJECTS = 100_000
MAX_PDF_STREAM_BYTES = 32 * 1024 * 1024
MAX_PDF_DECODED_BYTES = 128 * 1024 * 1024
MAX_PDF_PAGE_IMAGE_DECODED_BYTES = 128 * 1024 * 1024
MAX_PDF_TOTAL_IMAGE_DECODED_BYTES = 1024 * 1024 * 1024
MAX_PDF_IMAGE_PIXELS = 16_000_000
PDF_WORKER_MEMORY_BYTES = 1024 * 1024 * 1024
MIN_DPI: int = 72
MAX_DPI: int = 250
DEFAULT_DPI: int = 120

MAX_DOCX_ENTRIES: int = 2_000
MAX_DOCX_MEMBER_BYTES: int = 16 * 1024 * 1024
MAX_DOCX_UNCOMPRESSED_BYTES: int = 64 * 1024 * 1024
MAX_DOCX_COMPRESSION_RATIO: int = 100
DOCX_COMPRESSION_RATIO_MIN_BYTES: int = 65_536
DOCX_MAX_XML_NODES: int = 500_000
DOCX_MAX_XML_DEPTH: int = 256

_OCR_LANG_RE = re.compile(r"^[a-z]{3}(?:\+[a-z]{3})*\Z")


def _get_env_int(name: str, default: int, min_value: int, max_value: int) -> int:
    """Read an integer environment variable, falling back to default and clamping bounds."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(min_value, min(max_value, parsed))


def load_max_file_size_bytes() -> int:
    """Resolve max upload/PDF byte size from PDFCHECK_MAX_FILE_MB (clamped 1..200 MB)."""
    max_mb = _get_env_int("PDFCHECK_MAX_FILE_MB", default=50, min_value=1, max_value=200)
    return max_mb * 1024 * 1024


def load_max_pages() -> int:
    """Resolve max PDF page count from PDFCHECK_MAX_PAGES (clamped 1..500)."""
    return _get_env_int("PDFCHECK_MAX_PAGES", default=200, min_value=1, max_value=500)


MAX_FILE_SIZE_BYTES: int = load_max_file_size_bytes()
MAX_PAGES: int = load_max_pages()

ERROR_STATUS_CODES: dict[str, int] = {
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

DOCX_ERROR_STATUS_CODES: dict[str, int] = {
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


def get_error_status_code(error_code: str, default: int = 400) -> int:
    """Resolve HTTP status code across PDF and DOCX error status tables."""
    if error_code in ERROR_STATUS_CODES:
        return ERROR_STATUS_CODES[error_code]
    return DOCX_ERROR_STATUS_CODES.get(error_code, default)


class PdfSecurityError(ValueError):
    """Structured security or input validation error with HTTP status code mapping."""

    def __init__(
        self,
        message: str,
        error_code: str = "CORRUPT_PDF",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.status_code = (
            status_code
            if status_code is not None
            else get_error_status_code(error_code, 400)
        )


class AsyncReadableUpload(Protocol):
    """Minimal structural protocol matching FastAPI/Starlette UploadFile."""

    filename: str | None

    async def read(self, size: int = -1) -> bytes: ...


MAX_FORM_FILES = 2
MAX_FORM_FIELDS = 6
MAX_FORM_FIELD_BYTES = 1024
MAX_PART_HEADER_BYTES = 8192
MAX_MULTIPART_OVERHEAD = 64 * 1024
MAX_REPORT_JSON_ITEMS = 250_000
_JSON_STRUCTURE = re.compile(rb'["{}\[\],:]')
_JSON_STRING_SPECIAL = re.compile(rb'["\\]')


def payload_too_large() -> PdfSecurityError:
    return PdfSecurityError("Request payload exceeds the allowed limits.", "FILE_TOO_LARGE", 413)


def check_content_length(headers: Headers, limit: int) -> None:
    lengths = headers.getlist("content-length")
    if not lengths:
        return
    length = lengths[0]
    if len(lengths) != 1 or not length.isascii() or not length.isdecimal():
        raise PdfSecurityError("Invalid Content-Length header.", "INVALID_PAYLOAD")
    significant = length.lstrip("0") or "0"
    if len(significant) > len(str(limit)) or int(significant) > limit:
        raise payload_too_large()


def check_report_json_structure(body: bytes) -> None:
    """Bound JSON nesting and item count before the model decoder allocates objects."""
    position = depth = items = 0
    while match := _JSON_STRUCTURE.search(body, position):
        position = match.end()
        token = match.group()
        if token == b'"':
            while special := _JSON_STRING_SPECIAL.search(body, position):
                position = special.end()
                if special.group() == b'"':
                    break
                position += 1  # Skip the byte escaped by the backslash.
            else:
                return  # The JSON decoder reports unterminated strings.
        else:
            items += 1  # Structure and separators bound items, including unknown fields.
            if token in (b"[", b"{"):
                depth += 1
            elif token in (b"]", b"}"):
                depth -= 1
            if items > MAX_REPORT_JSON_ITEMS or depth > 32:
                raise payload_too_large()


def _invalid_multipart() -> PdfSecurityError:
    return PdfSecurityError("Invalid multipart form data.", "INVALID_PAYLOAD")


def _decode_form_value(value: bytes, charset: str) -> str:
    try:
        return value.decode(charset)
    except (LookupError, UnicodeDecodeError):
        return value.decode("latin-1")


@asynccontextmanager
async def read_multipart_in_memory(
    stream: AsyncIterator[bytes], options: dict[bytes, bytes], max_file_bytes: int,
) -> AsyncIterator[FormData]:
    """Stream bounded multipart parts into memory and close each buffer on every exit."""
    boundary = options.get(b"boundary", b"")
    if not 1 <= len(boundary) <= 70 or any(byte < 32 or byte > 126 for byte in boundary):
        raise _invalid_multipart()
    charset = options.get(b"charset", b"utf-8").decode("latin-1")
    items: list[tuple[str, str | UploadFile]] = []
    headers: list[tuple[bytes, bytes]] = []
    field, value = bytearray(), bytearray()
    name = ""
    filename: str | None = None
    buffer: BytesIO
    files = fields = header_bytes = 0
    complete = False

    def begin_part() -> None:
        nonlocal header_bytes
        if len(items) >= MAX_FORM_FILES + MAX_FORM_FIELDS:
            raise payload_too_large()
        headers.clear()
        header_bytes = 0

    def append_header(target: bytearray, data: bytes, start: int, end: int) -> None:
        nonlocal header_bytes
        header_bytes += end - start
        if header_bytes > MAX_PART_HEADER_BYTES:
            raise payload_too_large()
        target.extend(memoryview(data)[start:end])

    def end_header() -> None:
        headers.append((bytes(field).lower(), bytes(value)))
        field.clear()
        value.clear()

    def finish_headers() -> None:
        nonlocal name, filename, buffer, files, fields
        disposition = Headers(raw=headers).getlist("content-disposition")
        if len(disposition) != 1:
            raise _invalid_multipart()
        kind, params = parse_options_header(disposition[0])
        if kind != b"form-data" or not params.get(b"name"):
            raise _invalid_multipart()
        name = _decode_form_value(params[b"name"], charset)
        filename = _decode_form_value(params[b"filename"], charset) if b"filename" in params else None
        if filename is None:
            fields += 1
        else:
            files += 1
        if files > MAX_FORM_FILES or fields > MAX_FORM_FIELDS:
            raise payload_too_large()
        buffer = buffers.enter_context(BytesIO())

    def append_data(data: bytes, start: int, end: int) -> None:
        limit = MAX_FORM_FIELD_BYTES if filename is None else max_file_bytes
        if buffer.tell() + end - start > limit:
            raise payload_too_large()
        buffer.write(memoryview(data)[start:end])

    def end_part() -> None:
        if filename is None:
            items.append((name, _decode_form_value(buffer.getvalue(), charset)))
            buffer.close()
        else:
            size = buffer.tell()
            buffer.seek(0)
            items.append((name, UploadFile(
                buffer, filename=filename, size=size, headers=Headers(raw=headers.copy()),
            )))

    def end_form() -> None:
        nonlocal complete
        complete = True

    with ExitStack() as buffers:
        parser = MultipartParser(boundary, {
            "on_part_begin": begin_part,
            "on_header_field": lambda *args: append_header(field, *args),
            "on_header_value": lambda *args: append_header(value, *args),
            "on_header_end": end_header,
            "on_headers_finished": finish_headers,
            "on_part_data": append_data,
            "on_part_end": end_part,
            "on_end": end_form,
        })
        try:
            async for chunk in stream:
                for start in range(0, len(chunk), UPLOAD_CHUNK_SIZE):
                    parser.write(chunk[start:start + UPLOAD_CHUNK_SIZE])
        except MultipartParseError:
            raise _invalid_multipart() from None
        if not complete:
            raise _invalid_multipart()
        yield FormData(items)


def sanitize_filename(filename: str | None) -> str:
    """Sanitize a user-supplied filename for display/metadata use only.

    Normalizes Unicode to NFC, strips null bytes, Unicode control characters
    (category Cc, including ASCII < 0x20, 0x7F, and C1 0x80..0x9F), Unicode
    format characters (category Cf, e.g. Bidi overrides and zero-width marks),
    directory traversal segments across POSIX and Windows path styles, and
    leading dots. Caps output at 180 characters and falls back to 'document.pdf'.
    Never use the returned string to construct local filesystem paths.
    """
    if not filename or not isinstance(filename, str):
        return DEFAULT_FILENAME

    # Remove null bytes, Unicode control (Cc) and format (Cf, e.g. Bidi/ZW) chars
    # first so they cannot obscure separators or spoof filename display.
    cleaned = "".join(
        ch for ch in filename
        if ord(ch) >= 0x20 and ord(ch) != 0x7F and unicodedata.category(ch) not in {"Cc", "Cf"}
    )
    if not cleaned:
        return DEFAULT_FILENAME

    # Normalize decomposed macOS NFD filenames (e.g. Vietnamese diacritics) to NFC.
    cleaned = unicodedata.normalize("NFC", cleaned)

    # Extract basename across both Windows and POSIX path semantics.
    name = PureWindowsPath(cleaned).name
    name = PurePosixPath(name).name
    # Defensively remove any residual path separators or colon drive prefixes.
    name = name.replace("/", "").replace("\\", "")
    name = name.strip().lstrip(".").strip()

    if not name:
        return DEFAULT_FILENAME

    if len(name) > MAX_FILENAME_LENGTH:
        # Preserve short file extension (e.g. ".pdf") when possible.
        dot_idx = name.rfind(".")
        if 0 < dot_idx < len(name) - 1 and (len(name) - dot_idx) <= 10:
            ext = name[dot_idx:]
            stem_budget = MAX_FILENAME_LENGTH - len(ext)
            stem = name[:stem_budget].rstrip(". ")
            name = f"{stem}{ext}" if stem else name[:MAX_FILENAME_LENGTH]
        else:
            name = name[:MAX_FILENAME_LENGTH]
        name = name.strip().lstrip(".").strip()

    return name or DEFAULT_FILENAME


def validate_pdf_bytes(
    data: bytes,
    filename: str = DEFAULT_FILENAME,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> bytes:
    """Validate raw PDF payload size and strict %PDF- magic header."""
    safe_name = sanitize_filename(filename)

    if not isinstance(data, (bytes, bytearray)):
        raise PdfSecurityError(
            f"File '{safe_name}' payload must be bytes.",
            error_code="CORRUPT_PDF",
            status_code=400,
        )

    payload = bytes(data) if isinstance(data, bytearray) else data

    if len(payload) == 0:
        raise PdfSecurityError(
            f"File '{safe_name}' is empty.",
            error_code="EMPTY_FILE",
            status_code=400,
        )

    if max_bytes <= 0 or len(payload) > max_bytes:
        raise PdfSecurityError(
            f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
            error_code="FILE_TOO_LARGE",
            status_code=413,
        )

    if not payload.startswith(PDF_MAGIC):
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid %PDF- header.",
            error_code="INVALID_PDF_MAGIC",
            status_code=400,
        )

    return payload


_OLE2_ENCRYPTED_MARKERS: tuple[bytes, ...] = (
    "EncryptedPackage".encode("utf-16-le"),
    "EncryptionInfo".encode("utf-16-le"),
    b"EncryptedPackage",
    b"EncryptionInfo",
)
_OLE2_LEGACY_DOC_MARKERS: tuple[bytes, ...] = (
    "WordDocument".encode("utf-16-le"),
    b"WordDocument",
)
_FORBIDDEN_XML_DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_DECL_ENCODING_RE = re.compile(
    rb'^\s*<\?xml[^>]+encoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']',
    re.IGNORECASE,
)


def _has_ole2_encryption_markers(payload: bytes) -> bool:
    return any(marker in payload for marker in _OLE2_ENCRYPTED_MARKERS)


def _has_ole2_legacy_doc_markers(payload: bytes) -> bool:
    return any(marker in payload for marker in _OLE2_LEGACY_DOC_MARKERS)


def _unsupported_doc_error(safe_name: str) -> PdfSecurityError:
    return PdfSecurityError(
        f"File '{safe_name}' là định dạng Word cũ (.doc) không được hỗ trợ. "
        "Vui lòng mở trong Word và chọn Save As / Lưu thành định dạng .docx rồi thử lại.",
        error_code="UNSUPPORTED_DOC_FORMAT",
        status_code=400,
    )


def _modified_must_be_pdf_error(safe_name: str) -> PdfSecurityError:
    return PdfSecurityError(
        f"File '{safe_name}' là tệp Word không hợp lệ cho ô 2 (Bản trả về). "
        "Ô 2 bắt buộc là tệp PDF; vui lòng đặt tệp Word (.docx) vào ô 1 (Bản gốc).",
        error_code="MODIFIED_MUST_BE_PDF",
        status_code=400,
    )


def _encrypted_docx_error(safe_name: str) -> PdfSecurityError:
    return PdfSecurityError(
        f"File '{safe_name}' is password-protected/encrypted DOCX and cannot be processed.",
        error_code="ENCRYPTED_DOCX",
        status_code=422,
    )


def _macro_docx_error(safe_name: str) -> PdfSecurityError:
    return PdfSecurityError(
        f"File '{safe_name}' contains macros (.docm/VBA) and is rejected for security reasons.",
        error_code="MACRO_ENABLED_DOCX",
        status_code=422,
    )


def _is_macro_zip_member(lower_name: str) -> bool:
    basename = lower_name.rsplit("/", 1)[-1]
    return basename in {"vbaproject.bin", "vbadata.xml"} or lower_name.endswith(".docm")


def _is_macro_content_type(content_type: str) -> bool:
    lowered = content_type.lower()
    return (
        "macroenabled" in lowered
        or "vbaproject" in lowered
        or "vbadata" in lowered
    )


def _inspect_zip_for_ooxml(payload: bytes) -> tuple[bool, bool]:
    """Inspect a ZIP central directory without decompressing any entries.

    Returns (has_ooxml_markers, has_vba_member).
    """
    try:
        with zipfile.ZipFile(BytesIO(payload), "r") as zf:
            has_ooxml = False
            has_vba = False
            for info in zf.infolist():
                lower = info.filename.lower()
                if lower in {"[content_types].xml", "word/document.xml"}:
                    has_ooxml = True
                if _is_macro_zip_member(lower):
                    has_vba = True
            return has_ooxml, has_vba
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError):
        return False, False


def detect_document_format(
    data: bytes,
    filename: str = DEFAULT_FILENAME,
    side: DocumentSide = "original",
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> DocumentFormat:
    """Detect whether uploaded bytes represent a PDF or DOCX while enforcing side rules."""
    if side not in ("original", "modified"):
        raise ValueError("side must be 'original' or 'modified'.")

    safe_name = sanitize_filename(filename)
    ext = PurePosixPath(safe_name).suffix.lower()

    if not isinstance(data, (bytes, bytearray)):
        error_code = "CORRUPT_DOCX" if (side == "original" and ext in {".docx", ".docm"}) else "CORRUPT_PDF"
        raise PdfSecurityError(
            f"File '{safe_name}' payload must be bytes.",
            error_code=error_code,
            status_code=400,
        )

    payload = bytes(data) if isinstance(data, bytearray) else data

    if len(payload) == 0:
        raise PdfSecurityError(
            f"File '{safe_name}' is empty.",
            error_code="EMPTY_FILE",
            status_code=400,
        )

    if max_bytes <= 0 or len(payload) > max_bytes:
        raise PdfSecurityError(
            f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
            error_code="FILE_TOO_LARGE",
            status_code=413,
        )

    if payload.startswith(PDF_MAGIC):
        return "pdf"

    if side == "modified":
        if payload.startswith(DOCX_MAGIC):
            has_ooxml, _ = _inspect_zip_for_ooxml(payload)
            if has_ooxml or ext in {".docx", ".docm"}:
                raise _modified_must_be_pdf_error(safe_name)
        elif payload.startswith(OLE2_MAGIC):
            if (
                _has_ole2_encryption_markers(payload)
                or _has_ole2_legacy_doc_markers(payload)
                or ext in {".doc", ".docx", ".docm"}
            ):
                raise _modified_must_be_pdf_error(safe_name)
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid %PDF- header.",
            error_code="INVALID_PDF_MAGIC",
            status_code=400,
        )

    # side == "original"
    if payload.startswith(OLE2_MAGIC):
        if _has_ole2_encryption_markers(payload) or ext in {".docx", ".docm"}:
            raise _encrypted_docx_error(safe_name)
        if _has_ole2_legacy_doc_markers(payload) or ext == ".doc":
            raise _unsupported_doc_error(safe_name)
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid %PDF- header.",
            error_code="INVALID_PDF_MAGIC",
            status_code=400,
        )

    if payload.startswith(DOCX_MAGIC):
        if ext == ".docm":
            raise _macro_docx_error(safe_name)
        has_ooxml, has_vba = _inspect_zip_for_ooxml(payload)
        if has_ooxml:
            if has_vba:
                raise _macro_docx_error(safe_name)
            return "docx"
        if ext == ".docx":
            if has_vba:
                raise _macro_docx_error(safe_name)
            return "docx"
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid %PDF- header.",
            error_code="INVALID_PDF_MAGIC",
            status_code=400,
        )

    if ext == ".docm":
        raise _macro_docx_error(safe_name)
    if ext == ".doc":
        raise _unsupported_doc_error(safe_name)
    if ext == ".docx":
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid DOCX/ZIP header.",
            error_code="INVALID_DOCX_MAGIC",
            status_code=400,
        )
    raise PdfSecurityError(
        f"File '{safe_name}' does not have a valid %PDF- header.",
        error_code="INVALID_PDF_MAGIC",
        status_code=400,
    )


def validate_docx_bytes(
    data: bytes,
    filename: str = DEFAULT_DOCX_FILENAME,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> bytes:
    """Validate raw DOCX payload size, magic header, and reject OLE2/.doc/.docm."""
    safe_name = sanitize_filename(filename)
    ext = PurePosixPath(safe_name).suffix.lower()

    if not isinstance(data, (bytes, bytearray)):
        raise PdfSecurityError(
            f"File '{safe_name}' payload must be bytes.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )

    payload = bytes(data) if isinstance(data, bytearray) else data

    if len(payload) == 0:
        raise PdfSecurityError(
            f"File '{safe_name}' is empty.",
            error_code="EMPTY_FILE",
            status_code=400,
        )

    if max_bytes <= 0 or len(payload) > max_bytes:
        raise PdfSecurityError(
            f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
            error_code="FILE_TOO_LARGE",
            status_code=413,
        )

    if payload.startswith(OLE2_MAGIC):
        if _has_ole2_encryption_markers(payload) or ext in {".docx", ".docm"}:
            raise _encrypted_docx_error(safe_name)
        if _has_ole2_legacy_doc_markers(payload) or ext == ".doc":
            raise _unsupported_doc_error(safe_name)
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid DOCX/ZIP header.",
            error_code="INVALID_DOCX_MAGIC",
            status_code=400,
        )

    if ext == ".docm":
        raise _macro_docx_error(safe_name)

    if ext == ".doc" and not payload.startswith(DOCX_MAGIC):
        raise _unsupported_doc_error(safe_name)

    if not payload.startswith(DOCX_MAGIC):
        raise PdfSecurityError(
            f"File '{safe_name}' does not have a valid DOCX/ZIP header.",
            error_code="INVALID_DOCX_MAGIC",
            status_code=400,
        )

    return payload


def _validate_zip_member_path(name: str, safe_filename: str) -> None:
    if not name or "\x00" in name:
        raise PdfSecurityError(
            f"DOCX archive '{safe_filename}' contains an invalid member path.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise PdfSecurityError(
            f"DOCX archive '{safe_filename}' contains control characters in member path.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )
    if (
        "\\" in name
        or name.startswith("/")
        or (len(name) >= 2 and name[1] == ":")
        or PureWindowsPath(name).drive
    ):
        raise PdfSecurityError(
            f"DOCX archive '{safe_filename}' contains an unsafe absolute or backslash path.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )
    segments = [seg for seg in name.split("/") if seg != ""]
    if any(seg in {".", ".."} for seg in segments):
        raise PdfSecurityError(
            f"DOCX archive '{safe_filename}' contains a path traversal member.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )


def read_docx_zip_member_limited(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo | str,
    budget: WorkBudget | None = None,
    max_member_bytes: int | None = None,
) -> bytes:
    """Stream-read a DOCX ZIP member in 64 KiB chunks with size, budget, and ratio limits."""
    limit = MAX_DOCX_MEMBER_BYTES if max_member_bytes is None else max_member_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise PdfSecurityError(
            "Invalid DOCX member size limit.",
            error_code="DOCX_RESOURCE_LIMIT",
            status_code=413,
        )

    if isinstance(info, str):
        try:
            member_info = zf.getinfo(info)
        except KeyError as exc:
            raise PdfSecurityError(
                f"DOCX member '{info}' was not found in archive.",
                error_code="CORRUPT_DOCX",
                status_code=400,
            ) from exc
    else:
        member_info = info

    member_name = member_info.filename
    if member_info.flag_bits & 0x1:
        raise _encrypted_docx_error(member_name)

    if member_info.file_size > limit:
        raise PdfSecurityError(
            f"DOCX member '{member_name}' exceeds maximum allowed size of {limit} bytes.",
            error_code="DOCX_RESOURCE_LIMIT",
            status_code=413,
        )

    compressed_size = member_info.compress_size
    if member_info.file_size > DOCX_COMPRESSION_RATIO_MIN_BYTES and (
        compressed_size <= 0
        or member_info.file_size > compressed_size * MAX_DOCX_COMPRESSION_RATIO
    ):
        raise PdfSecurityError(
            f"DOCX member '{member_name}' exceeds maximum compression ratio "
            f"({MAX_DOCX_COMPRESSION_RATIO}:1).",
            error_code="DOCX_RESOURCE_LIMIT",
            status_code=413,
        )

    buf = bytearray()
    try:
        with zf.open(member_info, "r") as stream:
            while True:
                chunk = stream.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                chunk_len = len(chunk)
                new_total = len(buf) + chunk_len
                if new_total > limit:
                    raise PdfSecurityError(
                        f"DOCX member '{member_name}' exceeds maximum allowed size of {limit} bytes.",
                        error_code="DOCX_RESOURCE_LIMIT",
                        status_code=413,
                    )
                if budget is not None and not budget.consume(chunk_len):
                    raise PdfSecurityError(
                        f"DOCX archive exceeds total uncompressed budget while reading '{member_name}'.",
                        error_code="DOCX_RESOURCE_LIMIT",
                        status_code=413,
                    )
                if new_total > DOCX_COMPRESSION_RATIO_MIN_BYTES and (
                    compressed_size <= 0
                    or new_total > compressed_size * MAX_DOCX_COMPRESSION_RATIO
                ):
                    raise PdfSecurityError(
                        f"DOCX member '{member_name}' exceeds maximum compression ratio "
                        f"({MAX_DOCX_COMPRESSION_RATIO}:1).",
                        error_code="DOCX_RESOURCE_LIMIT",
                        status_code=413,
                    )
                buf.extend(chunk)
    except PdfSecurityError:
        raise
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, ValueError, OSError) as exc:
        if isinstance(exc, RuntimeError) and "encrypted" in str(exc).lower():
            raise _encrypted_docx_error(member_name) from exc
        raise PdfSecurityError(
            f"DOCX member '{member_name}' is corrupt or cannot be decompressed.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        ) from exc

    return bytes(buf)


_XML_LEADING_ASCII_BYTES: frozenset[int] = frozenset({
    ord("<"),
    ord(" "),
    ord("\t"),
    ord("\n"),
    ord("\r"),
})


def _decode_ooxml_xml_bytes(raw_xml: bytes, part_name: str) -> str:
    """Decode raw XML bytes handling UTF-8/UTF-16/UTF-32 BOMs, BOMless UTF-16/32, and declarations."""
    if not isinstance(raw_xml, (bytes, bytearray)):
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' must be bytes.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )
    data = bytes(raw_xml) if isinstance(raw_xml, bytearray) else raw_xml
    if not data:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' is empty.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )

    try:
        if data.startswith(codecs.BOM_UTF32_LE):
            text = data[4:].decode("utf-32-le")
        elif data.startswith(codecs.BOM_UTF32_BE):
            text = data[4:].decode("utf-32-be")
        elif data.startswith(codecs.BOM_UTF8):
            text = data[3:].decode("utf-8")
        elif data.startswith(codecs.BOM_UTF16_LE):
            text = data[2:].decode("utf-16-le")
        elif data.startswith(codecs.BOM_UTF16_BE):
            text = data[2:].decode("utf-16-be")
        elif len(data) >= 4 and data[:3] == b"\x00\x00\x00" and data[3] in _XML_LEADING_ASCII_BYTES:
            text = data.decode("utf-32-be")
        elif len(data) >= 4 and data[0] in _XML_LEADING_ASCII_BYTES and data[1:4] == b"\x00\x00\x00":
            text = data.decode("utf-32-le")
        elif len(data) >= 2 and data[0] == 0 and data[1] in _XML_LEADING_ASCII_BYTES:
            text = data.decode("utf-16-be")
        elif len(data) >= 2 and data[0] in _XML_LEADING_ASCII_BYTES and data[1] == 0:
            text = data.decode("utf-16-le")
        else:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                match = _XML_DECL_ENCODING_RE.match(data[:200])
                if match is None:
                    raise
                encoding = match.group(1).decode("ascii", errors="strict")
                text = data.decode(encoding)
    except (UnicodeDecodeError, LookupError) as exc:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' has invalid character encoding.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        ) from exc

    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    if "\x00" in text:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' contains forbidden NUL characters.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )
    return text


def _parse_xml_with_safe_expat(
    xml_input: str | bytes,
    part_name: str,
    node_budget: WorkBudget,
) -> ET.Element:
    """Parse XML with libexpat C-level handlers blocking all DTD/ENTITY/external constructs.

    Also enforces DOCX_MAX_XML_DEPTH and node_budget while streaming elements so
    deep or huge trees fail before full allocation.
    """
    target = ET.TreeBuilder()
    parser = expat.ParserCreate(None, "}")
    parser.buffer_text = True
    parser.ordered_attributes = True
    if hasattr(parser, "SetParamEntityParsing"):
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def _reject_unsafe_xml(*_args: Any) -> Any:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' contains forbidden DTD or ENTITY declarations.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )

    parser.StartDoctypeDeclHandler = _reject_unsafe_xml
    parser.EntityDeclHandler = _reject_unsafe_xml
    parser.UnparsedEntityDeclHandler = _reject_unsafe_xml
    parser.ExternalEntityRefHandler = _reject_unsafe_xml
    parser.NotationDeclHandler = _reject_unsafe_xml
    parser.SkippedEntityHandler = _reject_unsafe_xml

    max_depth = DOCX_MAX_XML_DEPTH
    current_depth = 0
    names: dict[str, str] = {}

    def _fixname(name: str) -> str:
        cached = names.get(name)
        if cached is not None:
            return cached
        fixed = "{" + name if "}" in name else name
        names[name] = fixed
        return fixed

    def _start_element(tag: str, attrib_in: list[str]) -> None:
        nonlocal current_depth
        current_depth += 1
        if current_depth > max_depth:
            raise PdfSecurityError(
                f"DOCX XML part '{part_name}' exceeds maximum nesting depth ({max_depth}).",
                error_code="DOCX_RESOURCE_LIMIT",
                status_code=413,
            )
        if not node_budget.consume(1):
            raise PdfSecurityError(
                f"DOCX XML part '{part_name}' exceeds maximum XML node budget.",
                error_code="DOCX_RESOURCE_LIMIT",
                status_code=413,
            )
        attrib: dict[str, str] = {}
        if attrib_in:
            for idx in range(0, len(attrib_in), 2):
                attrib[_fixname(attrib_in[idx])] = attrib_in[idx + 1]
        target.start(_fixname(tag), attrib)

    def _end_element(tag: str) -> None:
        nonlocal current_depth
        current_depth -= 1
        target.end(_fixname(tag))

    parser.StartElementHandler = _start_element
    parser.EndElementHandler = _end_element
    parser.CharacterDataHandler = target.data

    try:
        parser.Parse(xml_input, True)
        root = target.close()
    except PdfSecurityError:
        raise
    except RecursionError as exc:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' exceeds maximum nesting depth.",
            error_code="DOCX_RESOURCE_LIMIT",
            status_code=413,
        ) from exc
    except (expat.ExpatError, ET.ParseError, ValueError) as exc:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' is malformed XML.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        ) from exc

    if root is None:
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' contains no root element.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )
    return root


def parse_ooxml_xml_safely(
    raw_xml: bytes,
    part_name: str = "document.xml",
    node_budget: WorkBudget | None = None,
) -> ET.Element:
    """Safely parse OOXML XML bytes blocking DTD/ENTITY, deep nesting, and excessive nodes."""
    xml_text = _decode_ooxml_xml_bytes(raw_xml, part_name)

    if _FORBIDDEN_XML_DTD_RE.search(xml_text):
        raise PdfSecurityError(
            f"DOCX XML part '{part_name}' contains forbidden DTD or ENTITY declarations.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        )

    if node_budget is not None:
        budget = node_budget
    else:
        from pdf_checker.models import WorkBudget

        budget = WorkBudget(DOCX_MAX_XML_NODES)

    return _parse_xml_with_safe_expat(xml_text, part_name, budget)


def open_docx_zip_safely(
    data: bytes,
    filename: str = DEFAULT_DOCX_FILENAME,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> zipfile.ZipFile:
    """Validate and open a DOCX OOXML ZIP archive safely in memory.

    Enforces entry count, member/total uncompressed limits, compression ratio,
    safe paths (no traversal/absolute/null/backslash), no symlinks, no duplicate
    entries, no macros (.docm/VBA/macroEnabled), no DTD/ENTITY in XML parts, and
    required OOXML structure ([Content_Types].xml + word/document.xml or _rels/.rels target).
    Guarantees closing the ZipFile handle if any check fails.
    """
    safe_name = sanitize_filename(filename)
    payload = validate_docx_bytes(data, filename=safe_name, max_bytes=max_bytes)
    payload_len = len(payload)

    try:
        zf = zipfile.ZipFile(BytesIO(payload), mode="r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError) as exc:
        raise PdfSecurityError(
            f"File '{safe_name}' is not a valid ZIP/DOCX archive.",
            error_code="CORRUPT_DOCX",
            status_code=400,
        ) from exc

    try:
        infos = zf.infolist()
        if not infos:
            raise PdfSecurityError(
                f"DOCX archive '{safe_name}' contains no entries.",
                error_code="CORRUPT_DOCX",
                status_code=400,
            )
        if len(infos) > MAX_DOCX_ENTRIES:
            raise PdfSecurityError(
                f"DOCX archive '{safe_name}' has {len(infos)} entries, exceeding limit of {MAX_DOCX_ENTRIES}.",
                error_code="DOCX_RESOURCE_LIMIT",
                status_code=413,
            )

        name_map: dict[str, zipfile.ZipInfo] = {}
        total_uncompressed = 0

        for info in infos:
            raw_name = info.filename
            orig_name = getattr(info, "orig_filename", raw_name)
            if orig_name != raw_name or "\x00" in orig_name:
                raise PdfSecurityError(
                    f"DOCX archive '{safe_name}' contains a null byte in member path.",
                    error_code="CORRUPT_DOCX",
                    status_code=400,
                )
            _validate_zip_member_path(raw_name, safe_name)

            if info.flag_bits & 0x1:
                raise _encrypted_docx_error(safe_name)

            unix_mode = info.external_attr >> 16
            file_fmt = stat.S_IFMT(unix_mode)
            if stat.S_ISLNK(unix_mode) or (
                file_fmt != 0 and not (stat.S_ISREG(unix_mode) or stat.S_ISDIR(unix_mode))
            ):
                raise PdfSecurityError(
                    f"DOCX archive '{safe_name}' contains a forbidden symlink or special file entry.",
                    error_code="CORRUPT_DOCX",
                    status_code=400,
                )

            lower_name = raw_name.lower()
            if lower_name in name_map:
                raise PdfSecurityError(
                    f"DOCX archive '{safe_name}' contains duplicate entry '{raw_name}'.",
                    error_code="CORRUPT_DOCX",
                    status_code=400,
                )
            name_map[lower_name] = info

            if _is_macro_zip_member(lower_name):
                raise _macro_docx_error(safe_name)

            if info.file_size < 0 or info.compress_size < 0 or info.compress_size > payload_len:
                raise PdfSecurityError(
                    f"DOCX archive '{safe_name}' contains invalid entry size metadata.",
                    error_code="CORRUPT_DOCX",
                    status_code=400,
                )

            if info.file_size > MAX_DOCX_MEMBER_BYTES:
                raise PdfSecurityError(
                    f"DOCX member '{raw_name}' exceeds maximum member size ({MAX_DOCX_MEMBER_BYTES} bytes).",
                    error_code="DOCX_RESOURCE_LIMIT",
                    status_code=413,
                )

            total_uncompressed += info.file_size
            if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise PdfSecurityError(
                    f"DOCX archive '{safe_name}' exceeds maximum uncompressed size "
                    f"({MAX_DOCX_UNCOMPRESSED_BYTES} bytes).",
                    error_code="DOCX_RESOURCE_LIMIT",
                    status_code=413,
                )

            if info.file_size > DOCX_COMPRESSION_RATIO_MIN_BYTES and (
                info.compress_size <= 0
                or info.file_size > info.compress_size * MAX_DOCX_COMPRESSION_RATIO
            ):
                raise PdfSecurityError(
                    f"DOCX member '{raw_name}' exceeds maximum compression ratio "
                    f"({MAX_DOCX_COMPRESSION_RATIO}:1).",
                    error_code="DOCX_RESOURCE_LIMIT",
                    status_code=413,
                )

        content_types_info = name_map.get("[content_types].xml")
        if content_types_info is None:
            raise PdfSecurityError(
                f"DOCX archive '{safe_name}' is missing required '[Content_Types].xml'.",
                error_code="CORRUPT_DOCX",
                status_code=400,
            )

        from pdf_checker.models import WorkBudget

        byte_budget = WorkBudget(MAX_DOCX_UNCOMPRESSED_BYTES)
        xml_budget = WorkBudget(DOCX_MAX_XML_NODES)
        checked_xml_members: set[str] = set()

        ct_bytes = read_docx_zip_member_limited(zf, content_types_info, budget=byte_budget)
        ct_root = parse_ooxml_xml_safely(ct_bytes, part_name="[Content_Types].xml", node_budget=xml_budget)
        checked_xml_members.add("[content_types].xml")
        for elem in ct_root.iter():
            content_type = elem.attrib.get("ContentType", "")
            if content_type and _is_macro_content_type(content_type):
                raise _macro_docx_error(safe_name)

        has_main_doc = "word/document.xml" in name_map
        rels_info = name_map.get("_rels/.rels")
        resolved_targets: list[str] = []
        if rels_info is not None:
            rels_bytes = read_docx_zip_member_limited(zf, rels_info, budget=byte_budget)
            rels_root = parse_ooxml_xml_safely(rels_bytes, part_name="_rels/.rels", node_budget=xml_budget)
            checked_xml_members.add("_rels/.rels")
            for elem in rels_root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag != "Relationship":
                    continue
                rel_type = (elem.attrib.get("Type") or "").strip()
                target_mode = (elem.attrib.get("TargetMode") or "").strip().lower()
                target = (elem.attrib.get("Target") or "").strip()
                if target_mode == "external" or not target:
                    continue
                if rel_type.endswith("/officeDocument"):
                    normalized = target.lstrip("/")
                    _validate_zip_member_path(normalized, safe_name)
                    if normalized.lower() in name_map:
                        has_main_doc = True
                        resolved_targets.append(normalized.lower())

        if not has_main_doc:
            raise PdfSecurityError(
                f"DOCX archive '{safe_name}' is missing required 'word/document.xml'.",
                error_code="CORRUPT_DOCX",
                status_code=400,
            )

        # Preflight XML/rels/VML members via safe Expat parser for ZIP bombs and DTD/ENTITY payloads.
        for lower_name, info in name_map.items():
            if lower_name in checked_xml_members or info.is_dir():
                continue
            if (
                lower_name.endswith(".xml")
                or lower_name.endswith(".rels")
                or lower_name.endswith(".vml")
                or lower_name in resolved_targets
            ):
                member_bytes = read_docx_zip_member_limited(zf, info, budget=byte_budget)
                parse_ooxml_xml_safely(member_bytes, part_name=info.filename, node_budget=xml_budget)
                checked_xml_members.add(lower_name)

        return zf
    except BaseException:
        zf.close()
        raise


async def read_upload_stream_limited(
    upload_file: Any,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> bytes:
    """Read an async upload stream in 64 KiB chunks, aborting immediately past max_bytes."""
    safe_name = sanitize_filename(getattr(upload_file, "filename", None))
    if max_bytes <= 0:
        raise PdfSecurityError(
            f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
            error_code="FILE_TOO_LARGE",
            status_code=413,
        )

    buffer = bytearray()
    while True:
        chunk = await upload_file.read(UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        if len(buffer) + len(chunk) > max_bytes:
            raise PdfSecurityError(
                f"File '{safe_name}' exceeds maximum allowed size of {max_bytes} bytes.",
                error_code="FILE_TOO_LARGE",
                status_code=413,
            )
        buffer.extend(chunk)

    if len(buffer) == 0:
        raise PdfSecurityError(
            f"File '{safe_name}' is empty.",
            error_code="EMPTY_FILE",
            status_code=400,
        )

    return bytes(buffer)


def validate_ocr_lang(ocr_lang: str) -> str:
    """Validate Tesseract OCR language parameter against a strict allowlist pattern."""
    if not isinstance(ocr_lang, str) or not _OCR_LANG_RE.match(ocr_lang):
        raise PdfSecurityError(
            "Invalid OCR language specification. Expected 3-letter codes joined by '+' "
            "(e.g. 'vie+eng').",
            error_code="INVALID_OCR_LANG",
            status_code=400,
        )

    segments = ocr_lang.split("+")
    if len(segments) > MAX_OCR_LANG_SEGMENTS:
        raise PdfSecurityError(
            f"OCR language specification exceeds maximum of {MAX_OCR_LANG_SEGMENTS} languages.",
            error_code="INVALID_OCR_LANG",
            status_code=400,
        )

    return ocr_lang


def validate_page_number(
    page_num: int | None,
    page_count: int,
    *,
    allow_none: bool = False,
) -> int | None:
    """Validate a 1-based page number against the document page count."""
    if page_num is None:
        if allow_none:
            return None
        raise PdfSecurityError(
            "Page number is required.",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        )

    if isinstance(page_num, bool) or not isinstance(page_num, int):
        raise PdfSecurityError(
            "Page number must be an integer.",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        )

    if page_num < 1 or page_num > page_count:
        raise PdfSecurityError(
            f"Page number {page_num} is out of valid range 1..{page_count}.",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        )

    return page_num


def clamp_render_dpi(
    dpi: int,
    page_width_pt: float,
    page_height_pt: float,
    max_axis_px: int = MAX_RENDER_AXIS_PX,
) -> float:
    """Clamp requested DPI to [MIN_DPI, MAX_DPI] and cap max rendered axis to max_axis_px.

    Returns the effective DPI (float). Compute PyMuPDF matrix zoom via `scale = effective_dpi / 72.0`
    (or call `compute_render_scale`).
    """
    clamped_dpi = float(max(MIN_DPI, min(MAX_DPI, int(dpi))))
    safe_max_axis = max(1, int(max_axis_px))
    max_dim_pt = max(float(page_width_pt), float(page_height_pt))

    if max_dim_pt <= 0.0:
        return clamped_dpi

    scale = clamped_dpi / 72.0
    if max_dim_pt * scale > safe_max_axis:
        scale = safe_max_axis / max_dim_pt
        effective_dpi = scale * 72.0
        # Ensure floating-point round-trip never nudges rendered pixels over safe_max_axis.
        if max_dim_pt * (effective_dpi / 72.0) > safe_max_axis:
            effective_dpi = math.nextafter(effective_dpi, 0.0)
        return effective_dpi

    return clamped_dpi


def compute_render_scale(
    dpi: int,
    page_width_pt: float,
    page_height_pt: float,
    max_axis_px: int = MAX_RENDER_AXIS_PX,
) -> float:
    """Return the PyMuPDF zoom scale corresponding to `clamp_render_dpi`."""
    return clamp_render_dpi(dpi, page_width_pt, page_height_pt, max_axis_px=max_axis_px) / 72.0


_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_WORKER_JOB_HANDLE: int | None = None


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win32_last_error() -> int:
    get_last_error = getattr(ctypes, "get_last_error", None)
    return int(get_last_error()) if callable(get_last_error) else 0


def _load_win32_kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_int32
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int32
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int32
    return kernel32


def _apply_windows_job_limit(
    limit_bytes: int = PDF_WORKER_MEMORY_BYTES,
    *,
    kernel32: Any | None = None,
) -> int:
    """Create/update a Win32 Job Object capping worker process memory and killing children on close."""
    global _WORKER_JOB_HANDLE

    if isinstance(limit_bytes, bool) or not isinstance(limit_bytes, int) or limit_bytes <= 0:
        raise ValueError("limit_bytes must be a positive integer.")

    dll = _load_win32_kernel32() if kernel32 is None else kernel32
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        _JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    info.ProcessMemoryLimit = limit_bytes

    if _WORKER_JOB_HANDLE is not None:
        if not dll.SetInformationJobObject(
            _WORKER_JOB_HANDLE,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise OSError(_win32_last_error(), "SetInformationJobObject failed")
        return _WORKER_JOB_HANDLE

    job = dll.CreateJobObjectW(None, None)
    if not job:
        raise OSError(_win32_last_error(), "CreateJobObjectW failed")

    try:
        if not dll.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise OSError(_win32_last_error(), "SetInformationJobObject failed")

        if not dll.AssignProcessToJobObject(job, dll.GetCurrentProcess()):
            raise OSError(_win32_last_error(), "AssignProcessToJobObject failed")
    except BaseException:
        dll.CloseHandle(job)
        raise

    _WORKER_JOB_HANDLE = int(job)
    return _WORKER_JOB_HANDLE


def _darwin_virtual_size() -> int:
    from ctypes import CDLL, byref, c_uint64, get_errno, sizeof

    # Darwin's proc_taskinfo starts with the virtual size and is 96 bytes.
    task_info = (c_uint64 * 12)()
    proc_pidtaskinfo = 4
    if CDLL(None, use_errno=True).proc_pidinfo(
        os.getpid(), proc_pidtaskinfo, c_uint64(0), byref(task_info), sizeof(task_info),
    ) != sizeof(task_info):
        raise OSError(get_errno(), "Cannot measure the PDF worker's address space.")
    return task_info[0]


def limit_pdf_worker_memory() -> None:
    """Apply a kernel-enforced address-space or Win32 Job Object limit before receiving a PDF job."""
    if sys.platform == "win32":
        _apply_windows_job_limit(PDF_WORKER_MEMORY_BYTES)
        return

    import resource

    limit = PDF_WORKER_MEMORY_BYTES
    if sys.platform == "darwin":
        # Apple Silicon reserves hundreds of GiB of virtual space without backing
        # it with RAM. The kernel rejects a limit below that existing reservation.
        limit += _darwin_virtual_size()
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = min(value for value in (limit, soft, hard) if value != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


_STREAM_FILTERS = frozenset({
    "ASCIIHexDecode", "ASCII85Decode", "LZWDecode", "FlateDecode", "RunLengthDecode", "Crypt",
})
_IMAGE_FILTERS = frozenset({"DCTDecode", "JPXDecode", "CCITTFaxDecode", "JBIG2Decode"})
_NON_EXPANDING_FILTERS = frozenset({"ASCIIHexDecode", "ASCII85Decode", "Crypt"})
_DEVICE_IMAGE_CHANNELS = {"DeviceGray": 1, "DeviceRGB": 3, "DeviceCMYK": 4}
_INLINE_COLOR_SPACES = {"G": "DeviceGray", "RGB": "DeviceRGB", "CMYK": "DeviceCMYK"}
_INLINE_FILTERS = {
    "AHx": "ASCIIHexDecode", "A85": "ASCII85Decode", "LZW": "LZWDecode",
    "Fl": "FlateDecode", "RL": "RunLengthDecode",
    "DCT": "DCTDecode", "CCF": "CCITTFaxDecode",
}
_VERIFIABLE_INLINE_FILTERS = frozenset({
    "ASCIIHexDecode", "ASCII85Decode", "LZWDecode", "FlateDecode", "RunLengthDecode", "DCTDecode",
})
_INLINE_ID_SEPARATOR = re.compile(rb"\r\n|[\x00\t\n\f\r ]")
_INLINE_DCT_EOI = re.compile(rb"\xff+\xd9")
_INLINE_AHX_TRAILER = re.compile(rb"[\x00\t\n\f\r ]*>")
_INLINE_A85_TRAILER = re.compile(rb"[\x00\t\n\f\r ]*~>")
_INLINE_END = re.compile(rb"[\x00\t\n\f\r ]+EI(?=$|[\x00\t\n\f\r ()<>\[\]{}/%])")
_MAX_INLINE_HEADER_BYTES = 8192
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})
_GRAPHIC_WALK_MAX_DEPTH = 64
_GRAPHIC_WALK_MIN_STEPS = 1_000_000


def _pdf_resource_limit() -> PdfSecurityError:
    return PdfSecurityError("PDF exceeds the object or decoded stream budget.", "PDF_RESOURCE_LIMIT")


def _check_filter_chain(filters: list[str], allowed: frozenset[str]) -> None:
    if (
        any(name not in allowed for name in filters)
        or not set(filters[:-1]) <= _NON_EXPANDING_FILTERS
    ):
        raise _pdf_resource_limit()


def _filter_names(obj) -> list[str]:
    m = pymupdf.mupdf
    if m.pdf_is_array(obj):
        count = m.pdf_array_len(obj)
        if count > 4:
            raise _pdf_resource_limit()
        return [m.pdf_to_name(m.pdf_array_get(obj, index)) for index in range(count)]
    return [] if m.pdf_is_null(obj) else [m.pdf_to_name(obj)]


def _image_frame_cost(obj, width: int, height: int, filters: list[str]) -> int:
    m = pymupdf.mupdf
    if min(width, height) <= 0 or width * height > MAX_PDF_IMAGE_PIXELS:
        raise _pdf_resource_limit()

    bpc = m.pdf_dict_gets(obj, "BitsPerComponent")
    bits = 16 if m.pdf_is_null(bpc) else m.pdf_to_int64(bpc)
    if bits not in {1, 2, 4, 8, 16}:
        raise _pdf_resource_limit()

    color_space = m.pdf_dict_gets(obj, "ColorSpace")
    space = m.pdf_to_name(color_space)
    channels = _DEVICE_IMAGE_CHANNELS.get(space, m.FZ_MAX_COLORS)
    is_image_mask = (
        m.pdf_to_bool(m.pdf_dict_gets(obj, "ImageMask"))
        and bits == 1
        and not {"DCTDecode", "JPXDecode"}.intersection(filters)
    )
    if is_image_mask or {"CCITTFaxDecode", "JBIG2Decode"}.intersection(filters):
        channels = 1
    elif m.pdf_is_array(color_space) and m.pdf_to_name(m.pdf_array_get(color_space, 0)) == "ICCBased":
        channels = m.pdf_to_int64(m.pdf_dict_gets(m.pdf_array_get(color_space, 1), "N"))
        if not 1 <= channels <= m.FZ_MAX_COLORS:
            raise _pdf_resource_limit()

    # Decoders can expand packed samples to whole bytes in memory.
    return width * height * channels * (2 if bits > 8 else 1)


def _stream_cost(pdf, xref: int, obj, limit: int) -> int:
    m = pymupdf.mupdf
    params = m.pdf_dict_gets(obj, "DecodeParms")
    if not m.pdf_is_null(m.pdf_dict_gets(obj, "F")):
        raise _pdf_resource_limit()
    filters = _filter_names(m.pdf_dict_gets(obj, "Filter"))
    is_image = m.pdf_to_name(m.pdf_dict_gets(obj, "Subtype")) == "Image"
    _check_filter_chain(filters, _STREAM_FILTERS | _IMAGE_FILTERS if is_image else _STREAM_FILTERS)
    for index in range(len(filters)):
        settings = m.pdf_array_get(params, index) if m.pdf_is_array(params) else params
        for key, maximum in (("Columns", 32768), ("Rows", 32768), ("Colors", 32), ("BitsPerComponent", 16)):
            if not 0 <= m.pdf_to_int64(m.pdf_dict_gets(settings, key)) <= maximum:
                raise _pdf_resource_limit()
    width = m.pdf_to_int64(m.pdf_dict_gets(obj, "Width"))
    height = m.pdf_to_int64(m.pdf_dict_gets(obj, "Height"))
    frame_cost = 0
    if is_image or ("RunLengthDecode" in filters and (width or height)):
        frame_cost = _image_frame_cost(obj, width, height, filters)
        if frame_cost > limit:
            raise _pdf_resource_limit()
        if any(name in _IMAGE_FILTERS for name in filters):
            # Image codecs may allocate entire frames while opening a stream.
            # Bound their declared frame and keep native decoding inside the worker.
            if filters[-1] not in _IMAGE_FILTERS:
                raise _pdf_resource_limit()
            return max(frame_cost, m.pdf_to_int64(m.pdf_dict_gets(obj, "Length")))
    # MuPDF's streaming skip reads and discards decoded bytes in bounded chunks.
    # xref_stream() would allocate the entire uncompressed stream at once.
    return max(frame_cost, m.fz_skip(m.pdf_open_stream_number(pdf, xref), limit + 1))


def _inline_image_geometry(header, *, filters: list[str] | None = None) -> tuple[int, int, int, int]:
    m = pymupdf.mupdf
    width, height, bits = (
        m.pdf_dict_getsa(header, key, short)
        for key, short in (("Width", "W"), ("Height", "H"), ("BitsPerComponent", "BPC"))
    )
    mask = m.pdf_dict_getsa(header, "ImageMask", "IM")
    color = m.pdf_dict_getsa(header, "ColorSpace", "CS")
    if not (m.pdf_is_null(mask) or m.pdf_is_bool(mask)):
        raise _pdf_resource_limit()
    if not all(m.pdf_is_int(obj) and not m.pdf_is_indirect(obj) for obj in (width, height)):
        raise _pdf_resource_limit()
    is_dct = bool(filters and filters[-1] == "DCTDecode")
    if is_dct and m.pdf_to_bool(mask):
        raise _pdf_resource_limit()
    if m.pdf_to_bool(mask) and m.pdf_is_null(bits):
        bit_count = 1
    elif is_dct and m.pdf_is_null(bits):
        bit_count = 8
    elif m.pdf_is_int(bits) and not m.pdf_is_indirect(bits):
        bit_count = m.pdf_to_int64(bits)
    else:
        raise _pdf_resource_limit()
    if is_dct and bit_count != 8:
        raise _pdf_resource_limit()
    if m.pdf_to_bool(mask):
        channels = 1 if bit_count == 1 and m.pdf_is_null(color) else 0
    else:
        name = m.pdf_to_name(color)
        channels = _DEVICE_IMAGE_CHANNELS.get(_INLINE_COLOR_SPACES.get(name, name), 0)
    w, h = m.pdf_to_int64(width), m.pdf_to_int64(height)
    if not channels or bit_count not in {1, 2, 4, 8, 16} or min(w, h) <= 0 or w * h > MAX_PDF_IMAGE_PIXELS:
        raise _pdf_resource_limit()
    return w, h, bit_count, channels


def _check_inline_decode_parameters(params, filters: list[str], geometry: tuple[int, int, int, int]) -> None:
    m = pymupdf.mupdf
    width, _, bits, channels = geometry
    if m.pdf_is_indirect(params) or (
        m.pdf_is_array(params) and m.pdf_array_len(params) != len(filters)
    ):
        raise _pdf_resource_limit()
    for index, name in enumerate(filters):
        settings = m.pdf_array_get(params, index) if m.pdf_is_array(params) else params
        if m.pdf_is_null(settings):
            continue
        if m.pdf_is_indirect(settings) or not m.pdf_is_dict(settings):
            raise _pdf_resource_limit()
        if name == "DCTDecode":
            ct = m.pdf_dict_gets(settings, "ColorTransform")
            if m.pdf_is_indirect(ct) or not (
                m.pdf_is_null(ct) or (m.pdf_is_int(ct) and m.pdf_to_int64(ct) in {0, 1})
            ):
                raise _pdf_resource_limit()
            continue
        if name not in {"FlateDecode", "LZWDecode"}:
            continue
        values = []
        for key, default in (
            ("EarlyChange", 1), ("Predictor", 1), ("Columns", 1), ("Colors", 1), ("BitsPerComponent", 8),
        ):
            value = m.pdf_dict_gets(settings, key)
            if m.pdf_is_indirect(value) or not (m.pdf_is_null(value) or m.pdf_is_int(value)):
                raise _pdf_resource_limit()
            values.append(default if m.pdf_is_null(value) else m.pdf_to_int64(value))
        early_change, predictor, columns, colors, depth = values
        if early_change not in {0, 1} or (
            predictor != 1 and (
                predictor not in {2, 10, 11, 12, 13, 14, 15} or (columns, colors, depth) != (width, channels, bits)
            )
        ):
            raise _pdf_resource_limit()


def _validate_inline_jpeg_sof(
    data: bytes,
    start: int,
    outer_filters: list[str],
    geometry: tuple[int, int, int, int],
    *,
    data_buffer=None,
) -> None:
    """Verify JPEG SOF dimensions/components match the inline header before libjpeg runs."""
    width, height, bits, channels = geometry
    stream = None
    try:
        if not outer_filters:
            mv = memoryview(data)
            pos = start
            end = len(mv)

            def read_byte() -> int:
                nonlocal pos
                if pos >= end:
                    raise _pdf_resource_limit()
                val = mv[pos]
                pos += 1
                return val

            def skip_bytes(count: int) -> None:
                nonlocal pos
                if pos + count > end:
                    raise _pdf_resource_limit()
                pos += count
        else:
            m = pymupdf.mupdf
            if data_buffer is not None:
                stream = m.fz_open_buffer(data_buffer)
                m.fz_seek(stream, start, os.SEEK_SET)
            else:
                stream = m.fz_open_buffer(m.fz_new_buffer_from_copied_data(data[start:]))
            for name in outer_filters:
                if name == "ASCIIHexDecode":
                    stream = m.fz_open_ahxd(stream)
                elif name == "ASCII85Decode":
                    stream = m.fz_open_a85d(stream)
                else:
                    raise _pdf_resource_limit()

            def read_byte() -> int:
                val = m.fz_read_byte(stream)
                if val < 0:
                    raise _pdf_resource_limit()
                return val

            def skip_bytes(count: int) -> None:
                if m.fz_skip(stream, count) != count:
                    raise _pdf_resource_limit()

        if read_byte() != 0xFF or read_byte() != 0xD8:
            raise _pdf_resource_limit()
        for _ in range(256):
            if read_byte() != 0xFF:
                raise _pdf_resource_limit()
            while (marker := read_byte()) == 0xFF:
                continue
            if marker in (0xD9, 0xDA):
                break
            if marker == 0x01 or 0xD0 <= marker <= 0xD8:
                continue
            seg_len = (read_byte() << 8) | read_byte()
            if seg_len < 2:
                raise _pdf_resource_limit()
            if marker in _JPEG_SOF_MARKERS:
                if seg_len < 8:
                    raise _pdf_resource_limit()
                precision = read_byte()
                sof_h = (read_byte() << 8) | read_byte()
                sof_w = (read_byte() << 8) | read_byte()
                sof_components = read_byte()
                if (
                    precision != bits
                    or sof_w != width
                    or sof_h != height
                    or sof_components != channels
                ):
                    raise _pdf_resource_limit()
                return
            skip_bytes(seg_len - 2)
        raise _pdf_resource_limit()
    finally:
        stream = None


def _inline_image_cost(
    pdf,
    source,
    lexbuf,
    data: bytes,
    limit: int,
    *,
    data_buffer=None,
) -> int:
    m = pymupdf.mupdf
    start = m.fz_tell(source)
    header_stream = m.fz_open_buffer(m.fz_new_buffer_from_copied_data(data[start:start + _MAX_INLINE_HEADER_BYTES]))
    header = m.pdf_parse_dict(pdf, header_stream, lexbuf)
    end = start + m.fz_tell(header_stream)
    separator = _INLINE_ID_SEPARATOR.match(data, end)
    if data[end - 2:end] != b"ID" or separator is None:
        raise _pdf_resource_limit()

    filters = [
        _INLINE_FILTERS.get(name, name)
        for name in _filter_names(m.pdf_dict_getsa(header, "Filter", "F"))
    ]
    _check_filter_chain(filters, _VERIFIABLE_INLINE_FILTERS)
    geometry = _inline_image_geometry(header, filters=filters)
    width, height, bits, channels = geometry
    frame_cost = width * height * channels * (2 if bits > 8 else 1)
    if frame_cost > limit:
        raise _pdf_resource_limit()
    params = m.pdf_dict_getsa(header, "DecodeParms", "DP")
    _check_inline_decode_parameters(params, filters, geometry)
    is_dct = bool(filters and filters[-1] == "DCTDecode")
    if is_dct:
        _validate_inline_jpeg_sof(
            data, separator.end(), filters[:-1], geometry, data_buffer=data_buffer,
        )
    packed_bytes = ((width * channels * bits + 7) // 8) * height
    m.fz_seek(source, separator.end(), os.SEEK_SET)
    # A null compression-parameter pointer opens the complete decoder chain
    # without deferring its final filter. Inspect the exact boundary in the source.
    decoder = m.FzStream(m.ll_pdf_open_inline_stream(
        pdf.m_internal, header.m_internal, packed_bytes, source.m_internal, None,
    ))
    skipped = m.fz_skip(decoder, packed_bytes + 1)
    decoder_error = decoder.m_internal.error
    del decoder  # Drop decoder so MuPDF seeks source back to the exact end of compressed data.
    if skipped != packed_bytes or decoder_error:
        raise _pdf_resource_limit()
    pos = m.fz_tell(source)
    if is_dct:
        if eoi := _INLINE_DCT_EOI.match(data, pos):
            pos = eoi.end()
        if "ASCIIHexDecode" in filters[:-1]:
            if ahx := _INLINE_AHX_TRAILER.match(data, pos):
                pos = ahx.end()
        if "ASCII85Decode" in filters[:-1]:
            if a85 := _INLINE_A85_TRAILER.match(data, pos):
                pos = a85.end()
    marker = _INLINE_END.match(data, pos)
    if marker is None:
        raise _pdf_resource_limit()
    m.fz_seek(source, marker.end(), os.SEEK_SET)
    return frame_cost


def _add_graphic_stream(val, content_costs: dict[int, int], graphic_streams: set[int]) -> None:
    m = pymupdf.mupdf
    if m.pdf_is_null(val):
        return
    if not m.pdf_is_stream(val):
        raise _pdf_resource_limit()
    xref = m.pdf_to_num(val)
    if xref not in content_costs:
        raise _pdf_resource_limit()
    graphic_streams.add(xref)


def _collect_graphic_streams(
    pdf, xref_count: int, content_costs: dict[int, int], initial_streams: set[int],
) -> set[int]:
    """Discover all renderable graphic streams (Form, Tiling Pattern, Type3 CharProcs, AP, SMask)."""
    m = pymupdf.mupdf
    graphic_streams = set(initial_streams)
    visited_dicts: set[tuple[str, int]] = set()
    max_steps = max(_GRAPHIC_WALK_MIN_STEPS, xref_count * 32)
    steps = 0

    def inspect_special_dict(role: str, val) -> None:
        if m.pdf_is_null(val):
            return
        if not m.pdf_is_dict(val) or m.pdf_is_stream(val):
            raise _pdf_resource_limit()
        if m.pdf_is_indirect(val):
            ref_key = (role, m.pdf_to_num(val))
            if ref_key in visited_dicts:
                return
            visited_dicts.add(ref_key)
        d = m.pdf_resolve_indirect(val)
        if role == "CharProcs":
            for idx in range(m.pdf_dict_len(d)):
                _add_graphic_stream(m.pdf_dict_get_val(d, idx), content_costs, graphic_streams)
        elif role == "AP":
            for ap_key in ("N", "R", "D"):
                entry = m.pdf_dict_gets(d, ap_key)
                if m.pdf_is_null(entry):
                    continue
                if m.pdf_is_stream(entry):
                    _add_graphic_stream(entry, content_costs, graphic_streams)
                elif m.pdf_is_dict(entry):
                    sub = m.pdf_resolve_indirect(entry)
                    for idx in range(m.pdf_dict_len(sub)):
                        _add_graphic_stream(m.pdf_dict_get_val(sub, idx), content_costs, graphic_streams)
                else:
                    raise _pdf_resource_limit()
        elif role == "Pattern":
            for idx in range(m.pdf_dict_len(d)):
                entry = m.pdf_dict_get_val(d, idx)
                if m.pdf_is_null(entry):
                    continue
                if m.pdf_is_stream(entry):
                    _add_graphic_stream(entry, content_costs, graphic_streams)
                elif m.pdf_is_dict(entry):
                    pat_obj = m.pdf_resolve_indirect(entry)
                    if m.pdf_to_int64(m.pdf_dict_gets(pat_obj, "PatternType")) != 2:
                        raise _pdf_resource_limit()
                else:
                    raise _pdf_resource_limit()
        elif role == "XObject":
            for idx in range(m.pdf_dict_len(d)):
                entry = m.pdf_dict_get_val(d, idx)
                if m.pdf_is_null(entry):
                    continue
                if not m.pdf_is_stream(entry):
                    raise _pdf_resource_limit()
                xo_obj = m.pdf_resolve_indirect(entry)
                if m.pdf_to_name(m.pdf_dict_gets(xo_obj, "Subtype")) in {"Image", "PS"}:
                    continue
                _add_graphic_stream(entry, content_costs, graphic_streams)
        elif role == "SMask":
            g_val = m.pdf_dict_gets(d, "G")
            if not m.pdf_is_null(g_val):
                _add_graphic_stream(g_val, content_costs, graphic_streams)

    for xref in range(1, xref_count):
        if m.ll_pdf_get_xref_entry(pdf.m_internal, xref).type not in ("n", "o"):
            continue
        root = m.pdf_load_object(pdf, xref)
        if not (m.pdf_is_dict(root) or m.pdf_is_array(root)):
            continue
        stack: list[tuple[Any, int]] = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            steps += 1
            if steps > max_steps or depth > _GRAPHIC_WALK_MAX_DEPTH:
                raise _pdf_resource_limit()
            if m.pdf_is_dict(node):
                for idx in range(m.pdf_dict_len(node)):
                    key = m.pdf_to_name(m.pdf_dict_get_key(node, idx))
                    val = m.pdf_dict_get_val(node, idx)
                    if key in {"CharProcs", "AP", "Pattern", "XObject"}:
                        inspect_special_dict(key, val)
                    elif key == "SMask":
                        if m.pdf_is_dict(val) and not m.pdf_is_stream(val):
                            inspect_special_dict("SMask", val)
                    if not m.pdf_is_indirect(val) and (m.pdf_is_dict(val) or m.pdf_is_array(val)):
                        stack.append((val, depth + 1))
            elif m.pdf_is_array(node):
                for idx in range(m.pdf_array_len(node)):
                    elem = m.pdf_array_get(node, idx)
                    if not m.pdf_is_indirect(elem) and (m.pdf_is_dict(elem) or m.pdf_is_array(elem)):
                        stack.append((elem, depth + 1))
    return graphic_streams


def _inline_content_groups(
    doc, pdf, graphic_streams: set[int], stream_costs: dict[int, int],
) -> Iterator[tuple[int, ...]]:
    m = pymupdf.mupdf
    yield from ((xref,) for xref in sorted(graphic_streams))
    references = 0
    for index in range(doc.page_count):
        page = m.pdf_lookup_page_obj(pdf, index)
        contents = m.pdf_dict_gets(page, "Contents")
        if m.pdf_is_null(contents):
            continue
        count = m.pdf_array_len(contents) if m.pdf_is_array(contents) else 1
        references += count
        if references > MAX_PDF_OBJECTS:
            raise _pdf_resource_limit()
        group = (
            tuple(m.pdf_to_num(m.pdf_array_get(contents, i)) for i in range(count))
            if m.pdf_is_array(contents) else (m.pdf_to_num(contents),)
        )
        if any(xref not in stream_costs for xref in group):
            raise _pdf_resource_limit()
        if group:
            yield group


def _check_inline_content(
    doc, pdf, graphic_streams: set[int], stream_costs: dict[int, int], remaining: int,
) -> None:
    m = pymupdf.mupdf
    seen: set[tuple[int, ...]] = set()
    scan_budget = MAX_PDF_DECODED_BYTES
    for group in _inline_content_groups(doc, pdf, graphic_streams, stream_costs):
        if group in seen:
            continue
        seen.add(group)
        scan_budget -= sum(stream_costs[xref] for xref in group)
        if scan_budget < 0:
            raise _pdf_resource_limit()
        parts = [doc.xref_stream(xref) for xref in group]
        # MuPDF inserts a space between /Contents array entries. Preserve lexical
        # context across them and charge each image to the stream containing its BI.
        data = b" ".join(parts)
        if b"BI" not in data:
            continue
        offsets = [0]
        for part in parts:
            offsets.append(offsets[-1] + len(part) + 1)
        budgets = [MAX_PDF_STREAM_BYTES - stream_costs[xref] for xref in group]
        data_buffer = m.fz_new_buffer_from_copied_data(data)
        source = m.fz_open_buffer(data_buffer)
        lexbuf = m.PdfLexbuf(m.PDF_LEXBUF_SMALL)
        try:
            while (token := m.pdf_lex(source, lexbuf)) != m.PDF_TOK_EOF:
                if token == m.PDF_TOK_ERROR:
                    raise _pdf_resource_limit()
                if token == m.PDF_TOK_KEYWORD and lexbuf.m_internal.scratch == "BI":
                    index = bisect_right(offsets, m.fz_tell(source) - 2) - 1
                    cost = _inline_image_cost(
                        pdf,
                        source,
                        lexbuf,
                        data,
                        min(remaining, budgets[index]),
                        data_buffer=data_buffer,
                    )
                    budgets[index] -= cost
                    remaining -= cost
        except (pymupdf.mupdf.FzErrorBase, UnicodeError) as exc:
            raise _pdf_resource_limit() from exc


def _check_page_image_budgets(
    doc,
    pdf,
    xref_count: int,
    image_costs: dict[int, int],
    page_image_limit: int,
) -> None:
    """Enforce per-page (and unreferenced) decoded image frame budgets."""
    if not image_costs or sum(image_costs.values()) <= page_image_limit:
        return

    m = pymupdf.mupdf
    max_steps = max(_GRAPHIC_WALK_MIN_STEPS, xref_count * 32)
    steps = 0
    memo: dict[tuple[str, int], frozenset[int]] = {}
    active: set[tuple[str, int]] = set()

    def step() -> None:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            raise _pdf_resource_limit()

    def collect_image_obj(img_obj, depth: int) -> tuple[frozenset[int], bool]:
        step()
        if depth > _GRAPHIC_WALK_MAX_DEPTH:
            raise _pdf_resource_limit()
        if m.pdf_is_null(img_obj) or not m.pdf_is_stream(img_obj):
            return frozenset(), False
        xref = m.pdf_to_num(img_obj)
        if xref not in image_costs:
            return frozenset(), False
        key = ("img", xref)
        if key in memo:
            return memo[key], False
        if key in active:
            return frozenset(), True
        active.add(key)
        cycle_hit = False
        found: set[int] = {xref}
        try:
            resolved = m.pdf_resolve_indirect(img_obj)
            for mask_key in ("SMask", "Mask"):
                mask = m.pdf_dict_gets(resolved, mask_key)
                if m.pdf_is_stream(mask):
                    sub, sub_cycle = collect_image_obj(mask, depth + 1)
                    found.update(sub)
                    cycle_hit = cycle_hit or sub_cycle
            alternates = m.pdf_dict_gets(resolved, "Alternates")
            if m.pdf_is_array(alternates):
                alt_arr = m.pdf_resolve_indirect(alternates)
                for idx in range(m.pdf_array_len(alt_arr)):
                    step()
                    alt_entry = m.pdf_array_get(alt_arr, idx)
                    if m.pdf_is_dict(alt_entry):
                        alt_img = m.pdf_dict_gets(m.pdf_resolve_indirect(alt_entry), "Image")
                        if m.pdf_is_stream(alt_img):
                            sub, sub_cycle = collect_image_obj(alt_img, depth + 1)
                            found.update(sub)
                            cycle_hit = cycle_hit or sub_cycle
        finally:
            active.discard(key)
        result = frozenset(found)
        if not cycle_hit:
            memo[key] = result
        return result, cycle_hit

    def collect_resources(res_obj, depth: int) -> tuple[frozenset[int], bool]:
        step()
        if depth > _GRAPHIC_WALK_MAX_DEPTH:
            raise _pdf_resource_limit()
        if m.pdf_is_null(res_obj) or not m.pdf_is_dict(res_obj):
            return frozenset(), False

        cache_key: tuple[str, int] | None = None
        if m.pdf_is_indirect(res_obj):
            cache_key = ("res", m.pdf_to_num(res_obj))
            if cache_key in memo:
                return memo[cache_key], False
            if cache_key in active:
                return frozenset(), True
            active.add(cache_key)

        cycle_hit = False
        found: set[int] = set()
        try:
            res = m.pdf_resolve_indirect(res_obj)

            xobjs = m.pdf_dict_gets(res, "XObject")
            if m.pdf_is_dict(xobjs):
                xobjs_dict = m.pdf_resolve_indirect(xobjs)
                for idx in range(m.pdf_dict_len(xobjs_dict)):
                    step()
                    entry = m.pdf_dict_get_val(xobjs_dict, idx)
                    if not m.pdf_is_stream(entry):
                        continue
                    xref = m.pdf_to_num(entry)
                    if xref in image_costs:
                        sub, sub_cycle = collect_image_obj(entry, depth + 1)
                    else:
                        sub, sub_cycle = collect_stream_resources(entry, depth + 1)
                    found.update(sub)
                    cycle_hit = cycle_hit or sub_cycle

            patterns = m.pdf_dict_gets(res, "Pattern")
            if m.pdf_is_dict(patterns):
                pat_dict = m.pdf_resolve_indirect(patterns)
                for idx in range(m.pdf_dict_len(pat_dict)):
                    step()
                    entry = m.pdf_dict_get_val(pat_dict, idx)
                    if m.pdf_is_stream(entry):
                        sub, sub_cycle = collect_stream_resources(entry, depth + 1)
                        found.update(sub)
                        cycle_hit = cycle_hit or sub_cycle

            fonts = m.pdf_dict_gets(res, "Font")
            if m.pdf_is_dict(fonts):
                font_dict = m.pdf_resolve_indirect(fonts)
                for idx in range(m.pdf_dict_len(font_dict)):
                    step()
                    entry = m.pdf_dict_get_val(font_dict, idx)
                    if m.pdf_is_dict(entry):
                        font_res = m.pdf_dict_gets(m.pdf_resolve_indirect(entry), "Resources")
                        if not m.pdf_is_null(font_res):
                            sub, sub_cycle = collect_resources(font_res, depth + 1)
                            found.update(sub)
                            cycle_hit = cycle_hit or sub_cycle

            gstates = m.pdf_dict_gets(res, "ExtGState")
            if m.pdf_is_dict(gstates):
                gs_dict = m.pdf_resolve_indirect(gstates)
                for idx in range(m.pdf_dict_len(gs_dict)):
                    step()
                    entry = m.pdf_dict_get_val(gs_dict, idx)
                    if m.pdf_is_dict(entry):
                        smask = m.pdf_dict_gets(m.pdf_resolve_indirect(entry), "SMask")
                        if m.pdf_is_dict(smask) and not m.pdf_is_stream(smask):
                            g_stream = m.pdf_dict_gets(m.pdf_resolve_indirect(smask), "G")
                            if m.pdf_is_stream(g_stream):
                                sub, sub_cycle = collect_stream_resources(g_stream, depth + 1)
                                found.update(sub)
                                cycle_hit = cycle_hit or sub_cycle
        finally:
            if cache_key is not None:
                active.discard(cache_key)

        result = frozenset(found)
        if cache_key is not None and not cycle_hit:
            memo[cache_key] = result
        return result, cycle_hit

    def collect_stream_resources(stream_obj, depth: int) -> tuple[frozenset[int], bool]:
        step()
        if depth > _GRAPHIC_WALK_MAX_DEPTH:
            raise _pdf_resource_limit()
        if not m.pdf_is_stream(stream_obj):
            return frozenset(), False
        key = ("stream", m.pdf_to_num(stream_obj))
        if key in memo:
            return memo[key], False
        if key in active:
            return frozenset(), True
        active.add(key)
        cycle_hit = False
        try:
            stream_res = m.pdf_dict_gets(m.pdf_resolve_indirect(stream_obj), "Resources")
            result, cycle_hit = collect_resources(stream_res, depth + 1)
        finally:
            active.discard(key)
        if not cycle_hit:
            memo[key] = result
        return result, cycle_hit

    def resolve_page_resources(page_obj):
        node = page_obj
        seen_parents: set[int] = set()
        for _ in range(_GRAPHIC_WALK_MAX_DEPTH):
            step()
            if m.pdf_is_null(node) or not m.pdf_is_dict(node):
                return None
            if m.pdf_is_indirect(node):
                node_num = m.pdf_to_num(node)
                if node_num in seen_parents:
                    return None
                seen_parents.add(node_num)
            resolved = m.pdf_resolve_indirect(node)
            res = m.pdf_dict_gets(resolved, "Resources")
            if not m.pdf_is_null(res):
                return res
            node = m.pdf_dict_gets(resolved, "Parent")
        raise _pdf_resource_limit()

    referenced_images: set[int] = set()
    for page_index in range(doc.page_count):
        page = m.pdf_lookup_page_obj(pdf, page_index)
        page_images: set[int] = set()

        page_res = resolve_page_resources(page)
        if page_res is not None:
            sub, _ = collect_resources(page_res, 0)
            page_images.update(sub)

        annots = m.pdf_dict_gets(page, "Annots")
        if m.pdf_is_array(annots):
            annot_arr = m.pdf_resolve_indirect(annots)
            for annot_idx in range(m.pdf_array_len(annot_arr)):
                step()
                annot = m.pdf_array_get(annot_arr, annot_idx)
                if not m.pdf_is_dict(annot):
                    continue
                ap = m.pdf_dict_gets(m.pdf_resolve_indirect(annot), "AP")
                if not m.pdf_is_dict(ap) or m.pdf_is_stream(ap):
                    continue
                ap_dict = m.pdf_resolve_indirect(ap)
                for ap_key in ("N", "R", "D"):
                    ap_entry = m.pdf_dict_gets(ap_dict, ap_key)
                    if m.pdf_is_null(ap_entry):
                        continue
                    if m.pdf_is_stream(ap_entry):
                        sub, _ = collect_stream_resources(ap_entry, 1)
                        page_images.update(sub)
                    elif m.pdf_is_dict(ap_entry):
                        sub_dict = m.pdf_resolve_indirect(ap_entry)
                        for sub_idx in range(m.pdf_dict_len(sub_dict)):
                            step()
                            sub_val = m.pdf_dict_get_val(sub_dict, sub_idx)
                            if m.pdf_is_stream(sub_val):
                                sub, _ = collect_stream_resources(sub_val, 1)
                                page_images.update(sub)

        if sum(image_costs[xref] for xref in page_images) > page_image_limit:
            raise _pdf_resource_limit()
        referenced_images.update(page_images)

    unreferenced_cost = sum(
        cost for xref, cost in image_costs.items() if xref not in referenced_images
    )
    if unreferenced_cost > page_image_limit:
        raise _pdf_resource_limit()


def preflight_pdf_document(doc: pymupdf.Document, *, max_pages: int | None = None) -> None:
    """Bound object tables and decoded streams before native page operations."""
    if getattr(doc, "_pdfcheck_preflight_complete", False) and not doc.is_dirty:
        return
    m = pymupdf.mupdf
    pdf = pymupdf._as_pdf_document(doc.this)
    xref_count = doc.xref_length()
    if xref_count > MAX_PDF_OBJECTS:
        raise _pdf_resource_limit()
    remaining = MAX_PDF_DECODED_BYTES
    page_image_limit = min(MAX_PDF_PAGE_IMAGE_DECODED_BYTES, MAX_PDF_DECODED_BYTES)
    image_remaining = MAX_PDF_TOTAL_IMAGE_DECODED_BYTES
    compressed_objects = 0
    content_costs: dict[int, int] = {}
    image_costs: dict[int, int] = {}
    initial_streams: set[int] = set()
    for xref in range(1, xref_count):
        # Entries stored inside an object stream cannot themselves contain streams.
        # Check the containing ObjStm before a page load materializes its objects.
        if m.ll_pdf_get_xref_entry(pdf.m_internal, xref).type != "n" or not doc.xref_is_stream(xref):
            continue
        obj = m.pdf_load_object(pdf, xref)
        if m.pdf_to_name(m.pdf_dict_gets(obj, "Type")) == "ObjStm":
            count = m.pdf_to_int64(m.pdf_dict_gets(obj, "N"))
            compressed_objects += count
            if count < 0 or compressed_objects > MAX_PDF_OBJECTS:
                raise _pdf_resource_limit()
        subtype = m.pdf_to_name(m.pdf_dict_gets(obj, "Subtype"))
        if subtype == "Image":
            limit = min(image_remaining, page_image_limit, MAX_PDF_STREAM_BYTES)
            cost = _stream_cost(pdf, xref, obj, limit)
            if cost > limit:
                raise _pdf_resource_limit()
            image_remaining -= cost
            image_costs[xref] = cost
        else:
            limit = min(remaining, MAX_PDF_STREAM_BYTES)
            cost = _stream_cost(pdf, xref, obj, limit)
            if cost > limit:
                raise _pdf_resource_limit()
            remaining -= cost
            content_costs[xref] = cost
        obj_type = m.pdf_to_name(m.pdf_dict_gets(obj, "Type"))
        pattern_type = m.pdf_to_int64(m.pdf_dict_gets(obj, "PatternType"))
        if subtype == "Form" or pattern_type == 1 or (obj_type == "Pattern" and pattern_type != 2):
            initial_streams.add(xref)
    if max_pages is None or doc.page_count <= max_pages:
        _check_page_image_budgets(doc, pdf, xref_count, image_costs, page_image_limit)
        graphic_streams = _collect_graphic_streams(pdf, xref_count, content_costs, initial_streams)
        _check_inline_content(doc, pdf, graphic_streams, content_costs, remaining)
    else:
        return  # The caller rejects the page count before any page operations.
    doc._pdfcheck_preflight_complete = True


def open_pdf_safely(
    data: bytes,
    max_pages: int = MAX_PAGES,
    filename: str = DEFAULT_FILENAME,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> pymupdf.Document:
    """Validate and open PDF bytes in memory, rejecting encrypted, corrupt, or oversized docs.

    Guarantees closing the underlying PyMuPDF handle if any validation check fails.
    """
    safe_name = sanitize_filename(filename)
    validated = validate_pdf_bytes(data, filename=safe_name, max_bytes=max_bytes)

    try:
        doc = pymupdf.open(stream=validated, filetype="pdf")
    except MemoryError:
        raise
    except Exception as exc:
        raise PdfSecurityError(
            f"File '{safe_name}' is corrupt or cannot be parsed as a PDF.",
            error_code="CORRUPT_PDF",
            status_code=400,
        ) from exc

    try:
        if doc.needs_pass:
            raise PdfSecurityError(
                f"File '{safe_name}' is password-protected/encrypted and cannot be processed.",
                error_code="ENCRYPTED_PDF",
                status_code=422,
            )

        preflight_pdf_document(doc, max_pages=max_pages)
        page_count = doc.page_count
        if page_count < 1:
            raise PdfSecurityError(
                f"File '{safe_name}' contains no readable pages.",
                error_code="CORRUPT_PDF",
                status_code=400,
            )

        if page_count > max_pages:
            raise PdfSecurityError(
                f"File '{safe_name}' has {page_count} pages, exceeding the limit of {max_pages}.",
                error_code="TOO_MANY_PAGES",
                status_code=413,
            )

        return doc
    except (PdfSecurityError, MemoryError):
        doc.close()
        raise
    except Exception as exc:
        doc.close()
        raise PdfSecurityError(
            f"File '{safe_name}' is corrupt or malformed.",
            error_code="CORRUPT_PDF",
            status_code=400,
        ) from exc


__all__ = [
    "AsyncReadableUpload",
    "DEFAULT_DOCX_FILENAME",
    "DEFAULT_DPI",
    "DEFAULT_FILENAME",
    "DOCX_COMPRESSION_RATIO_MIN_BYTES",
    "DOCX_ERROR_STATUS_CODES",
    "DOCX_MAGIC",
    "DOCX_MAX_XML_DEPTH",
    "DOCX_MAX_XML_NODES",
    "ERROR_STATUS_CODES",
    "MAX_CHARS_PER_PAGE",
    "MAX_DOCX_COMPRESSION_RATIO",
    "MAX_DOCX_ENTRIES",
    "MAX_DOCX_MEMBER_BYTES",
    "MAX_DOCX_UNCOMPRESSED_BYTES",
    "MAX_DPI",
    "MAX_FILENAME_LENGTH",
    "MAX_FILE_SIZE_BYTES",
    "MAX_FORM_FIELDS",
    "MAX_OCR_LANG_SEGMENTS",
    "MAX_OCR_PAGES",
    "MAX_PAGES",
    "MAX_RENDER_AXIS_PX",
    "MAX_TOTAL_CHARS",
    "MIN_DPI",
    "OLE2_MAGIC",
    "PDF_MAGIC",
    "PdfSecurityError",
    "UPLOAD_CHUNK_SIZE",
    "clamp_render_dpi",
    "compute_render_scale",
    "detect_document_format",
    "get_error_status_code",
    "load_max_file_size_bytes",
    "load_max_pages",
    "open_docx_zip_safely",
    "open_pdf_safely",
    "parse_ooxml_xml_safely",
    "read_docx_zip_member_limited",
    "read_upload_stream_limited",
    "sanitize_filename",
    "validate_docx_bytes",
    "validate_ocr_lang",
    "validate_page_number",
    "validate_pdf_bytes",
]
