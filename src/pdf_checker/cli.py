"""Command-line interface for Double Check PDF."""

from __future__ import annotations

import argparse
import importlib
import ipaddress
import json
import multiprocessing
import os
import socket
import sys
import unicodedata
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from pdf_checker import __version__
from pdf_checker.extractor import DEFAULT_OCR_LANG
from pdf_checker.models import (
    ChangeType,
    ComparisonReport,
    DocxMode,
    OcrMode,
    PageGroup,
    RiskLevel,
    Verdict,
    VisualScope,
)
from pdf_checker.report_items import project_report_items
from pdf_checker.reporter import render_html_report, render_json_report
from pdf_checker.risk_analyzer import RISK_SEVERITY_ORDER
from pdf_checker.security import DEFAULT_DPI, DOCX_MAGIC, MAX_DPI, MIN_DPI, PdfSecurityError
from pdf_checker.selftest import format_status_label, run_selftest
from pdf_checker.service import (
    PDF_WORKER_TIMEOUT_SECONDS,
    ComparisonService,
    PdfWorker,
    compare_files_isolated,
)

EXIT_OK: int = 0
EXIT_THRESHOLD_EXCEEDED: int = 1
EXIT_INVALID_INPUT: int = 2

FAIL_ON_CHOICES: tuple[str, ...] = ("any", "medium", "high", "critical")
_FAIL_ON_TO_MIN_LEVEL: dict[str, RiskLevel] = {
    "medium": RiskLevel.MEDIUM,
    "high": RiskLevel.HIGH,
    "critical": RiskLevel.CRITICAL,
}


def should_fail_report(report: ComparisonReport, fail_on: str) -> bool:
    """Return True when ``report`` contains differences/anomalies meeting ``fail_on``."""
    if fail_on not in FAIL_ON_CHOICES:
        raise ValueError(f"Unsupported fail_on threshold: {fail_on!r}")

    if fail_on == "any":
        return (
            report.verdict is not Verdict.SAFE_EXACT_MATCH
            or report.metadata.incomplete
            or report.metadata.checks.incomplete
            or report.metadata.checks.page_sizes_match is False
            or report.metadata.checks.visual_exact_match is False
            or bool(report.metadata.checks.link_changes)
            or bool(report.changes)
            or bool(report.anomalies)
            or not report.similarity.strict_exact_match
            or not report.similarity.normalized_exact_match
            or report.metadata.page_count_diff != 0
            or any(vp.has_visual_diff or vp.size_mismatch for vp in report.visual_pages)
        )

    min_severity = RISK_SEVERITY_ORDER[_FAIL_ON_TO_MIN_LEVEL[fail_on]]

    is_docx_font_drift = (
        report.metadata.comparison_mode == "docx_via_pdf"
        and report.metadata.page_count_diff != 0
        and not any(
            change.change_type in (ChangeType.PAGE_ADDED, ChangeType.PAGE_REMOVED)
            for change in report.changes
        )
        and not any(pd.status in ("added", "removed") for pd in report.page_diffs)
    )
    if (
        report.metadata.comparison_mode != "docx_vs_pdf"
        and report.metadata.page_count_diff != 0
        and not is_docx_font_drift
    ):
        return True
    if report.metadata.checks.link_changes and min_severity < RISK_SEVERITY_ORDER[RiskLevel.CRITICAL]:
        return True

    for change in report.changes:
        if RISK_SEVERITY_ORDER[change.risk_level] >= min_severity:
            return True

    for anomaly in report.anomalies:
        if RISK_SEVERITY_ORDER[anomaly.risk_level] >= min_severity:
            return True

    return False


def _terminal_text(text: str) -> str:
    return "".join(char for char in text if unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"})


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error(_terminal_text(message))


def _truncate_inline(text: str, max_len: int = 80) -> str:
    """Collapse newlines/whitespace into a concise single-line preview."""
    compact = _terminal_text(" ".join(text.split()))
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3].rstrip() + "..."


