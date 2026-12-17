"""Contract & security tests for Windows PyInstaller spec, version info, and Tesseract bundling."""

from __future__ import annotations

import ast
import json
import re
import sys
import types
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from pdf_checker import __version__ as PACKAGE_VERSION

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
WINDOWS_PACKAGING_DIR: Path = REPO_ROOT / "packaging" / "windows"

VERSION_INFO_PATH: Path = WINDOWS_PACKAGING_DIR / "version_info.txt"
SPEC_PATH: Path = WINDOWS_PACKAGING_DIR / "double_check_pdf.spec"
TESSERACT_SOURCES_PATH: Path = WINDOWS_PACKAGING_DIR / "tesseract-sources.json"
FETCH_TESSERACT_PATH: Path = WINDOWS_PACKAGING_DIR / "fetch_tesseract.ps1"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


# ---------------------------------------------------------------------------
# Helpers: Mock PyInstaller environment & PowerShell structural scanner
# ---------------------------------------------------------------------------


def _eval_version_info(path: Path) -> dict[str, Any]:
    """Safely evaluate PyInstaller VSVersionInfo resource with mock constructors."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path), mode="eval")

    allowed_calls = {
        "VSVersionInfo",
        "FixedFileInfo",
        "StringFileInfo",
        "StringTable",
        "StringStruct",
        "VarFileInfo",
        "VarStruct",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            assert isinstance(node.func, ast.Name), "version_info.txt must only call simple constructors"
            assert node.func.id in allowed_calls, f"Unexpected call in version_info.txt: {node.func.id}"

    namespace: dict[str, Any] = {
        "__builtins__": {},
        "VSVersionInfo": lambda **kwargs: {"kind": "VSVersionInfo", **kwargs},
        "FixedFileInfo": lambda **kwargs: {"kind": "FixedFileInfo", **kwargs},
        "StringFileInfo": lambda tables: {"kind": "StringFileInfo", "tables": tables},
        "StringTable": lambda lang, structs: {
            "kind": "StringTable",
            "lang": lang,
            "values": dict(structs),
        },
        "StringStruct": lambda key, value: (key, value),
        "VarFileInfo": lambda structs: {"kind": "VarFileInfo", "structs": structs},
        "VarStruct": lambda key, value: (key, value),
    }
    return eval(compile(tree, str(path), "eval"), namespace, {})  # noqa: S307


class _MockAnalysis:
    def __init__(self, scripts: list[str], **kwargs: Any) -> None:
        self.scripts = list(scripts)
        self.kwargs = kwargs
        self.pure = [("pure_mod", "pure_mod.py", "PYMODULE")]
        script_tag = Path(scripts[0]).stem
        self.binaries = [
            *[(dest, src, "BINARY") for src, dest in kwargs.get("binaries", [])],
            ("shared.dll", "/mock/shared.dll", "BINARY"),
            (f"{script_tag}_only.dll", f"/mock/{script_tag}_only.dll", "BINARY"),
        ]
        self.datas = [
            *[(dest, src, "DATA") for src, dest in kwargs.get("datas", [])],
            ("shared.dat", "/mock/shared.dat", "DATA"),
            (f"{script_tag}_only.dat", f"/mock/{script_tag}_only.dat", "DATA"),
        ]


class _MockPYZ:
    def __init__(self, pure: Any, **kwargs: Any) -> None:
        self.pure = pure
        self.kwargs = kwargs


class _MockEXE:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.name = kwargs.get("name")


class _MockCOLLECT:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.name = kwargs.get("name")


def _execute_spec_with_mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    env_icon: str | None = None,
) -> dict[str, Any]:
    """Execute double_check_pdf.spec inside an isolated mocked PyInstaller runtime."""
    if env_icon is None:
        monkeypatch.delenv("DOUBLE_CHECK_PDF_ICON", raising=False)
    else:
        monkeypatch.setenv("DOUBLE_CHECK_PDF_ICON", env_icon)

    collect_all_calls: list[str] = []
    collect_submodules_calls: list[str] = []

    def _fake_collect_all(package_name: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[str]]:
        collect_all_calls.append(package_name)
        return (
            [(f"/mock/{package_name}/data", f"{package_name}/data")],
            [(f"/mock/{package_name}/_ext.pyd", package_name)],
            [package_name, f"{package_name}._internal_mock"],
        )

    def _fake_collect_submodules(package_name: str) -> list[str]:
        collect_submodules_calls.append(package_name)
        return [package_name, f"{package_name}._sub_mock"]

    pyinstaller_pkg = types.ModuleType("PyInstaller")
    utils_pkg = types.ModuleType("PyInstaller.utils")
    hooks_mod = types.ModuleType("PyInstaller.utils.hooks")
    hooks_mod.collect_all = _fake_collect_all  # type: ignore[attr-defined]
    hooks_mod.collect_submodules = _fake_collect_submodules  # type: ignore[attr-defined]
    pyinstaller_pkg.utils = utils_pkg  # type: ignore[attr-defined]
    utils_pkg.hooks = hooks_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "PyInstaller", pyinstaller_pkg)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", utils_pkg)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks_mod)

    analyses: list[_MockAnalysis] = []
    pyzs: list[_MockPYZ] = []
    exes: list[_MockEXE] = []
    collects: list[_MockCOLLECT] = []

    def _analysis_factory(scripts: list[str], **kwargs: Any) -> _MockAnalysis:
        obj = _MockAnalysis(scripts, **kwargs)
        analyses.append(obj)
        return obj

    def _pyz_factory(pure: Any, **kwargs: Any) -> _MockPYZ:
        obj = _MockPYZ(pure, **kwargs)
        pyzs.append(obj)
        return obj

    def _exe_factory(*args: Any, **kwargs: Any) -> _MockEXE:
        obj = _MockEXE(*args, **kwargs)
        exes.append(obj)
        return obj

    def _collect_factory(*args: Any, **kwargs: Any) -> _MockCOLLECT:
        obj = _MockCOLLECT(*args, **kwargs)
        collects.append(obj)
        return obj

    spec_globals: dict[str, Any] = {
        "__file__": str(SPEC_PATH),
        "__name__": "__spec__",
        "SPECPATH": str(WINDOWS_PACKAGING_DIR),
        "Analysis": _analysis_factory,
        "PYZ": _pyz_factory,
        "EXE": _exe_factory,
        "COLLECT": _collect_factory,
    }
    source = SPEC_PATH.read_text(encoding="utf-8")
    exec(compile(source, str(SPEC_PATH), "exec"), spec_globals)  # noqa: S102

    return {
        "globals": spec_globals,
        "analyses": analyses,
        "pyzs": pyzs,
        "exes": exes,
        "collects": collects,
        "collect_all_calls": collect_all_calls,
        "collect_submodules_calls": collect_submodules_calls,
    }


def _strip_powershell_comments_and_strings(source: str) -> str:
    """Return PowerShell code skeleton with comments & string literals blanked for syntax checks."""
    out: list[str] = []
    idx = 0
    length = len(source)
    while idx < length:
        ch = source[idx]
        nxt = source[idx + 1] if idx + 1 < length else ""

        # Block comment <# ... #>
        if ch == "<" and nxt == "#":
            end = source.find("#>", idx + 2)
            assert end != -1, "Unterminated PowerShell <# ... #> block comment"
            out.append(" " * (end + 2 - idx))
            idx = end + 2
            continue

        # Single-line comment # ...
        if ch == "#":
            end = source.find("\n", idx)
            if end == -1:
                break
            out.append("\n")
            idx = end + 1
            continue

        # Single-quoted literal '...' (escaped with '')
        if ch == "'":
            idx += 1
            closed = False
            while idx < length:
                if source[idx] == "'":
                    if idx + 1 < length and source[idx + 1] == "'":
                        idx += 2
                        continue
                    idx += 1
                    closed = True
                    break
                idx += 1
            assert closed, "Unterminated PowerShell single-quoted string"
            out.append("''")
            continue

        # Double-quoted expandable string "..." (escaped with ` or "")
        if ch == '"':
            idx += 1
            closed = False
            while idx < length:
                if source[idx] == "`" and idx + 1 < length:
                    idx += 2
                    continue
                if source[idx] == '"':
                    if idx + 1 < length and source[idx + 1] == '"':
                        idx += 2
                        continue
                    idx += 1
                    closed = True
                    break
                idx += 1
            assert closed, "Unterminated PowerShell double-quoted string"
            out.append('""')
            continue

        out.append(ch)
        idx += 1
    return "".join(out)


def _assert_balanced_delimiters(code_skeleton: str) -> None:
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    for ch in code_skeleton:
        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            assert stack, f"Unmatched closing delimiter {ch!r}"
            top = stack.pop()
            assert top == closing[ch], f"Mismatched delimiters: expected close for {top!r}, got {ch!r}"
    assert not stack, f"Unclosed delimiters remaining: {stack!r}"


# ---------------------------------------------------------------------------
# 1. Windows PE version resource (packaging/windows/version_info.txt)
# ---------------------------------------------------------------------------


def test_version_info_ast_and_metadata_match_package_version() -> None:
    assert VERSION_INFO_PATH.is_file()
    raw_bytes = VERSION_INFO_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "version_info.txt must be UTF-8 without BOM"

    info = _eval_version_info(VERSION_INFO_PATH)
    assert info["kind"] == "VSVersionInfo"

    version_parts = tuple(int(part) for part in re.sub(r"b\d+$", "", PACKAGE_VERSION).split("."))
    expected_quad = (*version_parts, 0) if len(version_parts) == 3 else version_parts
    expected_str = ".".join(str(part) for part in expected_quad)

    ffi = info["ffi"]
    assert ffi["kind"] == "FixedFileInfo"
    assert ffi["filevers"] == expected_quad
    assert ffi["prodvers"] == expected_quad
    assert ffi["OS"] == 0x40004
    assert ffi["fileType"] == 0x1

    string_file_info = next(kid for kid in info["kids"] if kid["kind"] == "StringFileInfo")
    table = string_file_info["tables"][0]
    assert table["lang"] == "040904B0"
    values = table["values"]
    assert values["ProductName"] == "Double Check PDF"
    assert values["OriginalFilename"] == "DoubleCheckPDF.exe"
    assert values["FileDescription"] == "100% Local PDF Contract Diff & Risk Checker"
    assert values["FileVersion"] == expected_str
    assert values["ProductVersion"] == expected_str
    assert values["InternalName"] == "DoubleCheckPDF"

    var_file_info = next(kid for kid in info["kids"] if kid["kind"] == "VarFileInfo")
    assert ("Translation", [1033, 1200]) in var_file_info["structs"]


# ---------------------------------------------------------------------------
# 2. PyInstaller --onedir dual-EXE spec (packaging/windows/double_check_pdf.spec)
# ---------------------------------------------------------------------------


def test_pyinstaller_spec_ast_and_directives() -> None:
    assert SPEC_PATH.is_file()
    source = SPEC_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SPEC_PATH))

    called_names: set[str] = set()
    upx_values: list[Any] = []
    attr_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called_names.add(node.func.attr)
            for kw in node.keywords:
                if kw.arg == "upx":
                    assert isinstance(kw.value, ast.Constant)
                    upx_values.append(kw.value.value)
        elif isinstance(node, ast.Attribute):
            attr_names.add(node.attr)

    assert {"Analysis", "PYZ", "EXE", "COLLECT"}.issubset(called_names)
    assert {"collect_all", "collect_submodules"}.issubset(called_names)
    assert upx_values and all(val is False for val in upx_values), f"upx must always be False: {upx_values!r}"
    assert "zipfiles" not in attr_names, "PyInstaller 6.x removed Analysis.zipfiles"


def test_pyinstaller_spec_builds_dual_exe_onedir_collect_with_required_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _execute_spec_with_mocks(monkeypatch)

    # Exactly two Analyses (GUI + CLI) targeting the real wrapper scripts
    analyses: list[_MockAnalysis] = result["analyses"]
    assert len(analyses) == 2
    analysis_scripts = {Path(a.scripts[0]).resolve() for a in analyses}
    assert analysis_scripts == {
        (WINDOWS_PACKAGING_DIR / "entry_gui.py").resolve(),
        (WINDOWS_PACKAGING_DIR / "entry_cli.py").resolve(),
    }
    for script_path in analysis_scripts:
        assert script_path.is_file()

    # Shared Analysis configuration: pathex, static assets, hidden imports, excludes
    assert "pymupdf" in result["collect_all_calls"]
    assert {
        "pdf_checker",
        "uvicorn",
        "fastapi",
        "starlette",
        "pydantic",
        "pydantic_core",
        "python_multipart",
        "multipart",
        "pytesseract",
        "PIL",
    }.issubset(set(result["collect_submodules_calls"]))

    expected_static_src = (REPO_ROOT / "src" / "pdf_checker" / "static").resolve()
    assert (expected_static_src / "index.html").is_file()
    assert (expected_static_src / "app.js").is_file()
    assert (expected_static_src / "styles.css").is_file()

    required_hidden = {
        "pdf_checker",
        "pdf_checker.launcher",
        "pdf_checker.cli",
        "pdf_checker.api",
        "pdf_checker.docx_extractor",
        "pdf_checker.docx_converter",
        "pdf_checker.extractor",
        "pdf_checker.security",
        "pdf_checker.service",
        "uvicorn",
        "fastapi",
        "starlette",
        "pymupdf",
        "pytesseract",
        "PIL",
        "PIL._tkinter_finder",
        "pydantic",
        "pydantic_core",
        "multipart",
        "python_multipart",
    }

    for analysis in analyses:
        pathex = {Path(p).resolve() for p in analysis.kwargs["pathex"]}
        assert (REPO_ROOT / "src").resolve() in pathex

        datas_map = {dest: Path(src).resolve() for src, dest in analysis.kwargs["datas"]}
        assert "pdf_checker/static" in datas_map
        assert datas_map["pdf_checker/static"] == expected_static_src

        hidden = set(analysis.kwargs["hiddenimports"])
        missing_hidden = required_hidden - hidden
        assert not missing_hidden, f"Missing required hiddenimports: {sorted(missing_hidden)}"

        excludes = set(analysis.kwargs["excludes"])
        assert {"pytest", "_pytest", "httpx"}.issubset(excludes)

    # Dual EXE targets: DoubleCheckPDF (console=False) + pdfcheck (console=True)
    exes: list[_MockEXE] = result["exes"]
    assert len(exes) == 2
    exes_by_name = {exe.name: exe for exe in exes}
    assert set(exes_by_name) == {"DoubleCheckPDF", "pdfcheck"}

    exe_gui = exes_by_name["DoubleCheckPDF"]
    exe_cli = exes_by_name["pdfcheck"]

    assert exe_gui.kwargs["console"] is False
    assert exe_cli.kwargs["console"] is True

    for exe in (exe_gui, exe_cli):
        assert exe.kwargs["exclude_binaries"] is True, "--onedir requires exclude_binaries=True on EXE"
        assert exe.kwargs["upx"] is False
        assert Path(exe.kwargs["version"]).resolve() == VERSION_INFO_PATH.resolve()
        assert str(exe.kwargs["icon"]).lower().endswith(".ico")

    # Single shared --onedir COLLECT bundling both EXEs and deduplicated binaries/datas
    collects: list[_MockCOLLECT] = result["collects"]
    assert len(collects) == 1
    coll = collects[0]
    assert coll.name == "DoubleCheckPDF"
    assert coll.kwargs["upx"] is False
    assert exe_gui in coll.args
    assert exe_cli in coll.args

    merged_binaries = result["globals"]["shared_binaries"]
    merged_datas = result["globals"]["shared_datas"]
    bin_dests = [entry[0].lower() for entry in merged_binaries]
    data_dests = [entry[0].lower() for entry in merged_datas]
    assert len(bin_dests) == len(set(bin_dests)), "COLLECT binaries contain duplicate destinations"
    assert len(data_dests) == len(set(data_dests)), "COLLECT datas contain duplicate destinations"
    assert {"shared.dll", "entry_gui_only.dll", "entry_cli_only.dll"}.issubset(set(bin_dests))
    assert {"pdf_checker/static", "shared.dat", "entry_gui_only.dat", "entry_cli_only.dat"}.issubset(
        set(data_dests)
    )


def test_pyinstaller_spec_icon_override_env_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    custom_ico = tmp_path / "app.ico"
    custom_ico.write_bytes(b"\x00\x00\x01\x00")

    result = _execute_spec_with_mocks(monkeypatch, env_icon=str(custom_ico))
    for exe in result["exes"]:
        assert Path(exe.kwargs["icon"]).resolve() == custom_ico.resolve()


def test_pyinstaller_spec_explicit_hidden_imports_include_docx_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _execute_spec_with_mocks(monkeypatch)
    explicit_hidden = set(result["globals"]["EXPLICIT_HIDDEN_IMPORTS"])
    assert "pdf_checker.docx_extractor" in explicit_hidden
    assert "pdf_checker.docx_converter" in explicit_hidden

    pkg_dir = REPO_ROOT / "src" / "pdf_checker"
    assert (pkg_dir / "docx_extractor.py").is_file()
    assert (pkg_dir / "docx_converter.py").is_file()


# ---------------------------------------------------------------------------
# 3. Pinned Tesseract manifest (packaging/windows/tesseract-sources.json)
# ---------------------------------------------------------------------------


def test_tesseract_sources_json_schema_and_supply_chain_pins() -> None:
    assert TESSERACT_SOURCES_PATH.is_file()
    raw_bytes = TESSERACT_SOURCES_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "tesseract-sources.json must be UTF-8 without BOM"

    data = json.loads(raw_bytes.decode("utf-8"))
    assert data["schema_version"] == 1
    assert data["checksum_policy"] == "fail-closed"
    assert set(data["required_languages"]) >= {"vie", "eng"}

    artifacts = data["artifacts"]
    installer = artifacts["installer"]
    assert installer["release_tag"] == "5.5.0"
    assert installer["version"] == "5.5.0.20241111"
    assert installer["filename"] == "tesseract-ocr-w64-setup-5.5.0.20241111.exe"
    assert installer["license"] == "Apache-2.0"
    assert installer["required"] is True

    inst_url = urlparse(installer["url"])
    assert inst_url.scheme == "https"
    assert inst_url.netloc == "github.com"
    assert "/tesseract-ocr/tesseract/releases/download/5.5.0/" in inst_url.path
    assert inst_url.path.endswith(installer["filename"])
    assert "latest" not in installer["url"].lower()

    tessdata_list = artifacts["tessdata"]
    assert isinstance(tessdata_list, list)
    by_lang = {entry["language"]: entry for entry in tessdata_list}
    assert set(by_lang) == {"vie", "eng"}

    for lang in ("vie", "eng"):
        entry = by_lang[lang]
        assert entry["source_repo"] == "tesseract-ocr/tessdata_fast"
        assert entry["version"] == "4.1.0"
        assert entry["release_tag"] == "4.1.0"
        assert entry["filename"] == f"{lang}.traineddata"
        assert entry["license"] == "Apache-2.0"
        assert entry["required"] is True

        parsed = urlparse(entry["url"])
        assert parsed.scheme == "https"
        assert parsed.netloc in {"raw.githubusercontent.com", "github.com"}
        assert "/tesseract-ocr/tessdata_fast/" in parsed.path
        assert "/4.1.0/" in parsed.path
        assert parsed.path.endswith(f"/{lang}.traineddata")
        assert not any(branch in parsed.path.lower() for branch in ("/main/", "/master/", "/latest/"))

    # Check filename safety and sha256 policy across all artifacts
    all_artifacts = [installer, *tessdata_list]
    for art in all_artifacts:
        fname = art["filename"]
        assert _SAFE_FILENAME_RE.match(fname) and ".." not in fname
        assert "sha256" in art and isinstance(art["sha256"], str)
        digest = art["sha256"].strip()
        # Either explicitly empty (fail-closed placeholder awaiting -ResolveChecksums)
        # or a valid 64-character lowercase hex SHA-256 digest.
        assert digest == "" or _SHA256_RE.match(digest), (
            f"Invalid sha256 value for {fname}: {digest!r}"
        )


# ---------------------------------------------------------------------------
# 4. Fail-closed fetch script (packaging/windows/fetch_tesseract.ps1)
# ---------------------------------------------------------------------------


def test_fetch_tesseract_ps1_structural_syntax_and_ps51_compat() -> None:
    assert FETCH_TESSERACT_PATH.is_file()
    source = FETCH_TESSERACT_PATH.read_text(encoding="utf-8")

    assert "Set-StrictMode -Version Latest" in source
    assert '$ErrorActionPreference = "Stop"' in source

    skeleton = _strip_powershell_comments_and_strings(source)
    _assert_balanced_delimiters(skeleton)

    # Ensure no PowerShell 7-only operators break built-in Windows PowerShell 5.1.
    assert "??" not in skeleton, "Avoid PowerShell 7-only '??' operator for Windows PowerShell 5.1 compatibility"
    assert "&&" not in skeleton, "Avoid PowerShell 7-only '&&' pipeline chain operator"
    assert "||" not in skeleton, "Avoid PowerShell 7-only '||' pipeline chain operator"


def test_fetch_tesseract_ps1_security_and_packaging_invariants() -> None:
    source = FETCH_TESSERACT_PATH.read_text(encoding="utf-8")
    lower = source.lower()

    # 1. TLS 1.2+ enforced, HTTPS-only, zero cert bypass or legacy protocols
    assert "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12" in source
    assert 'Scheme -ne "https"' in source
    for forbidden in (
        "ssl3",
        "tls11",
        "skipcertificatecheck",
        "servercertificatevalidationcallback",
        "trustall",
        "-verb runas",
    ):
        assert forbidden not in lower, f"Forbidden insecure pattern in fetch_tesseract.ps1: {forbidden}"

    # 2. Required workflow parameters
    for param_name in (
        "$ManifestPath",
        "$OutputDir",
        "$LocalCacheDir",
        "$ResolveChecksums",
        "$AllowUnpinnedChecksum",
        "$SevenZipPath",
    ):
        assert param_name in source, f"Missing expected parameter {param_name}"

    # 3. Fail-closed SHA-256 verification via Get-FileHash -Algorithm SHA256
    assert "Get-FileHash" in source
    assert "-Algorithm SHA256" in source
    assert "^[0-9a-fA-F]{64}$" in source
    assert "Fail-closed: missing pinned SHA-256 digest" in source
    assert "Fail-closed: malformed SHA-256 digest" in source
    assert "Fail-closed: SHA-256 mismatch" in source

    # 4. Non-admin extraction via 7z (never executes NSIS installer directly)
    assert "7z.exe" in source
    assert '& $sevenZip x -y "-o$extractDir" $installerPath' in source
    assert "& $installerPath" not in source
    assert "Start-Process" not in source

    # 5. Allowlist staging retains runtime binaries, DLLs, license files, configs, and vie+eng ONLY
    assert 'Join-Path $extractedRoot "tesseract.exe"' in source
    assert '-Filter "*.dll"' in source
    assert '"COPYING*"' in source and '"LICENSE*"' in source
    assert '"configs"' in source and '"tessconfigs"' in source
    assert '@("vie", "eng")' in source
    assert "Bloat stripping invariant violated: unexpected executables staged" in source
    assert "Bloat stripping invariant violated: unused traineddata staged" in source

    # 6. Smoke test checks tesseract.exe --version and --list-langs with TESSDATA_PREFIX
    assert "$env:TESSDATA_PREFIX = $tessdataDir" in source
    assert "& $tesseractExe --version" in source
    assert "& $tesseractExe --list-langs" in source
    assert "$detectedLangs -notcontains $lang" in source
