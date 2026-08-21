param(
    [string]$OneCBin = $env:ONEC_BIN,
    [string]$FixtureDir = "",
    [string]$RunRoot = "",
    [string]$DiagnosticsDir = $env:CI_RESULTS_DIR,
    [string]$ExpectedBaselineValue = "baseline",
    [string]$ReplacementValue = "changed",
    [int]$PhaseTimeoutMilliseconds = 60000
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

if ([string]::IsNullOrWhiteSpace($ExpectedBaselineValue)) {
    throw "ExpectedBaselineValue must not be empty."
}
if ([string]::IsNullOrWhiteSpace($ReplacementValue)) {
    throw "ReplacementValue must not be empty."
}
if ($ExpectedBaselineValue -eq $ReplacementValue) {
    throw "ExpectedBaselineValue and ReplacementValue must differ."
}
if ($PhaseTimeoutMilliseconds -lt 1 -or $PhaseTimeoutMilliseconds -gt 1800000) {
    throw "PhaseTimeoutMilliseconds must be between 1 and 1800000."
}

$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
if ([string]::IsNullOrWhiteSpace($FixtureDir)) {
    $FixtureDir = Join-Path $repoRoot "fixtures\onec\TestConfiguration"
}
$FixtureDir = [System.IO.Path]::GetFullPath($FixtureDir)
if (-not (Test-Path -LiteralPath (Join-Path $FixtureDir "Configuration.xml") -PathType Leaf)) {
    throw "1C fixture Configuration.xml not found: $FixtureDir"
}

if ([string]::IsNullOrWhiteSpace($RunRoot)) {
    $baseRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
    $RunRoot = Join-Path $baseRoot ("onec-fixture-" + [guid]::NewGuid().ToString("N"))
}
$RunRoot = [System.IO.Path]::GetFullPath($RunRoot)
$separator = [System.IO.Path]::DirectorySeparatorChar
$runComparable = $RunRoot.TrimEnd($separator)
$filesystemRoot = [System.IO.Path]::GetPathRoot($RunRoot)
$filesystemRootComparable = $filesystemRoot.TrimEnd($separator)
if (
    [string]::Equals(
        $runComparable,
        $filesystemRootComparable,
        [System.StringComparison]::OrdinalIgnoreCase
    )
) {
    throw "RunRoot must not be a filesystem root."
}
if (Test-Path -LiteralPath $RunRoot) {
    throw "RunRoot must not already exist; cleanup only owns directories created by this run."
}
$runParent = Split-Path -Parent $RunRoot
if ([string]::IsNullOrWhiteSpace($runParent) -or -not (Test-Path -LiteralPath $runParent -PathType Container)) {
    throw "RunRoot parent directory must already exist: $runParent"
}
$infobaseDir = Join-Path $RunRoot "infobase"

if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    $DiagnosticsDir = [System.IO.Path]::GetFullPath($DiagnosticsDir)
    $diagnosticsComparable = $DiagnosticsDir.TrimEnd($separator)
    $runPrefix = $runComparable + $separator
    if (
        [string]::Equals(
            $diagnosticsComparable,
            $runComparable,
            [System.StringComparison]::OrdinalIgnoreCase
        ) -or
        $diagnosticsComparable.StartsWith(
            $runPrefix,
            [System.StringComparison]::OrdinalIgnoreCase
        )
    ) {
        throw "DiagnosticsDir must be outside RunRoot so cleanup cannot delete diagnostics."
    }
}

$resolved = & "$PSScriptRoot\resolve-onec.ps1" -OneCBin $OneCBin
$oneCExe = $resolved.OneCExe

if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    New-Item -ItemType Directory -Force -Path $DiagnosticsDir | Out-Null
}
New-Item -ItemType Directory -Path $RunRoot -ErrorAction Stop | Out-Null

$timings = [ordered]@{}
$failure = $null
$cleanupError = $null
$beforeHash = ""
$afterHash = ""
$targetName = [string][char]0x041C
$targetObject = "CommonModule.$targetName"
$targetRelativeModule = "CommonModules\$targetName\Ext\Module.bsl"
$targetLoadModule = "CommonModules/$targetName/Ext/Module.bsl"
$baselineMarker = '"' + $ExpectedBaselineValue + '"'
$changedMarker = '"' + $ReplacementValue + '"'

function Write-Utf8Bom {
    param([string]$Path, [string]$Text)

    $parent = Split-Path -Parent $Path
    if ($parent) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $encoding = New-Object System.Text.UTF8Encoding($true)
    [System.IO.File]::WriteAllText($Path, $Text, $encoding)
}

function Copy-Diagnostic {
    param([string]$Source, [string]$Name)

    if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        return
    }
    if (Test-Path -LiteralPath $Source -PathType Leaf) {
        Copy-Item -LiteralPath $Source -Destination (Join-Path $DiagnosticsDir $Name) -Force
    }
}

