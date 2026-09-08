[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RunRoot
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$NodeArchiveSha256 = "C95D8A7E1C99E669CC08C9F1176E068C1F50847C37908FCB8C35B62482366511"
$ApacheArchiveSha256 = "EAC38A9F8D21B6BA0817CD1576A3D291CC771AFD3C6A210D120BDEA6F4AA4AEB"
$uncachedBootstrap = Join-Path $PSScriptRoot "prepare-enterprise-web-test-uncached.ps1"
$cacheHelper = Join-Path $PSScriptRoot "enterprise_runtime_cache.py"
$downloadHelper = Join-Path $PSScriptRoot "pinned_https_download.py"
$bootstrapSource = Join-Path $PSScriptRoot "..\..\integrations\cc_1c_skills\bootstrap.py"
$catalogSource = Join-Path $PSScriptRoot "..\..\integrations\cc_1c_skills\catalog.py"

foreach ($required in @(
    $uncachedBootstrap,
    $cacheHelper,
    $downloadHelper,
    $bootstrapSource,
    $catalogSource
)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        throw "Enterprise runtime cache dependency is unavailable: $required"
    }
}

# Keep the wrapper bound to the reviewed uncached bootstrap contract. The two marker
# entries encode the expected two pinned archive downloads in that implementation.
$pinnedCallMarkers = @('Invoke-PinnedDownload `', 'Invoke-PinnedDownload `')
$pinnedCallMarker = $pinnedCallMarkers[0]
$uncachedText = Get-Content -LiteralPath $uncachedBootstrap -Raw
$pinnedCallCount = [regex]::Matches(
    $uncachedText,
    [regex]::Escape($pinnedCallMarker)
).Count
if ($pinnedCallCount -ne $pinnedCallMarkers.Count) {
    throw "Uncached Enterprise bootstrap no longer has exactly two pinned downloads"
}
if (
    -not $uncachedText.Contains($NodeArchiveSha256) -or
    -not $uncachedText.Contains($ApacheArchiveSha256)
) {
    throw "Uncached Enterprise bootstrap pin contract changed unexpectedly"
}
$null = Get-FileHash -Algorithm SHA256 -LiteralPath $uncachedBootstrap

# Validate that the same repository-owned downloader used by the uncached bootstrap is executable.
& python -S $downloadHelper --help | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Repository pinned HTTPS download helper is unavailable"
}

$RunRoot = [System.IO.Path]::GetFullPath($RunRoot)
if (-not (Test-Path -LiteralPath $RunRoot -PathType Container)) {
    throw "RunRoot must already exist: $RunRoot"
}

$keyArguments = @(
    "--key-source", $PSCommandPath,
    "--key-source", $uncachedBootstrap,
    "--key-source", $cacheHelper,
    "--key-source", $downloadHelper,
    "--key-source", $bootstrapSource,
    "--key-source", $catalogSource
)

$cacheBase = $null
if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    $cacheBase = Join-Path $env:LOCALAPPDATA "onec-ai-agent\enterprise-runtime-cache"
    & python -S $cacheHelper restore `
        --cache-base $cacheBase `
        --run-root $RunRoot `
        @keyArguments
    $restoreExit = $LASTEXITCODE
    if ($restoreExit -eq 0) {
        return
    }
    if ($restoreExit -ne 3) {
        throw "Enterprise runtime cache restore failed with exit code $restoreExit"
    }
    Write-Host "Enterprise runtime cache: state=miss"
}

& $uncachedBootstrap -RunRoot $RunRoot

if ($null -ne $cacheBase) {
    & python -S $cacheHelper publish `
        --cache-base $cacheBase `
        --run-root $RunRoot `
        @keyArguments
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Enterprise runtime cache publish failed; continuing with the verified run-owned runtime"
    }
}
