"""Tier-1 DOCX-to-PDF conversion via isolated MS Word COM (Windows) or LibreOffice.

This module MUST be invoked outside ``PdfWorker`` so Microsoft Word and LibreOffice
are not constrained by ``limit_pdf_worker_memory()`` (1 GiB ``RLIMIT_AS`` / Job Object).
"""

from __future__ import annotations

import ctypes
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Any

from pdf_checker.models import DocxConverterEngine
from pdf_checker.security import (
    DEFAULT_DOCX_FILENAME,
    MAX_FILE_SIZE_BYTES,
    UPLOAD_CHUNK_SIZE,
    PdfSecurityError,
    open_docx_zip_safely,
    validate_docx_bytes,
    validate_pdf_bytes,
)

logger = logging.getLogger(__name__)

DOCX_CONVERT_TIMEOUT_SECONDS: int = 45
_CANCEL_POLL_INTERVAL_SECONDS: float = 0.1
_REAP_TIMEOUT_SECONDS: float = 5.0
_TASKKILL_TIMEOUT_SECONDS: float = 5.0
_MAX_STDERR_LOG_BYTES: int = 4096
_WINDOWS_CREATE_NO_WINDOW: int = 0x08000000

_JOB_OBJECT_LIMIT_PROCESS_MEMORY: int = 0x00000100
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: int = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: int = 9
_PROCESS_SET_QUOTA: int = 0x0100
_PROCESS_TERMINATE: int = 0x0001

_ENV_DOCX_IN: str = "PDFCHECK_DOCX_IN"
_ENV_DOCX_OUT: str = "PDFCHECK_DOCX_OUT"

_WINREG_APP_PATHS_WORD: str = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\WINWORD.EXE"
_WINREG_WORD_CLSID: str = r"Word.Application\CLSID"

# Static PowerShell STA script for headless MS Word COM conversion.
# NEVER interpolate user-supplied filenames or paths into this script.
_MS_WORD_POWERSHELL_SCRIPT: str = (
    "$ErrorActionPreference = 'Stop'\n"
    "$inPath = $env:PDFCHECK_DOCX_IN\n"
    "$outPath = $env:PDFCHECK_DOCX_OUT\n"
    "if ([string]::IsNullOrWhiteSpace($inPath) -or [string]::IsNullOrWhiteSpace($outPath)) {\n"
    "    throw 'Missing PDFCHECK_DOCX_IN or PDFCHECK_DOCX_OUT environment variable.'\n"
    "}\n"
    "$word = $null\n"
    "$doc = $null\n"
    "try {\n"
    "    $word = New-Object -ComObject Word.Application\n"
    "    $word.Visible = $false\n"
    "    $word.DisplayAlerts = 0\n"
    "    $word.AutomationSecurity = 3\n"
    "    $ConfirmConversions = $false\n"
    "    $ReadOnly = $true\n"
    "    $AddToRecentFiles = $false\n"
    "    $doc = $word.Documents.Open(\n"
    "        $inPath,\n"
    "        $ConfirmConversions,\n"
    "        $ReadOnly,\n"
    "        $AddToRecentFiles,\n"
    "        '',\n"
    "        '',\n"
    "        $false,\n"
    "        '',\n"
    "        '',\n"
    "        0,\n"
    "        [Type]::Missing,\n"
    "        $false,\n"
    "        $false,\n"
    "        [Type]::Missing,\n"
    "        $true\n"
    "    )\n"
    "    $doc.ExportAsFixedFormat($outPath, 17)\n"
    "} finally {\n"
    "    if ($null -ne $doc) {\n"
    "        try { $doc.Close(0) } catch {}\n"
    "        try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($doc) } catch {}\n"
    "    }\n"
    "    if ($null -ne $word) {\n"
    "        try {\n"
    "            if ($word.Documents.Count -eq 0) {\n"
    "                $word.Quit(0)\n"
    "            }\n"
    "        } catch {}\n"
    "        try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($word) } catch {}\n"
    "    }\n"
    "    [GC]::Collect()\n"
    "    [GC]::WaitForPendingFinalizers()\n"
    "}\n"
)


