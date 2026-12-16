"""Unit tests for Tier-1 DOCX-to-PDF converter detection, isolation, security, and cleanup."""

from __future__ import annotations

import ctypes
import io
import os
import signal
import stat
import subprocess
import threading
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest

import pdf_checker.docx_converter as dc
from pdf_checker.docx_converter import (
    DOCX_CONVERT_TIMEOUT_SECONDS,
    DocxConversionResult,
    DocxConverterInfo,
    convert_docx_to_pdf,
    detect_docx_converter,
)
from pdf_checker.security import PdfSecurityError

VALID_PDF_BYTES: bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def _make_minimal_docx(
    *,
    document_xml: str | None = None,
    extra_entries: dict[str, bytes] | None = None,
) -> bytes:
    """Create a minimal valid OOXML .docx ZIP payload in memory."""
    buf = io.BytesIO()
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_xml = document_xml or (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Hop dong kinh te</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_xml)
        if extra_entries:
            for name, data in extra_entries.items():
                zf.writestr(name, data)
    return buf.getvalue()


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _make_fake_winreg(entries: dict[tuple[int, str], str]) -> types.SimpleNamespace:
    """Create a minimal mock of Windows winreg module."""
    hklm = 1
    hkcr = 2

    class _FakeKey:
        def __init__(self, value: str) -> None:
            self.value = value

        def __enter__(self) -> _FakeKey:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def open_key(hkey: int, sub_key: str, reserved: int = 0, access: int = 0) -> _FakeKey:
        key = (hkey, sub_key)
        if key not in entries:
            raise FileNotFoundError(sub_key)
        return _FakeKey(entries[key])

    def query_value_ex(key: _FakeKey, value_name: str) -> tuple[str, int]:
        if value_name != "":
            raise FileNotFoundError(value_name)
        return key.value, 1

    return types.SimpleNamespace(
        HKEY_LOCAL_MACHINE=hklm,
        HKEY_CLASSES_ROOT=hkcr,
        KEY_READ=0x20019,
        OpenKey=open_key,
        QueryValueEx=query_value_ex,
    )


def _setup_fake_windows_powershell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    win_root = tmp_path / "Windows"
    ps_exe = win_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    ps_exe.parent.mkdir(parents=True, exist_ok=True)
    ps_exe.write_bytes(b"MZ")
    monkeypatch.setenv("SystemRoot", str(win_root))
    monkeypatch.delenv("WINDIR", raising=False)
    return ps_exe


