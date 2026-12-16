"""Unit and integration tests for the Windows desktop launcher and __main__ entrypoint."""

from __future__ import annotations

import http.server
import io
import json
import logging
import multiprocessing
import runpy
import socket
import sys
import threading
import time
import types
import urllib.request
from contextlib import closing
from typing import Any

import pytest

from pdf_checker import __version__, launcher


def _cleanup_fallback_streams(before_count: int) -> None:
    """Close any os.devnull streams opened during a test."""
    while len(launcher._FALLBACK_STREAMS) > before_count:
        stream = launcher._FALLBACK_STREAMS.pop()
        try:
            stream.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# __main__.py freeze_support guard
# ---------------------------------------------------------------------------


def test_dunder_main_calls_freeze_support_before_cli_main(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: events.append("freeze_support"))
    monkeypatch.setattr("pdf_checker.cli.main", lambda: (events.append("cli.main") or 0))

    with pytest.raises(SystemExit) as exc_info:
        runpy.run_module("pdf_checker", run_name="__main__")

    assert exc_info.value.code == 0
    assert events == ["freeze_support", "cli.main"]


# ---------------------------------------------------------------------------
# Socket binding & host/URL validation
# ---------------------------------------------------------------------------


def test_find_and_bind_socket_ephemeral_port_zero() -> None:
    sock, port = launcher.find_and_bind_socket(host="127.0.0.1", preferred_port=0)
    try:
        assert 1 <= port <= 65535
        assert sock.getsockname()[:2] == ("127.0.0.1", port)
        assert sock.get_inheritable() is True
    finally:
        sock.close()


def test_find_and_bind_socket_prefers_free_port_and_scans_busy_port() -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]

    sock: socket.socket | None = None
    try:
        sock, bound_port = launcher.find_and_bind_socket(
            host="127.0.0.1",
            preferred_port=busy_port,
            max_scan=20,
        )
        assert bound_port != busy_port
        assert 1 <= bound_port <= 65535
        assert sock.getsockname()[:2] == ("127.0.0.1", bound_port)
    finally:
        if sock is not None:
            sock.close()
        blocker.close()


def test_find_and_bind_socket_falls_back_to_ephemeral_when_scan_exhausted() -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]

    sock: socket.socket | None = None
    try:
        sock, bound_port = launcher.find_and_bind_socket(
            host="127.0.0.1",
            preferred_port=busy_port,
            max_scan=0,
        )
        assert bound_port != busy_port
        assert 1 <= bound_port <= 65535
    finally:
        if sock is not None:
            sock.close()
        blocker.close()


def test_find_and_bind_socket_uses_exclusive_addr_use_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_opts: list[tuple[int, int, int]] = []
    fake_exclusive = 0x55AA

    class _FakeSocket:
        def __init__(self, family: int, socktype: int) -> None:
            self.family = family
            self.socktype = socktype
            self.bound: tuple[str, int] | None = None
            self.inheritable = False
            self.closed = False

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            recorded_opts.append((level, optname, value))

        def bind(self, addr: tuple[str, int]) -> None:
            self.bound = addr

        def getsockname(self) -> tuple[str, int]:
            assert self.bound is not None
            return (self.bound[0], self.bound[1] or 49152)

        def set_inheritable(self, inheritable: bool) -> None:
            self.inheritable = inheritable

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", fake_exclusive, raising=False)
    monkeypatch.setattr(socket, "socket", _FakeSocket)

    sock, port = launcher.find_and_bind_socket(host="127.0.0.1", preferred_port=8000)
    assert port == 8000
    assert sock.inheritable is True
    assert recorded_opts == [(socket.SOL_SOCKET, fake_exclusive, 1)]
    assert all(opt != socket.SO_REUSEADDR for _, opt, _ in recorded_opts)


def test_find_and_bind_socket_uses_reuseaddr_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_opts: list[tuple[int, int, int]] = []

    class _FakeSocket:
        def __init__(self, family: int, socktype: int) -> None:
            self.family = family
            self.socktype = socktype
            self.bound: tuple[str, int] | None = None

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            recorded_opts.append((level, optname, value))

        def bind(self, addr: tuple[str, int]) -> None:
            self.bound = addr

        def getsockname(self) -> tuple[str, int]:
            assert self.bound is not None
            return (self.bound[0], self.bound[1] or 49153)

        def set_inheritable(self, inheritable: bool) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.delattr(socket, "SO_EXCLUSIVEADDRUSE", raising=False)
    monkeypatch.setattr(socket, "socket", _FakeSocket)

    _, port = launcher.find_and_bind_socket(host="127.0.0.1", preferred_port=8000)
    assert port == 8000
    assert recorded_opts == [(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)]