@dataclass(frozen=True, slots=True)
class DocxConverterInfo:
    """Result of non-blocking local DOCX converter capability detection."""

    available: bool
    engine: DocxConverterEngine | None
    executable_path: str | None


@dataclass(frozen=True, slots=True)
class DocxConversionResult:
    """Outcome of Tier-1 DOCX-to-PDF conversion, supporting graceful fallback to Tier 2."""

    success: bool
    engine: DocxConverterEngine | None
    pdf_bytes: bytes | None = None
    warning: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _SubprocessOutcome:
    returncode: int | None
    timed_out: bool = False
    cancelled: bool = False


def _is_absolute_path(raw: str, target_platform: str) -> bool:
    """Return True only for non-empty absolute paths without control characters."""
    if not raw or not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not cleaned or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return False
    if target_platform == "win32":
        return Path(cleaned).is_absolute() or PureWindowsPath(cleaned).is_absolute()
    return Path(cleaned).is_absolute()


def _safe_resolved_cwd() -> Path | None:
    try:
        return Path.cwd().resolve()
    except OSError:
        return None


def _is_same_dir_as_cwd(candidate_dir: Path, resolved_cwd: Path | None) -> bool:
    if resolved_cwd is None:
        return False
    try:
        return candidate_dir.resolve() == resolved_cwd
    except OSError:
        return False


def _is_usable_executable(candidate: Path, target_platform: str) -> bool:
    """Return True if candidate is an existing regular file executable on target_platform."""
    try:
        if not candidate.is_file():
            return False
    except OSError:
        return False
    if target_platform != "win32":
        return os.access(candidate, os.X_OK)
    return True


def _is_trusted_executable_path(executable_path: str | None, target_platform: str) -> bool:
    """Validate that an executable path is absolute, clean, and does not live in CWD."""
    if not executable_path or not _is_absolute_path(executable_path, target_platform):
        return False
    candidate = Path(executable_path)
    if target_platform == "win32" and os.name != "nt" and not candidate.is_absolute():
        # Mocked Windows drive path (e.g. C:\Windows\...) on a POSIX test host.
        return PureWindowsPath(executable_path).is_absolute()
    resolved_cwd = _safe_resolved_cwd()
    if resolved_cwd is not None:
        try:
            if candidate.parent.resolve() == resolved_cwd:
                return False
        except OSError:
            pass
    return True


def _split_env_path(raw_path: str, target_platform: str) -> list[str]:
    """Split PATH entries safely even when testing win32 logic on POSIX hosts."""
    if not raw_path:
        return []
    if target_platform == "win32":
        if os.name == "nt":
            return raw_path.split(os.pathsep)
        if ";" in raw_path:
            return raw_path.split(";")
        stripped = raw_path.strip().strip('"')
        if PureWindowsPath(stripped).drive:
            return [stripped]
        return raw_path.split(os.pathsep)
    return raw_path.split(os.pathsep)


def _search_trusted_path_dirs(
    executable_names: Sequence[str],
    *,
    target_platform: str,
) -> str | None:
    """Resolve an executable strictly from absolute PATH directories, never CWD or relative entries."""
    raw_path = os.environ.get("PATH", "")
    if not raw_path:
        return None

    resolved_cwd = _safe_resolved_cwd()
    seen: set[str] = set()

    for raw_entry in _split_env_path(raw_path, target_platform):
        entry = raw_entry.strip().strip('"')
        if not entry or entry in {".", ".."}:
            continue
        if not _is_absolute_path(entry, target_platform):
            continue

        entry_path = Path(entry)
        if _is_same_dir_as_cwd(entry_path, resolved_cwd):
            continue

        norm_entry = os.path.normcase(str(entry_path))
        if norm_entry in seen:
            continue
        seen.add(norm_entry)

        for name in executable_names:
            candidate = entry_path / name
            if _is_usable_executable(candidate, target_platform):
                return str(candidate)

    return None