def _patch_posix_killpg(monkeypatch: pytest.MonkeyPatch, killpg_fn: Any) -> int:
    """Patch os.killpg and signal.SIGKILL with raising=False for Windows compatibility."""
    sigkill = int(getattr(signal, "SIGKILL", 9))
    monkeypatch.setattr(os, "killpg", killpg_fn, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", sigkill, raising=False)
    return sigkill


class _FakePopen:
    """Configurable mock for subprocess.Popen supporting timeout, cancel, and kill tracking."""

    def __init__(
        self,
        *,
        pid: int = 42424,
        returncode: int = 0,
        on_start: Any = None,
        wait_side_effect: Any = None,
    ) -> None:
        self.pid = pid
        self._final_returncode = returncode
        self.returncode: int | None = None
        self._on_start = on_start
        self._wait_side_effect = wait_side_effect
        self.killed = False
        self.wait_calls: list[float | None] = []
        self._started = False

    def __call__(self, cmd: list[str], **kwargs: Any) -> _FakePopen:
        self.cmd = cmd
        self.kwargs = kwargs
        self._started = True
        if self._on_start is not None:
            self._on_start(cmd, kwargs, self)
        return self

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if self._wait_side_effect is not None:
            result = self._wait_side_effect(timeout, self)
            if isinstance(result, BaseException):
                raise result
            if isinstance(result, int):
                self.returncode = result
                return result
        self.returncode = self._final_returncode
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


# ---------------------------------------------------------------------------
# 1. Non-blocking Detection & CWD Blocking Tests
# ---------------------------------------------------------------------------


class TestDetectDocxConverter:
    def test_detection_is_strictly_non_blocking_never_spawns_subprocess(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def _forbid(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("detect_docx_converter must never spawn subprocesses")

        monkeypatch.setattr(subprocess, "Popen", _forbid)
        monkeypatch.setattr(subprocess, "run", _forbid)
        monkeypatch.setattr(subprocess, "call", _forbid)
        monkeypatch.setattr(subprocess, "check_output", _forbid)

        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        winword_exe = tmp_path / "Office" / "WINWORD.EXE"
        winword_exe.parent.mkdir(parents=True, exist_ok=True)
        winword_exe.write_bytes(b"MZ")
        fake_reg = _make_fake_winreg({(1, dc._WINREG_APP_PATHS_WORD): str(winword_exe)})

        info = detect_docx_converter(platform="win32", winreg_mod=fake_reg)
        assert info == DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=str(ps_exe),
        )

    def test_windows_detects_ms_word_via_clsid_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        fake_reg = _make_fake_winreg(
            {(2, dc._WINREG_WORD_CLSID): "{000209FF-0000-0000-C000-000000000046}"}
        )

        info = detect_docx_converter(platform="win32", winreg_mod=fake_reg)
        assert info.available is True
        assert info.engine == "ms_word"
        assert info.executable_path == str(ps_exe)

    def test_windows_prefers_ms_word_over_libreoffice(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        pf_dir = tmp_path / "ProgramFiles"
        lo_exe = pf_dir / "LibreOffice" / "program" / "soffice.exe"
        lo_exe.parent.mkdir(parents=True, exist_ok=True)
        lo_exe.write_bytes(b"MZ")

        fake_reg = _make_fake_winreg(
            {(2, dc._WINREG_WORD_CLSID): "{000209FF-0000-0000-C000-000000000046}"}
        )

        info = detect_docx_converter(
            platform="win32",
            winreg_mod=fake_reg,
            program_files_dirs=[pf_dir],
        )
        assert info.available is True
        assert info.engine == "ms_word"
        assert info.executable_path == str(ps_exe)

    def test_windows_falls_back_to_libreoffice_when_word_missing_or_powershell_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Word CLSID present, but powershell.exe missing -> fall back to LibreOffice.
        monkeypatch.setenv("SystemRoot", str(tmp_path / "MissingWindows"))
        monkeypatch.delenv("WINDIR", raising=False)
        monkeypatch.setenv("PATH", "")

        pf_dir = tmp_path / "ProgramFiles"
        lo_exe = pf_dir / "LibreOffice" / "program" / "soffice.exe"
        lo_exe.parent.mkdir(parents=True, exist_ok=True)
        lo_exe.write_bytes(b"MZ")

        fake_reg = _make_fake_winreg(
            {(2, dc._WINREG_WORD_CLSID): "{000209FF-0000-0000-C000-000000000046}"}
        )

        info = detect_docx_converter(
            platform="win32",
            winreg_mod=fake_reg,
            program_files_dirs=[pf_dir],
        )
        assert info == DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(lo_exe),
        )

    def test_windows_detects_libreoffice_in_absolute_path_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("SystemRoot", str(tmp_path / "NoWindows"))
        monkeypatch.delenv("WINDIR", raising=False)
        lo_bin_dir = tmp_path / "tools" / "lo"
        lo_exe = lo_bin_dir / "soffice.exe"
        lo_exe.parent.mkdir(parents=True, exist_ok=True)
        lo_exe.write_bytes(b"MZ")
        monkeypatch.setenv("PATH", str(lo_bin_dir))

        info = detect_docx_converter(
            platform="win32",
            winreg_mod=_make_fake_winreg({}),
            program_files_dirs=[],
        )
        assert info == DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(lo_exe),
        )

    def test_darwin_and_linux_detect_fixed_and_absolute_path_libreoffice(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fixed_soffice = _make_executable(tmp_path / "Applications" / "soffice")
        monkeypatch.setenv("PATH", "")

        info_fixed = detect_docx_converter(
            platform="darwin",
            fixed_candidates=[fixed_soffice],
        )
        assert info_fixed == DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(fixed_soffice),
        )

        # Fallback to absolute PATH directory on Linux.
        bin_dir = tmp_path / "usr_bin"
        lo_linux = _make_executable(bin_dir / "libreoffice")
        monkeypatch.setenv("PATH", str(bin_dir))

        info_path = detect_docx_converter(
            platform="linux",
            fixed_candidates=[],
        )
        assert info_path == DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(lo_linux),
        )

    def test_posix_ignores_non_executable_soffice_in_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        non_exec = bin_dir / "soffice"
        non_exec.write_bytes(b"not executable")
        non_exec.chmod(0o644)
        monkeypatch.setenv("PATH", str(bin_dir))

        if os.name == "nt":
            # Windows NTFS chmod(0o644) does not clear X_OK; simulate POSIX execute-bit check.
            real_access = os.access
            non_exec_resolved = non_exec.resolve()

            def _fake_access(path: Any, mode: int, *args: Any, **kwargs: Any) -> bool:
                if mode == os.X_OK and Path(path).resolve() == non_exec_resolved:
                    return False
                return real_access(path, mode, *args, **kwargs)

            monkeypatch.setattr(os, "access", _fake_access)

        info = detect_docx_converter(platform="darwin", fixed_candidates=[])
        assert info == DocxConverterInfo(available=False, engine=None, executable_path=None)

    def test_blocks_cwd_and_relative_path_entries_posix_and_windows(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cwd_dir = tmp_path / "untrusted_cwd"
        cwd_dir.mkdir()
        _make_executable(cwd_dir / "soffice")
        _make_executable(cwd_dir / "soffice.exe")
        rel_sub = cwd_dir / "relbin"
        _make_executable(rel_sub / "soffice")
        _make_executable(rel_sub / "soffice.exe")
        monkeypatch.chdir(cwd_dir)

        # Empty PATH, '.', '..', empty segment '::', relative 'relbin', AND explicit CWD in PATH.
        poisoned_paths = [
            "",
            ".",
            "..",
            ":",
            f".{os.pathsep}relbin",
            str(cwd_dir),
            f"{cwd_dir}{os.pathsep}.",
        ]
        for path_val in poisoned_paths:
            monkeypatch.setenv("PATH", path_val)
            posix_info = detect_docx_converter(platform="darwin", fixed_candidates=[])
            assert posix_info == DocxConverterInfo(available=False, engine=None, executable_path=None), (
                f"POSIX PATH={path_val!r} must never resolve CWD/relative soffice"
            )

            win_info = detect_docx_converter(
                platform="win32",
                winreg_mod=_make_fake_winreg({}),
                program_files_dirs=[],
            )
            assert win_info == DocxConverterInfo(available=False, engine=None, executable_path=None), (
                f"Windows PATH={path_val!r} must never resolve CWD/relative soffice.exe"
            )

    def test_returns_unavailable_when_no_converter_found(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("PATH", "")
        monkeypatch.setenv("SystemRoot", str(tmp_path / "None"))
        monkeypatch.delenv("WINDIR", raising=False)

        assert detect_docx_converter(platform="darwin", fixed_candidates=[]) == DocxConverterInfo(
            available=False, engine=None, executable_path=None
        )
        assert detect_docx_converter(
            platform="win32",
            winreg_mod=_make_fake_winreg({}),
            program_files_dirs=[],
        ) == DocxConverterInfo(available=False, engine=None, executable_path=None)


# ---------------------------------------------------------------------------
# 2. MS Word COM Conversion Branch Tests
# ---------------------------------------------------------------------------


class TestMsWordComConversion:
    def test_ms_word_com_static_script_security_flags_env_vars_and_cleanup(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        converter = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=str(ps_exe),
        )
        captured: dict[str, Any] = {}

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            env = kwargs["env"]
            in_path = Path(env["PDFCHECK_DOCX_IN"])
            out_path = Path(env["PDFCHECK_DOCX_OUT"])
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            captured["tmp_dir"] = in_path.parent
            captured["in_path"] = in_path
            captured["out_path"] = out_path
            assert in_path.is_file()
            assert in_path.name == "input.docx"
            assert out_path.name == "output.pdf"
            assert in_path.parent == out_path.parent
            out_path.write_bytes(VALID_PDF_BYTES)

        fake_popen = _FakePopen(returncode=0, on_start=_on_start)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        hostile_filename = "../../evil$(calc);'Remove-Item C:\\'.docx"
        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            filename=hostile_filename,
            converter=converter,
            platform="win32",
        )

        assert result == DocxConversionResult(
            success=True,
            engine="ms_word",
            pdf_bytes=VALID_PDF_BYTES,
            warning=None,
            error_code=None,
        )

        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        script = cmd[-1]

        assert cmd[0] == str(ps_exe)
        assert "-NoProfile" in cmd
        assert "-NonInteractive" in cmd
        assert "-STA" in cmd
        assert "-Command" in cmd
        assert script == dc._MS_WORD_POWERSHELL_SCRIPT

        # Verify mandatory macro-disabling and user-session-safe COM settings in static script.
        assert "$word.AutomationSecurity = 3" in script
        assert "$word.DisplayAlerts = 0" in script
        assert "$word.Visible = $false" in script
        assert "$ConfirmConversions = $false" in script
        assert "$ReadOnly = $true" in script
        assert "$AddToRecentFiles = $false" in script
        assert "$env:PDFCHECK_DOCX_IN" in script
        assert "$env:PDFCHECK_DOCX_OUT" in script
        assert "if ($word.Documents.Count -eq 0)" in script
        assert "$word.Quit(0)" in script
        assert "$doc.ExportAsFixedFormat($outPath, 17)" in script

        # Hostile user filename must NEVER appear anywhere in command, script, or env paths.
        assert "evil" not in script
        assert "calc" not in script
        assert "Remove-Item" not in script
        assert all("evil" not in arg for arg in cmd)
        assert "evil" not in str(captured["in_path"])
        assert "evil" not in str(captured["out_path"])

        # Subprocess isolation flags for Windows.
        assert kwargs["shell"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["creationflags"] & dc._WINDOWS_CREATE_NO_WINDOW
        assert "start_new_session" not in kwargs

        # Temporary directory must be completely removed after completion.
        assert not captured["tmp_dir"].exists()

    def test_ms_word_accepts_windows_drive_powershell_path_on_posix_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        converter = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        )

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            Path(kwargs["env"]["PDFCHECK_DOCX_OUT"]).write_bytes(VALID_PDF_BYTES)

        monkeypatch.setattr(subprocess, "Popen", _FakePopen(returncode=0, on_start=_on_start))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=converter,
            platform="win32",
        )
        assert result.success is True
        assert result.engine == "ms_word"
        assert result.pdf_bytes == VALID_PDF_BYTES


