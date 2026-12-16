"""Local FastAPI web server for Double Check PDF (REST API + offline static Web UI)."""

from __future__ import annotations

import asyncio
import re
import sys
import threading
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated, TypeVar
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pdf_checker import __version__
from pdf_checker.docx_converter import (
    DOCX_CONVERT_TIMEOUT_SECONDS,
    DocxConversionResult,
    convert_docx_to_pdf,
    detect_docx_converter,
)
from pdf_checker.docx_extractor import DocxExtractionResult, get_unsafe_conversion_reasons
from pdf_checker.extractor import DEFAULT_OCR_LANG, check_tesseract_availability
from pdf_checker.models import (
    ComparisonReport,
    DocumentFormat,
    DocumentSide,
    DocxConverterEngine,
    DocxMode,
    OcrMode,
    VisualPageResult,
    VisualScope,
)
from pdf_checker.reporter import HTMLReportTooLargeError, render_html_report
from pdf_checker.security import (
    DEFAULT_DPI,
    MAX_DPI,
    MAX_FILE_SIZE_BYTES,
    MAX_FORM_FIELD_BYTES,
    MAX_FORM_FIELDS,
    MAX_MULTIPART_OVERHEAD,
    MIN_DPI,
    PdfSecurityError,
    check_content_length,
    check_report_json_structure,
    detect_document_format,
    get_error_status_code,
    parse_options_header,
    payload_too_large,
    read_multipart_in_memory,
    read_upload_stream_limited,
    sanitize_filename,
    validate_ocr_lang,
)
from pdf_checker.service import (
    DEFAULT_VISUAL_PAGE_DPI, PDF_WORKER_TIMEOUT_SECONDS, ComparisonService, PdfWorker,
)

def resolve_static_dir() -> Path:
    """Resolve the Web UI static directory across PyInstaller frozen bundles and source trees."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            meipass_path = Path(meipass)
            candidates.append(meipass_path / "pdf_checker" / "static")
            candidates.append(meipass_path / "static")
        executable = getattr(sys, "executable", None)
        if executable:
            exe_dir = Path(executable).resolve().parent
            candidates.append(exe_dir / "pdf_checker" / "static")
            candidates.append(exe_dir / "static")

    default_static = Path(__file__).resolve().parent / "static"
    candidates.append(default_static)

    for candidate in candidates:
        if (candidate / "index.html").is_file() or candidate.is_dir():
            return candidate
    return default_static


STATIC_DIR: Path = resolve_static_dir()

COMPARE_MAX_DPI: int = 200
MAX_REPORT_BODY_BYTES: int = 50 * 1024 * 1024
MAX_PDF_WORKERS = 2
MAX_PDF_UPLOADS = 4
BODY_TIMEOUT_SECONDS = 15
_LOOPBACK_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\]|testserver)(?::([0-9]{1,5}))?")
_PdfResult = TypeVar("_PdfResult", ComparisonReport, VisualPageResult, DocxExtractionResult)

CSP_POLICY: str = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CSP_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_SAFE_HEADER_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DOT_UNDERSCORE_RE = re.compile(r"\._+|_+\.")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_UNSAFE_UTF8_FILENAME_RE = re.compile(r'[<>:"/\\|?*;]+')
_WHITESPACE_RE = re.compile(r"\s+")
_HTML_ASCII_STEM_MAX_CHARS = 80
_HTML_UTF8_STEM_MAX_BYTES = 150


class HealthResponse(BaseModel):
    """Readiness and local Tesseract OCR / DOCX converter capability status."""

    status: str = "ok"
    version: str
    tesseract_available: bool
    tesseract_languages: list[str]
    docx_converter_available: bool = False
    docx_converter_engine: DocxConverterEngine | None = None


class ErrorResponse(BaseModel):
    """Structured JSON error payload returned on 4xx/5xx API failures."""

    detail: str
    error_code: str


class OptionalStaticFiles(StaticFiles):
    """StaticFiles mount that returns 404 cleanly if the directory does not exist yet."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and self.directory is not None
            and not Path(self.directory).is_dir()
        ):
            response = JSONResponse(
                status_code=404,
                content={
                    "detail": "Static assets directory is not available.",
                    "error_code": "STATIC_NOT_FOUND",
                },
            )
            await response(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware enforcing strict CSP and privacy/security HTTP headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for header_name, header_value in SECURITY_HEADERS.items():
                    headers[header_name] = header_value
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def _error_response(exc: PdfSecurityError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.message, "error_code": exc.error_code},
    )


