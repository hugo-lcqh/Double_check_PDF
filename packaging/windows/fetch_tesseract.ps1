<#
.SYNOPSIS
    Downloads/stages and verifies pinned Windows x64 Tesseract OCR + vie/eng tessdata.

.DESCRIPTION
    Reads packaging/windows/tesseract-sources.json, enforces HTTPS TLS 1.2+, verifies
    SHA-256 digests fail-closed via Get-FileHash, extracts the UB-Mannheim NSIS installer
    silently without Admin privileges using 7z.exe, retains only runtime binaries/DLLs,
    license notices, and vie+eng tessdata, strips unused bloat, and smoke-tests
    tesseract.exe --version and --list-langs.

.PARAMETER ManifestPath
    Path to tesseract-sources.json (defaults to script directory).

.PARAMETER OutputDir
    Final staged Tesseract directory (defaults to build\windows\tesseract).

.PARAMETER WorkDir
    Scratch working directory for downloads and extraction.

.PARAMETER LocalCacheDir
    Optional offline directory containing pre-downloaded artifacts matching manifest filenames.

.PARAMETER ResolveChecksums
    Downloads/reads all manifest artifacts, computes exact SHA-256 digests, writes them back
    to tesseract-sources.json (UTF-8 without BOM), and exits cleanly.

.PARAMETER AllowUnpinnedChecksum
    Explicit opt-in escape hatch allowing empty SHA-256 entries during initial bootstrap.
    Any non-empty SHA-256 entry is STILL strictly verified and fails closed on mismatch.

.PARAMETER SevenZipPath
    Optional explicit path to 7z.exe.

.PARAMETER SkipSmokeTest
    Skip running tesseract.exe --version / --list-langs verification (not recommended).