def _format_page_ref(
    page_original: int | None,
    page_modified: int | None,
    *,
    docx_stream: bool = False,
) -> str:
    if page_original is not None and page_modified is not None:
        if page_original == page_modified:
            return f"trang {page_original}"
        return f"trang {page_original}->{page_modified}"
    if page_original is not None:
        return f"trang gốc {page_original} (xoá)"
    if page_modified is not None:
        if docx_stream:
            return f"trang PDF {page_modified}"
        return f"trang đối chiếu {page_modified} (thêm)"
    return "không rõ trang"


def format_terminal_summary(
    report: ComparisonReport,
    *,
    max_changes: int = 10,
    max_anomalies: int = 10,
) -> str:
    """Format a concise Vietnamese/UTF-8 terminal report summary."""
    meta = report.metadata
    sim = report.similarity
    risk = report.risk_summary

    page_diff_str = f"{meta.page_count_diff:+d}" if meta.page_count_diff != 0 else "0"
    is_docx_tier1 = meta.comparison_mode == "docx_via_pdf"
    is_docx_tier2 = meta.comparison_mode == "docx_vs_pdf"
    is_stream_diff = is_docx_tier2 or (
        is_docx_tier1
        and meta.page_count_diff != 0
        and not any(pd.status in ("added", "removed") for pd in report.page_diffs)
    )

    lines: list[str] = [
        "=== DOUBLE CHECK PDF — KẾT QUẢ ĐỐI CHIẾU HỢP ĐỒNG ===",
        f"Kết luận     : {report.verdict_label} ({report.verdict.value})",
        f"Nhận định    : {report.verdict_summary}",
    ]
    if is_docx_tier1:
        engine_label = meta.docx_converter_engine or "unknown"
        lines.append(f"Chế độ       : Word (.docx) -> PDF [{engine_label}]")
        lines.append(f"Bản gốc      : {meta.original_filename} (Word .docx -> {meta.original_page_count} trang PDF)")
        lines.append(
            f"Bản đối chiếu: {meta.modified_filename} ({meta.modified_page_count} trang, chênh lệch: {page_diff_str})"
        )
    elif is_docx_tier2:
        lines.append("Chế độ       : Word (.docx) vs PDF [văn bản thuần]")
        lines.append(f"Bản gốc      : {meta.original_filename} (Word .docx — văn bản thuần)")
        lines.append(f"Bản đối chiếu: {meta.modified_filename} ({meta.modified_page_count} trang)")
    else:
        lines.append(f"Bản gốc      : {meta.original_filename} ({meta.original_page_count} trang)")
        lines.append(
            f"Bản đối chiếu: {meta.modified_filename} ({meta.modified_page_count} trang, chênh lệch: {page_diff_str})"
        )

    lines.extend([
        (
            f"Độ khớp      : Nghiêm ngặt (Strict) {sim.strict_similarity:.2f}% | "
            f"Chuẩn hoá (Normalized) {sim.normalized_similarity:.2f}%"
        ),
        (
            f"Ký tự        : {sim.original_char_count:,} -> {sim.modified_char_count:,} "
            f"(-{sim.total_deleted_chars:,} / +{sim.total_inserted_chars:,})"
        ),
        (
            f"Rủi ro       : Critical={risk.critical} | High={risk.high} | "
            f"Medium={risk.medium} | Low={risk.low} | Văn bản ẩn={risk.anomaly_count}"
        ),
    ])

    if meta.ocr_used_pages:
        lines.append(f"Trang dùng OCR: {', '.join(meta.ocr_used_pages)} ({meta.ocr_lang})")

    if is_docx_tier2:
        if report.visual_pages:
            lines.append(
                f"Trực quan    : Xem trước {len(report.visual_pages)} trang PDF trả về "
                "(không đối chiếu pixel 1:1 với bản gốc Word)"
            )
        else:
            lines.append("Trực quan    : Không áp dụng (bản gốc Word ở chế độ văn bản thuần)")
    elif report.visual_pages:
        diff_visual = [vp for vp in report.visual_pages if vp.has_visual_diff]
        if diff_visual:
            pages_desc = ", ".join(
                _format_page_ref(vp.page_original, vp.page_modified) for vp in diff_visual
            )
            lines.append(
                f"Trực quan    : {len(diff_visual)}/{len(report.visual_pages)} trang có khác biệt hình ảnh ({pages_desc})"
            )
        else:
            lines.append(
                f"Trực quan    : {len(report.visual_pages)} trang đã kiểm tra — không phát hiện khác biệt hình ảnh"
            )

    if meta.warnings:
        lines.append("Cảnh báo:")
        for warning in meta.warnings:
            lines.append(f"  - {warning}")

    if report.anomalies:
        sorted_anomalies = sorted(
            report.anomalies,
            key=lambda a: RISK_SEVERITY_ORDER[a.risk_level],
            reverse=True,
        )
        lines.append(
            f"Văn bản ẩn / Bất thường ({len(sorted_anomalies)} — hiển thị tối đa {min(len(sorted_anomalies), max_anomalies)}):"
        )
        for anom in sorted_anomalies[:max_anomalies]:
            snippet_preview = _truncate_inline(anom.snippet, max_len=60)
            is_word_document = (
                anom.page_num is None or anom.anomaly_type.value.startswith("docx_")
                or (is_docx_tier2 and anom.document_side == "original")
                or (anom.amount_words is not None and anom.amount_words.location_kind == "word_text")
            )
            loc_ref = "Word .docx" if is_word_document else f"trang {anom.page_num}"
            lines.append(
                f"  - [{anom.risk_level.value.upper()}] {anom.id} "
                f"({anom.document_side}, {loc_ref}, {anom.anomaly_type.value}): "
                f"{anom.description} | \"{snippet_preview}\""
            )

    main_items, whitespace_changes = project_report_items(report.changes, report.page_groups)
    if main_items:
        sorted_items = sorted(
            main_items,
            key=lambda c: RISK_SEVERITY_ORDER[c.risk_level],
            reverse=True,
        )
        lines.append(
            f"Thay đổi nổi bật ({len(main_items)} — hiển thị tối đa {min(len(main_items), max_changes)}):"
        )
        for chg in sorted_items[:max_changes]:
            if isinstance(chg, PageGroup):
                side = "A" if chg.document_side == "original" else "B"
                pages = [member.page_num for member in chg.members if member.page_num is not None]
                location = f"Trang {pages[0]}" if pages else "Khối văn bản"
                if pages and pages[0] != pages[-1]:
                    location += f"–{pages[-1]}"
                label = f"{location} chỉ có trong bản {side}"
                for member in chg.members:
                    if member.partial and member.page_num is not None:
                        label += f" — Trang {member.page_num} có phần nội dung trùng"
                lines.append(f"  - [{chg.risk_level.value.upper()}] {chg.id} — {label}")
                continue
            page_ref = _format_page_ref(
                chg.page_original,
                chg.page_modified,
                docx_stream=is_stream_diff,
            )
            orig_preview = _truncate_inline(chg.original_text, max_len=45)
            mod_preview = _truncate_inline(chg.modified_text, max_len=45)
            reason = chg.risk_reasons[0] if chg.risk_reasons else ""
            reason_suffix = f" — {reason}" if reason else ""
            lines.append(
                f"  - [{chg.risk_level.value.upper()}] {chg.id} ({page_ref}, {chg.change_type.value}): "
                f"\"{orig_preview}\" -> \"{mod_preview}\"{reason_suffix}"
            )

    if whitespace_changes:
        lines.append(f"{len(whitespace_changes)} khác biệt chỉ do khoảng trắng")

    return "\n".join(_terminal_text(line) for line in lines)


