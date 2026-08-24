param(
    [string]$OneCBin = $env:ONEC_BIN,
    [string]$CfPath = $env:PRIVATE_CF_PATH,
    [string]$Profile = $env:PRIVATE_CF_PROFILE,
    [string]$DiagnosticsDir = "",
    [int]$PhaseTimeoutMilliseconds = 1800000,
    [switch]$PreservePreparedRun
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$ExpectedCfPath = [System.IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')
$TrustedRoot = [System.IO.Path]::GetFullPath('C:\1c-ai-sources')
$RunMarkerName = ".onec-ai-private-cf-run"
$RunMarkerValue = "onec-ai-private-cf-run-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint
$MaxSanitizedCreateLogChars = 4000
$MaxSanitizedCreateResultChars = 256

if ($Profile -ne $ExpectedProfile) {
    throw "Private CF profile is not trusted."
}
if ([string]::IsNullOrWhiteSpace($CfPath)) {
    throw "Private CF source is not configured."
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
    throw "Private CF source does not match the trusted profile."
}
$rootPrefix = $TrustedRoot.TrimEnd('\') + '\'
if (-not $resolvedCf.StartsWith(
    $rootPrefix,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF source is outside the trusted source root."
}
if (-not [string]::Equals(
    [System.IO.Path]::GetExtension($resolvedCf),
    ".cf",
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private source must be a CF file."
}

$trustedRootItem = Get-Item -LiteralPath $TrustedRoot -Force -ErrorAction Stop
if (
    -not $trustedRootItem.PSIsContainer -or
    ($trustedRootItem.Attributes -band $ReparsePoint)
) {
    throw "Trusted private source root is unsafe."
}
$cfItem = Get-Item -LiteralPath $resolvedCf -Force -ErrorAction Stop
if (
    $cfItem.PSIsContainer -or
    ($cfItem.Attributes -band $ReparsePoint)
) {
    throw "Private CF source must be a real file."
}

if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    $DiagnosticsDir = [System.IO.Path]::GetFullPath($DiagnosticsDir)
    if (-not (Test-Path -LiteralPath $DiagnosticsDir -PathType Container)) {
        throw "Private CF diagnostics directory is unavailable."
    }
}

$baseRoot = if ($env:RUNNER_TEMP) {
    [System.IO.Path]::GetFullPath($env:RUNNER_TEMP)
} else {
    [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
}
$RunRoot = Join-Path $baseRoot ("private-cf-" + [guid]::NewGuid().ToString("N"))
$infobaseDir = Join-Path $RunRoot "infobase"
$dumpDir = Join-Path $RunRoot "source"
$markerPath = Join-Path $RunRoot $RunMarkerName
$timings = [ordered]@{}
$phase = "preflight"
$cleanup = "not-run"
$failure = $null
$beforeHash = ""
$afterHash = ""
$fileCount = 0
$totalBytes = [int64]0
$createLog = ""
$createResult = ""
$createExit = $null
$createNativeRaw = "<not-run>"
$createNative = "<not-run>"
$createMaterialized = $null
$createEvidenceStatus = "not-run"
$createLogTail = ""
$summaryPersistence = if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) { "not-requested" } else { "pending" }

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
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $process = Start-Process `
            -FilePath $FilePath `
            -ArgumentList $Arguments `
            -PassThru `
            -NoNewWindow

        # Windows PowerShell can lose ExitCode for Start-Process -PassThru
        # with -NoNewWindow unless the native process handle is cached before
        # waiting. Keep that handle rooted until the process has finalized.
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

        # PowerShell 5.1 can return from the timed wait before the Process wrapper has
        # refreshed all terminal state. Finalize and refresh explicitly so a successful
        # native 1C batch cannot be misclassified as a blank process exit code.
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
        $watch.Stop()
        $timings[$Name] = [math]::Round($watch.Elapsed.TotalSeconds, 3)
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
}

function Invoke-DesignerPhase {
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
    if ($exitCode -ne 0 -or $native -ne "0") {
        throw "$Name failed."
    }
}

function Assert-TreeHasNoLinksAndMeasure {
    param([string]$Root)

    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($Root)
    $count = 0
    $bytes = [int64]0

    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Dumped private source contains an unsafe reparse point."
            }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
            } else {
                $count++
                $bytes += [int64]$item.Length
            }
        }
    }
    return @($count, $bytes)
}

