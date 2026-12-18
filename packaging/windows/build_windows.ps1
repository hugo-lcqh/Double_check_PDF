<#
.SYNOPSIS
    End-to-end 1-click Windows x64 build, test, smoke-test, and installer pipeline for Double Check PDF.

.DESCRIPTION
    Executes the complete Windows packaging workflow:
      1. Validates Python 3.13+ (x64), creates/updates .venv, installs `-e ".[dev]"` and
         `packaging/windows/requirements-build.txt` (pinned PyInstaller).
      2. Generates the multi-resolution Windows `.ico` offline via `generate_icon.py`.
      3. Stages and verifies pinned Tesseract OCR (`vie+eng`) via `fetch_tesseract.ps1`.
      4. Runs the full `pytest` suite against the staged Windows Tesseract OCR runtime.
      5. Builds the PyInstaller `--onedir` dual-EXE bundle (`DoubleCheckPDF.exe` + `pdfcheck.exe`).
      6. Copies bundled `tesseract/` (`vie+eng` + DLLs + license notices) into `dist/DoubleCheckPDF/tesseract/`.
      7. Executes live frozen `.exe` smoke tests (isolated from host PATH/TESSDATA_PREFIX):
         - Real Vietnamese+English scanned-PDF OCR comparison via `pdfcheck.exe compare`.
         - Live local server check via `DoubleCheckPDF.exe --headless --no-browser`
           (`GET /`, `GET /api/health`, `POST /api/compare`, and zero-orphan cleanup).
      8. Packages `dist/release/DoubleCheckPDF-Windows-Portable.zip`.
      9. Compiles `packaging/windows/installer.iss` via `ISCC.exe` into
         `dist/release/DoubleCheckPDF-Setup.exe` (and optionally runs `/VERYSILENT`
         install/uninstall verification with `-VerifyInstaller`).
     10. Generates `dist/release/SHA256SUMS.txt` (LF-terminated UTF-8 without BOM).

.PARAMETER PythonExe
    Optional explicit path to a Python 3.13+ executable.

.PARAMETER VenvDir
    Virtual environment directory (defaults to `<repo>\.venv`).

.PARAMETER TesseractCacheDir
    Optional offline directory passed to `fetch_tesseract.ps1 -LocalCacheDir`.

.PARAMETER AllowUnpinnedTesseract
    Explicit opt-in escape hatch forwarded to `fetch_tesseract.ps1 -AllowUnpinnedChecksum`
    during initial bootstrap before SHA-256 digests are committed to `tesseract-sources.json`.
    Default is fail-closed (`$false`).

.PARAMETER SevenZipPath
    Optional explicit path to `7z.exe` forwarded to `fetch_tesseract.ps1`.

.PARAMETER IsccPath
    Optional explicit path to Inno Setup compiler (`ISCC.exe`).

.PARAMETER SkipVenvInstall
    Skip `pip install` inside `.venv` when dependencies are already installed.

.PARAMETER SkipTests
    Skip running the full `pytest` suite before PyInstaller build.

.PARAMETER SkipSmokeTests
    Skip live `.exe` smoke tests (not recommended for release builds).

.PARAMETER SkipInstaller
    Skip Inno Setup (`ISCC.exe`) installer compilation.

.PARAMETER VerifyInstaller
    Run silent `/VERYSILENT` install -> smoke check -> `/VERYSILENT` uninstall verification
    against the newly built `DoubleCheckPDF-Setup.exe`.

.PARAMETER SmokeTestPort
    Loopback port used for the `DoubleCheckPDF.exe --headless` live smoke test (default: 18765).