def build_parser() -> argparse.ArgumentParser:
    """Build the ``pdfcheck`` CLI argument parser."""
    parser = _SafeArgumentParser(
        prog="pdfcheck",
        description="Double Check PDF — Công cụ đối chiếu hợp đồng PDF cục bộ (100% offline).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: compare
    compare_parser = subparsers.add_parser(
        "compare",
        help="Đối chiếu bản gốc (PDF hoặc Word .docx) với bản PDF nhà cung cấp gửi lại.",
    )
    compare_parser.add_argument(
        "original_pdf",
        type=Path,
        help="Đường dẫn tới file bản gốc (.pdf hoặc .docx).",
    )
    compare_parser.add_argument(
        "modified_pdf",
        type=Path,
        help="Đường dẫn tới file PDF đối chiếu / đã ký.",
    )
    compare_parser.add_argument(
        "--docx-mode",
        choices=[mode.value for mode in DocxMode],
        default=DocxMode.AUTO.value,
        help="Chế độ xử lý bản gốc Word (.docx): auto (Hybrid 2 tầng) hoặc text_only (chỉ văn bản, mặc định: auto).",
    )
    compare_parser.add_argument(
        "--ocr",
        choices=[mode.value for mode in OcrMode],
        default=OcrMode.AUTO.value,
        help="Chế độ nhận dạng OCR cục bộ (mặc định: auto).",
    )
    compare_parser.add_argument(
        "--ocr-lang",
        default=DEFAULT_OCR_LANG,
        help=f"Ngôn ngữ Tesseract OCR, ví dụ 'vie+eng' (mặc định: {DEFAULT_OCR_LANG}).",
    )
    compare_parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Xuất báo cáo chi tiết dạng JSON UTF-8 ra file.",
    )
    compare_parser.add_argument(
        "--output-html",
        type=Path,
        default=None,
        help="Xuất báo cáo HTML độc lập (offline) ra file.",
    )
    compare_parser.add_argument(
        "--visual",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Bật/tắt đối chiếu từng pixel (mặc định bật).",
    )
    compare_parser.add_argument(
        "--dpi",
        type=int,
        default=DEFAULT_DPI,
        help=f"DPI raster hoá trang cho so sánh trực quan ({MIN_DPI}..{MAX_DPI}, mặc định: {DEFAULT_DPI}).",
    )
    compare_parser.add_argument(
        "--fail-on",
        choices=list(FAIL_ON_CHOICES),
        default="any",
        help="Ngưỡng trả về mã thoát 1. Mặc định any yêu cầu kết quả khớp đã được xác minh.",
    )
    compare_parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Tắt in tóm tắt ra terminal (chỉ ghi file báo cáo nếu có và trả về exit code).",
    )

    selftest_parser = subparsers.add_parser(
        "selftest",
        help="Tự kiểm tra khả năng phát hiện đột biến trên một tệp PDF.",
    )
    selftest_parser.add_argument("pdf", type=Path, help="Đường dẫn tới tệp PDF nguồn.")
    selftest_parser.add_argument("--seed", type=int, default=0, help="Giá trị khởi tạo bộ sinh ngẫu nhiên (mặc định 0).")
    selftest_parser.add_argument("--output-json", action="store_true", help="In kết quả JSON ra stdout.")

    # Subcommand: serve
    serve_parser = subparsers.add_parser(
        "serve",
        help="Khởi chạy giao diện web cục bộ (FastAPI + Uvicorn).",
    )
    serve_parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Cho phép lắng nghe trên địa chỉ ngoài loopback.",
    )
    serve_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Địa chỉ host lắng nghe cục bộ (mặc định: 127.0.0.1).",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Cổng lắng nghe (1..65535, mặc định: 8000).",
    )

    return parser


