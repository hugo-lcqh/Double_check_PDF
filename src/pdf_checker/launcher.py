"""Windows desktop launcher for Double Check PDF (local FastAPI server + status UI)."""

from __future__ import annotations

import argparse
import atexit
import ctypes
import importlib
import ipaddress
import json
import multiprocessing
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Iterable, Sequence
from typing import IO, Any

from pdf_checker import __version__

APP_TITLE: str = "Double Check PDF"
APP_MUTEX_NAME: str = r"Local\DoubleCheckPDFAppMutex"
DEFAULT_HOST: str = "127.0.0.1"
DEFAULT_PORT: int = 8000
DEFAULT_PORT_SCAN_LIMIT: int = 20
DEFAULT_HEALTH_TIMEOUT_SECONDS: float = 15.0
DEFAULT_HEALTH_POLL_INTERVAL: float = 0.05
SERVER_SHUTDOWN_TIMEOUT_SECONDS: float = 5.0

CLI_SUBCOMMANDS: tuple[str, ...] = ("compare", "serve")

EXIT_OK: int = 0
EXIT_ERROR: int = 1
EXIT_INVALID_INPUT: int = 2

_ATTACH_PARENT_PROCESS: int = 0xFFFFFFFF


class _NonTtyStreamWrapper:
    """Wrap a fallback stream (such as ``os.devnull``) so ``isatty()`` always returns ``False``."""

    def __init__(self, stream: IO[str]) -> None:
        self._stream = stream

    @property
    def encoding(self) -> str:
        return self._stream.encoding

    @property
    def closed(self) -> bool:
        return self._stream.closed

    def write(self, data: str) -> int:
        return self._stream.write(data)

    def writelines(self, lines: Iterable[str]) -> None:
        self._stream.writelines(lines)

    def flush(self) -> None:
        self._stream.flush()

    def close(self) -> None:
        self._stream.close()

    def fileno(self) -> int:
        return self._stream.fileno()

    def readable(self) -> bool:
        return self._stream.readable()

    def writable(self) -> bool:
        return self._stream.writable()

    def seekable(self) -> bool:
        return self._stream.seekable()

    def isatty(self) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


_FALLBACK_STREAMS: list[IO[str] | _NonTtyStreamWrapper] = []


def _close_fallback_streams() -> None:
    """Close any fallback stdio streams opened for windowed execution."""
    while _FALLBACK_STREAMS:
        stream = _FALLBACK_STREAMS.pop()
        try:
            if not stream.closed:
                stream.close()
        except OSError:
            pass


atexit.register(_close_fallback_streams)


