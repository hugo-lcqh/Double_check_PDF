"""Local FastAPI web server for Double Check PDF (REST API + offline static Web UI)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated, TypeVar
from urllib.parse import parse_qsl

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
from pdf_checker.extractor import DEFAULT_OCR_LANG, check_tesseract_availability
from pdf_checker.models import ComparisonReport, OcrMode, VisualPageResult, VisualScope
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
    parse_options_header,
    payload_too_large,
    read_multipart_in_memory,
    read_upload_stream_limited,
    sanitize_filename,
    validate_ocr_lang,
    validate_pdf_bytes,
)
from pdf_checker.service import (
    DEFAULT_VISUAL_PAGE_DPI, PDF_WORKER_TIMEOUT_SECONDS, ComparisonService, PdfWorker,
)

STATIC_DIR: Path = Path(__file__).resolve().parent / "static"

COMPARE_MAX_DPI: int = 200
MAX_REPORT_BODY_BYTES: int = 50 * 1024 * 1024
MAX_PDF_WORKERS = 2
MAX_PDF_UPLOADS = 4
BODY_TIMEOUT_SECONDS = 15
_LOOPBACK_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\]|testserver)(?::([0-9]{1,5}))?")
_PdfResult = TypeVar("_PdfResult", ComparisonReport, VisualPageResult)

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


class HealthResponse(BaseModel):
    """Readiness and local Tesseract OCR capability status."""

    status: str = "ok"
    version: str
    tesseract_available: bool
    tesseract_languages: list[str]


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


def _build_html_download_filename(report: ComparisonReport) -> str:
    """Build a strict ASCII Content-Disposition filename safe against header injection."""
    sanitized = sanitize_filename(report.metadata.original_filename)
    stem = sanitized[:-4] if sanitized.lower().endswith(".pdf") else sanitized
    ascii_stem = _SAFE_HEADER_FILENAME_RE.sub("_", stem).strip("._-")[:60]
    if not ascii_stem:
        return "pdf-diff-report.html"
    return f"pdf-diff-report-{ascii_stem}.html"


def _render_report(raw_body: bytes) -> tuple[bytes, str]:
    check_report_json_structure(raw_body)
    try:
        report = ComparisonReport.model_validate_json(raw_body)
    except ValidationError:
        raise PdfSecurityError("Invalid report JSON.", "VALIDATION_ERROR", 422) from None
    return render_html_report(report).encode("utf-8"), _build_html_download_filename(report)


def _validated_pdf(upload: UploadFile, fallback_name: str, limit: int) -> tuple[bytes, str]:
    filename = sanitize_filename(upload.filename or fallback_name)
    try:
        return validate_pdf_bytes(upload.file.read(), filename=filename, max_bytes=limit), filename
    finally:
        upload.file.close()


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
        return HealthResponse(
            status="ok",
            version=__version__,
            tesseract_available=tesseract_available,
            tesseract_languages=tesseract_languages,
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
    ) -> ComparisonReport:
        validated_ocr_lang = validate_ocr_lang(ocr_lang)
        orig_bytes, orig_name = _validated_pdf(original_file, "original.pdf", upload_limit)
        mod_bytes, mod_name = _validated_pdf(modified_file, "modified.pdf", upload_limit)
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
    ) -> VisualPageResult:
        parsed_page_orig = _parse_optional_page_number(page_original, "page_original")
        parsed_page_mod = _parse_optional_page_number(page_modified, "page_modified")
        if parsed_page_orig is None and parsed_page_mod is None:
            raise PdfSecurityError(
                "At least one of page_original or page_modified must be provided.",
                "INVALID_PAGE_NUMBER",
            )

        orig_bytes, orig_name = None, "original.pdf"
        mod_bytes, mod_name = None, "modified.pdf"
        if original_file is not None:
            orig_bytes, orig_name = _validated_pdf(original_file, orig_name, upload_limit)
        elif parsed_page_orig is not None:
            raise PdfSecurityError("File 'original.pdf' is required when page_original is specified.", "EMPTY_FILE")
        if modified_file is not None:
            mod_bytes, mod_name = _validated_pdf(modified_file, mod_name, upload_limit)
        elif parsed_page_mod is not None:
            raise PdfSecurityError("File 'modified.pdf' is required when page_modified is specified.", "EMPTY_FILE")

        return await _run_pdf_worker(
            request,
            active_service.render_visual_page,
            orig_bytes=orig_bytes,
            mod_bytes=mod_bytes,
            page_original=parsed_page_orig,
            page_modified=parsed_page_mod,
            dpi=dpi,
            orig_name=orig_name,
            mod_name=mod_name,
            include_images=True,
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
            html_bytes, download_name = await run_in_threadpool(_render_report, raw_body)
        except HTMLReportTooLargeError as exc:
            return _error_response(exc)
        return Response(
            content=html_bytes,
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{download_name}"',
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
]
