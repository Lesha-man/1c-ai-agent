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

$trustedRootItem = Get-Item -LiteralPath $TrustedRoot -Force -ErrorAction Stop
if (-not $trustedRootItem.PSIsContainer -or ($trustedRootItem.Attributes -band $ReparsePoint)) {
    throw "Trusted private source root is unsafe."
}
$cfItem = Get-Item -LiteralPath $resolvedCf -Force -ErrorAction Stop
if ($cfItem.PSIsContainer -or ($cfItem.Attributes -band $ReparsePoint)) {
    throw "Private CF diagnostic source must be a real file."
}

if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    throw "Private CF diagnostic output directory is required."
}
$DiagnosticsDir = [System.IO.Path]::GetFullPath($DiagnosticsDir)
if (-not (Test-Path -LiteralPath $DiagnosticsDir -PathType Container)) {
    throw "Private CF diagnostic output directory is unavailable."
}

$baseRoot = if ($env:RUNNER_TEMP) {
    [System.IO.Path]::GetFullPath($env:RUNNER_TEMP)
} else {
    [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
}
$RunRoot = Join-Path $baseRoot ("private-cf-diagnostic-" + [guid]::NewGuid().ToString("N"))
$infobaseDir = Join-Path $RunRoot "infobase"
$markerPath = Join-Path $RunRoot $RunMarkerName
$timings = [ordered]@{}
$diagnosticPhase = "preflight"
$diagnosticStatus = "failed"
$diagnosticErrorClass = "not-run"
$cleanup = "not-run"
$sourceUnchanged = $false
$summaryPersistence = "pending"
$beforeHash = ""
$combined = [ordered]@{ status = "not-run"; process_exit_code = $null; dump_result = "<not-run>"; duration_seconds = $null }
$integrity = [ordered]@{ status = "not-run"; process_exit_code = $null; dump_result = "<not-run>"; duration_seconds = $null }
$server = [ordered]@{ status = "not-run"; process_exit_code = $null; dump_result = "<not-run>"; duration_seconds = $null }

function Get-SafeDumpResult {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return "<missing>"
    }
    $value = (Get-Content -LiteralPath $Path -Raw).Trim()
    if ([string]::IsNullOrWhiteSpace($value)) {
        return "<empty>"
    }
    if ($value.Length -le 32 -and $value -match '^-?[0-9]+$') {
        return $value
    }
    return "<non-numeric>"
}

function Invoke-OwnedProcess {
    param(
        [string]$Name,
        [string]$FilePath,
        [string[]]$Arguments
    )

    $process = $null
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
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
            throw "$Name could not cache its native process handle."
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
            throw "$Name completed without finalized process state."
        }
        try {
            $exitCode = $process.ExitCode
        }
        catch {
            throw "$Name completed without an available process exit code."
        }
        if ($null -eq $exitCode) {
            throw "$Name completed without an available process exit code."
        }
        return [int]$exitCode
    }
    finally {
        $watch.Stop()
        $timings[$Name] = [math]::Round($watch.Elapsed.TotalSeconds, 3)
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
}

function Get-ProcessFailureClass {
    param(
        [string]$Name,
        [string]$Message
    )

    if ($Message -eq "$Name timed out.") {
        return "timeout"
    }
    if ($Message -match 'process (state|exit code)') {
        return "process-state"
    }
    return "process-error"
}