def _load_win32_kernel32() -> Any:
    """Load kernel32.dll with explicit Win32 prototypes safe for 64-bit handles."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int32
    kernel32.AttachConsole.argtypes = [ctypes.c_uint32]
    kernel32.AttachConsole.restype = ctypes.c_int32
    return kernel32


def _ensure_stdio_streams() -> None:
    """Replace ``None`` stdio streams with non-TTY ``os.devnull`` in windowed PyInstaller builds."""
    for attr in ("stdout", "stderr"):
        if getattr(sys, attr, None) is None:
            stream = _NonTtyStreamWrapper(open(os.devnull, "w", encoding="utf-8"))
            _FALLBACK_STREAMS.append(stream)
            setattr(sys, attr, stream)


def _attach_parent_console_if_needed(*, kernel32: Any | None = None) -> bool:
    """Attach to a parent Windows console when a GUI executable is invoked with CLI args."""
    if sys.platform != "win32" and kernel32 is None:
        return False
    if sys.stdout is not None and sys.stderr is not None:
        return False

    try:
        dll = _load_win32_kernel32() if kernel32 is None else kernel32
        attached = bool(dll.AttachConsole(_ATTACH_PARENT_PROCESS))
    except OSError:
        return False

    if not attached:
        return False

    for attr in ("stdout", "stderr"):
        if getattr(sys, attr, None) is None:
            try:
                stream = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            except OSError:
                continue
            _FALLBACK_STREAMS.append(stream)
            setattr(sys, attr, stream)
    return True


def _configure_windows_stdio() -> None:
    """Reconfigure writable Windows stdio streams to UTF-8 when supported."""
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


def _acquire_win32_mutex(
    name: str = APP_MUTEX_NAME,
    *,
    kernel32: Any | None = None,
) -> int | None:
    """Create a named Win32 mutex so Inno Setup ``AppMutex`` detects running instances."""
    if kernel32 is None and sys.platform != "win32":
        return None
    try:
        dll = _load_win32_kernel32() if kernel32 is None else kernel32
        handle = dll.CreateMutexW(None, False, name)
    except OSError:
        return None
    return int(handle) if handle else None


def _release_win32_mutex(
    handle: int | None,
    *,
    kernel32: Any | None = None,
) -> None:
    """Close a previously acquired Win32 mutex handle cleanly."""
    if handle is None:
        return
    if kernel32 is None and sys.platform != "win32":
        return
    try:
        dll = _load_win32_kernel32() if kernel32 is None else kernel32
        dll.CloseHandle(handle)
    except OSError:
        pass


def _normalize_and_validate_host(raw_host: str, *, allow_non_loopback: bool = False) -> str:
    """Normalize host string and enforce loopback binding unless explicitly allowed."""
    host = str(raw_host).strip()
    if not host:
        raise ValueError("Lỗi: --host không được để trống.")
    if host.lower() == "localhost":
        host = DEFAULT_HOST
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
        if not host:
            raise ValueError("Lỗi: --host không được để trống.")

    if not allow_non_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
        if not is_loopback:
            raise ValueError("Lỗi: --host ngoài loopback yêu cầu --allow-non-loopback.")
    return host


def _format_client_url(host: str, port: int) -> str:
    """Format an HTTP URL reachable from the local browser and health probe."""
    if host == "0.0.0.0":
        client_host = DEFAULT_HOST
    elif host == "::":
        client_host = "[::1]"
    elif ":" in host and not host.startswith("["):
        client_host = f"[{host}]"
    else:
        client_host = host
    return f"http://{client_host}:{port}"


def find_and_bind_socket(
    host: str = DEFAULT_HOST,
    preferred_port: int = DEFAULT_PORT,
    max_scan: int = DEFAULT_PORT_SCAN_LIMIT,
) -> tuple[socket.socket, int]:
    """Bind a TCP socket on ``host``, scanning fallback ports and finally ephemeral port ``0``."""
    if isinstance(preferred_port, bool) or not isinstance(preferred_port, int) or not 0 <= preferred_port <= 65535:
        raise ValueError(f"preferred_port phải nằm trong khoảng 0..65535 (nhận được: {preferred_port!r}).")
    if isinstance(max_scan, bool) or not isinstance(max_scan, int) or max_scan < 0:
        raise ValueError(f"max_scan phải >= 0 (nhận được: {max_scan!r}).")

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    if preferred_port == 0:
        candidates = [0]
    else:
        end_port = min(65535, preferred_port + max_scan)
        candidates = [*range(preferred_port, end_port + 1), 0]

    last_error: OSError | None = None
    for candidate_port in candidates:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, candidate_port))
            bound_port = int(sock.getsockname()[1])
            sock.set_inheritable(True)
            return sock, bound_port
        except OSError as exc:
            sock.close()
            last_error = exc

    if last_error is not None:
        raise last_error
    raise OSError(f"Không thể mở cổng mạng cục bộ trên {host}.")


def wait_for_health(
    base_url: str,
    server_thread: threading.Thread,
    timeout: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_HEALTH_POLL_INTERVAL,
) -> dict[str, Any] | None:
    """Poll ``/api/health`` bypassing HTTP proxies until HTTP 200 ``status=='ok'`` or timeout."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    health_url = f"{base_url.rstrip('/')}/api/health"
    deadline = time.monotonic() + max(0.0, timeout)

    while True:
        if not server_thread.is_alive():
            return None

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None

        req = urllib.request.Request(
            health_url,
            headers={"Accept": "application/json"},
            method="GET",
        )
        req_timeout = min(2.0, max(0.1, remaining))
        try:
            with opener.open(req, timeout=req_timeout) as response:
                status_code = getattr(response, "status", None)
                if status_code is None:
                    status_code = response.getcode()
                if status_code == 200:
                    payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("status") == "ok":
                        return payload
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
            pass

        if not server_thread.is_alive():
            return None

        sleep_for = min(poll_interval, max(0.0, deadline - time.monotonic()))
        if sleep_for <= 0:
            return None
        time.sleep(sleep_for)