class _LocalApplication(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        return SecurityHeadersMiddleware(super().build_middleware_stack())


class _RequestBoundary:
    def __init__(self, app: ASGIApp, upload_bytes: int, report_bytes: int) -> None:
        self.app = app
        self.limits = {
            "/api/compare": 2 * upload_bytes + MAX_MULTIPART_OVERHEAD,
            "/api/visual-page": 2 * upload_bytes + MAX_MULTIPART_OVERHEAD,
            "/api/report/html": report_bytes,
        }
        self.upload_slots = BoundedSemaphore(MAX_PDF_UPLOADS)
        self.report_slot = BoundedSemaphore()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        host = _LOOPBACK_HOST.fullmatch(hosts[0].lower()) if len(hosts) == 1 else None
        if host is None or (host[2] and not 1 <= int(host[2]) <= 65535):
            error = PdfSecurityError("Invalid Host header.", "INVALID_HOST")
            return await _error_response(error)(scope, receive, send)

        path = scope["path"]
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root):]
        if scope["method"] != "POST":
            return await self.app(scope, receive, send)
        origins = headers.getlist("origin")
        scheme = scope["scheme"]
        port = int(host[2]) if host[2] else None
        same_origin = f"{scheme}://{host[1]}"
        if port is not None and port != {"http": 80, "https": 443}.get(scheme):
            same_origin += f":{port}"
        if headers.get("sec-fetch-site") in {"same-site", "cross-site"} or (
            origins and (len(origins) != 1 or origins[0].lower() != same_origin)
        ):
            error = PdfSecurityError("Cross-origin POST is forbidden.", "INVALID_ORIGIN", 403)
            return await _error_response(error)(scope, receive, send)

        limit = self.limits.get(path)
        if limit is None:
            return await self.app(scope, receive, send)
        try:
            check_content_length(headers, limit)
        except PdfSecurityError as exc:
            return await _error_response(exc)(scope, receive, send)

        received_bytes = 0
        body_complete = False
        is_report = path == "/api/report/html"
        slots = self.report_slot if is_report else self.upload_slots
        if not slots.acquire(blocking=False):
            error = PdfSecurityError("Server is busy. Retry shortly.", "SERVER_BUSY", 503)
            return await _error_response(error)(scope, receive, send)

        clock = asyncio.get_running_loop().time
        deadline = clock() + BODY_TIMEOUT_SECONDS

        async def receive_limited() -> Message:
            nonlocal received_bytes, body_complete
            if body_complete:
                return await receive()
            try:
                message = await asyncio.wait_for(receive(), deadline - clock())
            except TimeoutError:
                raise PdfSecurityError("Request body timed out.", "BODY_TIMEOUT", 408) from None
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > limit:
                    raise payload_too_large()
                if not message.get("more_body", False):
                    body_complete = True
                    if not is_report:
                        slots.release()
            return message

        try:
            await self.app(scope, receive_limited, send)
        finally:
            if not body_complete or is_report:
                slots.release()


class _InMemoryFormRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def with_bounded_form(request: Request) -> Response:
            media_type, options = parse_options_header(request.headers.get("content-type"))
            if media_type == b"multipart/form-data":
                async with (
                    aclosing(request.stream()) as stream,
                    read_multipart_in_memory(stream, options, request.app.state.max_upload_bytes) as form,
                ):
                    # Populate Starlette's form cache to keep FastAPI validation and OpenAPI.
                    request._form = form
                    return await handle(request)
            if media_type == b"application/x-www-form-urlencoded":
                raw = await _collect_body(request, MAX_MULTIPART_OVERHEAD)
                try:
                    fields = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=MAX_FORM_FIELDS)
                except UnicodeError:
                    raise PdfSecurityError("Invalid form data.", "INVALID_PAYLOAD") from None
                except ValueError:
                    raise payload_too_large() from None
                if any(len(value.encode("utf-8")) > MAX_FORM_FIELD_BYTES for _, value in fields):
                    raise payload_too_large()
                request._form = FormData(fields)
            else:
                request._form = FormData()
            return await handle(request)

        return with_bounded_form