@pytest.mark.parametrize("bad_port", [-1, 65536, True])
def test_find_and_bind_socket_rejects_invalid_port(bad_port: Any) -> None:
    with pytest.raises(ValueError):
        launcher.find_and_bind_socket(preferred_port=bad_port)


def test_host_normalization_and_loopback_enforcement() -> None:
    assert launcher._normalize_and_validate_host("127.0.0.1") == "127.0.0.1"
    assert launcher._normalize_and_validate_host("localhost") == "127.0.0.1"
    assert launcher._normalize_and_validate_host("[::1]") == "::1"

    with pytest.raises(ValueError):
        launcher._normalize_and_validate_host("")
    with pytest.raises(ValueError):
        launcher._normalize_and_validate_host("0.0.0.0")
    with pytest.raises(ValueError):
        launcher._normalize_and_validate_host("192.168.1.50")

    assert launcher._normalize_and_validate_host("0.0.0.0", allow_non_loopback=True) == "0.0.0.0"
    assert launcher._format_client_url("0.0.0.0", 8123) == "http://127.0.0.1:8123"
    assert launcher._format_client_url("::1", 8123) == "http://[::1]:8123"
    assert launcher._format_client_url("::", 8123) == "http://[::1]:8123"


# ---------------------------------------------------------------------------
# Stdio safety in console=False PyInstaller mode
# ---------------------------------------------------------------------------


def test_ensure_stdio_streams_replaces_none_streams_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    before_count = len(launcher._FALLBACK_STREAMS)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    try:
        launcher._ensure_stdio_streams()
        assert sys.stdout is not None
        assert sys.stderr is not None
        assert sys.stdout.isatty() is False
        assert sys.stderr.isatty() is False
        assert sys.stdout.write("stdout ok\n") >= 0
        assert sys.stderr.write("stderr ok\n") >= 0

        # Ensure stdlib logging.StreamHandler works with the fallback stderr stream.
        handler = logging.StreamHandler(sys.stderr)
        record = logging.LogRecord(
            name="test.launcher",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello windowed world",
            args=(),
            exc_info=None,
        )
        handler.emit(record)
    finally:
        _cleanup_fallback_streams(before_count)


def test_ensure_stdio_streams_preserves_existing_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_out = io.StringIO()
    fake_err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)

    launcher._ensure_stdio_streams()
    assert sys.stdout is fake_out
    assert sys.stderr is fake_err


# ---------------------------------------------------------------------------
# Health polling with proxy bypass
# ---------------------------------------------------------------------------


def test_wait_for_health_bypasses_http_proxy_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    class _FlakyHealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            nonlocal attempts
            attempts += 1
            if self.path != "/api/health":
                self.send_response(404)
                self.end_headers()
                return
            if attempts == 1:
                self.send_response(503)
                self.end_headers()
                return
            payload = json.dumps({
                "status": "ok",
                "version": __version__,
                "tesseract_available": True,
                "tesseract_languages": ["eng", "vie"],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    # Poison proxy env vars to prove ProxyHandler({}) bypasses them completely.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FlakyHealthHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        health = launcher.wait_for_health(
            f"http://127.0.0.1:{port}",
            thread,
            timeout=5.0,
            poll_interval=0.02,
        )
        assert health is not None
        assert health["status"] == "ok"
        assert health["tesseract_available"] is True
        assert attempts >= 2
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_wait_for_health_uses_empty_proxy_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_handlers: list[Any] = []

    class _FakeResponse:
        status = 200

        def read(self) -> bytes:
            return b'{"status":"ok","version":"0.1.0","tesseract_available":false,"tesseract_languages":[]}'

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 0.0) -> _FakeResponse:
            assert req.full_url == "http://127.0.0.1:8123/api/health"
            return _FakeResponse()

    def _fake_build_opener(*handlers: Any) -> _FakeOpener:
        captured_handlers.extend(handlers)
        return _FakeOpener()

    monkeypatch.setattr(urllib.request, "build_opener", _fake_build_opener)

    stop = threading.Event()
    alive_thread = threading.Thread(target=stop.wait, args=(5.0,), daemon=True)
    alive_thread.start()
    try:
        health = launcher.wait_for_health("http://127.0.0.1:8123", alive_thread, timeout=2.0)
        assert health is not None
        assert health["status"] == "ok"
        assert len(captured_handlers) == 1
        assert isinstance(captured_handlers[0], urllib.request.ProxyHandler)
        assert captured_handlers[0].proxies == {}
    finally:
        stop.set()
        alive_thread.join(timeout=2.0)