#>
[CmdletBinding()]
param(
    [string]$ManifestPath = (Join-Path $PSScriptRoot "tesseract-sources.json"),
    [string]$OutputDir = "",
    [string]$WorkDir = "",
    [string]$LocalCacheDir = "",
    [switch]$ResolveChecksums,
    [switch]$AllowUnpinnedChecksum,
    [string]$SevenZipPath = "",
    [switch]$SkipSmokeTest
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$Sha256HexPattern = '^[0-9a-fA-F]{64}$'

# Enforce TLS 1.2+ (and TLS 1.3 where supported by .NET runtime); never permit legacy TLS/SSL.
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if ([Enum]::GetNames([Net.SecurityProtocolType]) -contains "Tls13") {
    [Net.ServicePointManager]::SecurityProtocol = (
        [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls13
    )
}

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $OutputDir = Join-Path $RepoRoot "build\windows\tesseract"
}
if ([string]::IsNullOrWhiteSpace($WorkDir)) {
    $WorkDir = Join-Path $RepoRoot "build\windows\tesseract-work"
}

function Assert-SafeFilename {
    param([Parameter(Mandatory = $true)][string]$Filename)

    if ([string]::IsNullOrWhiteSpace($Filename)) {
        throw "Artifact filename must not be empty."
    }
    if ($Filename -match '[\\/]' -or $Filename -match '\.\.' -or [System.IO.Path]::IsPathRooted($Filename)) {
        throw "Unsafe artifact filename rejected (path traversal risk): '$Filename'."
    }
}

function Assert-HttpsUrl {
    param([Parameter(Mandatory = $true)][string]$Url)

    $uri = $null
    if (-not [System.Uri]::TryCreate($Url, [System.UriKind]::Absolute, [ref]$uri)) {
        throw "Invalid artifact URL in manifest: '$Url'."
    }
    if ($uri.Scheme -ne "https") {
        throw "Fail-closed: artifact URL must use HTTPS (got '$($uri.Scheme)'): '$Url'."
    }
}

function Get-ArtifactFile {
    param(
        [Parameter(Mandatory = $true)]$Artifact,
        [Parameter(Mandatory = $true)][string]$DownloadDir,
        [string]$CacheDir = ""
    )

    Assert-SafeFilename -Filename $Artifact.filename
    Assert-HttpsUrl -Url $Artifact.url

    $destPath = Join-Path $DownloadDir $Artifact.filename

    if (-not [string]::IsNullOrWhiteSpace($CacheDir)) {
        if (-not (Test-Path -LiteralPath $CacheDir -PathType Container)) {
            throw "LocalCacheDir does not exist or is not a directory: '$CacheDir'."
        }
        $cachedFile = Join-Path $CacheDir $Artifact.filename
        if (-not (Test-Path -LiteralPath $cachedFile -PathType Leaf)) {
            throw "Required artifact '$($Artifact.filename)' not found in LocalCacheDir '$CacheDir'."
        }
        Copy-Item -LiteralPath $cachedFile -Destination $destPath -Force
        Write-Host "[offline-cache] Loaded $($Artifact.filename) from $CacheDir"
        return $destPath
    }

    $partPath = "$destPath.part"
    if (Test-Path -LiteralPath $partPath) {
        Remove-Item -LiteralPath $partPath -Force
    }

    Write-Host "[download] Fetching $($Artifact.filename) from $($Artifact.url)"
    try {
        Invoke-WebRequest `
            -Uri $Artifact.url `
            -OutFile $partPath `
            -UseBasicParsing `
            -MaximumRedirection 5 `
            -TimeoutSec 180
        Move-Item -LiteralPath $partPath -Destination $destPath -Force
    }
    catch {
        if (Test-Path -LiteralPath $partPath) {
            Remove-Item -LiteralPath $partPath -Force -ErrorAction SilentlyContinue
        }
        throw "Failed to download '$($Artifact.filename)' from '$($Artifact.url)': $($_.Exception.Message)"
    }

    return $destPath
}

function Verify-ArtifactSha256 {
    param(
        [Parameter(Mandatory = $true)]$Artifact,
        [Parameter(Mandatory = $true)][string]$FilePath,
        [switch]$ResolveMode,
        [switch]$AllowUnpinned
    )

    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
        throw "Artifact file missing before SHA-256 verification: '$FilePath'."
    }

    $actualHash = (Get-FileHash -LiteralPath $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $expectedRaw = ""
    if ($null -ne $Artifact.PSObject.Properties["sha256"] -and $null -ne $Artifact.sha256) {
        $expectedRaw = [string]$Artifact.sha256
    }
    $expectedHash = $expectedRaw.Trim().ToLowerInvariant()

    if ($ResolveMode) {
        Write-Host "[resolve-sha256] $($Artifact.filename) = $actualHash"
        $Artifact | Add-Member -MemberType NoteProperty -Name "sha256" -Value $actualHash -Force
        return $actualHash
    }

    if ([string]::IsNullOrWhiteSpace($expectedHash)) {
        if ($AllowUnpinned) {
            Write-Warning (
                "UNPINNED CHECKSUM ALLOWED: '$($Artifact.filename)' has no pinned sha256 in " +
                "tesseract-sources.json (computed: $actualHash). Run with -ResolveChecksums and commit hashes."
            )
            return $actualHash
        }
        throw (
            "Fail-closed: missing pinned SHA-256 digest for '$($Artifact.filename)' in '$ManifestPath'. " +
            "Computed SHA-256: $actualHash. Populate digests via '-ResolveChecksums' or supply pinned hashes."
        )
    }

    if ($expectedHash -notmatch $Sha256HexPattern) {
        throw (
            "Fail-closed: malformed SHA-256 digest for '$($Artifact.filename)' in '$ManifestPath' " +
            "(expected 64 hex characters, got '$expectedRaw')."
        )
    }

    if ($actualHash -ne $expectedHash) {
        throw (
            "Fail-closed: SHA-256 mismatch for '$($Artifact.filename)'. " +
            "Expected: $expectedHash | Actual: $actualHash"
        )
    }

    Write-Host "[verified-sha256] $($Artifact.filename) OK ($actualHash)"
    return $actualHash
}

function Resolve-SevenZipExecutable {
    param([string]$ExplicitPath = "")

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "Specified SevenZipPath does not exist: '$ExplicitPath'."
        }
        return $ExplicitPath
    }

    foreach ($cmdName in @("7z.exe", "7z")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($null -ne $cmd -and -not [string]::IsNullOrWhiteSpace($cmd.Source)) {
            return $cmd.Source
        }
    }

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:ProgramFiles)) {
        $candidates += (Join-Path $env:ProgramFiles "7-Zip\7z.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace(${env:ProgramFiles(x86)})) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} "7-Zip\7z.exe")
    }
    $candidates += "C:\ProgramData\chocolatey\tools\7z.exe"
    foreach ($candidate in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }

    throw (
        "7-Zip (7z.exe) is required to extract the UB-Mannheim Tesseract installer silently " +
        "without Admin rights. Install 7-Zip or pass -SevenZipPath."
    )
}

function Invoke-SmokeTestTesseract {
    param(
        [Parameter(Mandatory = $true)][string]$StagedRoot,
        [Parameter(Mandatory = $true)][string[]]$RequiredLanguages
    )

    $tesseractExe = Join-Path $StagedRoot "tesseract.exe"
    $tessdataDir = Join-Path $StagedRoot "tessdata"
    if (-not (Test-Path -LiteralPath $tesseractExe -PathType Leaf)) {
        throw "Smoke test failed: tesseract.exe missing at '$tesseractExe'."
    }
    if (-not (Test-Path -LiteralPath $tessdataDir -PathType Container)) {
        throw "Smoke test failed: tessdata directory missing at '$tessdataDir'."
    }

    $previousTessdataPrefix = $env:TESSDATA_PREFIX
    try {
        $env:TESSDATA_PREFIX = $tessdataDir

        $versionOutput = & $tesseractExe --version 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "Smoke test failed: tesseract.exe --version exited with code $LASTEXITCODE. Output: $($versionOutput -join ' ')"
        }
        Write-Host "[smoke-test] $($versionOutput | Select-Object -First 1)"

        $langsOutput = & $tesseractExe --list-langs 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "Smoke test failed: tesseract.exe --list-langs exited with code $LASTEXITCODE. Output: $($langsOutput -join ' ')"
        }

        $detectedLangs = @(
            $langsOutput |
            ForEach-Object { ([string]$_).Trim() } |
            Where-Object {
                -not [string]::IsNullOrWhiteSpace($_) -and
                $_ -notmatch '^List of available languages' -and
                $_ -match '^[a-zA-Z0-9_-]+$'
            }
        )

        foreach ($lang in $RequiredLanguages) {
            if ($detectedLangs -notcontains $lang) {
                throw (
                    "Smoke test failed: required OCR language '$lang' was not reported by " +
                    "'tesseract.exe --list-langs'. Detected: [$($detectedLangs -join ', ')]"
                )
            }
        }

        Write-Host "[smoke-test] tesseract.exe --list-langs OK: $($detectedLangs -join ', ')"
    }
    finally {
        if ($null -eq $previousTessdataPrefix) {
            Remove-Item Env:TESSDATA_PREFIX -ErrorAction SilentlyContinue
        }
        else {
            $env:TESSDATA_PREFIX = $previousTessdataPrefix
        }
    }
}

# ---------------------------------------------------------------------------
# Main Execution
# ---------------------------------------------------------------------------

if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
    throw "Tesseract sources manifest not found: '$ManifestPath'."
}

$manifest = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if (
    $null -eq $manifest.PSObject.Properties["artifacts"] -or
    $null -eq $manifest.artifacts -or
    $null -eq $manifest.artifacts.PSObject.Properties["installer"] -or
    $null -eq $manifest.artifacts.installer -or
    $null -eq $manifest.artifacts.PSObject.Properties["tessdata"] -or
    $null -eq $manifest.artifacts.tessdata
) {
    throw "Invalid tesseract-sources.json schema: missing 'artifacts.installer' or 'artifacts.tessdata'."
}

$requiredLanguages = @()
if ($null -ne $manifest.PSObject.Properties["required_languages"] -and $null -ne $manifest.required_languages) {
    $requiredLanguages = @($manifest.required_languages)
}
if ($requiredLanguages.Count -eq 0) {
    $requiredLanguages = @("vie", "eng")
}
foreach ($mandatoryLang in @("vie", "eng")) {
    if ($requiredLanguages -notcontains $mandatoryLang) {
        throw "Invalid manifest: required_languages must include '$mandatoryLang'."
    }
}

$installerArtifact = $manifest.artifacts.installer
$tessdataArtifacts = @($manifest.artifacts.tessdata)

foreach ($mandatoryLang in $requiredLanguages) {
    $matched = @($tessdataArtifacts | Where-Object { $_.language -eq $mandatoryLang })
    if ($matched.Count -eq 0) {
        throw "Invalid manifest: missing tessdata entry for required language '$mandatoryLang'."
    }
}

$downloadDir = Join-Path $WorkDir "downloads"
$extractDir = Join-Path $WorkDir "extracted"
$stagingDir = Join-Path $WorkDir "staged"

New-Item -ItemType Directory -Path $downloadDir -Force | Out-Null

# 1. Acquire and verify installer + required tessdata artifacts fail-closed.
$installerPath = Get-ArtifactFile -Artifact $installerArtifact -DownloadDir $downloadDir -CacheDir $LocalCacheDir
Verify-ArtifactSha256 `
    -Artifact $installerArtifact `
    -FilePath $installerPath `
    -ResolveMode:$ResolveChecksums `
    -AllowUnpinned:$AllowUnpinnedChecksum | Out-Null

$verifiedTessdata = @{}
foreach ($td in $tessdataArtifacts) {
    $tdPath = Get-ArtifactFile -Artifact $td -DownloadDir $downloadDir -CacheDir $LocalCacheDir
    Verify-ArtifactSha256 `
        -Artifact $td `
        -FilePath $tdPath `
        -ResolveMode:$ResolveChecksums `
        -AllowUnpinned:$AllowUnpinnedChecksum | Out-Null
    $verifiedTessdata[$td.language] = @{
        Artifact = $td
        Path     = $tdPath
    }
}

if ($ResolveChecksums) {
    $updatedJson = ($manifest | ConvertTo-Json -Depth 10) + "`n"
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText((Resolve-Path -LiteralPath $ManifestPath).Path, $updatedJson, $utf8NoBom)
    Write-Host "[resolve-sha256] Updated '$ManifestPath' with verified SHA-256 digests."
    exit 0
}

# 2. Extract NSIS installer silently via 7z.exe without Admin rights or registry changes.
$sevenZip = Resolve-SevenZipExecutable -ExplicitPath $SevenZipPath
try {
    if (Test-Path -LiteralPath $extractDir) {
        Remove-Item -LiteralPath $extractDir -Recurse -Force
    }
    if (Test-Path -LiteralPath $stagingDir) {
        Remove-Item -LiteralPath $stagingDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $extractDir -Force | Out-Null
    New-Item -ItemType Directory -Path $stagingDir -Force | Out-Null

    Write-Host "[extract] Extracting $($installerArtifact.filename) using $sevenZip (non-admin)"
    & $sevenZip x -y "-o$extractDir" $installerPath | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "7z extraction failed with exit code $LASTEXITCODE for '$installerPath'."
    }

    # Locate extracted root containing tesseract.exe.
    $tesseractMatches = @(Get-ChildItem -LiteralPath $extractDir -Filter "tesseract.exe" -File -Recurse)
    if ($tesseractMatches.Count -eq 0) {
        throw "Extracted installer did not contain tesseract.exe."
    }
    $extractedRoot = $tesseractMatches[0].DirectoryName

    # 3. Stage ONLY runtime files (allowlist approach strips $PLUGINSDIR, Uninstall*,
    #    training executables, headers/libs/docs, and unused language packs).
    Copy-Item -LiteralPath (Join-Path $extractedRoot "tesseract.exe") -Destination $stagingDir -Force

    $runtimeDlls = @(Get-ChildItem -LiteralPath $extractedRoot -Filter "*.dll" -File)
    if ($runtimeDlls.Count -eq 0) {
        throw "Extracted Tesseract payload contained zero runtime DLLs."
    }
    foreach ($dll in $runtimeDlls) {
        Copy-Item -LiteralPath $dll.FullName -Destination $stagingDir -Force
    }

    # Copy license & attribution files (root first, then doc/ fallback).
    $licensePatterns = @("COPYING*", "LICENSE*", "AUTHORS*", "NOTICE*")
    $copiedLicenseCount = 0
    foreach ($pattern in $licensePatterns) {
        foreach ($lic in @(Get-ChildItem -LiteralPath $extractedRoot -Filter $pattern -File -ErrorAction SilentlyContinue)) {
            Copy-Item -LiteralPath $lic.FullName -Destination $stagingDir -Force
            $copiedLicenseCount++
        }
    }
    $docDir = Join-Path $extractedRoot "doc"
    if ($copiedLicenseCount -eq 0 -and (Test-Path -LiteralPath $docDir -PathType Container)) {
        foreach ($pattern in $licensePatterns) {
            foreach ($lic in @(Get-ChildItem -LiteralPath $docDir -Filter $pattern -File -ErrorAction SilentlyContinue)) {
                Copy-Item -LiteralPath $lic.FullName -Destination $stagingDir -Force
                $copiedLicenseCount++
            }
        }
    }
    if ($copiedLicenseCount -eq 0) {
        Write-Warning "No COPYING/LICENSE notice file found inside extracted Tesseract installer."
    }

    # Stage minimal tessdata directory (configs, tessconfigs, pdf.ttf, and verified vie+eng ONLY).
    $stagedTessdata = Join-Path $stagingDir "tessdata"
    New-Item -ItemType Directory -Path $stagedTessdata -Force | Out-Null

    $extractedTessdata = Join-Path $extractedRoot "tessdata"
    if (Test-Path -LiteralPath $extractedTessdata -PathType Container) {
        foreach ($subDirName in @("configs", "tessconfigs")) {
            $subDirSrc = Join-Path $extractedTessdata $subDirName
            if (Test-Path -LiteralPath $subDirSrc -PathType Container) {
                Copy-Item -LiteralPath $subDirSrc -Destination $stagedTessdata -Recurse -Force
            }
        }
        $pdfTtf = Join-Path $extractedTessdata "pdf.ttf"
        if (Test-Path -LiteralPath $pdfTtf -PathType Leaf) {
            Copy-Item -LiteralPath $pdfTtf -Destination $stagedTessdata -Force
        }
    }

    foreach ($lang in $requiredLanguages) {
        $entry = $verifiedTessdata[$lang]
        $destTraineddata = Join-Path $stagedTessdata $entry.Artifact.filename
        Copy-Item -LiteralPath $entry.Path -Destination $destTraineddata -Force
    }

    # Verify bloat stripping invariants before smoke test & promotion.
    $stagedExes = @(Get-ChildItem -LiteralPath $stagingDir -Filter "*.exe" -File -Recurse)
    $unexpectedExes = @($stagedExes | Where-Object { $_.Name -ne "tesseract.exe" })
    if ($unexpectedExes.Count -gt 0) {
        $names = ($unexpectedExes | ForEach-Object { $_.Name }) -join ", "
        throw "Bloat stripping invariant violated: unexpected executables staged: $names"
    }

    $stagedTraineddata = @(Get-ChildItem -LiteralPath $stagedTessdata -Filter "*.traineddata" -File)
    $expectedTraineddataNames = @($requiredLanguages | ForEach-Object { "$_.traineddata" })
    foreach ($expectedName in $expectedTraineddataNames) {
        if (-not (Test-Path -LiteralPath (Join-Path $stagedTessdata $expectedName) -PathType Leaf)) {
            throw "Required traineddata missing from staged tessdata: $expectedName"
        }
    }
    $unexpectedTraineddata = @($stagedTraineddata | Where-Object { $expectedTraineddataNames -notcontains $_.Name })
    if ($unexpectedTraineddata.Count -gt 0) {
        $names = ($unexpectedTraineddata | ForEach-Object { $_.Name }) -join ", "
        throw "Bloat stripping invariant violated: unused traineddata staged: $names"
    }

    # 4. Smoke-test staged tesseract.exe (--version & --list-langs with vie+eng).
    if (-not $SkipSmokeTest) {
        Invoke-SmokeTestTesseract -StagedRoot $stagingDir -RequiredLanguages $requiredLanguages
    }

    # 5. Promote verified staging directory to final OutputDir.
    $outputParent = Split-Path -Parent $OutputDir
    if (-not [string]::IsNullOrWhiteSpace($outputParent)) {
        New-Item -ItemType Directory -Path $outputParent -Force | Out-Null
    }
    if (Test-Path -LiteralPath $OutputDir) {
        Remove-Item -LiteralPath $OutputDir -Recurse -Force
    }
    Move-Item -LiteralPath $stagingDir -Destination $OutputDir -Force

    $totalBytes = (Get-ChildItem -LiteralPath $OutputDir -File -Recurse | Measure-Object -Property Length -Sum).Sum
    if ($null -eq $totalBytes) {
        $totalBytes = 0
    }
    $totalMb = [math]::Round(($totalBytes / 1MB), 2)
    Write-Host "[done] Bundled Tesseract staged at '$OutputDir' ($totalMb MB, languages: $($requiredLanguages -join '+'))"
}
finally {
    if (Test-Path -LiteralPath $extractDir) {
        Remove-Item -LiteralPath $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $stagingDir) {
        Remove-Item -LiteralPath $stagingDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