async def _wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        continue


async def _run_pdf_worker(
    request: Request, method: Callable[..., _PdfResult], **kwargs,
) -> _PdfResult:
    slots = request.app.state.pdf_slots
    if not slots.acquire(blocking=False):
        raise PdfSecurityError("Server is busy. Retry shortly.", "SERVER_BUSY", 503)
    try:
        worker = PdfWorker(method, **kwargs)
        result = asyncio.wrap_future(worker.future)
        disconnect = asyncio.create_task(_wait_for_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                (result, disconnect), timeout=PDF_WORKER_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if result in done:
                result.exception()  # PdfWorker translates the concurrent future's failure.
                return worker.result()
            if disconnect in done:
                disconnect.result()
                raise ClientDisconnect()
            raise PdfSecurityError("PDF processing timed out.", "PDF_TIMEOUT", 504)
        finally:
            disconnect.cancel()
            result.cancel()
            try:
                worker.stop()
            finally:
                await asyncio.shield(run_in_threadpool(worker.close))
    finally:
        slots.release()


async def _run_docx_conversion(
    request: Request,
    orig_bytes: bytes,
    orig_name: str,
    max_bytes: int,
) -> DocxConversionResult:
    """Run Phase-2 DOCX-to-PDF conversion outside ``PdfWorker`` with disconnect cancellation."""
    slots = request.app.state.pdf_slots
    if not slots.acquire(blocking=False):
        raise PdfSecurityError("Server is busy. Retry shortly.", "SERVER_BUSY", 503)
    cancel_event = threading.Event()
    convert_task = asyncio.create_task(
        run_in_threadpool(
            convert_docx_to_pdf,
            orig_bytes,
            filename=orig_name,
            timeout_seconds=DOCX_CONVERT_TIMEOUT_SECONDS,
            max_input_bytes=max_bytes,
            max_output_bytes=max_bytes,
            cancel_event=cancel_event,
            skip_preflight=True,
        )
    )
    disconnect = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            (convert_task, disconnect),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if convert_task in done:
            return convert_task.result()
        cancel_event.set()
        disconnect.result()
        raise ClientDisconnect()
    except BaseException:
        cancel_event.set()
        raise
    finally:
        disconnect.cancel()
        try:
            await disconnect
        except (asyncio.CancelledError, Exception):
            pass
        if not convert_task.done():
            cancel_event.set()
            try:
                await asyncio.shield(convert_task)
            except BaseException:
                pass
        slots.release()


async def read_upload_limited(
    upload_file: UploadFile,
    max_bytes: int | None = None,
) -> bytes:
    """Stream-read an uploaded file in bounded chunks, rejecting payloads past ``max_bytes``."""
    limit = MAX_FILE_SIZE_BYTES if max_bytes is None else max_bytes
    return await read_upload_stream_limited(upload_file, max_bytes=limit)


async def _collect_body(request: Request, limit: int) -> bytes:
    check_content_length(request.headers, limit)
    buffer = bytearray()
    try:
        async with aclosing(request.stream()) as stream:
            async for chunk in stream:
                if len(buffer) + len(chunk) > limit:
                    raise payload_too_large()
                buffer.extend(chunk)
        return bytes(buffer)
    finally:
        buffer.clear()


async def read_request_body_limited(
    request: Request, max_bytes: int | None = None,
) -> bytes:
    """Read a report body with declared and actual size limits."""
    raw_body = await _collect_body(
        request, MAX_REPORT_BODY_BYTES if max_bytes is None else max_bytes,
    )
    if not raw_body:
        raise PdfSecurityError("Report JSON body is empty.", "EMPTY_FILE")
    return raw_body


def _parse_optional_page_number(raw: str | None, field_name: str) -> int | None:
    """Parse an optional multipart form page number into a positive 1-based int or None."""
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped or stripped.lower() in {"null", "none"}:
        return None
    try:
        page_num = int(stripped)
    except ValueError:
        raise PdfSecurityError(
            f"{field_name} must be a positive integer.",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        ) from None
    if page_num < 1:
        raise PdfSecurityError(
            f"{field_name} must be >= 1 (received {page_num}).",
            error_code="INVALID_PAGE_NUMBER",
            status_code=400,
        )
    return page_num


def _extract_report_stem_nfc(original_filename: str | None) -> str:
    """Sanitize and NFC-normalize a report filename, stripping a trailing .docx/.pdf extension."""
    sanitized = sanitize_filename(original_filename)
    nfc = unicodedata.normalize("NFC", sanitized)
    lower = nfc.lower()
    if lower.endswith(".docx"):
        return nfc[:-5]
    if lower.endswith(".pdf"):
        return nfc[:-4]
    return nfc


def _build_html_download_filename(report: ComparisonReport) -> str:
    """Build a strict ASCII Content-Disposition filename safe against header injection."""
    stem_nfc = _extract_report_stem_nfc(report.metadata.original_filename)
    folded = stem_nfc.replace("Đ", "D").replace("đ", "d")
    unaccented = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", folded)
        if unicodedata.category(ch) not in ("Mn", "Mc", "Me")
    )
    ascii_stem = _SAFE_HEADER_FILENAME_RE.sub("_", unaccented)
    ascii_stem = _DOT_UNDERSCORE_RE.sub("_", ascii_stem)
    ascii_stem = _MULTI_UNDERSCORE_RE.sub("_", ascii_stem).strip("._-")
    if len(ascii_stem) > _HTML_ASCII_STEM_MAX_CHARS:
        ascii_stem = ascii_stem[:_HTML_ASCII_STEM_MAX_CHARS].rstrip("._-")
    if not ascii_stem:
        return "pdf-diff-report.html"
    return f"pdf-diff-report-{ascii_stem}.html"


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate a Unicode string cleanly on codepoint boundaries within max_bytes UTF-8."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    while truncated and unicodedata.category(truncated[-1]) in ("Mn", "Mc", "Me"):
        truncated = truncated[:-1]
    return truncated