function Invoke-DesignerDiagnostic {
    param(
        [string]$Name,
        [string[]]$BatchArguments
    )

    $logPath = Join-Path $RunRoot "$Name.log"
    $resultPath = Join-Path $RunRoot "$Name.result"
    $arguments = @("DESIGNER", "/F", "`"$infobaseDir`"") + $BatchArguments + @(
        "/Out", "`"$logPath`"",
        "/DumpResult", "`"$resultPath`"",
        "/DisableStartupDialogs"
    )
    $exitCode = $null
    try {
        $exitCode = Invoke-OwnedProcess $Name $oneCExe $arguments
    }
    catch {
        return [ordered]@{
            status = Get-ProcessFailureClass $Name $_.Exception.Message
            process_exit_code = $null
            dump_result = Get-SafeDumpResult $resultPath
            duration_seconds = $timings[$Name]
        }
    }

    $native = Get-SafeDumpResult $resultPath
    $status = if ($exitCode -eq 0 -and $native -eq "0") {
        "pass"
    } elseif ($exitCode -ne 0 -and $native -ne "0") {
        "process-and-native-failure"
    } elseif ($exitCode -ne 0) {
        "process-exit-failure"
    } else {
        "native-failure"
    }
    return [ordered]@{
        status = $status
        process_exit_code = [int]$exitCode
        dump_result = $native
        duration_seconds = $timings[$Name]
    }
}

function Assert-DiagnosticSetupPhase {
    param(
        [string]$Name,
        [string[]]$BatchArguments
    )

    $script:diagnosticPhase = $Name
    $result = Invoke-DesignerDiagnostic $Name $BatchArguments
    if ([string]$result.status -ne "pass") {
        throw "Private CF diagnostic setup phase failed."
    }
}

function Assert-TreeHasNoLinks {
    param([string]$Root)

    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($Root)
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Private CF diagnostic run contains an unsafe reparse point."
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
    $basePrefix = $baseRoot.TrimEnd('\') + '\'
    $resolvedRun = [System.IO.Path]::GetFullPath($RunRoot)
    if (-not $resolvedRun.StartsWith($basePrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to clean private CF diagnostic state outside RUNNER_TEMP."
    }
    $ownedMarkerPath = Join-Path $RunRoot $RunMarkerName
    if (-not (Test-Path -LiteralPath $ownedMarkerPath -PathType Leaf)) {
        throw "Private CF diagnostic ownership marker is missing."
    }
    if ((Get-Content -LiteralPath $ownedMarkerPath -Raw).Trim() -ne $RunMarkerValue) {
        throw "Private CF diagnostic ownership marker is invalid."
    }
    Assert-TreeHasNoLinks $RunRoot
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

    $diagnosticPhase = "00-create-infobase"
    $createLog = Join-Path $RunRoot "$diagnosticPhase.log"
    $createResult = Join-Path $RunRoot "$diagnosticPhase.result"
    $connection = "File=`"$infobaseDir`";"
    $createExit = Invoke-OwnedProcess $diagnosticPhase $oneCExe @(
        "CREATEINFOBASE",
        $connection,
        "/Out", $createLog,
        "/DumpResult", $createResult
    )
    if ($createExit -ne 0 -or (Get-SafeDumpResult $createResult) -ne "0") {
        throw "Private CF diagnostic CREATEINFOBASE failed."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $infobaseDir "1Cv8.1CD") -PathType Leaf)) {
        throw "Private CF diagnostic infobase was not materialized."
    }

    Assert-DiagnosticSetupPhase "10-load-cf" @("/LoadCfg", "`"$resolvedCf`"")
    Assert-DiagnosticSetupPhase "20-update-database" @("/UpdateDBCfg")

    $diagnosticPhase = "30-check-combined"
    $combined = Invoke-DesignerDiagnostic $diagnosticPhase @(
        "/CheckConfig",
        "-ConfigLogIntegrity",
        "-Server"
    )
    $diagnosticPhase = "31-check-log-integrity"
    $integrity = Invoke-DesignerDiagnostic $diagnosticPhase @(
        "/CheckConfig",
        "-ConfigLogIntegrity"
    )
    $diagnosticPhase = "32-check-server"
    $server = Invoke-DesignerDiagnostic $diagnosticPhase @(
        "/CheckConfig",
        "-Server"
    )

    $afterHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
    $sourceUnchanged = $afterHash -eq $beforeHash
    if (-not $sourceUnchanged) {
        throw "Private CF source changed during diagnostic replay."
    }
    $diagnosticStatus = "success"
    $diagnosticErrorClass = "none"
}
catch {
    if ($diagnosticErrorClass -eq "not-run") {
        $diagnosticErrorClass = "setup-failure"
    }
}
finally {
    try {
        if ($beforeHash) {
            $finalHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
            $sourceUnchanged = $finalHash -eq $beforeHash
        }
    }
    catch {
        $sourceUnchanged = $false
    }

    try {
        Remove-OwnedRunRoot
        $cleanup = "success"
    }
    catch {
        $cleanup = "failed"
    }

    try {
        $summary = [ordered]@{
            schema_version = 1
            profile = $ExpectedProfile
            status = $diagnosticStatus
            error_class = $diagnosticErrorClass
            last_phase = $diagnosticPhase
            source_unchanged = $sourceUnchanged
            cleanup = $cleanup
            combined = $combined
            config_log_integrity = $integrity
            server = $server
        }
        $summary | ConvertTo-Json -Depth 5 |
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
    "Private CF check diagnostic: status={0} combined={1} integrity={2} server={3} source_unchanged={4} cleanup={5}" -f `
        $diagnosticStatus,
        $combined.status,
        $integrity.status,
        $server.status,
        $sourceUnchanged,
        $cleanup
)
if ($cleanup -ne "success") {
    throw "Private CF check diagnostic cleanup failed."
}
if ($summaryPersistence -ne "success") {
    throw "Private CF check diagnostic summary persistence failed."
}
if (-not $sourceUnchanged) {
    throw "Private CF check diagnostic could not prove source immutability."
}
if ($diagnosticStatus -ne "success") {
    throw "Private CF check diagnostic replay failed before CheckConfig classification."
}