function Get-SanitizedCreateInfobaseResult {
    param([string]$Value)

    $text = [string]$Value
    foreach ($sensitivePath in @($resolvedCf, $TrustedRoot, $RunRoot, $infobaseDir, $dumpDir)) {
        if (-not [string]::IsNullOrWhiteSpace($sensitivePath)) {
            $text = [regex]::Replace(
                $text,
                [regex]::Escape($sensitivePath),
                "<redacted-path>",
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
        }
    }
    $text = [regex]::Replace($text, '[\x00-\x1F\x7F]+', " ").Trim()
    if ($text.Length -gt $MaxSanitizedCreateResultChars) {
        return $text.Substring(0, $MaxSanitizedCreateResultChars)
    }
    return $text
}


function Get-SanitizedCreateInfobaseLogTail {
    if ([string]::IsNullOrWhiteSpace($createLog) -or -not (Test-Path -LiteralPath $createLog -PathType Leaf)) {
        return ""
    }

    $text = Get-Content -LiteralPath $createLog -Raw
    foreach ($sensitivePath in @($resolvedCf, $TrustedRoot, $RunRoot, $infobaseDir, $dumpDir)) {
        if (-not [string]::IsNullOrWhiteSpace($sensitivePath)) {
            $text = [regex]::Replace(
                $text,
                [regex]::Escape($sensitivePath),
                "<redacted-path>",
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
        }
    }
    if ($text.Length -gt $MaxSanitizedCreateLogChars) {
        return $text.Substring($text.Length - $MaxSanitizedCreateLogChars)
    }
    return $text
}

function Capture-CreateInfobaseEvidence {
    if ($script:createEvidenceStatus -eq "success") {
        return
    }

    $capturedAny = $false
    $captureFailed = $false
    if (-not [string]::IsNullOrWhiteSpace($createResult)) {
        try {
            $script:createNativeRaw = Get-NativeResult $createResult
            $script:createNative = Get-SanitizedCreateInfobaseResult $script:createNativeRaw
            $capturedAny = $true
        }
        catch {
            $script:createNativeRaw = "<unavailable>"
            $script:createNative = "<unavailable>"
            $captureFailed = $true
        }
    }
    if (
        [string]::IsNullOrWhiteSpace($createLog) -or
        -not (Test-Path -LiteralPath $createLog -PathType Leaf)
    ) {
        $captureFailed = $true
    } else {
        try {
            $script:createLogTail = Get-SanitizedCreateInfobaseLogTail
            $capturedAny = $true
        }
        catch {
            $script:createLogTail = ""
            $captureFailed = $true
        }
    }

    if ($captureFailed) {
        $script:createEvidenceStatus = if ($capturedAny) { "partial" } else { "failed" }
    } elseif ($capturedAny) {
        $script:createEvidenceStatus = "success"
    } else {
        $script:createEvidenceStatus = "not-run"
    }
}

function Remove-OwnedRunRoot {
    param([string]$OwnedRunRoot)

    if (-not (Test-Path -LiteralPath $OwnedRunRoot)) {
        return
    }
    $ownedMarkerPath = Join-Path $OwnedRunRoot $RunMarkerName
    if (-not (Test-Path -LiteralPath $ownedMarkerPath -PathType Leaf)) {
        throw "Private CF run ownership marker is missing."
    }
    $marker = Get-Item -LiteralPath $ownedMarkerPath -Force
    if (
        ($marker.Attributes -band $ReparsePoint) -or
        ((Get-Content -LiteralPath $ownedMarkerPath -Raw).Trim() -ne $RunMarkerValue)
    ) {
        throw "Private CF run ownership marker is invalid."
    }
    [void](Assert-TreeHasNoLinksAndMeasure $OwnedRunRoot)
    Remove-Item -LiteralPath $OwnedRunRoot -Recurse -Force -ErrorAction Stop
}

function Complete-PrivateCfDiagnostics {
    param(
        [string]$EvidenceDir,
        [string]$OwnedRunRoot,
        [System.Collections.IDictionary]$Summary,
        [string]$CleanupState
    )

    $persistence = "pending"
    try {
        $Summary["cleanup"] = $CleanupState
        $Summary | ConvertTo-Json -Depth 4 |
            Set-Content -LiteralPath (Join-Path $EvidenceDir "private-cf-summary.json") -Encoding UTF8
        $persistence = "success"
    }
    catch {
        $persistence = "failed"
        Write-Warning "Private CF sanitized summary persistence failed."
    }

    if ($persistence -eq "failed" -and $CleanupState -eq "deferred") {
        try {
            if (Test-Path -LiteralPath $OwnedRunRoot) {
                Remove-OwnedRunRoot $OwnedRunRoot
            }
            $CleanupState = "success"
        }
        catch {
            $CleanupState = "failed"
        }
    }

    return [pscustomobject]@{
        summary_persistence = $persistence
        cleanup = $CleanupState
    }
}

try {
    $beforeHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()

    if (Test-Path -LiteralPath $RunRoot) {
        throw "Private CF run root unexpectedly exists."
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
    $createNativeRaw = Get-NativeResult $createResult
    $createNative = Get-SanitizedCreateInfobaseResult $createNativeRaw
    if ($createExit -ne 0 -or $createNativeRaw -ne "0") {
        Write-Host "CREATEINFOBASE failed: process_exit=$createExit dump_result=$createNative"
        throw "Disposable private CF infobase creation failed."
    }
    $createMaterialized = Test-Path -LiteralPath (Join-Path $infobaseDir "1Cv8.1CD") -PathType Leaf
    if (-not $createMaterialized) {
        throw "Disposable private CF infobase was not materialized."
    }
    Capture-CreateInfobaseEvidence

    Invoke-DesignerPhase "10-load-cf" @("/LoadCfg", "`"$resolvedCf`"")
    Invoke-DesignerPhase "20-update-database" @("/UpdateDBCfg")
    Invoke-DesignerPhase "30-check-configuration" @(
        "/CheckConfig",
        "-ConfigLogIntegrity",
        "-Server"
    )

    $phase = "40-dump-source"
    New-Item -ItemType Directory -Path $dumpDir | Out-Null
    Invoke-DesignerPhase $phase @(
        "/DumpConfigToFiles", "`"$dumpDir`"",
        "-Format", "Hierarchical"
    )

    if (-not (Test-Path -LiteralPath (Join-Path $dumpDir "Configuration.xml") -PathType Leaf)) {
        throw "Private CF source dump did not produce Configuration.xml."
    }
    $measurement = Assert-TreeHasNoLinksAndMeasure $dumpDir
    $fileCount = [int]$measurement[0]
    $totalBytes = [int64]$measurement[1]
    if ($fileCount -lt 1 -or $totalBytes -lt 1) {
        throw "Private CF source dump is unexpectedly empty."
    }

    $afterHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($afterHash -ne $beforeHash) {
        throw "Private CF source changed during validation."
    }

    if ($PreservePreparedRun) {
        if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
            throw "PreservePreparedRun requires a local diagnostics directory."
        }
        [ordered]@{
            schema_version = 1
            profile = $ExpectedProfile
            cf_sha256 = $afterHash
            run_root = $RunRoot
            source_root = $dumpDir
            infobase_path = $infobaseDir
        } | ConvertTo-Json -Depth 3 |
            Set-Content -LiteralPath (
                Join-Path $DiagnosticsDir "private-cf-prepared-local.json"
            ) -Encoding UTF8
        $cleanup = "deferred"
    } else {
        $phase = "cleanup"
        Remove-OwnedRunRoot $RunRoot
        $cleanup = "success"
    }
}
catch {
    $failure = $_
    Capture-CreateInfobaseEvidence

    try {
        if (Test-Path -LiteralPath $RunRoot) {
            Remove-OwnedRunRoot $RunRoot
        }
        $cleanup = "success"
    }
    catch {
        $cleanup = "failed"
    }
}
finally {
    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        $status = if ($null -eq $failure) { "success" } else { "failed" }
        $safeHash = if ($afterHash) { $afterHash } else { $beforeHash }
        $summary = [ordered]@{
            schema_version = 1
            profile = $ExpectedProfile
            status = $status
            failed_phase = if ($null -eq $failure) { $null } else { $phase }
            cf_sha256 = $safeHash
            dumped_file_count = $fileCount
            dumped_total_bytes = $totalBytes
            create_infobase_exit_code = $createExit
            create_infobase_result = $createNative
            create_infobase_materialized = $createMaterialized
            create_infobase_evidence = $createEvidenceStatus
            create_infobase_log_tail = $createLogTail
            cleanup = $cleanup
            timings_seconds = $timings
        }
        $completion = Complete-PrivateCfDiagnostics `
            -EvidenceDir $DiagnosticsDir `
            -OwnedRunRoot $RunRoot `
            -Summary $summary `
            -CleanupState $cleanup
        $summaryPersistence = [string]$completion.summary_persistence
        $cleanup = [string]$completion.cleanup
    }
}

Write-Host "Private CF diagnostics: create_evidence=$createEvidenceStatus summary_persistence=$summaryPersistence cleanup=$cleanup"
if ($null -ne $failure) {
    if ($phase -eq "00-create-infobase") {
        $materializedStatus = if ($null -eq $createMaterialized) {
            "<unknown>"
        } else {
            [string]$createMaterialized
        }
        Write-Host (
            "CREATEINFOBASE sanitized failure: process_exit={0} dump_result={1} materialized={2}" -f `
                $createExit, $createNative, $materializedStatus
        )
    }
    throw "Private CF source smoke failed in phase '$phase'."
}
if ($cleanup -notin @("success", "deferred")) {
    throw "Private CF source cleanup failed."
}
if ($summaryPersistence -eq "failed") {
    throw "Private CF sanitized diagnostics persistence failed."
}
if ($PreservePreparedRun) {
    Write-Host "Private CF source preparation passed for trusted profile '$ExpectedProfile'."
} else {
    Write-Host "Private CF source smoke passed for trusted profile '$ExpectedProfile'."
}
