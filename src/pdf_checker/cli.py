"""Command-line interface for Double Check PDF (``pdfcheck compare`` and ``pdfcheck serve``)."""

from __future__ import annotations

import argparse
import importlib
import ipaddress
import os
import sys
import unicodedata
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from pdf_checker import __version__
from pdf_checker.extractor import DEFAULT_OCR_LANG
from pdf_checker.models import ComparisonReport, OcrMode, RiskLevel, Verdict, VisualScope
from pdf_checker.reporter import render_html_report, render_json_report
from pdf_checker.risk_analyzer import RISK_SEVERITY_ORDER
from pdf_checker.security import DEFAULT_DPI, MAX_DPI, MIN_DPI, PdfSecurityError
from pdf_checker.service import PDF_WORKER_TIMEOUT_SECONDS, ComparisonService, PdfWorker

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

    if report.metadata.page_count_diff != 0:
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


def _format_page_ref(page_original: int | None, page_modified: int | None) -> str:
    if page_original is not None and page_modified is not None:
        if page_original == page_modified:
            return f"trang {page_original}"
        return f"trang {page_original}->{page_modified}"
    if page_original is not None:
        return f"trang gốc {page_original} (xoá)"
    if page_modified is not None:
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
    lines: list[str] = [
        "=== DOUBLE CHECK PDF — KẾT QUẢ ĐỐI CHIẾU HỢP ĐỒNG ===",
        f"Kết luận     : {report.verdict_label} ({report.verdict.value})",
        f"Nhận định    : {report.verdict_summary}",
        f"Bản gốc      : {meta.original_filename} ({meta.original_page_count} trang)",
        f"Bản đối chiếu: {meta.modified_filename} ({meta.modified_page_count} trang, chênh lệch: {page_diff_str})",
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
    ]

    if meta.ocr_used_pages:
        lines.append(f"Trang dùng OCR: {', '.join(meta.ocr_used_pages)} ({meta.ocr_lang})")

    if report.visual_pages:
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
            lines.append(
                f"  - [{anom.risk_level.value.upper()}] {anom.id} "
                f"({anom.document_side}, trang {anom.page_num}, {anom.anomaly_type.value}): "
                f"{anom.description} | \"{snippet_preview}\""
            )

    if report.changes:
        sorted_changes = sorted(
            report.changes,
            key=lambda c: RISK_SEVERITY_ORDER[c.risk_level],
            reverse=True,
        )
        lines.append(
            f"Thay đổi nổi bật ({len(sorted_changes)} — hiển thị tối đa {min(len(sorted_changes), max_changes)}):"
        )
        for chg in sorted_changes[:max_changes]:
            page_ref = _format_page_ref(chg.page_original, chg.page_modified)
            orig_preview = _truncate_inline(chg.original_text, max_len=45)
            mod_preview = _truncate_inline(chg.modified_text, max_len=45)
            reason = chg.risk_reasons[0] if chg.risk_reasons else ""
            reason_suffix = f" — {reason}" if reason else ""
            lines.append(
                f"  - [{chg.risk_level.value.upper()}] {chg.id} ({page_ref}, {chg.change_type.value}): "
                f"\"{orig_preview}\" -> \"{mod_preview}\"{reason_suffix}"
            )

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
        help="Đối chiếu hai file PDF (bản gốc và bản nhà cung cấp gửi lại).",
    )
    compare_parser.add_argument(
        "original_pdf",
        type=Path,
        help="Đường dẫn tới file PDF bản gốc.",
    )
    compare_parser.add_argument(
        "modified_pdf",
        type=Path,
        help="Đường dẫn tới file PDF đối chiếu / đã ký.",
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
            os.fchmod(output.fileno(), 0o600)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _run_compare(args: argparse.Namespace) -> int:
    if args.dpi < MIN_DPI or args.dpi > MAX_DPI:
        print(
            f"Lỗi: --dpi phải nằm trong khoảng {MIN_DPI}..{MAX_DPI} (nhận được: {args.dpi}).",
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    visual_scope = VisualScope.NONE if args.visual is False else VisualScope.CHANGED_ONLY
    service = ComparisonService()

    try:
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
        print(_terminal_text(f"Lỗi kiểm tra PDF [{exc.error_code}]: {exc.message}"), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except (FileNotFoundError, IsADirectoryError, PermissionError, OSError, ValueError) as exc:
        print(_terminal_text(f"Lỗi đầu vào: {exc}"), file=sys.stderr)
        return EXIT_INVALID_INPUT

    try:
        if args.output_json is not None:
            _write_report_file(args.output_json, render_json_report(report))
        if args.output_html is not None:
            _write_report_file(args.output_html, render_html_report(report))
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
        importlib.import_module("pdf_checker.api")
    except ImportError as exc:
        print(
            f"Lỗi: Không thể nạp ứng dụng web pdf_checker.api ({exc}).",
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    uvicorn.run("pdf_checker.api:app", host=host, port=args.port)
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``pdfcheck`` and ``python -m pdf_checker``."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return EXIT_INVALID_INPUT

    if args.command == "compare":
        return _run_compare(args)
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
