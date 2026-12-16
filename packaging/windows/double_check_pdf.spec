# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir dual-EXE build specification for Double Check PDF (Windows x64).

Builds two PE entrypoints inside a single shared ``dist/DoubleCheckPDF/`` directory:
  1. ``DoubleCheckPDF.exe`` (GUI subsystem, ``console=False``) -> ``pdf_checker.launcher:main``
  2. ``pdfcheck.exe``       (Console CLI,   ``console=True``)  -> ``pdf_checker.cli:main``

Both executables share ``_internal/`` (zero duplicated wheels) and side-by-side
bundled ``tesseract/`` (copied by ``packaging/windows/build_windows.ps1``).
``upx=False`` avoids UPX packer heuristics in Windows Defender.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

from PyInstaller.utils.hooks import collect_all, collect_submodules

SPEC_DIR: Path = Path(SPECPATH).resolve()  # noqa: F821
REPO_ROOT: Path = SPEC_DIR.parent.parent
SRC_DIR: Path = REPO_ROOT / "src"

ENTRY_GUI_SCRIPT: Path = SPEC_DIR / "entry_gui.py"
ENTRY_CLI_SCRIPT: Path = SPEC_DIR / "entry_cli.py"
VERSION_INFO_PATH: Path = SPEC_DIR / "version_info.txt"
STATIC_SRC_DIR: Path = SRC_DIR / "pdf_checker" / "static"


def _resolve_icon_path() -> Path:
    """Resolve Windows .ico asset, honoring explicit override or standard build locations."""
    env_override = os.environ.get("DOUBLE_CHECK_PDF_ICON", "").strip()
    candidates: list[Path] = []
    if env_override:
        candidates.append(Path(env_override).expanduser().resolve())
    candidates.extend(
        [
            REPO_ROOT / "build" / "windows" / "double_check_pdf.ico",
            SPEC_DIR / "app.ico",
            REPO_ROOT / "build" / "windows" / "app.ico",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _dedupe_strings(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _merge_toc_entries(
    primary: Iterable[tuple[str, ...]],
    secondary: Iterable[tuple[str, ...]],
) -> list[tuple[str, ...]]:
    """Merge PyInstaller 6.x binary/data lists without duplicate destination entries."""
    merged: list[tuple[str, ...]] = []
    seen_dests: set[str] = set()
    for entry in (*primary, *secondary):
        dest_key = entry[0].replace("\\", "/").lower()
        if dest_key in seen_dests:
            continue
        seen_dests.add(dest_key)
        merged.append(entry)
    return merged


ICON_PATH: Path = _resolve_icon_path()

# Collect PyMuPDF native extensions, data files, and hidden submodules.
pymupdf_datas, pymupdf_binaries, pymupdf_hiddenimports = collect_all("pymupdf")

STATIC_DATAS: list[tuple[str, str]] = [
    (str(STATIC_SRC_DIR), "pdf_checker/static"),
]
COMMON_DATAS: list[tuple[str, str]] = [
    *STATIC_DATAS,
    *pymupdf_datas,
]
COMMON_BINARIES: list[tuple[str, str]] = [
    *pymupdf_binaries,
]

EXPLICIT_HIDDEN_IMPORTS: list[str] = [
    # Application modules
    "pdf_checker",
    "pdf_checker.api",
    "pdf_checker.cli",
    "pdf_checker.diff_engine",
    "pdf_checker.docx_converter",
    "pdf_checker.docx_extractor",
    "pdf_checker.extractor",
    "pdf_checker.hidden_text",
    "pdf_checker.launcher",
    "pdf_checker.models",
    "pdf_checker.reporter",
    "pdf_checker.risk_analyzer",
    "pdf_checker.security",
    "pdf_checker.service",
    "pdf_checker.visual_diff",
    # Web / ASGI server dynamic imports
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "fastapi",
    "starlette",
    "pydantic",
    "pydantic_core",
    "multipart",
    "python_multipart",
    # PDF / OCR / Imaging / Desktop UI
    "pymupdf",
    "fitz",
    "pytesseract",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL._tkinter_finder",
    "tkinter",
    "tkinter.ttk",
]

COLLECTED_SUBMODULES: list[str] = [
    *collect_submodules("pdf_checker"),
    *collect_submodules("uvicorn"),
    *collect_submodules("fastapi"),
    *collect_submodules("starlette"),
    *collect_submodules("pydantic"),
    *collect_submodules("pydantic_core"),
    *collect_submodules("python_multipart"),
    *collect_submodules("multipart"),
    *collect_submodules("pytesseract"),
    *collect_submodules("PIL"),
    *pymupdf_hiddenimports,
]

COMMON_HIDDEN_IMPORTS: list[str] = _dedupe_strings(
    [*EXPLICIT_HIDDEN_IMPORTS, *COLLECTED_SUBMODULES]
)

COMMON_EXCLUDES: list[str] = [
    "pytest",
    "_pytest",
    "httpx",
    "pip",
    "wheel",
]

COMMON_PATHEX: list[str] = [
    str(SRC_DIR),
    str(SPEC_DIR),
]

a_gui = Analysis(  # noqa: F821
    [str(ENTRY_GUI_SCRIPT)],
    pathex=COMMON_PATHEX,
    binaries=list(COMMON_BINARIES),
    datas=list(COMMON_DATAS),
    hiddenimports=list(COMMON_HIDDEN_IMPORTS),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=list(COMMON_EXCLUDES),
    noarchive=False,
    optimize=0,
)

a_cli = Analysis(  # noqa: F821
    [str(ENTRY_CLI_SCRIPT)],
    pathex=COMMON_PATHEX,
    binaries=list(COMMON_BINARIES),
    datas=list(COMMON_DATAS),
    hiddenimports=list(COMMON_HIDDEN_IMPORTS),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=list(COMMON_EXCLUDES),
    noarchive=False,
    optimize=0,
)

pyz_gui = PYZ(a_gui.pure)  # noqa: F821
pyz_cli = PYZ(a_cli.pure)  # noqa: F821

exe_gui = EXE(  # noqa: F821
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="DoubleCheckPDF",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_PATH),
    version=str(VERSION_INFO_PATH),
)

exe_cli = EXE(  # noqa: F821
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="pdfcheck",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_PATH),
    version=str(VERSION_INFO_PATH),
)

shared_binaries = _merge_toc_entries(a_gui.binaries, a_cli.binaries)
shared_datas = _merge_toc_entries(a_gui.datas, a_cli.datas)

coll = COLLECT(  # noqa: F821
    exe_gui,
    exe_cli,
    shared_binaries,
    shared_datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DoubleCheckPDF",
)