def test_wait_for_health_aborts_early_when_server_thread_dead() -> None:
    dead_thread = threading.Thread(target=lambda: None)
    dead_thread.start()
    dead_thread.join()

    started = time.monotonic()
    result = launcher.wait_for_health("http://127.0.0.1:1", dead_thread, timeout=10.0)
    elapsed = time.monotonic() - started
    assert result is None
    assert elapsed < 1.0


def test_wait_for_health_returns_none_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailingOpener:
        def open(self, req: Any, timeout: float = 0.0) -> Any:
            raise OSError("connection refused")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FailingOpener())

    stop = threading.Event()
    alive_thread = threading.Thread(target=stop.wait, args=(5.0,), daemon=True)
    alive_thread.start()
    try:
        result = launcher.wait_for_health(
            "http://127.0.0.1:9999",
            alive_thread,
            timeout=0.1,
            poll_interval=0.02,
        )
        assert result is None
    finally:
        stop.set()
        alive_thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Win32 AppMutex mock
# ---------------------------------------------------------------------------


def test_win32_app_mutex_acquire_and_release_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeKernel32:
        def CreateMutexW(self, sec_attrs: Any, initial_owner: Any, name: str) -> int:
            calls.append(("CreateMutexW", (sec_attrs, initial_owner, name)))
            return 0x12345678

        def CloseHandle(self, handle: int) -> int:
            calls.append(("CloseHandle", (handle,)))
            return 1

    fake_k32 = _FakeKernel32()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(launcher, "_load_win32_kernel32", lambda: fake_k32)

    handle = launcher._acquire_win32_mutex()
    assert handle == 0x12345678
    launcher._release_win32_mutex(handle)

    assert calls == [
        ("CreateMutexW", (None, False, r"Local\DoubleCheckPDFAppMutex")),
        ("CloseHandle", (0x12345678,)),
    ]


def test_win32_app_mutex_noop_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert launcher._acquire_win32_mutex() is None
    launcher._release_win32_mutex(12345)  # Must not raise or touch ctypes.WinDLL.


def test_win32_app_mutex_handles_failure_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailingKernel32:
        def CreateMutexW(self, *args: Any) -> int:
            return 0

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(launcher, "_load_win32_kernel32", lambda: _FailingKernel32())
    assert launcher._acquire_win32_mutex() is None


# ---------------------------------------------------------------------------
# CLI delegation & launcher.main flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subcommand", ["compare", "serve"])
def test_launcher_main_calls_freeze_support_first_and_delegates_cli(
    monkeypatch: pytest.MonkeyPatch,
    subcommand: str,
) -> None:
    events: list[str] = []
    delegated_args: list[list[str]] = []

    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: events.append("freeze_support"))

    def _fake_cli_main(argv: list[str]) -> int:
        events.append("cli.main")
        delegated_args.append(list(argv))
        return 7

    monkeypatch.setattr("pdf_checker.cli.main", _fake_cli_main)

    rc = launcher.main([subcommand, "--help"])
    assert rc == 7
    assert events == ["freeze_support", "cli.main"]
    assert delegated_args == [[subcommand, "--help"]]