#>
[CmdletBinding()]
param(
    [string]$PythonExe = "",
    [string]$VenvDir = "",
    [string]$TesseractCacheDir = "",
    [switch]$AllowUnpinnedTesseract,
    [string]$SevenZipPath = "",
    [string]$IsccPath = "",
    [switch]$SkipVenvInstall,
    [switch]$SkipTests,
    [switch]$SkipSmokeTests,
    [switch]$SkipInstaller,
    [switch]$VerifyInstaller,
    [ValidateRange(1024, 65535)]
    [int]$SmokeTestPort = 18765
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
if ([string]::IsNullOrWhiteSpace($VenvDir)) {
    $VenvDir = Join-Path $RepoRoot ".venv"
}

$BuildWindowsDir = Join-Path $RepoRoot "build\windows"
$IconPath = Join-Path $BuildWindowsDir "double_check_pdf.ico"
$StagedTesseractDir = Join-Path $BuildWindowsDir "tesseract"
$DistAppDir = Join-Path $RepoRoot "dist\DoubleCheckPDF"
$DistTesseractDir = Join-Path $DistAppDir "tesseract"
$ReleaseDir = Join-Path $RepoRoot "dist\release"
$PortableZipPath = Join-Path $ReleaseDir "DoubleCheckPDF-Windows-Portable.zip"
$SetupExePath = Join-Path $ReleaseDir "DoubleCheckPDF-Setup.exe"
$Sha256SumsPath = Join-Path $ReleaseDir "SHA256SUMS.txt"

$GenerateIconScript = Join-Path $PSScriptRoot "generate_icon.py"
$FetchTesseractScript = Join-Path $PSScriptRoot "fetch_tesseract.ps1"
$BuildRequirementsPath = Join-Path $PSScriptRoot "requirements-build.txt"
$PyInstallerSpecPath = Join-Path $PSScriptRoot "double_check_pdf.spec"
$InstallerIssPath = Join-Path $PSScriptRoot "installer.iss"

function Write-Step {
    param([Parameter(Mandatory = $true)][string]$Message)
    Write-Host ""
    Write-Host "========================================================================"
    Write-Host "[build-windows] $Message"
    Write-Host "========================================================================"
}

function Invoke-CheckedCommand {
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [string[]]$Arguments = @(),
        [string]$Description = ""
    )

    if ([string]::IsNullOrWhiteSpace($Description)) {
        $Description = "$Executable $($Arguments -join ' ')"
    }
    Write-Host "[exec] $Description"
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}: $Description"
    }
}

function Resolve-BasePython {
    param([string]$ExplicitPath = "")

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "Specified PythonExe does not exist: '$ExplicitPath'."
        }
        $candidates += @{ Exe = $ExplicitPath; Args = @() }
    }
    else {
        $venvCandidate = Join-Path $VenvDir "Scripts\python.exe"
        if (Test-Path -LiteralPath $venvCandidate -PathType Leaf) {
            $candidates += @{ Exe = $venvCandidate; Args = @() }
        }
        if (-not [string]::IsNullOrWhiteSpace($env:pythonLocation)) {
            $ciPy = Join-Path $env:pythonLocation "python.exe"
            if (Test-Path -LiteralPath $ciPy -PathType Leaf) {
                $candidates += @{ Exe = $ciPy; Args = @() }
            }
        }
        $pyLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
        if ($null -eq $pyLauncher) {
            $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
        }
        if ($null -ne $pyLauncher -and -not [string]::IsNullOrWhiteSpace($pyLauncher.Source)) {
            $candidates += @{ Exe = $pyLauncher.Source; Args = @("-3.13") }
        }
        foreach ($cmdName in @("python.exe", "python")) {
            $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
            if ($null -ne $cmd -and -not [string]::IsNullOrWhiteSpace($cmd.Source)) {
                $candidates += @{ Exe = $cmd.Source; Args = @() }
            }
        }
    }

    $probeCode = "import struct, sys; v = sys.version_info; print(str(v[0]) + '.' + str(v[1]) + '.' + str(v[2]) + '|' + str(struct.calcsize('P') * 8) + '|' + sys.executable)"
    foreach ($candidate in $candidates) {
        try {
            $probeArgs = @($candidate.Args) + @("-c", $probeCode)
            $rawLines = @(& $candidate.Exe @probeArgs 2>$null)
            $probeExit = if (Test-Path variable:LASTEXITCODE) { $LASTEXITCODE } else { 0 }
            $output = if ($rawLines.Count -gt 0) { [string]$rawLines[0] } else { "" }
            if ($probeExit -ne 0 -or [string]::IsNullOrWhiteSpace($output)) {
                Write-Warning "Probe for '$($candidate.Exe)' returned exit=$probeExit output='$output'."
                continue
            }
            $parts = $output.Trim().Split("|")
            if ($parts.Count -lt 3) {
                continue
            }
            $ver = [Version]$parts[0]
            $bits = [int]$parts[1]
            $resolvedExe = $parts[2]
            if ($ver -ge [Version]"3.13.0" -and $bits -eq 64) {
                Write-Host "[python] Selected Python $($parts[0]) (x64): $resolvedExe"
                return $resolvedExe
            }
            Write-Warning "Skipping Python $($parts[0]) (${bits}-bit) at '$resolvedExe' (requires Python 3.13+ x64)."
        }
        catch {
            Write-Warning "Probe exception for '$($candidate.Exe)': $($_.Exception.Message)"
            continue
        }
    }

    throw "Python 3.13+ (64-bit) is required. Install Python 3.13 x64 or pass -PythonExe."
}

function Resolve-IsccExecutable {
    param([string]$ExplicitPath = "")

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "Specified IsccPath does not exist: '$ExplicitPath'."
        }
        return $ExplicitPath
    }

    foreach ($cmdName in @("ISCC.exe", "ISCC")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($null -ne $cmd -and -not [string]::IsNullOrWhiteSpace($cmd.Source)) {
            return $cmd.Source
        }
    }

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace(${env:ProgramFiles(x86)})) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:ProgramFiles)) {
        $candidates += (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    }

    foreach ($candidate in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }

    throw (
        "Inno Setup 6 compiler (ISCC.exe) was not found. Install Inno Setup 6, " +
        "pass -IsccPath, or run with -SkipInstaller."
    )
}