# ---------------------------------------------------------------------------
# 3. LibreOffice Conversion Branch Tests
# ---------------------------------------------------------------------------


class TestLibreOfficeConversion:
    def test_libreoffice_posix_isolated_profile_args_and_cleanup(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "opt" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        captured: dict[str, Any] = {}

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            outdir_idx = cmd.index("--outdir")
            out_dir = Path(cmd[outdir_idx + 1])
            input_path = Path(cmd[-1])
            captured["tmp_dir"] = input_path.parent
            captured["out_dir"] = out_dir
            captured["profile_dir"] = input_path.parent / "lo_profile"
            assert input_path.name == "input.docx"
            assert input_path.is_file()
            assert captured["profile_dir"].is_dir()
            if os.name != "nt":
                assert stat.S_IMODE(captured["tmp_dir"].stat().st_mode) == 0o700
                assert stat.S_IMODE(captured["profile_dir"].stat().st_mode) == 0o700
            (out_dir / "input.pdf").write_bytes(VALID_PDF_BYTES)

        fake_popen = _FakePopen(returncode=0, on_start=_on_start)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            filename="hop_dong_ban_goc.docx",
            converter=converter,
            platform="darwin",
        )

        assert result == DocxConversionResult(
            success=True,
            engine="libreoffice",
            pdf_bytes=VALID_PDF_BYTES,
            warning=None,
            error_code=None,
        )

        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        assert cmd[0] == str(soffice_exe)
        user_install_arg = cmd[1]
        assert user_install_arg.startswith("-env:UserInstallation=file:///")
        assert "lo_profile" in user_install_arg
        for required_flag in (
            "--headless",
            "--norestore",
            "--nolockcheck",
            "--nodefault",
            "--nofirststartwizard",
            "--invisible",
            "--convert-to",
            "pdf:writer_pdf_Export",
            "--outdir",
        ):
            assert required_flag in cmd
        assert all("hop_dong_ban_goc" not in arg for arg in cmd)

        assert kwargs["shell"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert "creationflags" not in kwargs
        assert kwargs["env"]["HOME"] == str(captured["tmp_dir"])
        assert kwargs["cwd"] == str(captured["tmp_dir"])

        assert not captured["tmp_dir"].exists()

    def test_libreoffice_windows_sets_create_no_window_without_start_new_session(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = tmp_path / "ProgramFiles" / "LibreOffice" / "program" / "soffice.exe"
        soffice_exe.parent.mkdir(parents=True, exist_ok=True)
        soffice_exe.write_bytes(b"MZ")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        captured: dict[str, Any] = {}

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            captured["kwargs"] = dict(kwargs)
            out_dir = Path(cmd[cmd.index("--outdir") + 1])
            (out_dir / "input.pdf").write_bytes(VALID_PDF_BYTES)

        monkeypatch.setattr(subprocess, "Popen", _FakePopen(returncode=0, on_start=_on_start))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=converter,
            platform="win32",
        )
        assert result.success is True
        assert captured["kwargs"]["creationflags"] & dc._WINDOWS_CREATE_NO_WINDOW
        assert "start_new_session" not in captured["kwargs"]


# ---------------------------------------------------------------------------
# 4. Timeout, killpg, Cancellation & Cleanup Tests
# ---------------------------------------------------------------------------


class TestTimeoutCancelAndKillpg:
    def test_posix_timeout_calls_os_killpg_and_cleans_temp_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        tmp_dirs: list[Path] = []
        killpg_calls: list[tuple[int, int]] = []

        def _fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append((pgid, sig))
            fake_popen.returncode = -9

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            tmp_dirs.append(Path(cmd[-1]).parent)

        def _wait_timeout(timeout: float | None, proc: _FakePopen) -> Any:
            return subprocess.TimeoutExpired(cmd="soffice", timeout=timeout or 0.0)

        fake_popen = _FakePopen(pid=55123, on_start=_on_start, wait_side_effect=_wait_timeout)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        sigkill = _patch_posix_killpg(monkeypatch, _fake_killpg)

        # Advance monotonic clock deterministically past deadline on second check.
        ticks = iter([100.0, 100.0, 101.5])
        monkeypatch.setattr(dc.time, "monotonic", lambda: next(ticks))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            timeout_seconds=1.0,
            converter=converter,
            platform="darwin",
        )

        assert result.success is False
        assert result.engine == "libreoffice"
        assert result.pdf_bytes is None
        assert result.error_code == "DOCX_CONVERSION_TIMEOUT"
        assert result.warning
        assert killpg_calls == [(55123, sigkill)]
        assert len(tmp_dirs) == 1
        assert not tmp_dirs[0].exists()

    def test_killpg_permission_error_falls_back_to_proc_kill(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )

        def _failing_killpg(pgid: int, sig: int) -> None:
            raise PermissionError("Darwin reap race")

        def _wait_timeout(timeout: float | None, proc: _FakePopen) -> Any:
            return subprocess.TimeoutExpired(cmd="soffice", timeout=timeout or 0.0)

        fake_popen = _FakePopen(pid=77123, wait_side_effect=_wait_timeout)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        _patch_posix_killpg(monkeypatch, _failing_killpg)

        ticks = iter([10.0, 10.0, 12.0])
        monkeypatch.setattr(dc.time, "monotonic", lambda: next(ticks))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            timeout_seconds=1.0,
            converter=converter,
            platform="darwin",
        )

        assert result.success is False
        assert result.error_code == "DOCX_CONVERSION_TIMEOUT"
        assert fake_popen.killed is True

    def test_windows_timeout_uses_proc_kill_not_killpg(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        converter = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=str(ps_exe),
        )
        killpg_called = False

        def _forbid_killpg(pgid: int, sig: int) -> None:
            nonlocal killpg_called
            killpg_called = True

        def _wait_timeout(timeout: float | None, proc: _FakePopen) -> Any:
            return subprocess.TimeoutExpired(cmd="powershell.exe", timeout=timeout or 0.0)

        fake_popen = _FakePopen(pid=8888, wait_side_effect=_wait_timeout)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        _patch_posix_killpg(monkeypatch, _forbid_killpg)

        ticks = iter([50.0, 50.0, 55.0])
        monkeypatch.setattr(dc.time, "monotonic", lambda: next(ticks))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            timeout_seconds=2.0,
            converter=converter,
            platform="win32",
        )

        assert result.success is False
        assert result.error_code == "DOCX_CONVERSION_TIMEOUT"
        assert fake_popen.killed is True
        assert killpg_called is False

    def test_windows_attaches_kill_on_close_job_object_without_memory_limit_and_closes_in_finally(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        converter = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=str(ps_exe),
        )
        events: list[tuple[Any, ...]] = []
        captured_info: dict[str, int] = {}

        class _FakeKernel32:
            def CreateJobObjectW(self, attrs: Any, name: Any) -> int:
                events.append(("CreateJobObjectW",))
                return 0x1111

            def SetInformationJobObject(
                self, job: int, info_class: int, info_ptr: Any, info_size: int
            ) -> int:
                info = ctypes.cast(
                    info_ptr, ctypes.POINTER(dc._JOBOBJECT_EXTENDED_LIMIT_INFORMATION)
                ).contents
                captured_info["job"] = job
                captured_info["info_class"] = info_class
                captured_info["info_size"] = info_size
                captured_info["limit_flags"] = int(info.BasicLimitInformation.LimitFlags)
                captured_info["process_memory_limit"] = int(info.ProcessMemoryLimit)
                captured_info["job_memory_limit"] = int(info.JobMemoryLimit)
                events.append(("SetInformationJobObject", job, info_class))
                return 1

            def OpenProcess(self, access: int, inherit: int, pid: int) -> int:
                events.append(("OpenProcess", access, inherit, pid))
                return 0x2222

            def AssignProcessToJobObject(self, job: int, proc_handle: int) -> int:
                events.append(("AssignProcessToJobObject", job, proc_handle))
                return 1

            def CloseHandle(self, handle: int) -> int:
                events.append(("CloseHandle", handle))
                return 1

        monkeypatch.setattr(dc, "_load_win32_kernel32", lambda: _FakeKernel32())

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            Path(kwargs["env"]["PDFCHECK_DOCX_OUT"]).write_bytes(VALID_PDF_BYTES)

        def _wait_record(timeout: float | None, proc: _FakePopen) -> int:
            # Job handle must still be open while subprocess is running.
            assert ("CloseHandle", 0x1111) not in events
            events.append(("wait",))
            return 0

        fake_popen = _FakePopen(pid=9901, on_start=_on_start, wait_side_effect=_wait_record)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=converter,
            platform="win32",
        )

        assert result.success is True
        assert captured_info["job"] == 0x1111
        assert captured_info["info_class"] == dc._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS
        assert captured_info["info_size"] == ctypes.sizeof(dc._JOBOBJECT_EXTENDED_LIMIT_INFORMATION)
        assert captured_info["limit_flags"] == dc._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert (captured_info["limit_flags"] & dc._JOB_OBJECT_LIMIT_PROCESS_MEMORY) == 0
        assert captured_info["process_memory_limit"] == 0
        assert captured_info["job_memory_limit"] == 0

        # Opened process handle closed right after assignment; job handle closed in finally AFTER wait.
        assert events == [
            ("CreateJobObjectW",),
            ("SetInformationJobObject", 0x1111, dc._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS),
            ("OpenProcess", dc._PROCESS_SET_QUOTA | dc._PROCESS_TERMINATE, 0, 9901),
            ("AssignProcessToJobObject", 0x1111, 0x2222),
            ("CloseHandle", 0x2222),
            ("wait",),
            ("CloseHandle", 0x1111),
        ]

    def test_windows_job_uses_popen_handle_and_closes_job_on_exception(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        converter = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=str(ps_exe),
        )
        closed_handles: list[int] = []
        assigned_pairs: list[tuple[int, int]] = []

        class _FakeKernel32:
            def CreateJobObjectW(self, attrs: Any, name: Any) -> int:
                return 0x3333

            def SetInformationJobObject(
                self, job: int, info_class: int, info_ptr: Any, info_size: int
            ) -> int:
                return 1

            def OpenProcess(self, access: int, inherit: int, pid: int) -> int:
                raise AssertionError("Should reuse proc._handle instead of calling OpenProcess")

            def AssignProcessToJobObject(self, job: int, proc_handle: int) -> int:
                assigned_pairs.append((job, proc_handle))
                return 1

            def CloseHandle(self, handle: int) -> int:
                closed_handles.append(handle)
                return 1

        monkeypatch.setattr(dc, "_load_win32_kernel32", lambda: _FakeKernel32())

        fake_popen = _FakePopen(
            pid=9902,
            wait_side_effect=lambda timeout, proc: RuntimeError("interrupted"),
        )
        fake_popen._handle = 0x4444  # type: ignore[attr-defined]
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        with pytest.raises(RuntimeError, match="interrupted"):
            convert_docx_to_pdf(
                _make_minimal_docx(),
                converter=converter,
                platform="win32",
            )

        assert assigned_pairs == [(0x3333, 0x4444)]
        # Job handle closed in finally; Popen-owned _handle must NOT be closed by Job helper.
        assert closed_handles == [0x3333]
        assert fake_popen.killed is True

    def test_windows_terminate_calls_absolute_taskkill_with_create_no_window_and_falls_back_to_kill(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ps_exe = _setup_fake_windows_powershell(monkeypatch, tmp_path)
        taskkill_exe = tmp_path / "Windows" / "System32" / "taskkill.exe"
        taskkill_exe.parent.mkdir(parents=True, exist_ok=True)
        taskkill_exe.write_bytes(b"MZ")

        converter = DocxConverterInfo(
            available=True,
            engine="ms_word",
            executable_path=str(ps_exe),
        )
        run_calls: list[tuple[list[str], dict[str, Any]]] = []

        def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
            run_calls.append((list(cmd), dict(kwargs)))
            return subprocess.CompletedProcess(cmd, 0)

        def _wait_timeout(timeout: float | None, proc: _FakePopen) -> Any:
            return subprocess.TimeoutExpired(cmd="powershell.exe", timeout=timeout or 0.0)

        fake_popen = _FakePopen(pid=31337, wait_side_effect=_wait_timeout)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        monkeypatch.setattr(subprocess, "run", _fake_run)

        ticks = iter([50.0, 50.0, 55.0])
        monkeypatch.setattr(dc.time, "monotonic", lambda: next(ticks))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            timeout_seconds=2.0,
            converter=converter,
            platform="win32",
        )

        assert result.success is False
        assert result.error_code == "DOCX_CONVERSION_TIMEOUT"
        assert len(run_calls) == 1
        tk_cmd, tk_kwargs = run_calls[0]
        assert tk_cmd == [str(taskkill_exe), "/F", "/T", "/PID", "31337"]
        assert Path(tk_cmd[0]).is_absolute()
        assert tk_cmd[0] != "taskkill"
        assert tk_kwargs["shell"] is False
        assert tk_kwargs["check"] is False
        assert tk_kwargs["stdin"] is subprocess.DEVNULL
        assert tk_kwargs["stdout"] is subprocess.DEVNULL
        assert tk_kwargs["stderr"] is subprocess.DEVNULL
        assert tk_kwargs["timeout"] == dc._TASKKILL_TIMEOUT_SECONDS
        assert tk_kwargs["creationflags"] & dc._WINDOWS_CREATE_NO_WINDOW
        assert fake_popen.killed is True

    def test_windows_terminate_ignores_taskkill_error_and_never_uses_cwd_taskkill(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Case 1: taskkill.exe in CWD must NEVER be executed when SystemRoot has no taskkill.exe.
        cwd_dir = tmp_path / "cwd_with_fake_taskkill"
        cwd_dir.mkdir()
        (cwd_dir / "taskkill.exe").write_bytes(b"MZ")
        monkeypatch.chdir(cwd_dir)
        monkeypatch.setenv("SystemRoot", str(tmp_path / "MissingSystemRoot"))
        monkeypatch.delenv("WINDIR", raising=False)

        run_called = False

        def _forbid_run(*args: Any, **kwargs: Any) -> Any:
            nonlocal run_called
            run_called = True
            raise AssertionError("Must never execute CWD or bare taskkill")

        monkeypatch.setattr(subprocess, "run", _forbid_run)
        proc_no_tk = _FakePopen(pid=4444)
        dc._terminate_process_tree(proc_no_tk, target_platform="win32")
        assert run_called is False
        assert proc_no_tk.killed is True

        # Case 2: trusted taskkill.exe times out -> error ignored and proc.kill() still runs.
        _setup_fake_windows_powershell(monkeypatch, tmp_path)
        taskkill_exe = tmp_path / "Windows" / "System32" / "taskkill.exe"
        taskkill_exe.write_bytes(b"MZ")

        def _timeout_run(cmd: list[str], **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5.0)

        monkeypatch.setattr(subprocess, "run", _timeout_run)
        proc_tk_err = _FakePopen(pid=5555)
        dc._terminate_process_tree(proc_tk_err, target_platform="win32")
        assert proc_tk_err.killed is True

    def test_pre_set_cancel_event_skips_spawning_subprocess(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )

        def _forbid_popen(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Popen must not be called when already cancelled")

        monkeypatch.setattr(subprocess, "Popen", _forbid_popen)
        cancel_event = threading.Event()
        cancel_event.set()

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            cancel_event=cancel_event,
            converter=converter,
            platform="darwin",
        )
        assert result.success is False
        assert result.error_code == "DOCX_CONVERSION_CANCELLED"
        assert result.warning

    def test_mid_flight_cancel_event_kills_process_group_and_cleans_temp_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        cancel_event = threading.Event()
        tmp_dirs: list[Path] = []
        killpg_calls: list[tuple[int, int]] = []

        def _fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append((pgid, sig))
            fake_popen.returncode = -9

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            tmp_dirs.append(Path(cmd[-1]).parent)

        def _wait_then_cancel(timeout: float | None, proc: _FakePopen) -> Any:
            cancel_event.set()
            return subprocess.TimeoutExpired(cmd="soffice", timeout=timeout or 0.0)

        fake_popen = _FakePopen(pid=61234, on_start=_on_start, wait_side_effect=_wait_then_cancel)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        sigkill = _patch_posix_killpg(monkeypatch, _fake_killpg)

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            timeout_seconds=10.0,
            cancel_event=cancel_event,
            converter=converter,
            platform="darwin",
        )
        assert result.success is False
        assert result.error_code == "DOCX_CONVERSION_CANCELLED"
        assert killpg_calls == [(61234, sigkill)]
        assert len(tmp_dirs) == 1
        assert not tmp_dirs[0].exists()


