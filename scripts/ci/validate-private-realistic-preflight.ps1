param(
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$ProductCommit,
    [Parameter(Mandatory = $true)][string]$PreparedManifest
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$ExpectedCfPath = [IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')
$RunMarkerName = ".onec-ai-private-cf-run"
$RunMarkerValue = "onec-ai-private-cf-run-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint

function Get-FullPath {
    param([string]$Path, [string]$Label)
    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw "$Label is empty."
    }
    return [IO.Path]::GetFullPath($Path)
}

function Assert-ContainedPath {
    param([string]$Path, [string]$Root, [string]$Label)
    $full = Get-FullPath $Path $Label
    $base = (Get-FullPath $Root "$Label root").TrimEnd('\', '/')
    $prefix = $base + [IO.Path]::DirectorySeparatorChar
    if (-not $full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "$Label is outside its trusted root."
    }
    return $full
}

function Assert-RealDirectory {
    param([string]$Path, [string]$Label)
    $full = Get-FullPath $Path $Label
    $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop
    if (-not $item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "$Label must be a real directory."
    }
    return $full
}

function Get-TreeFingerprint {
    param([string]$Root)
    $rootFull = Assert-RealDirectory $Root "private realistic source"
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($rootFull)
    $files = New-Object System.Collections.Generic.List[object]
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Private realistic source contains a reparse point."
            }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
            } else {
                $files.Add($item)
            }
        }
    }
    $records = New-Object System.Collections.Generic.List[string]
    $totalBytes = [int64]0
    foreach ($file in ($files | Sort-Object FullName)) {
        $relative = $file.FullName.Substring($rootFull.Length).TrimStart('\', '/').Replace('\', '/')
        $hash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $totalBytes += [int64]$file.Length
        $records.Add("$relative|$hash|$($file.Length)")
    }
    if ($records.Count -lt 1) {
        throw "Private realistic source is empty."
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $payload = [Text.Encoding]::UTF8.GetBytes(($records -join "`n"))
        $digest = $sha.ComputeHash($payload)
    }
    finally {
        $sha.Dispose()
    }
    return [pscustomobject]@{
        sha256 = ([BitConverter]::ToString($digest)).Replace("-", "").ToLowerInvariant()
        file_count = $records.Count
        total_bytes = $totalBytes
    }
}

function Remove-OwnedPreparedRun {
    param([string]$RunRoot, [string]$RunnerTemp)
    if (-not (Test-Path -LiteralPath $RunRoot)) {
        return
    }
    $run = Assert-ContainedPath $RunRoot $RunnerTemp "private CF prepared run"
    $item = Get-Item -LiteralPath $run -Force -ErrorAction Stop
    if (-not $item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "Private CF prepared run is unsafe."
    }
    $marker = Join-Path $run $RunMarkerName
    $markerItem = Get-Item -LiteralPath $marker -Force -ErrorAction Stop
    if (
        $markerItem.PSIsContainer -or
        ($markerItem.Attributes -band $ReparsePoint) -or
        ((Get-Content -LiteralPath $marker -Raw).Trim() -ne $RunMarkerValue)
    ) {
        throw "Private CF prepared run ownership marker is invalid."
    }
    [void](Get-TreeFingerprint $run)
    Remove-Item -LiteralPath $run -Recurse -Force -ErrorAction Stop
}

# The trusted preparation script writes the local manifest before it defers cleanup.
# Resolve only the minimum cleanup identity first. Once a contained run root is known,
# every remaining validation is inside the lifecycle try/finally so a validation error
# cannot strand the preserved disposable TEST/source on the self-hosted runner.
$runnerTemp = Assert-RealDirectory $env:RUNNER_TEMP "RUNNER_TEMP"
$manifestPath = Get-FullPath $PreparedManifest "prepared private CF manifest"
$manifestItem = Get-Item -LiteralPath $manifestPath -Force -ErrorAction Stop
if ($manifestItem.PSIsContainer -or ($manifestItem.Attributes -band $ReparsePoint)) {
    throw "Prepared private CF manifest must be a real file."
}
$prepared = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$runRoot = Assert-ContainedPath ([string]$prepared.run_root) $runnerTemp "prepared run root"
$failure = $null
$cleanupFailure = $null

try {
    if ($ProductCommit -notmatch '^[0-9a-f]{40}$') {
        throw "ProductCommit must be one full lowercase 40-hex SHA."
    }

    $candidate = Assert-RealDirectory $CandidateRoot "candidate checkout"
    $config = Get-FullPath $ConfigPath "runtime config"
    if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
        throw "Runner-local runtime config is unavailable."
    }
    $configItem = Get-Item -LiteralPath $config -Force -ErrorAction Stop
    if ($configItem.Attributes -band $ReparsePoint) {
        throw "Runner-local runtime config must be a real file."
    }
    $runtime = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
    if (
        [string]$runtime.source_origin -ne $ExpectedProfile -or
        [string]$runtime.provider -ne "openai" -or
        [string]$runtime.model -ne "gpt-5.6-terra" -or
        [string]$runtime.reasoning_effort -ne "high" -or
        [string]$runtime.change_mode -ne "direct"
    ) {
        throw "Trusted runtime policy differs from the realistic benchmark contract."
    }
    $candidatePrefix = $candidate.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    if ($config.StartsWith($candidatePrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Trusted runtime config cannot be candidate-owned."
    }

    if ([string]$prepared.profile -ne $ExpectedProfile) {
        throw "Prepared private CF profile is not trusted."
    }
    $cfHash = ([string]$prepared.cf_sha256).ToLowerInvariant()
    if ($cfHash -notmatch '^[0-9a-f]{64}$') {
        throw "Prepared private CF hash is malformed."
    }

    $sourceRoot = Assert-ContainedPath ([string]$prepared.source_root) $runRoot "prepared source root"
    $infobasePath = Assert-ContainedPath ([string]$prepared.infobase_path) $runRoot "prepared infobase"
    [void](Assert-RealDirectory $sourceRoot "prepared source root")
    [void](Assert-RealDirectory $infobasePath "prepared infobase")
    if (-not (Test-Path -LiteralPath (Join-Path $infobasePath "1Cv8.1CD") -PathType Leaf)) {
        throw "Prepared disposable infobase is not materialized."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot "Configuration.xml") -PathType Leaf)) {
        throw "Prepared source is not a hierarchical 1C configuration dump."
    }

    $sourceBefore = Get-TreeFingerprint $sourceRoot
    $currentCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($currentCfHash -ne $cfHash) {
        throw "Owner CF changed after trusted preparation."
    }

    $sourceAfter = Get-TreeFingerprint $sourceRoot
    if (
        $sourceAfter.sha256 -ne $sourceBefore.sha256 -or
        $sourceAfter.file_count -ne $sourceBefore.file_count -or
        $sourceAfter.total_bytes -ne $sourceBefore.total_bytes
    ) {
        throw "Prepared private source changed during unpaid validation."
    }
    $finalCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($finalCfHash -ne $cfHash) {
        throw "Owner CF changed during unpaid validation."
    }
}
catch {
    $failure = $_
}
finally {
    try {
        Remove-OwnedPreparedRun $runRoot $runnerTemp
    }
    catch {
        $cleanupFailure = $_
    }
}

if ($null -ne $cleanupFailure) {
    throw "Unpaid realistic preflight cleanup failed."
}
if ($null -ne $failure) {
    throw "Unpaid realistic preflight failed trusted integrity validation."
}
Write-Host "Trusted unpaid realistic preflight completed without starting a model broker."