def _write_report_file(path: Path, content: str) -> None:
    """Write UTF-8 report output safely, creating missing parent directories."""
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"Output path is a directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".pdfcheck-", delete=False,
        ) as output:
            temporary_path = Path(output.name)
            if hasattr(os, "fchmod"):
                os.fchmod(output.fileno(), 0o600)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _should_use_docx_isolated_flow(path: Path) -> bool:
    """Return True when ``path`` looks like a Word (.docx) payload requiring 3-phase orchestration."""
    try:
        if not path.is_file():
            return False
        with path.open("rb") as fh:
            magic = fh.read(len(DOCX_MAGIC))
    except OSError:
        return False
    return magic == DOCX_MAGIC or path.suffix.lower() == ".docx"


def _run_compare(args: argparse.Namespace) -> int:
    if args.dpi < MIN_DPI or args.dpi > MAX_DPI:
        print(
            f"Lỗi: --dpi phải nằm trong khoảng {MIN_DPI}..{MAX_DPI} (nhận được: {args.dpi}).",
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    visual_scope = VisualScope.NONE if args.visual is False else VisualScope.CHANGED_ONLY
    docx_mode = getattr(args, "docx_mode", DocxMode.AUTO.value)
    service = ComparisonService()

    try:
        if _should_use_docx_isolated_flow(args.original_pdf):
            report = compare_files_isolated(
                service,
                args.original_pdf,
                args.modified_pdf,
                ocr_mode=args.ocr,
                ocr_lang=args.ocr_lang,
                visual_scope=visual_scope,
                visual_dpi=args.dpi,
                docx_mode=docx_mode,
                worker_timeout=PDF_WORKER_TIMEOUT_SECONDS,
                report_input_errors=True,
            )
        else:
            with closing(PdfWorker(
                service.compare_files,
                report_input_errors=True,
                orig_path=args.original_pdf,
                mod_path=args.modified_pdf,
                ocr_mode=args.ocr,
                ocr_lang=args.ocr_lang,
                visual_scope=visual_scope,
                visual_dpi=args.dpi,
            )) as worker:
                report = worker.result(PDF_WORKER_TIMEOUT_SECONDS)
    except PdfSecurityError as exc:
        print(_terminal_text(f"Lỗi kiểm tra tài liệu [{exc.error_code}]: {exc.message}"), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except (FileNotFoundError, IsADirectoryError, PermissionError, OSError, ValueError) as exc:
        print(_terminal_text(f"Lỗi đầu vào: {exc}"), file=sys.stderr)
        return EXIT_INVALID_INPUT

    try:
        if args.output_json is not None:
            _write_report_file(args.output_json, render_json_report(report))
        if args.output_html is not None:
            _write_report_file(args.output_html, render_html_report(report))
    except PdfSecurityError as exc:
        print(_terminal_text(f"Lỗi xuất báo cáo [{exc.error_code}]: {exc.message}"), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except OSError as exc:
        print(_terminal_text(f"Lỗi ghi file báo cáo: {exc}"), file=sys.stderr)
        return EXIT_INVALID_INPUT

    if not args.quiet:
        print(format_terminal_summary(report))
        if args.output_json is not None:
            print(_terminal_text(f"Đã lưu báo cáo JSON: {args.output_json}"))
        if args.output_html is not None:
            print(_terminal_text(f"Đã lưu báo cáo HTML: {args.output_html}"))

    return EXIT_THRESHOLD_EXCEEDED if should_fail_report(report, args.fail_on) else EXIT_OK


def _run_selftest(args: argparse.Namespace) -> int:
    try:
        result = run_selftest(args.pdf, seed=args.seed)
    except PdfSecurityError as exc:
        print(_terminal_text(f"Lỗi tự kiểm tra [{exc.error_code}]: {exc.message}"), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except (OSError, ValueError) as exc:
        print(_terminal_text(f"Lỗi tự kiểm tra: {exc}"), file=sys.stderr)
        return EXIT_INVALID_INPUT

    if args.output_json:
        print(json.dumps(result.to_dict(), ensure_ascii=True))
    else:
        labels = {
            "money": "Số tiền", "date": "Ngày tháng", "percent": "Tỷ lệ phần trăm",
            "negation": "Từ phủ định", "party_role": "Vai trò Bên A/B",
            "white_text": "Chữ trắng", "tiny_text": "Chữ siêu nhỏ",
        }
        print(f"Kết quả tự kiểm tra (seed {result.seed})")
        print(f"{'Đột biến':<16} | {'Trang':>5} | {'Kết quả':<8} | Chi tiết")
        for score in result.mutations:
            item = score.mutation
            detail = item.skip_reason or f"{item.before or '∅'} → {item.after or '∅'}"
            print(_terminal_text(
                f"{labels[item.kind]:<16} | {item.page_num or '–':>5} | {format_status_label(score):<8} | {detail}"
            ))
        if (rate := result.detection_rate) is None:
            print("Không có đột biến áp dụng được. Tỷ lệ phát hiện không xác định.")
        else:
            print(f"Tỷ lệ phát hiện {result.detected}/{result.applied} ({rate:.2%}).")
    return EXIT_THRESHOLD_EXCEEDED if result.missed else EXIT_OK


def _bind_serve_socket(host: str, port: int) -> socket.socket:
    """Bind the exact TCP socket for ``pdfcheck serve`` without scanning fallback ports."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        elif sys.platform != "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.set_inheritable(True)
        return sock
    except OSError:
        sock.close()
        raise


def _run_serve(args: argparse.Namespace) -> int:
    host = str(args.host).strip()
    if not host:
        print("Lỗi: --host không được để trống.", file=sys.stderr)
        return EXIT_INVALID_INPUT
    if host.lower() == "localhost":
        host = "127.0.0.1"
    if not args.allow_non_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
        if not is_loopback:
            print("Lỗi: --host ngoài loopback yêu cầu --allow-non-loopback.", file=sys.stderr)
            return EXIT_INVALID_INPUT

    if args.port < 1 or args.port > 65535:
        print(
            f"Lỗi: --port phải nằm trong khoảng 1..65535 (nhận được: {args.port}).",
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    try:
        import uvicorn
    except ImportError as exc:
        print(f"Lỗi: Không thể nạp uvicorn ({exc}).", file=sys.stderr)
        return EXIT_INVALID_INPUT

    try:
        api_module = importlib.import_module("pdf_checker.api")
        app = api_module.app
    except (ImportError, AttributeError) as exc:
        print(
            f"Lỗi: Không thể nạp ứng dụng web pdf_checker.api ({exc}).",
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    try:
        sock = _bind_serve_socket(host, args.port)
    except OSError as exc:
        print(
            _terminal_text(f"Lỗi: Không thể mở cổng {host}:{args.port}: {exc}"),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    try:
        config = uvicorn.Config(
            app,
            host=host,
            port=args.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        server.run(sockets=[sock])
    finally:
        sock.close()
    return EXIT_OK


def _configure_windows_stdio() -> None:
    """Configure Windows console stdio streams to UTF-8 when reconfigurable."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        encoding = getattr(stream, "encoding", None)
        if isinstance(encoding, str) and encoding.lower().replace("_", "-") in {"utf-8", "utf8"}:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``pdfcheck`` and ``python -m pdf_checker``."""
    multiprocessing.freeze_support()
    _configure_windows_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return EXIT_INVALID_INPUT

    if args.command == "compare":
        return _run_compare(args)
    if args.command == "selftest":
        return _run_selftest(args)
    if args.command == "serve":
        return _run_serve(args)

    print(f"Lỗi: Lệnh không hợp lệ: {args.command!r}", file=sys.stderr)
    return EXIT_INVALID_INPUT


__all__ = [
    "EXIT_INVALID_INPUT",
    "EXIT_OK",
    "EXIT_THRESHOLD_EXCEEDED",
    "FAIL_ON_CHOICES",
    "build_parser",
    "format_terminal_summary",
    "main",
    "should_fail_report",
]