def _resolve_windows_system_root() -> Path | None:
    """Resolve an absolute %SystemRoot% / %WINDIR% directory on Windows."""
    raw_root = (
        os.environ.get("SystemRoot", "").strip()
        or os.environ.get("WINDIR", "").strip()
        or (r"C:\Windows" if os.name == "nt" else "")
    )
    cleaned_root = raw_root.strip('"')
    if not _is_absolute_path(cleaned_root, "win32"):
        return None
    return Path(cleaned_root)


def _resolve_windows_powershell_path() -> str | None:
    """Locate Windows PowerShell strictly under %SystemRoot%\\System32\\WindowsPowerShell\\v1.0."""
    system_root = _resolve_windows_system_root()
    if system_root is None:
        return None

    ps_path = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if _is_usable_executable(ps_path, "win32"):
        return str(ps_path)
    return None


def _resolve_windows_taskkill_path() -> str | None:
    """Locate Windows taskkill.exe strictly under %SystemRoot%\\System32\\taskkill.exe."""
    system_root = _resolve_windows_system_root()
    if system_root is None:
        return None

    taskkill_path = system_root / "System32" / "taskkill.exe"
    if _is_usable_executable(taskkill_path, "win32"):
        return str(taskkill_path)
    return None


def _load_winreg() -> Any | None:
    """Import Windows winreg module lazily so POSIX platforms never fail at import time."""
    try:
        import winreg
    except ImportError:
        return None
    return winreg


def _is_ms_word_registered(winreg_mod: Any | None = None) -> bool:
    """Check Windows Registry non-blockingly for an installed Microsoft Word registration."""
    reg = _load_winreg() if winreg_mod is None else winreg_mod
    if reg is None:
        return False

    key_read = getattr(reg, "KEY_READ", 0x20019)

    # 1. Check App Paths\WINWORD.EXE under HKLM.
    hklm = getattr(reg, "HKEY_LOCAL_MACHINE", None)
    if hklm is not None:
        try:
            with reg.OpenKey(hklm, _WINREG_APP_PATHS_WORD, 0, key_read) as key:
                raw_val, _ = reg.QueryValueEx(key, "")
            if isinstance(raw_val, str):
                cleaned = raw_val.strip().strip('"')
                if _is_absolute_path(cleaned, "win32") and _is_usable_executable(Path(cleaned), "win32"):
                    return True
        except OSError:
            pass

    # 2. Fallback: Check COM ProgID CLSID under HKCR\Word.Application\CLSID.
    hkcr = getattr(reg, "HKEY_CLASSES_ROOT", None)
    if hkcr is not None:
        try:
            with reg.OpenKey(hkcr, _WINREG_WORD_CLSID, 0, key_read) as key:
                raw_clsid, _ = reg.QueryValueEx(key, "")
            if isinstance(raw_clsid, str) and raw_clsid.strip():
                return True
        except OSError:
            pass

    return False


def _resolve_windows_program_files_dirs(
    program_files_dirs: Sequence[Path] | None = None,
) -> list[Path]:
    """Return deduplicated absolute Program Files directories for LibreOffice lookup."""
    if program_files_dirs is not None:
        return [
            Path(directory)
            for directory in program_files_dirs
            if _is_absolute_path(str(directory), "win32")
        ]

    roots: list[Path] = []
    seen: set[str] = set()

    def _add(raw_value: str) -> None:
        cleaned = raw_value.strip().strip('"')
        if not _is_absolute_path(cleaned, "win32"):
            return
        norm = os.path.normcase(cleaned)
        if norm not in seen:
            seen.add(norm)
            roots.append(Path(cleaned))

    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        value = os.environ.get(env_key, "")
        if value:
            _add(value)

    if os.name == "nt":
        _add(r"C:\Program Files")
        _add(r"C:\Program Files (x86)")

    return roots