# ---------------------------------------------------------------------------
# 5. Invalid PDF Output, Error Handling & Security Preflight Tests
# ---------------------------------------------------------------------------


class TestOutputValidationAndErrorFallback:
    @pytest.mark.parametrize(
        "output_payload",
        [
            None,  # Output file missing
            b"",  # Empty 0-byte output file
            b"<html>LibreOffice crashed</html>",  # Invalid magic header (not %PDF-)
            b"%PDF-1.4\n" + (b"A" * 2048),  # Exceeds max_output_bytes=1024
        ],
        ids=["missing", "empty", "invalid_magic", "oversized"],
    )
    def test_invalid_pdf_output_returns_graceful_fallback_and_cleans_temp_dir(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        output_payload: bytes | None,
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        tmp_dirs: list[Path] = []

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            out_dir = Path(cmd[cmd.index("--outdir") + 1])
            tmp_dirs.append(Path(cmd[-1]).parent)
            if output_payload is not None:
                (out_dir / "input.pdf").write_bytes(output_payload)

        monkeypatch.setattr(subprocess, "Popen", _FakePopen(returncode=0, on_start=_on_start))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            max_output_bytes=1024,
            converter=converter,
            platform="darwin",
        )

        assert result.success is False
        assert result.engine == "libreoffice"
        assert result.pdf_bytes is None
        assert result.error_code == "DOCX_CONVERSION_FAILED"
        assert result.warning
        assert len(tmp_dirs) == 1
        assert not tmp_dirs[0].exists()

    def test_symlink_output_pdf_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        secret_pdf = tmp_path / "outside_secret.pdf"
        secret_pdf.write_bytes(VALID_PDF_BYTES)

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            out_dir = Path(cmd[cmd.index("--outdir") + 1])
            (out_dir / "input.pdf").symlink_to(secret_pdf)

        monkeypatch.setattr(subprocess, "Popen", _FakePopen(returncode=0, on_start=_on_start))

        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=converter,
            platform="darwin",
        )
        assert result.success is False
        assert result.pdf_bytes is None
        assert result.error_code == "DOCX_CONVERSION_FAILED"

    def test_nonzero_exit_code_and_oserror_return_graceful_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        tmp_dirs: list[Path] = []

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            tmp_dirs.append(Path(cmd[-1]).parent)
            kwargs["stderr"].write(b"Error: failed to convert document")

        monkeypatch.setattr(subprocess, "Popen", _FakePopen(returncode=1, on_start=_on_start))

        result_exit = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=converter,
            platform="darwin",
        )
        assert result_exit.success is False
        assert result_exit.error_code == "DOCX_CONVERSION_FAILED"
        assert "mã thoát 1" in (result_exit.warning or "")
        assert not tmp_dirs[0].exists()

        def _raise_oserror(*args: Any, **kwargs: Any) -> Any:
            raise FileNotFoundError("soffice removed")

        monkeypatch.setattr(subprocess, "Popen", _raise_oserror)
        result_oserr = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=converter,
            platform="darwin",
        )
        assert result_oserr.success is False
        assert result_oserr.error_code == "DOCX_CONVERSION_FAILED"

    def test_unavailable_converter_returns_fallback_result(self) -> None:
        result = convert_docx_to_pdf(
            _make_minimal_docx(),
            converter=DocxConverterInfo(available=False, engine=None, executable_path=None),
        )
        assert result.success is False
        assert result.engine is None
        assert result.pdf_bytes is None
        assert result.error_code == "DOCX_CONVERTER_UNAVAILABLE"
        assert result.warning

    def test_explicit_relative_or_cwd_converter_path_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cwd_dir = tmp_path / "cwd_attack"
        cwd_dir.mkdir()
        cwd_soffice = _make_executable(cwd_dir / "soffice")
        monkeypatch.chdir(cwd_dir)

        def _forbid_popen(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Untrusted executable path must never be spawned")

        monkeypatch.setattr(subprocess, "Popen", _forbid_popen)

        for bad_path in ("soffice", "./soffice", str(cwd_soffice)):
            res = convert_docx_to_pdf(
                _make_minimal_docx(),
                converter=DocxConverterInfo(
                    available=True,
                    engine="libreoffice",
                    executable_path=bad_path,
                ),
                platform="darwin",
            )
            assert res.success is False
            assert res.error_code == "DOCX_CONVERSION_FAILED"

    def test_preflight_blocks_macro_and_xxe_docx_before_spawning_converter(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )

        def _forbid_popen(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Malicious DOCX must be rejected before spawning converter")

        monkeypatch.setattr(subprocess, "Popen", _forbid_popen)

        macro_docx = _make_minimal_docx(extra_entries={"word/vbaProject.bin": b"VBA"})
        with pytest.raises(PdfSecurityError) as exc_macro:
            convert_docx_to_pdf(macro_docx, converter=converter)
        assert exc_macro.value.error_code == "MACRO_ENABLED_DOCX"

        xxe_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
        )
        xxe_docx = _make_minimal_docx(document_xml=xxe_xml)
        with pytest.raises(PdfSecurityError) as exc_xxe:
            convert_docx_to_pdf(xxe_docx, converter=converter)
        assert exc_xxe.value.error_code == "CORRUPT_DOCX"

    def test_unexpected_exception_still_kills_process_and_cleans_temp_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        soffice_exe = _make_executable(tmp_path / "bin" / "soffice")
        converter = DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=str(soffice_exe),
        )
        tmp_dirs: list[Path] = []
        killpg_calls: list[tuple[int, int]] = []

        def _fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append((pgid, sig))
            fake_popen.returncode = -9

        def _on_start(cmd: list[str], kwargs: dict[str, Any], proc: _FakePopen) -> None:
            tmp_dirs.append(Path(cmd[-1]).parent)

        def _wait_boom(timeout: float | None, proc: _FakePopen) -> Any:
            return RuntimeError("unexpected interruption")

        fake_popen = _FakePopen(pid=91234, on_start=_on_start, wait_side_effect=_wait_boom)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        sigkill = _patch_posix_killpg(monkeypatch, _fake_killpg)

        with pytest.raises(RuntimeError, match="unexpected interruption"):
            convert_docx_to_pdf(
                _make_minimal_docx(),
                converter=converter,
                platform="darwin",
            )

        assert killpg_calls == [(91234, sigkill)]
        assert len(tmp_dirs) == 1
        assert not tmp_dirs[0].exists()

    @pytest.mark.parametrize("bad_timeout", [0, -1, float("nan"), float("inf"), True])
    def test_invalid_timeout_raises_value_error(self, bad_timeout: Any) -> None:
        with pytest.raises(ValueError, match="timeout_seconds"):
            convert_docx_to_pdf(_make_minimal_docx(), timeout_seconds=bad_timeout)

    def test_default_timeout_constant_matches_spec(self) -> None:
        assert DOCX_CONVERT_TIMEOUT_SECONDS == 45