def _build_html_utf8_filename(report: ComparisonReport) -> str:
    """Build a safe NFC UTF-8 download filename for RFC 5987 Content-Disposition."""
    stem_nfc = _extract_report_stem_nfc(report.metadata.original_filename)
    cleaned_chars: list[str] = []
    for ch in stem_nfc:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs"):
            continue
        if cat in ("Zl", "Zp"):
            cleaned_chars.append(" ")
        else:
            cleaned_chars.append(ch)
    utf8_stem = "".join(cleaned_chars)
    utf8_stem = _UNSAFE_UTF8_FILENAME_RE.sub(" ", utf8_stem)
    utf8_stem = _WHITESPACE_RE.sub(" ", utf8_stem).strip(" .")
    utf8_stem = _truncate_utf8_bytes(utf8_stem, _HTML_UTF8_STEM_MAX_BYTES).rstrip(" ._-")
    if not utf8_stem:
        return "pdf-diff-report.html"
    return f"pdf-diff-report-{utf8_stem}.html"


def _build_html_content_disposition(report: ComparisonReport) -> str:
    """Build a safe Content-Disposition header with ASCII fallback and RFC 5987 UTF-8 filename*."""
    ascii_filename = _build_html_download_filename(report)
    utf8_filename = _build_html_utf8_filename(report)
    if utf8_filename != ascii_filename and not utf8_filename.isascii():
        encoded_utf8 = quote(utf8_filename, safe="-._~", encoding="utf-8")
        return f"attachment; filename=\"{ascii_filename}\"; filename*=UTF-8''{encoded_utf8}"
    return f'attachment; filename="{ascii_filename}"'


def _render_report(raw_body: bytes) -> tuple[bytes, str]:
    check_report_json_structure(raw_body)
    try:
        report = ComparisonReport.model_validate_json(raw_body)
    except ValidationError:
        raise PdfSecurityError("Invalid report JSON.", "VALIDATION_ERROR", 422) from None
    return render_html_report(report).encode("utf-8"), _build_html_content_disposition(report)


def _build_unsafe_docx_conversion_warning(
    reasons: list[str],
    *,
    for_visual_page: bool = False,
) -> str:
    joined = "; ".join(reasons)
    if for_visual_page:
        return (
            "Đã chặn chuyển đổi tệp Word (.docx) sang PDF qua Word/LibreOffice vì lý do bảo mật "
            f"({joined}). Vui lòng dùng chế độ preview_only=true để xem trang PDF trả về an toàn."
        )
    return (
        "Đã chặn chuyển đổi tự động Word (.docx) sang PDF qua Word/LibreOffice vì lý do bảo mật "
        f"({joined}); hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần (docx_vs_pdf)."
    )