def test_launcher_cli_delegation_attaches_console_or_falls_back_to_devnull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_count = len(launcher._FALLBACK_STREAMS)
    attach_calls: list[int] = []

    class _FakeKernel32:
        def AttachConsole(self, pid: int) -> int:
            attach_calls.append(pid)
            return 0  # Simulate launched without a parent console.

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(launcher, "_load_win32_kernel32", lambda: _FakeKernel32())
    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: None)

    seen_streams: list[tuple[bool, bool]] = []

    def _fake_cli_main(argv: list[str]) -> int:
        seen_streams.append((sys.stdout is not None, sys.stderr is not None))
        return 0

    monkeypatch.setattr("pdf_checker.cli.main", _fake_cli_main)

    try:
        rc = launcher.main(["compare", "a.pdf", "b.pdf"])
        assert rc == 0
        assert attach_calls == [0xFFFFFFFF]
        assert seen_streams == [(True, True)]
    finally:
        _cleanup_fallback_streams(before_count)


def test_launcher_main_version_and_validation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    freeze_called = False

    def _mark_freeze() -> None:
        nonlocal freeze_called
        freeze_called = True

    monkeypatch.setattr(multiprocessing, "freeze_support", _mark_freeze)

    assert launcher.main(["--version"]) == 0
    assert freeze_called is True
    assert f"Double Check PDF {__version__}" in capsys.readouterr().out

    assert launcher.main(["--host", "0.0.0.0"]) == launcher.EXIT_INVALID_INPUT
    assert "loopback" in capsys.readouterr().err

    assert launcher.main(["--port", "70000"]) == launcher.EXIT_INVALID_INPUT
    assert "0..65535" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Tkinter Vietnamese status window & fallback
# ---------------------------------------------------------------------------


def test_format_ocr_status_variants() -> None:
    text_ok, ready_ok = launcher._format_ocr_status(
        {"tesseract_available": True, "tesseract_languages": ["eng", "vie"]},
    )
    assert text_ok == "OCR (vie+eng): Sẵn sàng"
    assert ready_ok is True

    text_missing, ready_missing = launcher._format_ocr_status(
        {"tesseract_available": True, "tesseract_languages": ["eng"]},
    )
    assert "vie" in text_missing
    assert ready_missing is False

    text_off, ready_off = launcher._format_ocr_status(
        {"tesseract_available": False, "tesseract_languages": []},
    )
    assert "Không khả dụng" in text_off
    assert ready_off is False


def test_tkinter_status_window_buttons_clipboard_and_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buttons: dict[str, Any] = {}
    labels: list[str] = []
    protocols: dict[str, Any] = {}
    after_callbacks: list[Any] = []
    clipboard: list[str] = []
    destroyed = False

    class _FakeStringVar:
        def __init__(self, value: str = "") -> None:
            self._value = value

        def set(self, value: str) -> None:
            self._value = value

        def get(self) -> str:
            return self._value

    class _FakeWidget:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def grid(self, *args: Any, **kwargs: Any) -> None:
            pass

        def configure(self, **kwargs: Any) -> None:
            self.kwargs.update(kwargs)

    class _FakeLabel(_FakeWidget):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            if "text" in kwargs:
                labels.append(kwargs["text"])
            elif "textvariable" in kwargs:
                labels.append(kwargs["textvariable"].get())

    class _FakeButton(_FakeWidget):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            buttons[kwargs["text"]] = kwargs["command"]

    class _FakeTk:
        def title(self, value: str) -> None:
            self._title = value

        def resizable(self, w: bool, h: bool) -> None:
            pass

        def protocol(self, name: str, callback: Any) -> None:
            protocols[name] = callback

        def after(self, ms: int, callback: Any) -> None:
            after_callbacks.append((ms, callback))

        def clipboard_clear(self) -> None:
            clipboard.clear()

        def clipboard_append(self, value: str) -> None:
            clipboard.append(value)

        def update(self) -> None:
            pass

        def update_idletasks(self) -> None:
            pass

        def destroy(self) -> None:
            nonlocal destroyed
            destroyed = True

        def mainloop(self) -> None:
            # Exercise all three Vietnamese buttons before closing.
            buttons["Mở lại trình duyệt"]()
            buttons["Sao chép địa chỉ"]()
            buttons["Đóng chương trình"]()

    fake_tk = types.ModuleType("tkinter")
    fake_tk.Tk = _FakeTk  # type: ignore[attr-defined]
    fake_tk.StringVar = _FakeStringVar  # type: ignore[attr-defined]
    fake_ttk = types.ModuleType("tkinter.ttk")
    fake_ttk.Frame = _FakeWidget  # type: ignore[attr-defined]
    fake_ttk.Label = _FakeLabel  # type: ignore[attr-defined]
    fake_ttk.Button = _FakeButton  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)

    opened_urls: list[str] = []

    class _FakeServer:
        should_exit = False

    class _FakeThread:
        def __init__(self) -> None:
            self.alive = True
            self.joined = False

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float | None = None) -> None:
            self.joined = True
            self.alive = False

    server = _FakeServer()
    server_thread = _FakeThread()
    base_url = "http://127.0.0.1:8123"
    health = {"status": "ok", "tesseract_available": True, "tesseract_languages": ["vie", "eng"]}

    result = launcher._run_tkinter_window(
        base_url,
        health,
        server,
        server_thread,  # type: ignore[arg-type]
        open_browser_fn=opened_urls.append,
    )

    assert result is True
    assert "Mở lại trình duyệt" in buttons
    assert "Sao chép địa chỉ" in buttons
    assert "Đóng chương trình" in buttons
    assert "WM_DELETE_WINDOW" in protocols
    assert any("Đang chạy cục bộ (100% offline)" in text for text in labels)
    assert any("OCR (vie+eng): Sẵn sàng" in text for text in labels)
    assert opened_urls == [base_url]
    assert clipboard == [base_url]
    assert server.should_exit is True
    assert server_thread.joined is True
    assert destroyed is True
    assert after_callbacks and after_callbacks[0][0] == 250


