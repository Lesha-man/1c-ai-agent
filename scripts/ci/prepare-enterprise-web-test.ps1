[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RunRoot
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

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