function Assert-NoLingeringBundleProcesses {
    param([Parameter(Mandatory = $true)][string]$BundleRoot)

    $normalizedRoot = [System.IO.Path]::GetFullPath($BundleRoot).TrimEnd("\").ToLowerInvariant()
    $matching = @(
        Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $null -ne $_.ExecutablePath -and
            $_.ExecutablePath.ToLowerInvariant().StartsWith($normalizedRoot + "\")
        }
    )

    if ($matching.Count -gt 0) {
        $details = ($matching | ForEach-Object { "$($_.Name) (PID $($_.ProcessId))" }) -join ", "
        foreach ($proc in $matching) {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        }
        throw "Smoke test failed: lingering processes remained after shutdown: $details"
    }
}

function Invoke-LiveExeSmokeTests {
    param(
        [Parameter(Mandatory = $true)][string]$VenvPython,
        [Parameter(Mandatory = $true)][string]$BundleRoot,
        [Parameter(Mandatory = $true)][int]$Port
    )

    $guiExe = Join-Path $BundleRoot "DoubleCheckPDF.exe"
    $cliExe = Join-Path $BundleRoot "pdfcheck.exe"
    $smokeWorkDir = Join-Path $BuildWindowsDir "smoke-test"

    if (Test-Path -LiteralPath $smokeWorkDir) {
        Remove-Item -LiteralPath $smokeWorkDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $smokeWorkDir -Force | Out-Null

    $origPdf = Join-Path $smokeWorkDir "contract_orig_scan.pdf"
    $modPdf = Join-Path $smokeWorkDir "contract_mod_scan.pdf"
    $cliDiffJson = Join-Path $smokeWorkDir "cli_diff_report.json"
    $cliSameJson = Join-Path $smokeWorkDir "cli_same_report.json"
    $fixtureScript = Join-Path $smokeWorkDir "make_scanned_pdfs.py"
    $httpProbeScript = Join-Path $smokeWorkDir "verify_http_server.py"

    # Generate real image-only scanned PDFs with Vietnamese + English contract text.
    $fixtureCode = @'
import io
import os
import sys
from pathlib import Path

import fitz
from PIL import Image, ImageDraw, ImageFont


def load_font(size: int):
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    for name in ("arial.ttf", "segoeui.ttf", "tahoma.ttf", "times.ttf"):
        candidate = windir / "Fonts" / name
        if candidate.is_file():
            return ImageFont.truetype(str(candidate), size=size)
    return ImageFont.load_default()


def make_scanned_pdf(output_path: Path, lines: list[str]) -> None:
    img = Image.new("RGB", (1654, 720), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = load_font(44)
    y = 70
    for line in lines:
        draw.text((70, y), line, fill=(0, 0, 0), font=font)
        y += 95

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    doc = fitz.open()
    page = doc.new_page(width=595, height=260)
    page.insert_image(page.rect, stream=png_bytes)
    doc.save(str(output_path))
    doc.close()


orig_path = Path(sys.argv[1])
mod_path = Path(sys.argv[2])

make_scanned_pdf(
    orig_path,
    [
        "HOP DONG DICH VU - SERVICE CONTRACT",
        "Gia tri hop dong: 100.000.000 VND",
        "Thoi han thanh toan: 15 ngay ke tu ngay ky",
        "H\u1ee3p \u0111\u1ed3ng d\u1ecbch v\u1ee5 - Thanh to\u00e1n \u0111\u1ee3t 1",
    ],
)
make_scanned_pdf(
    mod_path,
    [
        "HOP DONG DICH VU - SERVICE CONTRACT",
        "Gia tri hop dong: 250.000.000 VND",
        "Thoi han thanh toan: 45 ngay ke tu ngay ky",
        "H\u1ee3p \u0111\u1ed3ng d\u1ecbch v\u1ee5 - Thanh to\u00e1n \u0111\u1ee3t 1",
    ],
)
'@
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($fixtureScript, $fixtureCode, $utf8NoBom)
    Invoke-CheckedCommand -Executable $VenvPython -Arguments @($fixtureScript, $origPdf, $modPdf) -Description "Generate synthetic Vietnamese+English scanned PDFs"

    # Isolate from staged PATH and host TESSDATA_PREFIX so frozen EXEs must resolve
    # their own side-by-side dist\DoubleCheckPDF\tesseract\ bundle.
    $savedPath = $env:PATH
    $savedTessdataPrefix = $env:TESSDATA_PREFIX
    $guiProc = $null

    try {
        $stagedNorm = [System.IO.Path]::GetFullPath($StagedTesseractDir).TrimEnd("\").ToLowerInvariant()
        $filteredPathEntries = @(
            ($savedPath -split ";") |
            Where-Object {
                -not [string]::IsNullOrWhiteSpace($_) -and
                $_.TrimEnd("\").ToLowerInvariant() -ne $stagedNorm
            }
        )
        $env:PATH = ($filteredPathEntries -join ";")
        Remove-Item Env:TESSDATA_PREFIX -ErrorAction SilentlyContinue

        # 1. CLI smoke test: version check
        Invoke-CheckedCommand -Executable $cliExe -Arguments @("--version") -Description "pdfcheck.exe --version"

        # 2. CLI smoke test: identical scanned PDFs with forced vie+eng OCR (OCR caps verdict at REVIEW_REQUIRED, exits 0 under --fail-on high)
        Invoke-CheckedCommand `
            -Executable $cliExe `
            -Arguments @("compare", $origPdf, $origPdf, "--ocr", "force", "--ocr-lang", "vie+eng", "--fail-on", "high", "--output-json", $cliSameJson, "--quiet") `
            -Description "pdfcheck.exe compare (identical scanned PDF, --ocr force --ocr-lang vie+eng)"

        if (-not (Test-Path -LiteralPath $cliSameJson -PathType Leaf)) {
            throw "Smoke test failed: CLI JSON report missing at '$cliSameJson'."
        }
        $sameReport = Get-Content -LiteralPath $cliSameJson -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($sameReport.verdict -notin @("REVIEW_REQUIRED", "SAFE_EXACT_MATCH")) {
            throw "Smoke test failed: expected REVIEW_REQUIRED/SAFE_EXACT_MATCH for identical scanned PDF, got '$($sameReport.verdict)'."
        }
        if (@($sameReport.changes).Count -ne 0) {
            throw "Smoke test failed: expected 0 text changes for identical scanned PDF, got $(@($sameReport.changes).Count)."
        }
        if (@($sameReport.metadata.ocr_used_pages).Count -eq 0) {
            throw "Smoke test failed: pdfcheck.exe did not record OCR usage on scanned PDF."
        }
        if ($sameReport.metadata.ocr_lang -ne "vie+eng") {
            throw "Smoke test failed: expected ocr_lang 'vie+eng', got '$($sameReport.metadata.ocr_lang)'."
        }
        Write-Host "[smoke-test] pdfcheck.exe identical OCR check passed (ocr_used_pages=$($sameReport.metadata.ocr_used_pages -join ','))"

        # 3. CLI smoke test: differing scanned PDFs with forced vie+eng OCR (must exit 1 and report changes)
        Write-Host "[exec] pdfcheck.exe compare (diff scanned PDF, --ocr force --ocr-lang vie+eng)"
        & $cliExe compare $origPdf $modPdf --ocr force --ocr-lang vie+eng --output-json $cliDiffJson --fail-on any --quiet
        $diffExitCode = $LASTEXITCODE
        if ($diffExitCode -ne 1) {
            throw "Smoke test failed: expected exit code 1 for differing scanned PDFs, got $diffExitCode."
        }
        if (-not (Test-Path -LiteralPath $cliDiffJson -PathType Leaf)) {
            throw "Smoke test failed: CLI diff JSON report missing at '$cliDiffJson'."
        }
        $diffReport = Get-Content -LiteralPath $cliDiffJson -Raw -Encoding UTF8 | ConvertFrom-Json
        if (@($diffReport.metadata.ocr_used_pages).Count -eq 0) {
            throw "Smoke test failed: pdfcheck.exe diff run did not record OCR usage."
        }
        if (@($diffReport.changes).Count -eq 0) {
            throw "Smoke test failed: pdfcheck.exe OCR diff run detected zero text changes."
        }
        Write-Host "[smoke-test] pdfcheck.exe OCR diff check passed (changes=$(@($diffReport.changes).Count), verdict=$($diffReport.verdict))"

        $docxSmokeScript = Join-Path $smokeWorkDir "verify_docx_auto.py"
        $docxSmokeCode = @'
import subprocess
import sys
from pathlib import Path

import pymupdf

from pdf_checker.docx_converter import detect_docx_converter
from pdf_checker.models import ComparisonReport


def validate_auto_docx_result(metadata, converter):
    if metadata.docx_mode != "auto":
        raise SystemExit(f"Expected auto DOCX mode, got {metadata.docx_mode}")
    if metadata.comparison_mode == "docx_vs_pdf":
        if metadata.docx_converter_engine is not None or metadata.checks.visual_status != "skipped_docx_source":
            raise SystemExit(f"Invalid auto DOCX text fallback metadata: {metadata}")
    elif (
        metadata.comparison_mode != "docx_via_pdf"
        or not converter.available
        or metadata.docx_converter_engine != converter.engine
        or metadata.checks.visual_status not in ("completed", "disabled")
    ):
        raise SystemExit(f"Unexpected auto DOCX result (detected converter: {converter.engine}): {metadata}")


cli, fixture, work_dir = map(Path, sys.argv[1:])
target_pdf = work_dir / "contract_word_export.pdf"
report_path = work_dir / "cli_docx_report.json"

with pymupdf.open() as document:
    page = document.new_page()
    page.insert_text((72, 72), "Service contract for the Windows smoke test.")
    document.save(target_pdf)

converter = detect_docx_converter()
process = subprocess.run(
    [str(cli), "compare", str(fixture), str(target_pdf), "--docx-mode", "auto",
     "--fail-on", "critical", "--output-json", str(report_path), "--quiet"],
    timeout=120,
    check=False,
)
if process.returncode not in (0, 1):
    raise SystemExit(f"pdfcheck.exe DOCX smoke test exited {process.returncode}")
report = ComparisonReport.model_validate_json(report_path.read_bytes())
validate_auto_docx_result(report.metadata, converter)
print(f"[smoke-test] pdfcheck.exe auto DOCX check passed ({report.metadata.comparison_mode})")
'@
        [System.IO.File]::WriteAllText($docxSmokeScript, $docxSmokeCode, $utf8NoBom)
        $docxFixture = Join-Path $RepoRoot "tests\fixtures\windows-smoke-contract.docx"
        Invoke-CheckedCommand `
            -Executable $VenvPython `
            -Arguments @($docxSmokeScript, $cliExe, $docxFixture, $smokeWorkDir) `
            -Description "Live pdfcheck.exe smoke test (DOCX auto)"

        # 4. GUI executable smoke test: headless local server (/ , /api/health, /api/compare)
        Write-Host "[smoke-test] Starting DoubleCheckPDF.exe --headless --no-browser --host 127.0.0.1 --port $Port"
        $guiProc = Start-Process `
            -FilePath $guiExe `
            -ArgumentList @("--headless", "--no-browser", "--host", "127.0.0.1", "--port", "$Port") `
            -WorkingDirectory $BundleRoot `
            -PassThru

        $probeCode = @'
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

base_url = sys.argv[1].rstrip("/")
orig_pdf = Path(sys.argv[2])
mod_pdf = Path(sys.argv[3])

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 1. Poll /api/health
health_payload = None
deadline = time.monotonic() + 30.0
last_err = None
while time.monotonic() < deadline:
    try:
        with opener.open(f"{base_url}/api/health", timeout=3.0) as resp:
            if resp.status == 200:
                health_payload = json.loads(resp.read().decode("utf-8"))
                break
    except Exception as exc:
        last_err = exc
    time.sleep(0.25)

if health_payload is None:
    raise SystemExit(f"Timed out waiting for {base_url}/api/health: {last_err}")

assert health_payload.get("status") == "ok", f"Unexpected health status: {health_payload}"
assert health_payload.get("tesseract_available") is True, f"Bundled Tesseract unavailable: {health_payload}"
langs = set(health_payload.get("tesseract_languages", []))
assert {"vie", "eng"}.issubset(langs), f"Missing vie/eng in bundled Tesseract languages: {sorted(langs)}"

# 2. Verify GET / serves offline Web UI HTML
with opener.open(f"{base_url}/", timeout=5.0) as resp:
    assert resp.status == 200, f"GET / returned {resp.status}"
    html = resp.read().decode("utf-8", errors="replace")
    assert "Double Check PDF" in html, "GET / did not serve expected Double Check PDF UI"

# 3. Verify POST /api/compare with multipart scanned PDFs and same-origin Origin header
boundary = "----DoubleCheckPDFSmokeBoundary987654321"
chunks = []

def add_field(name: str, value: str) -> None:
    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
    chunks.append(f"{value}\r\n".encode("utf-8"))

def add_file(name: str, filename: str, data: bytes) -> None:
    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n".encode("ascii")
    )
    chunks.append(data)
    chunks.append(b"\r\n")

add_file("original_file", orig_pdf.name, orig_pdf.read_bytes())
add_file("modified_file", mod_pdf.name, mod_pdf.read_bytes())
add_field("ocr_mode", "force")
add_field("ocr_lang", "vie+eng")
chunks.append(f"--{boundary}--\r\n".encode("ascii"))
body = b"".join(chunks)

req = urllib.request.Request(
    f"{base_url}/api/compare",
    data=body,
    method="POST",
    headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Origin": base_url,
    },
)
with opener.open(req, timeout=60.0) as resp:
    assert resp.status == 200, f"POST /api/compare returned {resp.status}"
    compare_payload = json.loads(resp.read().decode("utf-8"))

assert compare_payload.get("metadata", {}).get("ocr_used_pages"), (
    f"POST /api/compare did not execute OCR: {compare_payload.get('metadata')}"
)
assert compare_payload.get("changes"), "POST /api/compare detected zero changes on modified scanned PDF"
print(
    f"[smoke-test] HTTP live check OK: tesseract_languages={sorted(langs)}, "
    f"verdict={compare_payload.get('verdict')}, changes={len(compare_payload.get('changes', []))}"
)
'@
        [System.IO.File]::WriteAllText($httpProbeScript, $probeCode, $utf8NoBom)
        Invoke-CheckedCommand `
            -Executable $VenvPython `
            -Arguments @($httpProbeScript, "http://127.0.0.1:$Port", $origPdf, $modPdf) `
            -Description "Live HTTP smoke test (GET /, GET /api/health, POST /api/compare)"
    }
    finally {
        if ($null -ne $guiProc) {
            try {
                if (-not $guiProc.HasExited) {
                    Write-Host "[smoke-test] Stopping DoubleCheckPDF.exe (PID $($guiProc.Id))"
                    & taskkill.exe /PID $guiProc.Id /T /F 2>$null | Out-Null
                    $guiProc.WaitForExit(10000) | Out-Null
                }
            }
            catch {
                Stop-Process -Id $guiProc.Id -Force -ErrorAction SilentlyContinue
            }
        }
        $env:PATH = $savedPath
        if ($null -eq $savedTessdataPrefix) {
            Remove-Item Env:TESSDATA_PREFIX -ErrorAction SilentlyContinue
        }
        else {
            $env:TESSDATA_PREFIX = $savedTessdataPrefix
        }
    }

    Start-Sleep -Milliseconds 500
    Assert-NoLingeringBundleProcesses -BundleRoot $BundleRoot
    Write-Host "[smoke-test] Verified zero lingering processes from '$BundleRoot'."
}

function Invoke-SilentInstallerVerification {
    param([Parameter(Mandatory = $true)][string]$SetupPath)

    $verifyInstallDir = Join-Path $BuildWindowsDir "install-verify"
    if (Test-Path -LiteralPath $verifyInstallDir) {
        Remove-Item -LiteralPath $verifyInstallDir -Recurse -Force
    }

    Write-Host "[verify-installer] Running silent install into '$verifyInstallDir'"
    $installArgs = @(
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/DIR=`"$verifyInstallDir`""
    )
    $installProc = Start-Process -FilePath $SetupPath -ArgumentList $installArgs -Wait -PassThru
    if ($installProc.ExitCode -ne 0) {
        throw "Silent installer failed with exit code $($installProc.ExitCode)."
    }

    $expectedInstalledFiles = @(
        "DoubleCheckPDF.exe",
        "pdfcheck.exe",
        "_internal\pdf_checker\static\index.html",
        "tesseract\tesseract.exe",
        "tesseract\tessdata\vie.traineddata",
        "tesseract\tessdata\eng.traineddata",
        "unins000.exe"
    )
    foreach ($relPath in $expectedInstalledFiles) {
        $fullPath = Join-Path $verifyInstallDir $relPath
        if (-not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
            throw "Silent installer verification failed: missing installed file '$relPath'."
        }
    }

    $installedCli = Join-Path $verifyInstallDir "pdfcheck.exe"
    Invoke-CheckedCommand -Executable $installedCli -Arguments @("--version") -Description "Installed pdfcheck.exe --version"

    $uninstaller = Join-Path $verifyInstallDir "unins000.exe"
    Write-Host "[verify-installer] Running silent uninstall from '$verifyInstallDir'"
    $uninstallProc = Start-Process `
        -FilePath $uninstaller `
        -ArgumentList @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART") `
        -Wait `
        -PassThru
    if ($uninstallProc.ExitCode -ne 0) {
        throw "Silent uninstaller failed with exit code $($uninstallProc.ExitCode)."
    }

    # Allow Inno Setup's background uninstaller stub a brief moment to remove itself.
    $deadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $deadline) {
        if (
            -not (Test-Path -LiteralPath (Join-Path $verifyInstallDir "DoubleCheckPDF.exe")) -and
            -not (Test-Path -LiteralPath (Join-Path $verifyInstallDir "pdfcheck.exe"))
        ) {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    if (
        (Test-Path -LiteralPath (Join-Path $verifyInstallDir "DoubleCheckPDF.exe")) -or
        (Test-Path -LiteralPath (Join-Path $verifyInstallDir "pdfcheck.exe"))
    ) {
        throw "Silent uninstaller verification failed: executables still present in '$verifyInstallDir'."
    }
    if (Test-Path -LiteralPath $verifyInstallDir) {
        Remove-Item -LiteralPath $verifyInstallDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Host "[verify-installer] Silent install & uninstall verification passed."
}

# ---------------------------------------------------------------------------
# Main Build Pipeline
# ---------------------------------------------------------------------------

Push-Location $RepoRoot
try {
    # Step 1: Validate Python 3.13+ (x64) & prepare .venv
    Write-Step "1/10 -- Validate Python 3.13+ & prepare virtual environment"
    $venvPython = Join-Path $VenvDir "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        $basePython = Resolve-BasePython -ExplicitPath $PythonExe
        Invoke-CheckedCommand -Executable $basePython -Arguments @("-m", "venv", $VenvDir) -Description "Create virtual environment at $VenvDir"
    }
    else {
        $null = Resolve-BasePython -ExplicitPath $venvPython
    }

    if (-not $SkipVenvInstall) {
        Invoke-CheckedCommand `
            -Executable $venvPython `
            -Arguments @("-m", "pip", "install", "-e", ".[dev]", "-r", $BuildRequirementsPath) `
            -Description "Install project dev & Windows packaging dependencies"
    }

    $appVersion = (& $venvPython -c "import pdf_checker; print(pdf_checker.__version__)" | Select-Object -First 1).Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($appVersion)) {
        throw "Failed to read package version from pdf_checker.__version__."
    }
    $appDisplayVersion = $appVersion -replace 'b(\d+)$', '-beta.$1'
    $appNumericVersion = ($appVersion -replace 'b\d+$', '') + '.0'
    Write-Host "[version] Double Check PDF v$appDisplayVersion"

    # Step 2: Offline icon generation
    Write-Step "2/10 -- Generate multi-resolution Windows icon offline"
    New-Item -ItemType Directory -Path $BuildWindowsDir -Force | Out-Null
    Invoke-CheckedCommand `
        -Executable $venvPython `
        -Arguments @($GenerateIconScript, "--output", $IconPath) `
        -Description "Generate Windows .ico via generate_icon.py"
    if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) {
        throw "Icon generation failed: '$IconPath' was not created."
    }
    $env:DOUBLE_CHECK_PDF_ICON = $IconPath

    # Step 3: Fetch & stage pinned Tesseract OCR (vie+eng)
    Write-Step "3/10 -- Fetch & verify pinned Tesseract OCR (vie+eng)"
    $fetchParams = @{
        OutputDir = $StagedTesseractDir
    }
    if (-not [string]::IsNullOrWhiteSpace($TesseractCacheDir)) {
        $fetchParams["LocalCacheDir"] = $TesseractCacheDir
    }
    if (-not [string]::IsNullOrWhiteSpace($SevenZipPath)) {
        $fetchParams["SevenZipPath"] = $SevenZipPath
    }
    if ($AllowUnpinnedTesseract) {
        $fetchParams["AllowUnpinnedChecksum"] = $true
    }
    & $FetchTesseractScript @fetchParams

    $stagedTessdataDir = Join-Path $StagedTesseractDir "tessdata"
    foreach ($reqFile in @(
        (Join-Path $StagedTesseractDir "tesseract.exe"),
        (Join-Path $stagedTessdataDir "vie.traineddata"),
        (Join-Path $stagedTessdataDir "eng.traineddata")
    )) {
        if (-not (Test-Path -LiteralPath $reqFile -PathType Leaf)) {
            throw "Tesseract staging incomplete: missing '$reqFile'."
        }
    }

    $env:PATH = "$StagedTesseractDir;$env:PATH"
    $env:TESSDATA_PREFIX = $stagedTessdataDir
    Write-Host "[tesseract] Configured PATH and TESSDATA_PREFIX='$stagedTessdataDir' for pytest"

    # Step 4: Full pytest suite
    Write-Step "4/10 -- Run full pytest suite (including real Windows Tesseract vie+eng tests)"
    if (-not $SkipTests) {
        Invoke-CheckedCommand -Executable $venvPython -Arguments @("-m", "pytest", "-v") -Description "Run full pytest test suite"
    }
    else {
        Write-Warning "Skipping pytest because -SkipTests was specified."
    }

    # Step 5: PyInstaller --onedir dual-EXE build
    Write-Step "5/10 -- Build PyInstaller --onedir dual-EXE bundle"
    Invoke-CheckedCommand `
        -Executable $venvPython `
        -Arguments @("-m", "PyInstaller", "--noconfirm", "--clean", $PyInstallerSpecPath) `
        -Description "PyInstaller build (double_check_pdf.spec)"

    foreach ($bundleFile in @(
        (Join-Path $DistAppDir "DoubleCheckPDF.exe"),
        (Join-Path $DistAppDir "pdfcheck.exe"),
        (Join-Path $DistAppDir "_internal\pdf_checker\static\index.html")
    )) {
        if (-not (Test-Path -LiteralPath $bundleFile -PathType Leaf)) {
            throw "PyInstaller build output missing expected file: '$bundleFile'."
        }
    }

    # Step 6: Copy bundled Tesseract into dist\DoubleCheckPDF\tesseract\
    Write-Step "6/10 -- Bundle Tesseract OCR runtime into dist\DoubleCheckPDF\tesseract"
    if (Test-Path -LiteralPath $DistTesseractDir) {
        Remove-Item -LiteralPath $DistTesseractDir -Recurse -Force
    }
    Copy-Item -LiteralPath $StagedTesseractDir -Destination $DistTesseractDir -Recurse -Force

    foreach ($bundledOcrFile in @(
        (Join-Path $DistTesseractDir "tesseract.exe"),
        (Join-Path $DistTesseractDir "tessdata\vie.traineddata"),
        (Join-Path $DistTesseractDir "tessdata\eng.traineddata")
    )) {
        if (-not (Test-Path -LiteralPath $bundledOcrFile -PathType Leaf)) {
            throw "Bundled Tesseract missing required file: '$bundledOcrFile'."
        }
    }
    $licenseFiles = @(Get-ChildItem -LiteralPath $DistTesseractDir -File | Where-Object { $_.Name -match '^(COPYING|LICENSE|AUTHORS|NOTICE)' })
    if ($licenseFiles.Count -eq 0) {
        Write-Warning "No Tesseract license notice file found in '$DistTesseractDir'."
    }
    else {
        Write-Host "[tesseract] Bundled license notices: $(($licenseFiles | ForEach-Object { $_.Name }) -join ', ')"
    }

    # Step 7: Live frozen EXE smoke tests
    Write-Step "7/10 -- Execute live EXE smoke tests (pdfcheck.exe OCR + DoubleCheckPDF.exe HTTP)"
    if (-not $SkipSmokeTests) {
        Invoke-LiveExeSmokeTests -VenvPython $venvPython -BundleRoot $DistAppDir -Port $SmokeTestPort
    }
    else {
        Write-Warning "Skipping live EXE smoke tests because -SkipSmokeTests was specified."
    }

    # Step 8: Portable ZIP package
    Write-Step "8/10 -- Create portable ZIP archive"
    New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
    if (Test-Path -LiteralPath $PortableZipPath) {
        Remove-Item -LiteralPath $PortableZipPath -Force
    }
    Compress-Archive -Path $DistAppDir -DestinationPath $PortableZipPath -CompressionLevel Optimal -Force
    if (-not (Test-Path -LiteralPath $PortableZipPath -PathType Leaf)) {
        throw "Failed to create portable archive at '$PortableZipPath'."
    }
    Write-Host "[release] Created $PortableZipPath"

    # Step 9: Inno Setup installer compilation (+ optional silent install verification)
    Write-Step "9/10 -- Compile Inno Setup installer (DoubleCheckPDF-Setup.exe)"
    $releaseArtifacts = @($PortableZipPath)
    if (-not $SkipInstaller) {
        $isccExe = Resolve-IsccExecutable -ExplicitPath $IsccPath
        if (Test-Path -LiteralPath $SetupExePath) {
            Remove-Item -LiteralPath $SetupExePath -Force
        }
        Invoke-CheckedCommand `
            -Executable $isccExe `
            -Arguments @(
                "/DMyAppVersion=$appDisplayVersion",
                "/DMyAppVersionNumeric=$appNumericVersion",
                "/DMyDistDir=$DistAppDir",
                "/DMyOutputDir=$ReleaseDir",
                "/DMyIconFile=$IconPath",
                $InstallerIssPath
            ) `
            -Description "Compile installer.iss with ISCC.exe"

        if (-not (Test-Path -LiteralPath $SetupExePath -PathType Leaf)) {
            throw "Inno Setup compiler did not emit '$SetupExePath'."
        }
        Write-Host "[release] Created $SetupExePath"
        $releaseArtifacts = @($SetupExePath, $PortableZipPath)

        if ($VerifyInstaller) {
            Invoke-SilentInstallerVerification -SetupPath $SetupExePath
        }
    }
    else {
        Write-Warning "Skipping Inno Setup installer build because -SkipInstaller was specified."
    }

    # Step 10: Write SHA256SUMS.txt (GNU sha256sum compatible: lowercase hex + two spaces + filename, LF)
    Write-Step "10/10 -- Write SHA256SUMS.txt"
    $sumLines = @()
    foreach ($artifactPath in $releaseArtifacts) {
        $digest = (Get-FileHash -LiteralPath $artifactPath -Algorithm SHA256).Hash.ToLowerInvariant()
        $fileName = [System.IO.Path]::GetFileName($artifactPath)
        $sumLines += "$digest  $fileName"
    }
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($Sha256SumsPath, (($sumLines -join "`n") + "`n"), $utf8NoBom)
    Write-Host "[release] Wrote $Sha256SumsPath"
    foreach ($line in $sumLines) {
        Write-Host "  $line"
    }

    Write-Host ""
    Write-Host "[build-windows] SUCCESS -- Release outputs ready in '$ReleaseDir'."
}
finally {
    Pop-Location
}