def _detect_libreoffice_path(
    *,
    target_platform: str,
    program_files_dirs: Sequence[Path] | None = None,
    fixed_candidates: Sequence[Path] | None = None,
) -> str | None:
    """Locate a trusted LibreOffice soffice binary from fixed install paths or absolute PATH."""
    candidates: list[Path] = []

    if fixed_candidates is not None:
        candidates.extend(
            Path(item) for item in fixed_candidates if _is_absolute_path(str(item), target_platform)
        )
    elif target_platform == "win32":
        for pf_root in _resolve_windows_program_files_dirs(program_files_dirs):
            candidates.append(pf_root / "LibreOffice" / "program" / "soffice.exe")
    elif target_platform == "darwin":
        candidates.append(Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"))
        try:
            home_dir = Path.home()
            if home_dir.is_absolute():
                candidates.append(home_dir / "Applications/LibreOffice.app/Contents/MacOS/soffice")
        except RuntimeError:
            pass
        candidates.append(Path("/opt/homebrew/bin/soffice"))
        candidates.append(Path("/usr/local/bin/soffice"))
    else:
        candidates.extend(
            [
                Path("/usr/bin/soffice"),
                Path("/usr/local/bin/soffice"),
                Path("/usr/bin/libreoffice"),
                Path("/snap/bin/libreoffice"),
            ]
        )

    for candidate in candidates:
        if _is_usable_executable(candidate, target_platform):
            return str(candidate)

    if target_platform == "win32":
        path_names: tuple[str, ...] = ("soffice.exe",)
    elif target_platform == "darwin":
        path_names = ("soffice",)
    else:
        path_names = ("soffice", "libreoffice")

    return _search_trusted_path_dirs(path_names, target_platform=target_platform)


def detect_docx_converter(
    *,
    platform: str | None = None,
    winreg_mod: Any | None = None,
    program_files_dirs: Sequence[Path] | None = None,
    fixed_candidates: Sequence[Path] | None = None,
) -> DocxConverterInfo:
    """Detect an installed local DOCX-to-PDF converter non-blockingly (never searches CWD).

    - On Windows (``win32``): prefers Microsoft Word COM (detected via Windows Registry
      plus trusted ``powershell.exe``), falling back to LibreOffice ``soffice.exe``.
    - On macOS (``darwin``) and Linux: checks trusted LibreOffice installation paths and
      absolute ``PATH`` directories only.
    """
    target_platform = sys.platform if platform is None else platform

    if target_platform == "win32":
        powershell_exe = _resolve_windows_powershell_path()
        if powershell_exe and _is_ms_word_registered(winreg_mod=winreg_mod):
            return DocxConverterInfo(
                available=True,
                engine="ms_word",
                executable_path=powershell_exe,
            )

    soffice_exe = _detect_libreoffice_path(
        target_platform=target_platform,
        program_files_dirs=program_files_dirs,
        fixed_candidates=fixed_candidates,
    )
    if soffice_exe:
        return DocxConverterInfo(
            available=True,
            engine="libreoffice",
            executable_path=soffice_exe,
        )

    return DocxConverterInfo(available=False, engine=None, executable_path=None)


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


@dataclass(slots=True)
class _WindowsJobObject:
    """Owns a Win32 Job Object handle configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    kernel32: Any
    handle: int

    def close(self) -> None:
        if self.handle:
            handle = self.handle
            self.handle = 0
            try:
                self.kernel32.CloseHandle(handle)
            except Exception:
                pass


def _load_win32_kernel32() -> Any | None:
    """Load Win32 kernel32 DLL with Job Object prototypes, or return None on non-Windows."""
    windll_ctor = getattr(ctypes, "WinDLL", None)
    if windll_ctor is None:
        return None
    kernel32 = windll_ctor("kernel32", use_last_error=True)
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
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int32
    return kernel32


def _attach_windows_kill_on_close_job(
    proc: subprocess.Popen[Any],
    *,
    kernel32: Any | None = None,
) -> _WindowsJobObject | None:
    """Attach a Windows subprocess to a kill-on-close Job Object without any memory limit."""
    dll = _load_win32_kernel32() if kernel32 is None else kernel32
    if dll is None:
        return None

    job_handle: int = 0
    opened_proc_handle: int = 0
    try:
        raw_job = dll.CreateJobObjectW(None, None)
        if not raw_job:
            return None
        job_handle = int(raw_job)

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # Only set KILL_ON_JOB_CLOSE; NEVER set JOB_OBJECT_LIMIT_PROCESS_MEMORY so
        # Word/LibreOffice are not constrained by an address-space cap.
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not dll.SetInformationJobObject(
            job_handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            return None

        raw_proc_handle = getattr(proc, "_handle", None)
        if (
            isinstance(raw_proc_handle, int)
            and not isinstance(raw_proc_handle, bool)
            and raw_proc_handle > 0
        ):
            proc_handle = raw_proc_handle
        else:
            pid = getattr(proc, "pid", None)
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return None
            raw_opened = dll.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, pid)
            if not raw_opened:
                return None
            opened_proc_handle = int(raw_opened)
            proc_handle = opened_proc_handle

        if not dll.AssignProcessToJobObject(job_handle, proc_handle):
            return None

        assigned_job = _WindowsJobObject(kernel32=dll, handle=job_handle)
        job_handle = 0
        return assigned_job
    except Exception:
        logger.debug("Could not attach Windows kill-on-close Job Object", exc_info=True)
        return None
    finally:
        if opened_proc_handle:
            try:
                dll.CloseHandle(opened_proc_handle)
            except Exception:
                pass
        if job_handle:
            try:
                dll.CloseHandle(job_handle)
            except Exception:
                pass


def _terminate_windows_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Force-terminate a Windows converter process tree via trusted taskkill.exe + proc.kill()."""
    pid = getattr(proc, "pid", None)
    taskkill_exe = _resolve_windows_taskkill_path()
    if taskkill_exe and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        try:
            subprocess.run(
                [taskkill_exe, "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                shell=False,
                timeout=_TASKKILL_TIMEOUT_SECONDS,
                creationflags=int(
                    getattr(subprocess, "CREATE_NO_WINDOW", _WINDOWS_CREATE_NO_WINDOW)
                ),
            )
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        still_running = proc.poll() is None
    except OSError:
        still_running = True

    if still_running:
        try:
            proc.kill()
        except OSError:
            pass


def _terminate_process_tree(proc: subprocess.Popen[Any], *, target_platform: str) -> None:
    """Force-terminate a converter process and its entire child process tree."""
    try:
        already_exited = proc.poll() is not None
    except OSError:
        already_exited = False

    if not already_exited:
        if target_platform == "win32":
            _terminate_windows_process_tree(proc)
        elif hasattr(os, "killpg") and hasattr(signal, "SIGKILL"):
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            try:
                proc.kill()
            except OSError:
                pass

    try:
        proc.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _run_subprocess_with_limits(
    cmd: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path,
    stderr_path: Path,
    timeout_seconds: float,
    cancel_event: threading.Event | None,
    target_platform: str,
) -> _SubprocessOutcome:
    """Spawn a converter subprocess with isolation, timeout, and cancellation enforcement."""
    if cancel_event is not None and cancel_event.is_set():
        return _SubprocessOutcome(returncode=None, timed_out=False, cancelled=True)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "env": env,
        "cwd": str(cwd),
        "shell": False,
    }
    if target_platform == "win32":
        popen_kwargs["creationflags"] = int(
            getattr(subprocess, "CREATE_NO_WINDOW", _WINDOWS_CREATE_NO_WINDOW)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with stderr_path.open("wb") as stderr_fh:
        popen_kwargs["stderr"] = stderr_fh
        proc = subprocess.Popen(list(cmd), **popen_kwargs)
        win_job: _WindowsJobObject | None = None
        try:
            if target_platform == "win32":
                win_job = _attach_windows_kill_on_close_job(proc)

            deadline = time.monotonic() + timeout_seconds
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_tree(proc, target_platform=target_platform)
                    return _SubprocessOutcome(returncode=None, timed_out=False, cancelled=True)

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _terminate_process_tree(proc, target_platform=target_platform)
                    return _SubprocessOutcome(returncode=None, timed_out=True, cancelled=False)

                wait_slice = (
                    min(_CANCEL_POLL_INTERVAL_SECONDS, remaining)
                    if cancel_event is not None
                    else remaining
                )
                try:
                    returncode = proc.wait(timeout=wait_slice)
                    return _SubprocessOutcome(returncode=returncode, timed_out=False, cancelled=False)
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            _terminate_process_tree(proc, target_platform=target_platform)
            raise
        finally:
            if win_job is not None:
                win_job.close()


def _read_stderr_snippet(stderr_path: Path) -> str:
    """Read a bounded diagnostic snippet from converter stderr for debug logging."""
    try:
        with stderr_path.open("rb") as fh:
            raw = fh.read(_MAX_STDERR_LOG_BYTES)
        return raw.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_file_limited(path: Path, max_bytes: int) -> bytes:
    """Read a local file in bounded 64 KiB chunks up to ``max_bytes``."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise PdfSecurityError(
            "Converted PDF exceeds maximum allowed size.",
            error_code="FILE_TOO_LARGE",
            status_code=413,
        )

    if not path.exists():
        raise PdfSecurityError(
            "Converted PDF file was not created.",
            error_code="DOCX_CONVERSION_FAILED",
            status_code=500,
        )
    if path.is_symlink() or not path.is_file():
        raise PdfSecurityError(
            "Converted PDF path is not a regular file.",
            error_code="DOCX_CONVERSION_FAILED",
            status_code=500,
        )

    buffer = bytearray()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            if len(buffer) + len(chunk) > max_bytes:
                raise PdfSecurityError(
                    f"Converted PDF exceeds maximum allowed size of {max_bytes} bytes.",
                    error_code="FILE_TOO_LARGE",
                    status_code=413,
                )
            buffer.extend(chunk)

    if len(buffer) == 0:
        raise PdfSecurityError(
            "Converted PDF file is empty.",
            error_code="EMPTY_FILE",
            status_code=400,
        )

    return bytes(buffer)


def _convert_via_ms_word(
    *,
    powershell_exe: str,
    tmp_dir: Path,
    input_path: Path,
    output_path: Path,
    timeout_seconds: float,
    cancel_event: threading.Event | None,
) -> _SubprocessOutcome:
    """Run static PowerShell STA script driving MS Word COM with macros force-disabled."""
    cmd = [
        powershell_exe,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-STA",
        "-Command",
        _MS_WORD_POWERSHELL_SCRIPT,
    ]
    env = os.environ.copy()
    env[_ENV_DOCX_IN] = str(input_path)
    env[_ENV_DOCX_OUT] = str(output_path)

    return _run_subprocess_with_limits(
        cmd,
        env=env,
        cwd=tmp_dir,
        stderr_path=tmp_dir / "ms_word_stderr.log",
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        target_platform="win32",
    )


def _convert_via_libreoffice(
    *,
    soffice_exe: str,
    tmp_dir: Path,
    input_path: Path,
    out_dir: Path,
    timeout_seconds: float,
    cancel_event: threading.Event | None,
    target_platform: str,
) -> _SubprocessOutcome:
    """Run LibreOffice headless with an isolated UserInstallation profile directory."""
    profile_dir = tmp_dir / "lo_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(profile_dir, 0o700)
        os.chmod(out_dir, 0o700)

    cmd = [
        soffice_exe,
        f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
        "--headless",
        "--norestore",
        "--nolockcheck",
        "--nodefault",
        "--nofirststartwizard",
        "--invisible",
        "--convert-to",
        "pdf:writer_pdf_Export",
        "--outdir",
        str(out_dir),
        str(input_path),
    ]
    env = os.environ.copy()
    if target_platform != "win32":
        env["HOME"] = str(tmp_dir)

    return _run_subprocess_with_limits(
        cmd,
        env=env,
        cwd=tmp_dir,
        stderr_path=tmp_dir / "libreoffice_stderr.log",
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        target_platform=target_platform,
    )


def convert_docx_to_pdf(
    docx_bytes: bytes,
    *,
    filename: str = DEFAULT_DOCX_FILENAME,
    timeout_seconds: float = DOCX_CONVERT_TIMEOUT_SECONDS,
    max_input_bytes: int = MAX_FILE_SIZE_BYTES,
    max_output_bytes: int = MAX_FILE_SIZE_BYTES,
    cancel_event: threading.Event | None = None,
    converter: DocxConverterInfo | None = None,
    skip_preflight: bool = False,
    platform: str | None = None,
) -> DocxConversionResult:
    """Convert validated DOCX bytes into PDF bytes using MS Word COM or LibreOffice.

    Security guarantees:
    - Preflights OOXML via ``open_docx_zip_safely`` unless ``skip_preflight=True`` (raises
      ``PdfSecurityError`` immediately for macros/encryption/ZIP bombs/XXE).
    - Never passes user-controlled filenames into paths, CLI args, or PowerShell scripts.
    - Uses fixed ``input.docx`` / ``output.pdf`` inside a ``0700`` temporary directory
      cleaned up unconditionally in ``finally``.
    - Post-validates the generated PDF with ``validate_pdf_bytes``.
    - Returns ``DocxConversionResult(success=False, ...)`` on converter unavailability,
      timeout, cancellation, or invalid PDF output so callers can fall back to Tier 2.
    """
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be a positive finite number.")

    if not skip_preflight:
        with open_docx_zip_safely(docx_bytes, filename=filename, max_bytes=max_input_bytes):
            pass
    else:
        validate_docx_bytes(docx_bytes, filename=filename, max_bytes=max_input_bytes)

    target_platform = sys.platform if platform is None else platform
    info = detect_docx_converter(platform=target_platform) if converter is None else converter

    if not info.available or info.engine is None or not info.executable_path:
        return DocxConversionResult(
            success=False,
            engine=None,
            pdf_bytes=None,
            warning=(
                "Không tìm thấy Microsoft Word hoặc LibreOffice trên máy; "
                "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
            ),
            error_code="DOCX_CONVERTER_UNAVAILABLE",
        )

    exec_platform = "win32" if info.engine == "ms_word" else target_platform
    if not _is_trusted_executable_path(info.executable_path, exec_platform):
        return DocxConversionResult(
            success=False,
            engine=info.engine,
            pdf_bytes=None,
            warning=(
                "Đường dẫn bộ chuyển đổi Word→PDF không hợp lệ hoặc không an toàn; "
                "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
            ),
            error_code="DOCX_CONVERSION_FAILED",
        )

    if cancel_event is not None and cancel_event.is_set():
        return DocxConversionResult(
            success=False,
            engine=info.engine,
            pdf_bytes=None,
            warning=(
                "Quá trình chuyển đổi Word→PDF đã bị huỷ; "
                "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
            ),
            error_code="DOCX_CONVERSION_CANCELLED",
        )

    engine = info.engine
    with TemporaryDirectory(prefix="pdfcheck-convert-", ignore_cleanup_errors=True) as tmp_str:
        tmp_dir = Path(tmp_str)
        if os.name != "nt":
            os.chmod(tmp_dir, 0o700)

        input_path = tmp_dir / "input.docx"
        input_path.write_bytes(bytes(docx_bytes))

        try:
            if engine == "ms_word":
                expected_pdf_path = tmp_dir / "output.pdf"
                stderr_path = tmp_dir / "ms_word_stderr.log"
                outcome = _convert_via_ms_word(
                    powershell_exe=info.executable_path,
                    tmp_dir=tmp_dir,
                    input_path=input_path,
                    output_path=expected_pdf_path,
                    timeout_seconds=float(timeout_seconds),
                    cancel_event=cancel_event,
                )
            elif engine == "libreoffice":
                out_dir = tmp_dir / "out"
                expected_pdf_path = out_dir / "input.pdf"
                stderr_path = tmp_dir / "libreoffice_stderr.log"
                outcome = _convert_via_libreoffice(
                    soffice_exe=info.executable_path,
                    tmp_dir=tmp_dir,
                    input_path=input_path,
                    out_dir=out_dir,
                    timeout_seconds=float(timeout_seconds),
                    cancel_event=cancel_event,
                    target_platform=target_platform,
                )
            else:
                return DocxConversionResult(
                    success=False,
                    engine=None,
                    pdf_bytes=None,
                    warning=(
                        "Bộ chuyển đổi Word→PDF không được hỗ trợ; "
                        "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
                    ),
                    error_code="DOCX_CONVERSION_FAILED",
                )
        except OSError as exc:
            logger.warning("DOCX converter (%s) failed to start: %s", engine, type(exc).__name__)
            return DocxConversionResult(
                success=False,
                engine=engine,
                pdf_bytes=None,
                warning=(
                    f"Không thể khởi chạy bộ chuyển đổi Word→PDF ({engine}); "
                    "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
                ),
                error_code="DOCX_CONVERSION_FAILED",
            )

        if outcome.cancelled:
            return DocxConversionResult(
                success=False,
                engine=engine,
                pdf_bytes=None,
                warning=(
                    f"Quá trình chuyển đổi Word→PDF ({engine}) đã bị huỷ; "
                    "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
                ),
                error_code="DOCX_CONVERSION_CANCELLED",
            )

        if outcome.timed_out:
            logger.warning("DOCX converter (%s) timed out after %.1fs", engine, timeout_seconds)
            return DocxConversionResult(
                success=False,
                engine=engine,
                pdf_bytes=None,
                warning=(
                    f"Chuyển đổi Word→PDF ({engine}) vượt quá thời gian chờ ({int(timeout_seconds)}s); "
                    "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
                ),
                error_code="DOCX_CONVERSION_TIMEOUT",
            )

        if outcome.returncode != 0:
            stderr_snippet = _read_stderr_snippet(stderr_path)
            if stderr_snippet:
                logger.debug("DOCX converter (%s) stderr: %s", engine, stderr_snippet)
            logger.warning("DOCX converter (%s) exited with code %s", engine, outcome.returncode)
            return DocxConversionResult(
                success=False,
                engine=engine,
                pdf_bytes=None,
                warning=(
                    f"Chuyển đổi Word→PDF ({engine}) thất bại (mã thoát {outcome.returncode}); "
                    "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
                ),
                error_code="DOCX_CONVERSION_FAILED",
            )

        try:
            raw_pdf = _read_file_limited(expected_pdf_path, max_bytes=max_output_bytes)
            validated_pdf = validate_pdf_bytes(
                raw_pdf,
                filename="output.pdf",
                max_bytes=max_output_bytes,
            )
        except (PdfSecurityError, OSError) as exc:
            logger.warning("Converted PDF post-validation failed (%s): %s", engine, exc)
            return DocxConversionResult(
                success=False,
                engine=engine,
                pdf_bytes=None,
                warning=(
                    f"Tệp PDF sinh ra từ bộ chuyển đổi ({engine}) không hợp lệ hoặc bị trống; "
                    "hệ thống tự động chuyển sang chế độ đối chiếu văn bản thuần."
                ),
                error_code="DOCX_CONVERSION_FAILED",
            )

        return DocxConversionResult(
            success=True,
            engine=engine,
            pdf_bytes=validated_pdf,
            warning=None,
            error_code=None,
        )


__all__ = [
    "DOCX_CONVERT_TIMEOUT_SECONDS",
    "DocxConversionResult",
    "DocxConverterInfo",
    "convert_docx_to_pdf",
    "detect_docx_converter",
]
