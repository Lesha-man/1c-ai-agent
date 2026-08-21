param(
    [string]$OneCBin = $env:ONEC_BIN,
    [string]$CfPath = $env:PRIVATE_CF_PATH,
    [string]$Profile = $env:PRIVATE_CF_PROFILE,
    [string]$DiagnosticsDir = "",
    [int]$PhaseTimeoutMilliseconds = 1800000
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$ExpectedCfPath = [System.IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')
$TrustedRoot = [System.IO.Path]::GetFullPath('C:\1c-ai-sources')
$RunMarkerName = ".onec-ai-private-cf-diagnostic-run"
$RunMarkerValue = "onec-ai-private-cf-diagnostic-run-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint

if ($Profile -ne $ExpectedProfile) {
    throw "Private CF diagnostic profile is not trusted."
}
if ([string]::IsNullOrWhiteSpace($CfPath)) {
    throw "Private CF diagnostic source is not configured."
}
if ($PhaseTimeoutMilliseconds -lt 1000 -or $PhaseTimeoutMilliseconds -gt 1800000) {
    throw "PhaseTimeoutMilliseconds must be between 1000 and 1800000."
}

$resolvedCf = [System.IO.Path]::GetFullPath($CfPath)
if (-not [string]::Equals(
    $resolvedCf,
    $ExpectedCfPath,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF diagnostic source does not match the trusted profile."
}
$rootPrefix = $TrustedRoot.TrimEnd('\') + '\'
if (-not $resolvedCf.StartsWith(
    $rootPrefix,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF diagnostic source is outside the trusted source root."
}
if (-not [string]::Equals(
    [System.IO.Path]::GetExtension($resolvedCf),
    ".cf",
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF diagnostic source must be a CF file."
}

$trustedRootItem = Get-Item -LiteralPath $TrustedRoot -Force -ErrorAction Stop
if (
    -not $trustedRootItem.PSIsContainer -or
    ($trustedRootItem.Attributes -band $ReparsePoint)
) {
    throw "Trusted private source root is unsafe."
}
$cfItem = Get-Item -LiteralPath $resolvedCf -Force -ErrorAction Stop
if ($cfItem.PSIsContainer -or ($cfItem.Attributes -band $ReparsePoint)) {
    throw "Private CF diagnostic source must be a real file."
}

$baseRoot = if ($env:RUNNER_TEMP) {
    [System.IO.Path]::GetFullPath($env:RUNNER_TEMP)
} else {
    [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
}
$basePrefix = $baseRoot.TrimEnd('\') + '\'

if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    throw "Private CF diagnostic requires an owned diagnostics directory."
}
$DiagnosticsDir = [System.IO.Path]::GetFullPath($DiagnosticsDir)
if (-not $DiagnosticsDir.StartsWith(
    $basePrefix,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF diagnostic evidence must stay under RUNNER_TEMP."
}
if (-not (Test-Path -LiteralPath $DiagnosticsDir -PathType Container)) {
    throw "Private CF diagnostic evidence directory is unavailable."
}
$diagnosticsItem = Get-Item -LiteralPath $DiagnosticsDir -Force
if ($diagnosticsItem.Attributes -band $ReparsePoint) {
    throw "Private CF diagnostic evidence directory is unsafe."
}

$RunRoot = Join-Path $baseRoot ("private-cf-diagnostic-" + [guid]::NewGuid().ToString("N"))
$infobaseDir = Join-Path $RunRoot "infobase"
$markerPath = Join-Path $RunRoot $RunMarkerName
$phase = "preflight"
$status = "failed"
$cleanup = "not-run"
$summaryPersistence = "pending"
$failure = $null
$beforeHash = ""
$afterHash = ""
$probes = [ordered]@{}

function Get-NativeResult {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return "<missing>"
    }
    return (Get-Content -LiteralPath $Path -Raw).Trim()
}

function Invoke-OwnedProcess {
    param(
        [string]$Name,
        [string]$FilePath,
        [string[]]$Arguments
    )

    $process = $null
    try {
        $process = Start-Process `
            -FilePath $FilePath `
            -ArgumentList $Arguments `
            -PassThru `
            -NoNewWindow

        try {
            $processHandle = $process.Handle
        }
        catch {
            throw "$Name could not cache its native process handle: $($_.Exception.Message)"
        }
        if ($processHandle -eq [IntPtr]::Zero) {
            throw "$Name returned an invalid native process handle."
        }

        if (-not $process.WaitForExit($PhaseTimeoutMilliseconds)) {
            $ownedPid = $process.Id
            if (-not $process.HasExited) {
                Stop-Process -Id $ownedPid -Force -ErrorAction SilentlyContinue
            }
            [void]$process.WaitForExit(5000)
            throw "$Name timed out."
        }

        $process.WaitForExit()
        $process.Refresh()
        if (-not $process.HasExited) {
            throw "$Name completed its timed wait without a finalized process state."
        }
        try {
            $exitCode = $process.ExitCode
        }
        catch {
            throw "$Name completed but its process exit code is unavailable: $($_.Exception.Message)"
        }
        if ($null -eq $exitCode) {
            throw "$Name completed but its process exit code is unavailable."
        }
        return [int]$exitCode
    }
    finally {
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
}

function Invoke-DesignerProbe {
    param(
        [string]$Name,
        [string[]]$BatchArguments
    )

    $script:phase = $Name
    $logPath = Join-Path $RunRoot "$Name.log"
    $resultPath = Join-Path $RunRoot "$Name.result"
    $arguments = @("DESIGNER", "/F", "`"$infobaseDir`"") + $BatchArguments + @(
        "/Out", "`"$logPath`"",
        "/DumpResult", "`"$resultPath`"",
        "/DisableStartupDialogs"
    )
    $exitCode = Invoke-OwnedProcess $Name $oneCExe $arguments
    $native = Get-NativeResult $resultPath
    return [pscustomobject]@{
        exit_code = [int]$exitCode
        dump_result = [string]$native
        passed = ($exitCode -eq 0 -and $native -eq "0")
    }
}

function Require-DesignerPhase {
    param(
        [string]$Name,
        [string[]]$BatchArguments
    )

    $result = Invoke-DesignerProbe $Name $BatchArguments
    if (-not $result.passed) {
        throw "$Name failed."
    }
}

function Assert-OwnedTreeHasNoReparsePoints {
    param([string]$Root)

    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($Root)
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Private CF diagnostic run contains a reparse point."
            }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
            }
        }
    }
}

function Remove-OwnedRunRoot {
    if (-not (Test-Path -LiteralPath $RunRoot)) {
        return
    }
    if (-not (Test-Path -LiteralPath $markerPath -PathType Leaf)) {
        throw "Private CF diagnostic ownership marker is missing."
    }
    $marker = Get-Item -LiteralPath $markerPath -Force
    if (
        ($marker.Attributes -band $ReparsePoint) -or
        ((Get-Content -LiteralPath $markerPath -Raw).Trim() -ne $RunMarkerValue)
    ) {
        throw "Private CF diagnostic ownership marker is invalid."
    }
    Assert-OwnedTreeHasNoReparsePoints $RunRoot
    Remove-Item -LiteralPath $RunRoot -Recurse -Force -ErrorAction Stop
}

try {
    $beforeHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
    if (Test-Path -LiteralPath $RunRoot) {
        throw "Private CF diagnostic run root unexpectedly exists."
    }
    New-Item -ItemType Directory -Path $RunRoot | Out-Null
    Set-Content -LiteralPath $markerPath -Value $RunMarkerValue -Encoding ASCII -NoNewline

    $resolved = & "$PSScriptRoot\resolve-onec.ps1" -OneCBin $OneCBin
    $oneCExe = $resolved.OneCExe

    $phase = "00-create-infobase"
    $createLog = Join-Path $RunRoot "$phase.log"
    $createResult = Join-Path $RunRoot "$phase.result"
    $connection = "File=`"$infobaseDir`";"
    $createExit = Invoke-OwnedProcess $phase $oneCExe @(
        "CREATEINFOBASE",
        $connection,
        "/Out", $createLog,
        "/DumpResult", $createResult
    )
    $createNative = Get-NativeResult $createResult
    if ($createExit -ne 0 -or $createNative -ne "0") {
        throw "Private CF diagnostic CREATEINFOBASE failed."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $infobaseDir "1Cv8.1CD") -PathType Leaf)) {
        throw "Private CF diagnostic infobase was not materialized."
    }

    Require-DesignerPhase "10-load-cf" @("/LoadCfg", "`"$resolvedCf`"")
    Require-DesignerPhase "20-update-database" @("/UpdateDBCfg")

    $matrix = @(
        [pscustomobject]@{
            key = "plain"
            arguments = [string[]]@("/CheckConfig")
        },
        [pscustomobject]@{
            key = "config_log_integrity"
            arguments = [string[]]@("/CheckConfig", "-ConfigLogIntegrity")
        },
        [pscustomobject]@{
            key = "server"
            arguments = [string[]]@("/CheckConfig", "-Server")
        },
        [pscustomobject]@{
            key = "combined"
            arguments = [string[]]@("/CheckConfig", "-ConfigLogIntegrity", "-Server")
        }
    )
    foreach ($entry in $matrix) {
        $key = [string]$entry.key
        $result = Invoke-DesignerProbe ("30-check-" + $key) ([string[]]$entry.arguments)
        $probes[$key] = [ordered]@{
            passed = [bool]$result.passed
            exit_code = [int]$result.exit_code
            dump_result = [string]$result.dump_result
        }
    }

    $afterHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($afterHash -ne $beforeHash) {
        throw "Private CF source changed during diagnostic validation."
    }
    $phase = "complete"
    $status = "success"
}
catch {
    $failure = $_
}
finally {
    try {
        if (Test-Path -LiteralPath $RunRoot) {
            Remove-OwnedRunRoot
        }
        $cleanup = "success"
    }
    catch {
        $cleanup = "failed"
    }

    try {
        [ordered]@{
            schema_version = 1
            profile = $ExpectedProfile
            status = $status
            failed_phase = if ($null -eq $failure) { $null } else { $phase }
            cf_sha256 = if ($afterHash) { $afterHash } else { $beforeHash }
            probes = $probes
            cleanup = $cleanup
        } | ConvertTo-Json -Depth 6 |
            Set-Content -LiteralPath (
                Join-Path $DiagnosticsDir "private-cf-check-diagnostic.json"
            ) -Encoding UTF8
        $summaryPersistence = "success"
    }
    catch {
        $summaryPersistence = "failed"
    }
}

Write-Host (
    "Private CF check diagnostic: status={0} phase={1} cleanup={2} summary={3}" -f `
        $status, $phase, $cleanup, $summaryPersistence
)
if ($null -ne $failure) {
    throw "Private CF check diagnostic failed in phase '$phase'."
}
if ($cleanup -ne "success") {
    throw "Private CF check diagnostic cleanup failed."
}
if ($summaryPersistence -ne "success") {
    throw "Private CF check diagnostic summary persistence failed."
}