function Get-LogTail {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return "<1C /Out log was not created>"
    }
    $lines = Get-Content -LiteralPath $Path
    return (($lines | Select-Object -Last 80) -join [Environment]::NewLine)
}

function Invoke-OwnedProcess {
    param(
        [string]$Phase,
        [string]$FilePath,
        [string[]]$Arguments
    )

    $process = $null
    try {
        $process = Start-Process -FilePath $FilePath -ArgumentList $Arguments -PassThru -NoNewWindow
        try {
            $processHandle = $process.Handle
        }
        catch {
            throw "$Phase could not cache its native process handle: $($_.Exception.Message)"
        }
        if ($processHandle -eq [IntPtr]::Zero) {
            throw "$Phase returned an invalid native process handle."
        }
        if (-not $process.WaitForExit($PhaseTimeoutMilliseconds)) {
            $ownedPid = $process.Id
            if (-not $process.HasExited) {
                try {
                    Stop-Process -Id $ownedPid -Force -ErrorAction Stop
                }
                catch {
                    if (-not $process.HasExited) {
                        throw "$Phase timed out and owned 1C PID $ownedPid could not be terminated: $($_.Exception.Message)"
                    }
                }
            }
            if (-not $process.WaitForExit(5000)) {
                throw "$Phase timed out and owned 1C PID $ownedPid did not exit after termination."
            }
            throw "$Phase timed out after $PhaseTimeoutMilliseconds ms. Owned 1C PID $ownedPid was terminated."
        }
        $process.WaitForExit()
        $process.Refresh()
        if (-not $process.HasExited) {
            throw "$Phase completed its timed wait without a finalized process state."
        }
        try {
            $exitCode = $process.ExitCode
        }
        catch {
            throw "$Phase completed but its process exit code is unavailable: $($_.Exception.Message)"
        }
        if ($null -eq $exitCode) {
            throw "$Phase completed but its process exit code is unavailable."
        }
        return [int]$exitCode
    }
    finally {
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
}

function Assert-BatchResult {
    param(
        [string]$Phase,
        [int]$ProcessExitCode,
        [string]$ResultPath,
        [string]$LogPath
    )

    if (-not (Test-Path -LiteralPath $ResultPath -PathType Leaf)) {
        throw "$Phase did not create /DumpResult. Process exit: $ProcessExitCode.`n$(Get-LogTail $LogPath)"
    }
    $nativeResult = (Get-Content -LiteralPath $ResultPath -Raw).Trim()
    if ($ProcessExitCode -ne 0 -or $nativeResult -ne "0") {
        throw "$Phase failed. Process exit: $ProcessExitCode; /DumpResult: '$nativeResult'.`n$(Get-LogTail $LogPath)"
    }
}

function Invoke-CreateInfobase {
    $phase = "00-create-infobase"
    $logPath = Join-Path $RunRoot "$phase.log"
    $resultPath = Join-Path $RunRoot "$phase.result"
    $connection = "File=`"$infobaseDir`";"
    $arguments = @("CREATEINFOBASE", $connection, "/Out", "`"$logPath`"", "/DumpResult", "`"$resultPath`"")
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $processExitCode = -1
    try {
        Write-Host "[$phase] creating $infobaseDir"
        $processExitCode = Invoke-OwnedProcess $phase $oneCExe $arguments
    }
    finally {
        $watch.Stop()
        $timings[$phase] = [math]::Round($watch.Elapsed.TotalSeconds, 3)
        Copy-Diagnostic $logPath "$phase.log"
        Copy-Diagnostic $resultPath "$phase.result"
    }
    Assert-BatchResult $phase $processExitCode $resultPath $logPath

    $databaseFile = Join-Path $infobaseDir "1Cv8.1CD"
    if (-not (Test-Path -LiteralPath $databaseFile -PathType Leaf)) {
        throw "$phase reported success but $databaseFile does not exist."
    }
}