def _read_and_detect_upload(
    upload: UploadFile,
    fallback_name: str,
    side: DocumentSide,
    limit: int,
) -> tuple[bytes, str, DocumentFormat]:
    filename = sanitize_filename(upload.filename or fallback_name)
    try:
        raw = upload.file.read()
    finally:
        upload.file.close()
    fmt = detect_document_format(raw, filename=filename, side=side, max_bytes=limit)
    return raw, filename, fmt


def create_app(
    *,
    service: ComparisonService | None = None,
    static_dir: Path | None = None,
    max_upload_bytes: int | None = None,
    max_report_bytes: int | None = None,
) -> FastAPI:
    """Create and configure the local Double Check PDF FastAPI application."""
    resolved_static_dir = Path(static_dir) if static_dir is not None else STATIC_DIR

    upload_limit = max_upload_bytes
    if upload_limit is None:
        upload_limit = MAX_FILE_SIZE_BYTES if service is None else service.max_file_size_bytes
    report_limit = MAX_REPORT_BODY_BYTES if max_report_bytes is None else max_report_bytes
    active_service = service if service is not None else ComparisonService(max_file_size_bytes=upload_limit)

    fastapi_app = _LocalApplication(
        title="Double Check PDF",
        description="100% local PDF contract diff, hidden-text forensics, and risk checker.",
        version=__version__,
        docs_url=None,
        redoc_url=None,
    )

    fastapi_app.state.max_upload_bytes = upload_limit
    fastapi_app.state.pdf_slots = BoundedSemaphore(MAX_PDF_WORKERS)
    fastapi_app.add_middleware(_RequestBoundary, upload_bytes=upload_limit, report_bytes=report_limit)
    pdf_routes = APIRouter(route_class=_InMemoryFormRoute)
    fastapi_app.mount(
        "/static",
        OptionalStaticFiles(directory=resolved_static_dir, check_dir=False),
        name="static",
    )

    @fastapi_app.exception_handler(PdfSecurityError)
    async def _handle_pdf_security_error(request: Request, exc: PdfSecurityError) -> JSONResponse:
        return _error_response(exc)

    @fastapi_app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error_response(PdfSecurityError("Invalid request parameters.", "VALIDATION_ERROR", 422))

    @fastapi_app.exception_handler(ClientDisconnect)
    async def _handle_disconnect(request: Request, exc: ClientDisconnect) -> JSONResponse:
        return _error_response(PdfSecurityError("Client disconnected.", "CLIENT_DISCONNECTED"))

    @fastapi_app.get("/", include_in_schema=False)
    async def serve_index() -> Response:
        index_path = resolved_static_dir / "index.html"
        if not index_path.is_file():
            return JSONResponse(
                status_code=404,
                content={
                    "detail": "Web UI index.html is not available.",
                    "error_code": "UI_NOT_FOUND",
                },
            )
        return FileResponse(index_path, media_type="text/html; charset=utf-8")

    @fastapi_app.get("/api/health", response_model=HealthResponse)
    async def api_health() -> HealthResponse:
        tesseract_available, tesseract_languages = await run_in_threadpool(
            check_tesseract_availability
        )
        converter_info = await run_in_threadpool(detect_docx_converter)
        return HealthResponse(
            status="ok",
            version=__version__,
            tesseract_available=tesseract_available,
            tesseract_languages=tesseract_languages,
            docx_converter_available=converter_info.available,
            docx_converter_engine=converter_info.engine,
        )

    @pdf_routes.post(
        "/api/compare",
        response_model=ComparisonReport,
        responses={
            400: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def api_compare(
        request: Request,
        original_file: Annotated[UploadFile, File(...)],
        modified_file: Annotated[UploadFile, File(...)],
        ocr_mode: Annotated[OcrMode, Form()] = OcrMode.AUTO,
        ocr_lang: Annotated[str, Form()] = DEFAULT_OCR_LANG,
        visual_scope: Annotated[VisualScope, Form()] = VisualScope.CHANGED_ONLY,
        visual_dpi: Annotated[int, Form(ge=MIN_DPI, le=COMPARE_MAX_DPI)] = DEFAULT_DPI,
        docx_mode: Annotated[DocxMode, Form()] = DocxMode.AUTO,
    ) -> ComparisonReport:
        validated_ocr_lang = validate_ocr_lang(ocr_lang)
        orig_bytes, orig_name, orig_fmt = _read_and_detect_upload(
            original_file, "original.pdf", "original", upload_limit
        )
        mod_bytes, mod_name, _ = _read_and_detect_upload(
            modified_file, "modified.pdf", "modified", upload_limit
        )
        if orig_fmt == "pdf":
            return await _run_pdf_worker(
                request,
                active_service.compare_pdfs,
                orig_bytes=orig_bytes,
                mod_bytes=mod_bytes,
                orig_name=orig_name,
                mod_name=mod_name,
                ocr_mode=ocr_mode,
                ocr_lang=validated_ocr_lang,
                visual_scope=visual_scope,
                visual_dpi=visual_dpi,
            )

        # Phase 1: OOXML trust-boundary validation and XML forensics inside 1 GiB PdfWorker.
        docx_result = await _run_pdf_worker(
            request,
            active_service.inspect_docx_bytes,
            orig_bytes=orig_bytes,
            orig_name=orig_name,
        )

        # Security gate: NEVER invoke Word COM / LibreOffice when Phase 1 flags unsafe constructs.
        unsafe_conversion_reasons = get_unsafe_conversion_reasons(docx_result)

        # Phase 2: Run Word/LibreOffice conversion outside PdfWorker (no RLIMIT_AS 1 GiB cap).
        conversion: DocxConversionResult | None = None
        fallback_warning: str | None = None
        if unsafe_conversion_reasons:
            fallback_warning = _build_unsafe_docx_conversion_warning(unsafe_conversion_reasons)
        elif docx_mode is DocxMode.AUTO:
            conversion = await _run_docx_conversion(
                request,
                orig_bytes,
                orig_name,
                upload_limit,
            )
            fallback_warning = conversion.warning

        # Phase 3: Tier-1 PDF↔PDF hybrid or Tier-2 docx_vs_pdf inside 1 GiB PdfWorker.
        if (
            not unsafe_conversion_reasons
            and conversion is not None
            and conversion.success
            and conversion.pdf_bytes is not None
        ):
            return await _run_pdf_worker(
                request,
                active_service.compare_hybrid_with_converted_pdf,
                docx_result=docx_result,
                converted_pdf_bytes=conversion.pdf_bytes,
                mod_bytes=mod_bytes,
                orig_name=orig_name,
                mod_name=mod_name,
                ocr_mode=ocr_mode,
                ocr_lang=validated_ocr_lang,
                visual_scope=visual_scope,
                visual_dpi=visual_dpi,
                docx_mode=docx_mode,
                converter_engine=conversion.engine,
            )

        return await _run_pdf_worker(
            request,
            active_service.compare_docx_text_only,
            docx_result=docx_result,
            mod_bytes=mod_bytes,
            orig_name=orig_name,
            mod_name=mod_name,
            ocr_mode=ocr_mode,
            ocr_lang=validated_ocr_lang,
            visual_scope=visual_scope,
            visual_dpi=visual_dpi,
            docx_mode=docx_mode,
            fallback_warning=fallback_warning,
        )

    @pdf_routes.post(
        "/api/visual-page",
        response_model=VisualPageResult,
        responses={
            400: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def api_visual_page(
        request: Request,
        original_file: Annotated[UploadFile | None, File()] = None,
        modified_file: Annotated[UploadFile | None, File()] = None,
        page_original: Annotated[str | None, Form()] = None,
        page_modified: Annotated[str | None, Form()] = None,
        dpi: Annotated[int, Form(ge=MIN_DPI, le=MAX_DPI)] = DEFAULT_VISUAL_PAGE_DPI,
        preview_only: Annotated[bool, Form()] = False,
    ) -> VisualPageResult:
        parsed_page_orig = _parse_optional_page_number(page_original, "page_original")
        parsed_page_mod = _parse_optional_page_number(page_modified, "page_modified")
        if parsed_page_orig is None and parsed_page_mod is None:
            raise PdfSecurityError(
                "At least one of page_original or page_modified must be provided.",
                "INVALID_PAGE_NUMBER",
            )

        orig_bytes: bytes | None = None
        orig_name = "original.pdf"
        orig_fmt: DocumentFormat | None = None
        mod_bytes: bytes | None = None
        mod_name = "modified.pdf"

        if original_file is not None:
            orig_bytes, orig_name, orig_fmt = _read_and_detect_upload(
                original_file, orig_name, "original", upload_limit
            )
        elif parsed_page_orig is not None:
            raise PdfSecurityError("File 'original.pdf' is required when page_original is specified.", "EMPTY_FILE")
        if modified_file is not None:
            mod_bytes, mod_name, _ = _read_and_detect_upload(
                modified_file, mod_name, "modified", upload_limit
            )
        elif parsed_page_mod is not None:
            raise PdfSecurityError("File 'modified.pdf' is required when page_modified is specified.", "EMPTY_FILE")

        if preview_only:
            if parsed_page_orig is not None:
                if orig_fmt == "docx":
                    raise PdfSecurityError(
                        "Không thể đối chiếu trực quan trang gốc trực tiếp từ tệp Word (.docx) ở chế độ preview_only.",
                        "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX",
                        get_error_status_code("VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"),
                    )
                raise PdfSecurityError(
                    "page_original is not supported when preview_only=True.",
                    "INVALID_PAGE_NUMBER",
                )
            if parsed_page_mod is None:
                raise PdfSecurityError(
                    "page_modified is required when preview_only=True.",
                    "INVALID_PAGE_NUMBER",
                )

        effective_orig_bytes = orig_bytes
        if orig_fmt == "docx" and parsed_page_orig is not None and not preview_only:
            assert orig_bytes is not None
            docx_result = await _run_pdf_worker(
                request,
                active_service.inspect_docx_bytes,
                orig_bytes=orig_bytes,
                orig_name=orig_name,
            )
            unsafe_conversion_reasons = get_unsafe_conversion_reasons(docx_result)
            if unsafe_conversion_reasons:
                raise PdfSecurityError(
                    _build_unsafe_docx_conversion_warning(
                        unsafe_conversion_reasons, for_visual_page=True
                    ),
                    "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX",
                    get_error_status_code("VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"),
                )
            conversion = await _run_docx_conversion(
                request,
                orig_bytes,
                orig_name,
                upload_limit,
            )
            if not conversion.success or conversion.pdf_bytes is None:
                raise PdfSecurityError(
                    conversion.warning
                    or "Không thể chuyển đổi tệp Word (.docx) sang PDF để hiển thị đối chiếu trực quan.",
                    "VISUAL_DIFF_UNSUPPORTED_FOR_DOCX",
                    get_error_status_code("VISUAL_DIFF_UNSUPPORTED_FOR_DOCX"),
                )
            effective_orig_bytes = conversion.pdf_bytes

        return await _run_pdf_worker(
            request,
            active_service.render_visual_page,
            orig_bytes=effective_orig_bytes,
            mod_bytes=mod_bytes,
            page_original=parsed_page_orig,
            page_modified=parsed_page_mod,
            dpi=dpi,
            orig_name=orig_name,
            mod_name=mod_name,
            include_images=True,
            preview_only=preview_only,
        )

    fastapi_app.include_router(pdf_routes)

    @fastapi_app.post(
        "/api/report/html",
        responses={
            200: {"content": {"text/html; charset=utf-8": {}}},
            400: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def api_report_html(request: Request) -> Response:
        raw_body = await read_request_body_limited(request, max_bytes=report_limit)
        try:
            html_bytes, content_disposition = await run_in_threadpool(_render_report, raw_body)
        except HTMLReportTooLargeError as exc:
            return _error_response(exc)
        return Response(
            content=html_bytes,
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": content_disposition,
            },
        )

    return fastapi_app


app: FastAPI = create_app()

__all__ = [
    "COMPARE_MAX_DPI",
    "CSP_POLICY",
    "ErrorResponse",
    "HealthResponse",
    "MAX_FILE_SIZE_BYTES",
    "MAX_REPORT_BODY_BYTES",
    "SECURITY_HEADERS",
    "STATIC_DIR",
    "SecurityHeadersMiddleware",
    "app",
    "create_app",
    "read_request_body_limited",
    "read_upload_limited",
    "resolve_static_dir",
]
