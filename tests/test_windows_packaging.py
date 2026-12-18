"""Contract & security tests for Windows Inno Setup installer, build script, and GitHub Actions workflow."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from pdf_checker import __version__ as PACKAGE_VERSION
from pdf_checker.docx_converter import DocxConverterInfo
from pdf_checker.launcher import APP_MUTEX_NAME
from pdf_checker.models import ComparisonMetadata, DocxConverterEngine

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
WINDOWS_PACKAGING_DIR: Path = REPO_ROOT / "packaging" / "windows"

INSTALLER_ISS_PATH: Path = WINDOWS_PACKAGING_DIR / "installer.iss"
BUILD_WINDOWS_PS1_PATH: Path = WINDOWS_PACKAGING_DIR / "build_windows.ps1"
WORKFLOW_YML_PATH: Path = REPO_ROOT / ".github" / "workflows" / "build-windows.yml"

_GUID_APP_ID_RE = re.compile(
    r"^\{\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}$"
)
_ACTION_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*@(?P<ref>.+)$")
_PINNED_ACTION_REF_RE = re.compile(r"^(?:v\d+(?:\.\d+)*|[0-9a-f]{40})$")
_UNSAFE_EXPR_IN_RUN_RE = re.compile(
    r"\$\{\{\s*(?:github\.event\.|inputs\.|github\.head_ref\b)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers: Inno Setup parser, PowerShell scanner, and stdlib YAML parser
# ---------------------------------------------------------------------------


def _parse_inno_setup(path: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Parse Inno Setup preprocessor `#define` macros and `[Section]` lines."""
    defines: dict[str, str] = {}
    sections: dict[str, list[str]] = {}
    current_section: str | None = None

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        if stripped.startswith("#"):
            match = re.match(r'^#define\s+([A-Za-z0-9_]+)\s+"(.*)"$', stripped)
            if match:
                defines[match.group(1)] = match.group(2)
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped[1:-1].strip()
            sections.setdefault(current_section, [])
            continue
        if current_section is not None:
            sections[current_section].append(stripped)

    return defines, sections


def _parse_iss_key_values(lines: list[str]) -> dict[str, str]:
    """Parse `Key=Value` directives from Inno Setup `[Setup]`."""
    result: dict[str, str] = {}
    for line in lines:
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def _expand_iss_macros(text: str, defines: dict[str, str]) -> str:
    """Expand `{#MacroName}` placeholders using parsed `#define` definitions."""
    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        return defines.get(name, match.group(0))

    return re.sub(r"\{#([A-Za-z0-9_]+)\}", _replace, text)


def _strip_powershell_comments_and_strings(source: str) -> tuple[str, list[str]]:
    """Return PowerShell code skeleton (comments/strings blanked) and extracted `@'...'@` blocks."""
    out: list[str] = []
    single_here_strings: list[str] = []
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

        # Single-quoted here-string @'\n ... \n'@
        if ch == "@" and nxt == "'":
            line_end = source.find("\n", idx + 2)
            assert line_end != -1, "Malformed PowerShell @' here-string header"
            close_match = re.search(r"\r?\n'@(?=\r?\n|$)", source[line_end:])
            assert close_match is not None, "Unterminated PowerShell @' ... '@ here-string"
            body = source[line_end + 1 : line_end + close_match.start()]
            single_here_strings.append(body)
            out.append("''")
            idx = line_end + close_match.end()
            continue

        # Double-quoted here-string @"\n ... \n"@
        if ch == "@" and nxt == '"':
            line_end = source.find("\n", idx + 2)
            assert line_end != -1, 'Malformed PowerShell @" here-string header'
            close_match = re.search(r'\r?\n"@(?=\r?\n|$)', source[line_end:])
            assert close_match is not None, 'Unterminated PowerShell @" ... "@ here-string'
            out.append('""')
            idx = line_end + close_match.end()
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

    return "".join(out), single_here_strings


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


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse a YAML scalar or simple inline list."""
    val = raw.strip()
    if val == "":
        return ""
    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        return val[1:-1].replace("''", "'")
    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",")]
    if val == "true":
        return True
    if val == "false":
        return False
    if val in {"null", "~"}:
        return None
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def _split_yaml_key_value(line: str) -> tuple[str, str]:
    """Split a YAML mapping line into `(key, value_str)`, ignoring colons inside quotes or `${{ }}`."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(line) or line[idx + 1] == " ":
                return line[:idx].strip(), line[idx + 1 :].strip()
    raise AssertionError(f"Expected YAML mapping 'key: value' entry, got: {line!r}")