def test_tkinter_window_returns_false_on_tcl_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tk = types.ModuleType("tkinter")
    fake_ttk = types.ModuleType("tkinter.ttk")

    def _boom() -> Any:
        raise RuntimeError("no display name and no $DISPLAY environment variable")

    fake_tk.Tk = _boom  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)

    result = launcher._run_tkinter_window(
        "http://127.0.0.1:8000",
        {"status": "ok"},
        types.SimpleNamespace(should_exit=False),
        threading.Thread(),
    )
    assert result is False


# ---------------------------------------------------------------------------
# End-to-end headless server startup, browser open, AppMutex, & clean shutdown
# ---------------------------------------------------------------------------


def test_run_launcher_headless_lifecycle_and_clean_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened_urls: list[str] = []
    mutex_events: list[str] = []
    stop_event = threading.Event()
    health_while_running: dict[str, Any] = {}

    monkeypatch.setattr(
        launcher,
        "_acquire_win32_mutex",
        lambda name=launcher.APP_MUTEX_NAME: (mutex_events.append(f"acquire:{name}") or 99),
    )
    monkeypatch.setattr(
        launcher,
        "_release_win32_mutex",
        lambda handle: mutex_events.append(f"release:{handle}"),
    )

    def _fake_open_browser(url: str) -> bool:
        opened_urls.append(url)
        # Verify the server is already live and serving /api/health when browser opens.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{url}/api/health", timeout=3.0) as resp:
            assert resp.status == 200
            health_while_running.update(json.loads(resp.read().decode("utf-8")))
        stop_event.set()
        return True

    monkeypatch.setattr(launcher, "_open_browser", _fake_open_browser)

    rc = launcher.run_launcher(
        host="127.0.0.1",
        port=0,
        no_browser=False,
        headless=True,
        health_timeout=10.0,
        stop_event=stop_event,
    )

    assert rc == launcher.EXIT_OK
    assert len(opened_urls) == 1
    assert opened_urls[0].startswith("http://127.0.0.1:")
    assert health_while_running.get("status") == "ok"
    assert mutex_events == [
        f"acquire:{launcher.APP_MUTEX_NAME}",
        "release:99",
    ]

    # Confirm the bound port was released cleanly after shutdown.
    bound_port = int(opened_urls[0].rsplit(":", 1)[1])
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", bound_port))