def _format_ocr_status(health: dict[str, Any]) -> tuple[str, bool]:
    """Build a concise Vietnamese OCR readiness label from ``/api/health`` payload."""
    available = bool(health.get("tesseract_available", False))
    raw_langs = health.get("tesseract_languages") or []
    langs = {str(lang).lower() for lang in raw_langs}
    if available and {"vie", "eng"}.issubset(langs):
        return "OCR (vie+eng): Sẵn sàng", True
    if available:
        missing = [lang for lang in ("vie", "eng") if lang not in langs]
        return f"OCR: Sẵn sàng (thiếu gói ngôn ngữ: {', '.join(missing)})", False
    return "OCR (vie+eng): Không khả dụng (chỉ hỗ trợ PDF có lớp văn bản)", False


def _open_browser(url: str) -> bool:
    """Open ``url`` in the default browser without propagating platform errors."""
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def _safe_write_line(stream: IO[str] | None, message: str) -> None:
    if stream is None:
        return
    try:
        print(message, file=stream, flush=True)
    except OSError:
        pass


def _show_startup_error_dialog(message: str) -> None:
    """Show a native error dialog only in frozen Windows GUI mode."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        try:
            messagebox.showerror(APP_TITLE, message, parent=root)
        finally:
            root.destroy()
    except Exception:
        pass


def _run_tkinter_window(
    base_url: str,
    health: dict[str, Any],
    server: Any,
    server_thread: threading.Thread,
    *,
    open_browser_fn: Callable[[str], Any] = _open_browser,
) -> bool:
    """Display the Vietnamese Tkinter status dialog; return ``False`` if Tk is unavailable."""
    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception:
        return False

    try:
        root = tk.Tk()
    except Exception:
        return False

    shutting_down = False
    ocr_text, ocr_ready = _format_ocr_status(health)

    root.title(APP_TITLE)
    root.resizable(False, False)

    container = ttk.Frame(root, padding=16)
    container.grid(row=0, column=0, sticky="nsew")

    ttk.Label(
        container,
        text=f"{APP_TITLE} v{__version__}",
        font=("Segoe UI", 12, "bold"),
    ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

    status_var = tk.StringVar(value="Đang chạy cục bộ (100% offline)")
    ttk.Label(container, textvariable=status_var).grid(
        row=1, column=0, columnspan=3, sticky="w", pady=(0, 4),
    )

    ttk.Label(container, text=f"Địa chỉ: {base_url}").grid(
        row=2, column=0, columnspan=3, sticky="w", pady=(0, 4),
    )

    ocr_label = ttk.Label(container, text=ocr_text)
    if not ocr_ready:
        try:
            ocr_label.configure(foreground="#b45309")
        except Exception:
            pass
    ocr_label.grid(row=3, column=0, columnspan=3, sticky="w", pady=(0, 8))

    feedback_var = tk.StringVar(value="")
    ttk.Label(container, textvariable=feedback_var).grid(
        row=4, column=0, columnspan=3, sticky="w", pady=(0, 10),
    )

    def _on_reopen_browser() -> None:
        open_browser_fn(base_url)

    def _on_copy_url() -> None:
        try:
            root.clipboard_clear()
            root.clipboard_append(base_url)
            root.update()
            feedback_var.set("Đã sao chép địa chỉ vào bộ nhớ tạm.")
        except Exception:
            feedback_var.set("Không thể sao chép địa chỉ vào bộ nhớ tạm.")

    def _request_shutdown() -> None:
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        try:
            status_var.set("Đang đóng chương trình...")
            root.update_idletasks()
        except Exception:
            pass
        server.should_exit = True
        if server_thread.is_alive():
            server_thread.join(timeout=SERVER_SHUTDOWN_TIMEOUT_SECONDS)
        try:
            root.destroy()
        except Exception:
            pass

    ttk.Button(
        container,
        text="Mở lại trình duyệt",
        command=_on_reopen_browser,
    ).grid(row=5, column=0, padx=(0, 8))

    ttk.Button(
        container,
        text="Sao chép địa chỉ",
        command=_on_copy_url,
    ).grid(row=5, column=1, padx=(0, 8))

    ttk.Button(
        container,
        text="Đóng chương trình",
        command=_request_shutdown,
    ).grid(row=5, column=2)

    def _poll_server() -> None:
        if shutting_down:
            return
        if not server_thread.is_alive():
            try:
                root.destroy()
            except Exception:
                pass
            return
        root.after(250, _poll_server)

    root.protocol("WM_DELETE_WINDOW", _request_shutdown)
    root.after(250, _poll_server)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        _request_shutdown()
    return True


def _run_headless_loop(
    base_url: str,
    server: Any,
    server_thread: threading.Thread,
    *,
    stop_event: threading.Event | None = None,
) -> None:
    """Block until shutdown signal, ``stop_event``, or background server exit."""
    active_stop = stop_event if stop_event is not None else threading.Event()
    _safe_write_line(sys.stdout, base_url)

    previous_handlers: dict[int, Any] = {}
    is_main_thread = threading.current_thread() is threading.main_thread()

    def _handle_stop_signal(_signum: int, _frame: Any) -> None:
        active_stop.set()
        server.should_exit = True

    if is_main_thread:
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_stop_signal)
            except (OSError, ValueError):
                pass

    try:
        while not active_stop.is_set() and server_thread.is_alive():
            active_stop.wait(0.2)
    except KeyboardInterrupt:
        active_stop.set()
        server.should_exit = True
    finally:
        server.should_exit = True
        for sig, previous in previous_handlers.items():
            try:
                signal.signal(sig, previous)
            except (OSError, ValueError):
                pass


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``DoubleCheckPDF`` desktop launcher flags."""
    parser = argparse.ArgumentParser(
        prog="DoubleCheckPDF",
        description="Double Check PDF — Khởi chạy giao diện đối chiếu hợp đồng PDF cục bộ (100% offline).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_TITLE} {__version__}",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Địa chỉ host lắng nghe cục bộ (mặc định: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Cổng lắng nghe ưu tiên (0 = tự chọn, 1..65535, mặc định: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Cho phép lắng nghe trên địa chỉ ngoài loopback.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Không tự động mở trình duyệt sau khi máy chủ sẵn sàng.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Chạy không mở cửa sổ trạng thái Tkinter.",
    )
    return parser


def run_launcher(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    allow_non_loopback: bool = False,
    no_browser: bool = False,
    headless: bool = False,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
    stop_event: threading.Event | None = None,
) -> int:
    """Start the local FastAPI/Uvicorn server, open the UI, and guarantee clean teardown."""
    try:
        normalized_host = _normalize_and_validate_host(host, allow_non_loopback=allow_non_loopback)
    except ValueError as exc:
        _safe_write_line(sys.stderr, str(exc))
        return EXIT_INVALID_INPUT

    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        _safe_write_line(
            sys.stderr,
            f"Lỗi: --port phải nằm trong khoảng 0..65535 (nhận được: {port}).",
        )
        return EXIT_INVALID_INPUT

    mutex_handle = _acquire_win32_mutex(APP_MUTEX_NAME)
    sock: socket.socket | None = None
    server: Any | None = None
    server_thread: threading.Thread | None = None

    try:
        try:
            import uvicorn
        except ImportError as exc:
            _safe_write_line(sys.stderr, f"Lỗi: Không thể nạp uvicorn ({exc}).")
            return EXIT_ERROR

        try:
            api_module = importlib.import_module("pdf_checker.api")
            fastapi_app = api_module.app
        except ImportError as exc:
            _safe_write_line(sys.stderr, f"Lỗi: Không thể nạp ứng dụng web pdf_checker.api ({exc}).")
            return EXIT_ERROR

        try:
            sock, bound_port = find_and_bind_socket(host=normalized_host, preferred_port=port)
        except OSError as exc:
            error_msg = f"Lỗi: Không thể mở cổng mạng cục bộ trên {normalized_host}: {exc}"
            _safe_write_line(sys.stderr, error_msg)
            if not headless:
                _show_startup_error_dialog(error_msg)
            return EXIT_ERROR

        base_url = _format_client_url(normalized_host, bound_port)
        config = uvicorn.Config(
            fastapi_app,
            host=normalized_host,
            port=bound_port,
            log_config=None,
            access_log=False,
            use_colors=False,
            lifespan="on",
        )
        server = uvicorn.Server(config)

        server_errors: list[BaseException] = []

        def _serve() -> None:
            assert server is not None and sock is not None
            try:
                server.run(sockets=[sock])
            except BaseException as exc:  # pragma: no cover - defensive error capture
                server_errors.append(exc)

        server_thread = threading.Thread(
            target=_serve,
            name="double-check-pdf-server",
            daemon=True,
        )
        server_thread.start()

        health = wait_for_health(base_url, server_thread, timeout=health_timeout)
        if health is None:
            detail = f" ({server_errors[0]})" if server_errors else ""
            error_msg = f"Lỗi: Máy chủ cục bộ không sẵn sàng tại {base_url}{detail}."
            _safe_write_line(sys.stderr, error_msg)
            if not headless:
                _show_startup_error_dialog(error_msg)
            return EXIT_ERROR

        if not no_browser:
            _open_browser(base_url)

        ui_opened = False
        if not headless:
            ui_opened = _run_tkinter_window(base_url, health, server, server_thread)

        if headless or not ui_opened:
            _run_headless_loop(base_url, server, server_thread, stop_event=stop_event)

        return EXIT_OK
    finally:
        if server is not None:
            server.should_exit = True
        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=SERVER_SHUTDOWN_TIMEOUT_SECONDS)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        _release_win32_mutex(mutex_handle)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the Double Check PDF Windows desktop launcher."""
    multiprocessing.freeze_support()

    raw_args = list(sys.argv[1:]) if argv is None else list(argv)
    if raw_args and raw_args[0] in CLI_SUBCOMMANDS:
        _attach_parent_console_if_needed()
        _ensure_stdio_streams()
        from pdf_checker.cli import main as cli_main

        return int(cli_main(raw_args))

    _ensure_stdio_streams()
    _configure_windows_stdio()

    parser = build_parser()
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return EXIT_INVALID_INPUT

    return run_launcher(
        host=args.host,
        port=args.port,
        allow_non_loopback=args.allow_non_loopback,
        no_browser=args.no_browser,
        headless=args.headless,
    )


__all__ = [
    "APP_MUTEX_NAME",
    "APP_TITLE",
    "CLI_SUBCOMMANDS",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_PORT_SCAN_LIMIT",
    "EXIT_ERROR",
    "EXIT_INVALID_INPUT",
    "EXIT_OK",
    "build_parser",
    "find_and_bind_socket",
    "main",
    "run_launcher",
    "wait_for_health",
]