def _parse_workflow_yaml(text: str) -> dict[str, Any]:
    """Parse a GitHub Actions workflow YAML file using only Python stdlib."""
    raw_lines = text.splitlines()
    for lineno, line in enumerate(raw_lines, start=1):
        assert "\t" not in line, f"YAML line {lineno} contains tab indentation"

    def _next_meaningful(pos: int) -> int:
        while pos < len(raw_lines):
            stripped = raw_lines[pos].strip()
            if stripped and not stripped.startswith("#"):
                return pos
            pos += 1
        return len(raw_lines)

    def _indent_of(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def _parse_block_scalar(pos: int, parent_indent: int, indicator: str) -> tuple[str, int]:
        collected: list[str] = []
        block_indent: int | None = None
        while pos < len(raw_lines):
            line = raw_lines[pos]
            if line.strip() == "":
                collected.append("")
                pos += 1
                continue
            indent = _indent_of(line)
            if indent <= parent_indent:
                break
            if block_indent is None:
                block_indent = indent
            collected.append(line[min(block_indent, len(line)) :])
            pos += 1
        while collected and collected[-1] == "":
            collected.pop()
        joined = "\n".join(collected)
        if not indicator.endswith("-"):
            joined += "\n"
        return joined, pos

    def _parse_node(pos: int, min_indent: int) -> tuple[Any, int]:
        pos = _next_meaningful(pos)
        if pos >= len(raw_lines):
            return None, pos
        first_line = raw_lines[pos]
        indent = _indent_of(first_line)
        assert indent >= min_indent, f"Unexpected dedent at line {pos + 1}: {first_line!r}"
        if first_line[indent:].startswith("- ") or first_line[indent:] == "-":
            return _parse_sequence(pos, indent)
        return _parse_mapping(pos, indent)

    def _parse_sequence(pos: int, seq_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while True:
            pos = _next_meaningful(pos)
            if pos >= len(raw_lines):
                break
            line = raw_lines[pos]
            indent = _indent_of(line)
            if indent < seq_indent:
                break
            assert indent == seq_indent, f"Misaligned sequence item at line {pos + 1}: {line!r}"
            content = line[indent:]
            if not (content.startswith("- ") or content == "-"):
                break
            rest = content[2:].strip() if content.startswith("- ") else ""
            if rest == "":
                val, pos = _parse_node(pos + 1, seq_indent + 1)
                items.append(val)
                continue

            # Inline mapping item on same line as `- key: value`
            is_inline_map = False
            try:
                key, val_part = _split_yaml_key_value(rest)
                is_inline_map = bool(key) and not rest.startswith(("'", '"'))
            except AssertionError:
                is_inline_map = False

            if is_inline_map:
                item_map: dict[str, Any] = {}
                item_indent = seq_indent + 2
                if val_part in {"|", "|-", ">", ">-"}:
                    val, pos = _parse_block_scalar(pos + 1, item_indent - 1, val_part)
                    item_map[key] = val
                elif val_part == "":
                    nxt = _next_meaningful(pos + 1)
                    if nxt < len(raw_lines) and _indent_of(raw_lines[nxt]) > item_indent:
                        val, pos = _parse_node(nxt, item_indent + 1)
                    else:
                        val, pos = None, pos + 1
                    item_map[key] = val
                else:
                    item_map[key] = _parse_yaml_scalar(val_part)
                    pos += 1

                # Parse remaining sibling keys in the same sequence-item mapping
                nxt = _next_meaningful(pos)
                if nxt < len(raw_lines) and _indent_of(raw_lines[nxt]) == item_indent:
                    extra, pos = _parse_mapping(nxt, item_indent)
                    item_map.update(extra)
                items.append(item_map)
            else:
                items.append(_parse_yaml_scalar(rest))
                pos += 1

        return items, pos

    def _parse_mapping(pos: int, map_indent: int) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = {}
        while True:
            pos = _next_meaningful(pos)
            if pos >= len(raw_lines):
                break
            line = raw_lines[pos]
            indent = _indent_of(line)
            if indent < map_indent:
                break
            assert indent == map_indent, f"Misaligned mapping key at line {pos + 1}: {line!r}"
            content = line[indent:]
            if content.startswith("- "):
                break
            key, val_part = _split_yaml_key_value(content)
            assert key not in mapping, f"Duplicate YAML key {key!r} at line {pos + 1}"
            if val_part in {"|", "|-", ">", ">-"}:
                val, pos = _parse_block_scalar(pos + 1, map_indent, val_part)
                mapping[key] = val
            elif val_part == "":
                nxt = _next_meaningful(pos + 1)
                if nxt < len(raw_lines) and _indent_of(raw_lines[nxt]) > map_indent:
                    val, pos = _parse_node(nxt, map_indent + 1)
                else:
                    val, pos = None, pos + 1
                mapping[key] = val
            else:
                mapping[key] = _parse_yaml_scalar(val_part)
                pos += 1
        return mapping, pos

    parsed, _ = _parse_node(0, 0)
    assert isinstance(parsed, dict), "Top-level workflow YAML must be a mapping"
    return parsed


# ---------------------------------------------------------------------------
# 1. Inno Setup installer script (packaging/windows/installer.iss)
# ---------------------------------------------------------------------------


def test_installer_iss_encoding_and_version_sync() -> None:
    assert INSTALLER_ISS_PATH.is_file()
    raw_bytes = INSTALLER_ISS_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "installer.iss must be UTF-8 without BOM"

    defines, sections = _parse_inno_setup(INSTALLER_ISS_PATH)
    assert defines["MyAppName"] == "Double Check PDF"
    assert defines["MyAppVersion"] == re.sub(r"b(\d+)$", r"-beta.\1", PACKAGE_VERSION)
    assert defines["MyAppExeName"] == "DoubleCheckPDF.exe"
    assert defines["MyCliExeName"] == "pdfcheck.exe"
    assert defines["MyDistDir"].endswith(r"dist\DoubleCheckPDF")
    assert defines["MyOutputDir"].endswith(r"dist\release")
    assert defines["MyIconFile"].endswith("double_check_pdf.ico")

    for required_section in ("Setup", "Languages", "Tasks", "Files", "Icons", "Run"):
        assert required_section in sections, f"Missing [{required_section}] section in installer.iss"


def test_installer_iss_per_user_and_upgrade_safety_directives() -> None:
    defines, sections = _parse_inno_setup(INSTALLER_ISS_PATH)
    setup = _parse_iss_key_values(sections["Setup"])

    # Fixed GUID with Inno Setup `{{` escape
    assert "AppId" in setup
    assert _GUID_APP_ID_RE.match(setup["AppId"]), f"AppId must be an escaped fixed GUID: {setup['AppId']!r}"

    # Per-user installation without Admin UAC prompt
    assert setup["PrivilegesRequired"] == "lowest"
    assert setup["DefaultDirName"] == r"{localappdata}\Programs\DoubleCheckPDF"

    # 64-bit Windows x64 mode
    assert setup["ArchitecturesAllowed"] == "x64compatible"
    assert setup["ArchitecturesInstallIn64BitMode"] == "x64compatible"

    # Mutex & graceful upgrade/uninstall application closing (synced with launcher.py)
    assert setup["AppMutex"] == APP_MUTEX_NAME
    assert setup["AppMutex"] == r"Local\DoubleCheckPDFAppMutex"
    assert setup["CloseApplications"] == "yes"
    assert setup["CloseApplicationsFilter"] == "*.exe"
    assert setup["RestartApplications"] == "no"

    # Output naming, compression, icon, and version metadata
    assert setup["OutputBaseFilename"] == "DoubleCheckPDF-Setup"
    assert setup["Compression"] == "lzma2/max"
    assert setup["SolidCompression"] == "yes"
    assert setup["WizardStyle"] == "modern"
    assert _expand_iss_macros(setup["SetupIconFile"], defines).endswith("double_check_pdf.ico")
    assert _expand_iss_macros(setup["AppVersion"], defines) == re.sub(r"b(\d+)$", r"-beta.\1", PACKAGE_VERSION)
    numeric_version = re.sub(r"b\d+$", "", PACKAGE_VERSION) + ".0"
    assert _expand_iss_macros(setup["VersionInfoVersion"], defines) == numeric_version

    # Built-in default Inno Setup language file (no third-party .isl dependency)
    languages = sections["Languages"]
    assert any("compiler:Default.isl" in line for line in languages)


def test_installer_iss_bundles_dual_exes_tesseract_and_shortcuts() -> None:
    defines, sections = _parse_inno_setup(INSTALLER_ISS_PATH)

    expanded_files = [_expand_iss_macros(line, defines) for line in sections["Files"]]
    files_blob = "\n".join(expanded_files)

    # Both EXEs, shared PyInstaller _internal/, and bundled Tesseract (vie+eng + runtime DLLs/licenses)
    assert r'\DoubleCheckPDF.exe"; DestDir: "{app}"' in files_blob
    assert r'\pdfcheck.exe"; DestDir: "{app}"' in files_blob
    assert r'\_internal\*"; DestDir: "{app}\_internal"' in files_blob
    assert r'\tesseract\tesseract.exe"; DestDir: "{app}\tesseract"' in files_blob
    assert r'\tesseract\tessdata\vie.traineddata"; DestDir: "{app}\tesseract\tessdata"' in files_blob
    assert r'\tesseract\tessdata\eng.traineddata"; DestDir: "{app}\tesseract\tessdata"' in files_blob
    assert r'\tesseract\*"; DestDir: "{app}\tesseract"' in files_blob
    assert "recursesubdirs createallsubdirs" in files_blob

    # Desktop icon task enabled by default (not marked `unchecked`)
    tasks = sections["Tasks"]
    desktop_task_lines = [line for line in tasks if 'Name: "desktopicon"' in line]
    assert len(desktop_task_lines) == 1
    assert "unchecked" not in desktop_task_lines[0].lower()

    # Desktop & Start Menu shortcuts target DoubleCheckPDF.exe
    expanded_icons = [_expand_iss_macros(line, defines) for line in sections["Icons"]]
    assert any(
        "{autoprograms}" in line and r"{app}\DoubleCheckPDF.exe" in line
        for line in expanded_icons
    ), "Missing Start Menu shortcut for DoubleCheckPDF.exe"
    assert any(
        "{autodesktop}" in line and r"{app}\DoubleCheckPDF.exe" in line and "Tasks: desktopicon" in line
        for line in expanded_icons
    ), "Missing Desktop shortcut for DoubleCheckPDF.exe tied to desktopicon task"

    # Post-install launch must skip in /VERYSILENT CI verification runs
    expanded_runs = [_expand_iss_macros(line, defines) for line in sections["Run"]]
    assert any(
        r"{app}\DoubleCheckPDF.exe" in line and "skipifsilent" in line.lower()
        for line in expanded_runs
    ), "[Run] launch entry must specify skipifsilent for headless CI verification"


# ---------------------------------------------------------------------------
# 2. 1-click Windows build script (packaging/windows/build_windows.ps1)
# ---------------------------------------------------------------------------


def test_build_windows_ps1_structural_syntax_ps51_compat_and_embedded_python_ast() -> None:
    assert BUILD_WINDOWS_PS1_PATH.is_file()
    raw_bytes = BUILD_WINDOWS_PS1_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "build_windows.ps1 must be UTF-8 without BOM"
    assert all(b < 128 for b in raw_bytes), (
        "build_windows.ps1 should remain pure ASCII for Windows PowerShell 5.1 encoding safety"
    )

    source = raw_bytes.decode("utf-8")
    assert "Set-StrictMode -Version Latest" in source
    assert '$ErrorActionPreference = "Stop"' in source

    skeleton, embedded_blocks = _strip_powershell_comments_and_strings(source)
    _assert_balanced_delimiters(skeleton)

    # PowerShell 5.1 compatibility (avoid PS 7-only operators)
    assert "??" not in skeleton, "Avoid PowerShell 7-only '??' operator"
    assert "&&" not in skeleton, "Avoid PowerShell 7-only '&&' operator"
    assert "||" not in skeleton, "Avoid PowerShell 7-only '||' operator"

    # Validate syntax of embedded Python smoke-test helper scripts
    assert len(embedded_blocks) >= 2, "Expected embedded Python fixture and HTTP smoke-test helpers"
    for idx, block in enumerate(embedded_blocks):
        ast.parse(block, filename=f"build_windows.ps1#embedded_{idx}")


def test_build_windows_ps1_security_and_fail_closed_defaults() -> None:
    source = BUILD_WINDOWS_PS1_PATH.read_text(encoding="utf-8")
    lower = source.lower()

    for forbidden in (
        "invoke-expression",
        "skipcertificatecheck",
        "servercertificatevalidationcallback",
        "trustall",
        "-verb runas",
    ):
        assert forbidden not in lower, f"Forbidden unsafe pattern in build_windows.ps1: {forbidden}"

    # Fail-closed by default: AllowUnpinnedChecksum is only passed when -AllowUnpinnedTesseract switch is set
    assert "[switch]$AllowUnpinnedTesseract" in source
    assert "if ($AllowUnpinnedTesseract)" in source
    assert '$fetchParams["AllowUnpinnedChecksum"] = $true' in source

    # Smoke-test HTTP client bypasses corporate proxies on loopback and uses Origin header
    assert "ProxyHandler({})" in source
    assert '"Origin": base_url' in source

    # Process cleanup in finally + zero lingering bundle process assertion
    assert "Assert-NoLingeringBundleProcesses" in source
    assert "taskkill.exe /PID" in source

    # T3: DOCX auto-mode fallback smoke test without Word installed
    assert "windows-smoke-contract.docx" in source
    assert '"--docx-mode", "auto"' in source
    assert "skipped_docx_source" in source
    smoke_docx = REPO_ROOT / "tests" / "fixtures" / "windows-smoke-contract.docx"
    assert smoke_docx.is_file()
    from pdf_checker.docx_extractor import extract_docx_document
    extracted_smoke = extract_docx_document(smoke_docx.read_bytes())
    assert extracted_smoke.document.source_format == "docx"
    assert len(extracted_smoke.document.pages) == 1
    assert "Service contract" in extracted_smoke.document.pages[0].raw_text


@pytest.mark.parametrize(
    ("detected_engine", "report_engine", "valid"),
    [
        (None, None, True),
        ("ms_word", "ms_word", True),
        ("libreoffice", "libreoffice", True),
        ("ms_word", None, True),
        (None, "ms_word", False),
        ("libreoffice", "ms_word", False),
    ],
)
def test_docx_smoke_validates_results_for_detected_converter(
    detected_engine: DocxConverterEngine | None, report_engine: DocxConverterEngine | None, valid: bool,
) -> None:
    _, scripts = _strip_powershell_comments_and_strings(BUILD_WINDOWS_PS1_PATH.read_text(encoding="ascii"))
    validator, = [
        node for script in scripts for node in ast.parse(script).body
        if isinstance(node, ast.FunctionDef) and node.name == "validate_auto_docx_result"
    ]
    namespace = {}
    exec(compile(ast.Module(body=[validator], type_ignores=[]), str(BUILD_WINDOWS_PS1_PATH), "exec"), namespace)
    validate = namespace[validator.name]
    converter = DocxConverterInfo(detected_engine is not None, detected_engine, None)
    metadata = ComparisonMetadata(
        compared_at="2026-12-18T00:00:00Z",
        original_filename="original.docx", modified_filename="modified.pdf",
        original_page_count=1, modified_page_count=1, page_count_diff=0,
        ocr_mode="off", ocr_lang="eng", original_format="docx",
        comparison_mode="docx_via_pdf" if report_engine else "docx_vs_pdf",
        docx_converter_engine=report_engine,
        checks={"visual_status": "completed" if report_engine else "skipped_docx_source"},
    )
    if valid:
        validate(metadata, converter)
    else:
        with pytest.raises(SystemExit, match="Unexpected auto DOCX result"):
            validate(metadata, converter)


def test_build_windows_ps1_pipeline_order_and_smoke_test_invariants() -> None:
    source = BUILD_WINDOWS_PS1_PATH.read_text(encoding="utf-8")

    # Verify all required build stages occur in the exact expected order in main execution
    main_section = source.split("# Main Build Pipeline", 1)[1]
    ordered_markers = [
        "1/10",
        "$BuildRequirementsPath",
        "2/10",
        "$GenerateIconScript",
        "DOUBLE_CHECK_PDF_ICON",
        "3/10",
        "$FetchTesseractScript",
        "TESSDATA_PREFIX",
        "4/10",
        '"pytest"',
        "5/10",
        '"PyInstaller", "--noconfirm", "--clean"',
        "6/10",
        "$DistTesseractDir",
        "7/10",
        "Invoke-LiveExeSmokeTests",
        "8/10",
        "Compress-Archive",
        "9/10",
        "Resolve-IsccExecutable",
        "Invoke-SilentInstallerVerification",
        "10/10",
        "Get-FileHash",
        "$Sha256SumsPath",
    ]
    cursor = -1
    for marker in ordered_markers:
        pos = main_section.find(marker, cursor + 1)
        assert pos != -1, f"Missing or out-of-order build stage marker in build_windows.ps1: {marker!r}"
        cursor = pos

    # Verify exact output artifact filenames & scripts referenced
    for expected_literal in (
        "requirements-build.txt",
        "generate_icon.py",
        "fetch_tesseract.ps1",
        "double_check_pdf.spec",
        "installer.iss",
        "DoubleCheckPDF-Windows-Portable.zip",
        "DoubleCheckPDF-Setup.exe",
        "SHA256SUMS.txt",
        "double_check_pdf.ico",
    ):
        assert expected_literal in source, f"Missing expected reference {expected_literal!r} in build_windows.ps1"

    # Verify live EXE smoke tests isolate host TESSDATA_PREFIX & exercise both EXEs with real vie+eng OCR
    assert "Remove-Item Env:TESSDATA_PREFIX" in source
    assert '"compare"' in source and '"--ocr"' in source and '"force"' in source and '"vie+eng"' in source
    assert '"--headless", "--no-browser", "--host", "127.0.0.1", "--port"' in source
    assert "/api/health" in source
    assert "/api/compare" in source
    assert 'tesseract_available' in source
    assert '{"vie", "eng"}' in source
    assert "ocr_used_pages" in source

    # Verify silent Inno Setup verification flags
    for flag in ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"):
        assert flag in source, f"Missing silent installer verification flag {flag}"
    assert "unins000.exe" in source

    # Verify SHA256SUMS.txt uses SHA256 and LF-only UTF-8 without BOM
    assert "-Algorithm SHA256" in source
    assert '($sumLines -join "`n") + "`n"' in source


# ---------------------------------------------------------------------------
# 3. GitHub Actions CI/Release workflow (.github/workflows/build-windows.yml)
# ---------------------------------------------------------------------------


def test_workflow_yaml_parses_cleanly_with_valid_triggers_and_least_privilege_permissions() -> None:
    assert WORKFLOW_YML_PATH.is_file()
    raw_bytes = WORKFLOW_YML_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "build-windows.yml must be UTF-8 without BOM"

    workflow = _parse_workflow_yaml(raw_bytes.decode("utf-8"))

    # Top-level least-privilege permissions: contents: read ONLY
    assert workflow.get("permissions") == {"contents": "read"}

    # Triggers: push (main + v* tags), pull_request (main), workflow_dispatch
    triggers = workflow.get("on")
    assert isinstance(triggers, dict)
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["tags"] == ["v*"]
    assert triggers["pull_request"]["branches"] == ["main"]
    assert "workflow_dispatch" in triggers

    # Concurrency cancels superseded branch/PR runs without cancelling tag releases
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict)
    assert "github.ref" in str(concurrency.get("group", ""))
    assert "refs/tags/" in str(concurrency.get("cancel-in-progress", ""))


def test_workflow_build_job_contract_actions_pinning_and_injection_safety() -> None:
    workflow = _parse_workflow_yaml(WORKFLOW_YML_PATH.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert set(jobs) == {"build", "release"}

    build_job = jobs["build"]
    assert build_job["runs-on"] == "windows-latest"
    timeout = build_job.get("timeout-minutes")
    assert isinstance(timeout, int) and 1 <= timeout <= 60

    # Build job must never escalate to write permissions
    build_perms = build_job.get("permissions", {"contents": "read"})
    assert build_perms == {"contents": "read"}

    steps = build_job["steps"]
    assert isinstance(steps, list) and len(steps) >= 5

    # Validate pinned action versions and anti-injection rule across ALL jobs
    all_uses: list[str] = []
    for job_name, job in jobs.items():
        for step in job["steps"]:
            if "uses" in step:
                uses_val = str(step["uses"])
                all_uses.append(uses_val)
                match = _ACTION_REF_RE.match(uses_val)
                assert match is not None, f"Invalid action reference in job {job_name}: {uses_val!r}"
                ref = match.group("ref")
                assert _PINNED_ACTION_REF_RE.match(ref), (
                    f"Action {uses_val!r} in job {job_name} must pin a version tag or commit SHA"
                )
            if "run" in step:
                run_body = str(step["run"])
                assert not _UNSAFE_EXPR_IN_RUN_RE.search(run_body), (
                    f"Unsafe GitHub expression interpolation inside run block in job {job_name}"
                )

    assert "actions/checkout@v4" in all_uses
    assert "actions/setup-python@v5" in all_uses
    assert "actions/upload-artifact@v4" in all_uses

    # Python 3.13 x64 setup with pip dependency caching
    setup_py = next(step for step in steps if step.get("uses") == "actions/setup-python@v5")
    py_with = setup_py["with"]
    assert str(py_with["python-version"]) == "3.13"
    assert py_with["architecture"] == "x64"
    assert py_with["cache"] == "pip"
    cache_paths = str(py_with["cache-dependency-path"])
    assert "pyproject.toml" in cache_paths
    assert "packaging/windows/requirements-build.txt" in cache_paths

    # Inno Setup check + build_windows.ps1 execution with silent installer verification
    run_scripts = "\n".join(str(step["run"]) for step in steps if "run" in step)
    assert "ISCC.exe" in run_scripts
    assert "choco install innosetup" in run_scripts
    assert r"packaging\windows\build_windows.ps1" in run_scripts
    assert "-VerifyInstaller" in run_scripts

    # Upload artifact step includes all 3 deliverables and fails if missing
    upload_step = next(step for step in steps if step.get("uses") == "actions/upload-artifact@v4")
    upload_with = upload_step["with"]
    assert upload_with["if-no-files-found"] == "error"
    upload_paths = str(upload_with["path"])
    for artifact in (
        "dist/release/DoubleCheckPDF-Setup.exe",
        "dist/release/DoubleCheckPDF-Windows-Portable.zip",
        "dist/release/SHA256SUMS.txt",
    ):
        assert artifact in upload_paths, f"Upload artifact step missing {artifact}"


def test_workflow_release_job_tag_gate_permissions_and_assets() -> None:
    workflow = _parse_workflow_yaml(WORKFLOW_YML_PATH.read_text(encoding="utf-8"))
    release_job = workflow["jobs"]["release"]

    assert release_job["needs"] == "build"
    condition = str(release_job["if"])
    assert "github.event_name == 'push'" in condition
    assert "startsWith(github.ref, 'refs/tags/v')" in condition

    # Only the tag-gated release job receives contents: write
    assert release_job["permissions"] == {"contents": "write"}

    timeout = release_job.get("timeout-minutes")
    assert isinstance(timeout, int) and 1 <= timeout <= 30

    steps = release_job["steps"]
    download_step = next(step for step in steps if step.get("uses") == "actions/download-artifact@v4")
    assert download_step["with"]["name"] == "double-check-pdf-windows"

    # Integrity verification before publishing release assets
    run_scripts = "\n".join(str(step["run"]) for step in steps if "run" in step)
    assert "sha256sum -c SHA256SUMS.txt" in run_scripts

    # GitHub Release publication attaches all 3 assets fail-closed
    gh_release = next(step for step in steps if step.get("uses") == "softprops/action-gh-release@v2")
    rel_with = gh_release["with"]
    assert rel_with["fail_on_unmatched_files"] is True
    assert rel_with["prerelease"] == "${{ contains(github.ref_name, '-') }}"
    files_spec = str(rel_with["files"])
    for asset in (
        "DoubleCheckPDF-Setup.exe",
        "DoubleCheckPDF-Windows-Portable.zip",
        "SHA256SUMS.txt",
    ):
        assert asset in files_spec, f"Release job missing asset {asset}"