def test_run_launcher_no_browser_skips_browser_and_falls_back_from_tk_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened_urls: list[str] = []
    headless_called = False
    stop_event = threading.Event()
    real_headless = launcher._run_headless_loop

    monkeypatch.setattr(launcher, "_open_browser", lambda url: opened_urls.append(url) or True)
    monkeypatch.setattr(launcher, "_run_tkinter_window", lambda *args, **kwargs: False)

    def _fast_headless(base_url: str, server: Any, server_thread: threading.Thread, **kwargs: Any) -> None:
        nonlocal headless_called
        headless_called = True
        stop_event.set()
        real_headless(base_url, server, server_thread, stop_event=stop_event)

    monkeypatch.setattr(launcher, "_run_headless_loop", _fast_headless)

    rc = launcher.run_launcher(
        host="127.0.0.1",
        port=0,
        no_browser=True,
        headless=False,
        health_timeout=10.0,
        stop_event=stop_event,
    )

    assert rc == launcher.EXIT_OK
    assert opened_urls == []
    assert headless_called is True


def test_tkinter_window_poll_destroys_on_unexpected_server_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    after_callbacks: list[Any] = []
    destroyed = False

    class _FakeStringVar:
        def __init__(self, value: str = "") -> None:
            self._value = value

        def set(self, value: str) -> None:
            self._value = value

        def get(self) -> str:
            return self._value

    class _FakeWidget:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def grid(self, *args: Any, **kwargs: Any) -> None:
            pass

        def configure(self, **kwargs: Any) -> None:
            pass

    class _FakeTk:
        def title(self, value: str) -> None:
            pass

        def resizable(self, w: bool, h: bool) -> None:
            pass

        def protocol(self, name: str, callback: Any) -> None:
            pass

        def after(self, ms: int, callback: Any) -> None:
            after_callbacks.append(callback)

        def destroy(self) -> None:
            nonlocal destroyed
            destroyed = True

        def mainloop(self) -> None:
            assert after_callbacks
            # Simulate server thread exiting unexpectedly between polls.
            server_thread.alive = False
            after_callbacks[0]()

    fake_tk = types.ModuleType("tkinter")
    fake_tk.Tk = _FakeTk  # type: ignore[attr-defined]
    fake_tk.StringVar = _FakeStringVar  # type: ignore[attr-defined]
    fake_ttk = types.ModuleType("tkinter.ttk")
    fake_ttk.Frame = _FakeWidget  # type: ignore[attr-defined]
    fake_ttk.Label = _FakeWidget  # type: ignore[attr-defined]
    fake_ttk.Button = _FakeWidget  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)

    class _FakeThread:
        alive = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float | None = None) -> None:
            self.alive = False

    server_thread = _FakeThread()
    ok = launcher._run_tkinter_window(
        "http://127.0.0.1:8124",
        {"status": "ok", "tesseract_available": False, "tesseract_languages": []},
        types.SimpleNamespace(should_exit=False),
        server_thread,  # type: ignore[arg-type]
    )
    assert ok is True
    assert destroyed is True


def test_run_launcher_windowed_none_stdio_starts_uvicorn_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_count = len(launcher._FALLBACK_STREAMS)
    stop_event = threading.Event()
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    real_headless = launcher._run_headless_loop

    def _stop_immediately(base_url: str, server: Any, server_thread: threading.Thread, **kwargs: Any) -> None:
        stop_event.set()
        real_headless(base_url, server, server_thread, stop_event=stop_event)

    monkeypatch.setattr(launcher, "_run_headless_loop", _stop_immediately)

    try:
        rc = launcher.main(["--headless", "--no-browser", "--port", "0"])
        assert rc == launcher.EXIT_OK
        assert sys.stdout is not None
        assert sys.stderr is not None
    finally:
        _cleanup_fallback_streams(before_count)


def test_run_launcher_releases_mutex_and_returns_error_on_health_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[int | None] = []
    browser_called = False

    monkeypatch.setattr(launcher, "_acquire_win32_mutex", lambda name=launcher.APP_MUTEX_NAME: 77)
    monkeypatch.setattr(launcher, "_release_win32_mutex", lambda handle: released.append(handle))
    monkeypatch.setattr(launcher, "wait_for_health", lambda *args, **kwargs: None)

    def _fail_if_browser_called(url: str) -> bool:
        nonlocal browser_called
        browser_called = True
        return True

    monkeypatch.setattr(launcher, "_open_browser", _fail_if_browser_called)

    rc = launcher.run_launcher(
        host="127.0.0.1",
        port=0,
        no_browser=False,
        headless=True,
        health_timeout=1.0,
    )

    assert rc == launcher.EXIT_ERROR
    assert browser_called is False
    assert released == [77]