function Invoke-DesignerPhase {
    param(
        [string]$Phase,
        [string[]]$BatchArguments
    )

    $logPath = Join-Path $RunRoot "$Phase.log"
    $resultPath = Join-Path $RunRoot "$Phase.result"
    $arguments = @("DESIGNER", "/F", "`"$infobaseDir`"") + $BatchArguments + @(
        "/Out", "`"$logPath`"",
        "/DumpResult", "`"$resultPath`"",
        "/DisableStartupDialogs"
    )
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $processExitCode = -1
    try {
        Write-Host "[$Phase] 1cv8 DESIGNER"
        $processExitCode = Invoke-OwnedProcess $Phase $oneCExe $arguments
    }
    finally {
        $watch.Stop()
        $timings[$Phase] = [math]::Round($watch.Elapsed.TotalSeconds, 3)
        Copy-Diagnostic $logPath "$Phase.log"
        Copy-Diagnostic $resultPath "$Phase.result"
    }
    Assert-BatchResult $Phase $processExitCode $resultPath $logPath
}

try {
    Invoke-CreateInfobase

    Invoke-DesignerPhase "10-load-fixture" @(
        "/LoadConfigFromFiles", "`"$FixtureDir`"",
        "-Format", "Hierarchical"
    )

    Invoke-DesignerPhase "15-update-database" @("/UpdateDBCfg")

    $dumpList = Join-Path $RunRoot "dump-objects.txt"
    Write-Utf8Bom $dumpList ($targetObject + "`r`n")

    $dumpBefore = Join-Path $RunRoot "dump-before"
    New-Item -ItemType Directory -Force -Path $dumpBefore | Out-Null
    Invoke-DesignerPhase "20-dump-before" @(
        "/DumpConfigToFiles", "`"$dumpBefore`"",
        "-listFile", "`"$dumpList`"",
        "-Format", "Hierarchical"
    )

    $beforeModule = Join-Path $dumpBefore $targetRelativeModule
    if (-not (Test-Path -LiteralPath $beforeModule -PathType Leaf)) {
        throw "Target BSL module was not dumped: $beforeModule"
    }
    $beforeText = Get-Content -LiteralPath $beforeModule -Raw
    if (-not $beforeText.Contains($baselineMarker)) {
        throw "Dumped fixture module does not contain the expected baseline marker."
    }
    $beforeHash = (Get-FileHash -LiteralPath $beforeModule -Algorithm SHA256).Hash
    Copy-Diagnostic $beforeModule "20-before-Module.bsl"

    $changedText = $beforeText.Replace($baselineMarker, $changedMarker)
    if ($changedText -eq $beforeText) {
        throw "Deterministic BSL edit produced no change."
    }
    Write-Utf8Bom $beforeModule $changedText

    $loadList = Join-Path $RunRoot "load-files.txt"
    Write-Utf8Bom $loadList ($targetLoadModule + "`r`n")
    Invoke-DesignerPhase "30-partial-load" @(
        "/LoadConfigFromFiles", "`"$dumpBefore`"",
        "-listFile", "`"$loadList`"",
        "-partial",
        "-updateConfigDumpInfo",
        "-Format", "Hierarchical"
    )

    Invoke-DesignerPhase "40-check-configuration" @(
        "/CheckConfig",
        "-ConfigLogIntegrity",
        "-Server"
    )

    $dumpAfter = Join-Path $RunRoot "dump-after"
    New-Item -ItemType Directory -Force -Path $dumpAfter | Out-Null
    Invoke-DesignerPhase "50-dump-after" @(
        "/DumpConfigToFiles", "`"$dumpAfter`"",
        "-listFile", "`"$dumpList`"",
        "-Format", "Hierarchical"
    )

    $afterModule = Join-Path $dumpAfter $targetRelativeModule
    if (-not (Test-Path -LiteralPath $afterModule -PathType Leaf)) {
        throw "Changed BSL module was not re-dumped: $afterModule"
    }
    $afterText = Get-Content -LiteralPath $afterModule -Raw
    if (-not $afterText.Contains($changedMarker) -or $afterText.Contains($baselineMarker)) {
        throw "Authoritative re-dump does not contain the expected changed BSL state."
    }
    $afterHash = (Get-FileHash -LiteralPath $afterModule -Algorithm SHA256).Hash
    if ($afterHash -eq $beforeHash) {
        throw "Authoritative before/after BSL hashes are unexpectedly identical."
    }
    Copy-Diagnostic $afterModule "50-after-Module.bsl"

    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        @"
status=success
target=$targetObject
fixture=$FixtureDir
before_sha256=$beforeHash
after_sha256=$afterHash
"@ | Set-Content -LiteralPath (Join-Path $DiagnosticsDir "fixture-summary.txt") -Encoding UTF8
    }

    Write-Host "1C fixture round-trip passed: dump -> edit -> partial load -> check -> re-dump."
}
catch {
    $failure = $_
    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        ($_ | Out-String) | Set-Content -LiteralPath (Join-Path $DiagnosticsDir "fixture-failure.txt") -Encoding UTF8
    }
}
finally {
    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        $timings | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $DiagnosticsDir "fixture-timings.json") -Encoding UTF8
    }

    if (Test-Path -LiteralPath $RunRoot) {
        try {
            Write-Host "Cleaning temporary fixture directory: $RunRoot"
            Remove-Item -LiteralPath $RunRoot -Recurse -Force -ErrorAction Stop
        }
        catch {
            $cleanupError = $_
            if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
                ($_ | Out-String) | Set-Content -LiteralPath (Join-Path $DiagnosticsDir "fixture-cleanup-failure.txt") -Encoding UTF8
            }
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        $cleanupStatus = if ($null -eq $cleanupError) { "success" } else { "failed" }
        "cleanup=$cleanupStatus" | Set-Content -LiteralPath (Join-Path $DiagnosticsDir "fixture-cleanup.txt") -Encoding UTF8
    }
}

if ($null -ne $failure) {
    throw $failure
}
if ($null -ne $cleanupError) {
    throw $cleanupError
}
