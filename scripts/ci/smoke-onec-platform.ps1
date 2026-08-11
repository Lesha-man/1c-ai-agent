param(
    [string]$OneCBin = $env:ONEC_BIN,
    [string]$RunRoot = "",
    [string]$DiagnosticsDir = $env:CI_RESULTS_DIR
)

$ErrorActionPreference = "Stop"

$resolved = & "$PSScriptRoot\resolve-onec.ps1" -OneCBin $OneCBin
$oneCExe = $resolved.OneCExe

if ([string]::IsNullOrWhiteSpace($RunRoot)) {
    $baseRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
    $RunRoot = Join-Path $baseRoot ("onec-ai-agent-" + [guid]::NewGuid().ToString("N"))
}

$RunRoot = [System.IO.Path]::GetFullPath($RunRoot)
$infobaseDir = Join-Path $RunRoot "infobase"
$logPath = Join-Path $RunRoot "create-infobase.log"
$resultPath = Join-Path $RunRoot "create-infobase.result"

New-Item -ItemType Directory -Force -Path $RunRoot | Out-Null
if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    $DiagnosticsDir = [System.IO.Path]::GetFullPath($DiagnosticsDir)
    New-Item -ItemType Directory -Force -Path $DiagnosticsDir | Out-Null
}

try {
    Write-Host "Creating temporary 1C infobase: $infobaseDir"
    $connection = "File=`"$infobaseDir`";"
    $arguments = @(
        "CREATEINFOBASE",
        $connection,
        "/Out", $logPath,
        "/DumpResult", $resultPath
    )

    # 1cv8.exe is a Windows GUI executable. Invoke it through Start-Process so
    # PowerShell waits for CREATEINFOBASE to finish before inspecting result files.
    $process = Start-Process `
        -FilePath $oneCExe `
        -ArgumentList $arguments `
        -Wait `
        -PassThru `
        -NoNewWindow
    $processExitCode = $process.ExitCode

    if (-not (Test-Path -LiteralPath $resultPath -PathType Leaf)) {
        $log = if (Test-Path -LiteralPath $logPath -PathType Leaf) {
            Get-Content -LiteralPath $logPath -Raw
        } else {
            "<1C /Out log was not created>"
        }
        throw "1C did not produce /DumpResult file. Process exit code: $processExitCode.`n$log"
    }

    $result = (Get-Content -LiteralPath $resultPath -Raw).Trim()
    if ($result -ne "0") {
        $log = if (Test-Path -LiteralPath $logPath -PathType Leaf) {
            Get-Content -LiteralPath $logPath -Raw
        } else {
            "<1C /Out log was not created>"
        }
        throw "CREATEINFOBASE failed with result '$result' (process exit $processExitCode).`n$log"
    }

    $databaseFile = Join-Path $infobaseDir "1Cv8.1CD"
    if (-not (Test-Path -LiteralPath $databaseFile -PathType Leaf)) {
        throw "CREATEINFOBASE reported success but $databaseFile was not created."
    }

    Write-Host "1C platform smoke test passed. Temporary infobase was created successfully."
}
finally {
    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        if (Test-Path -LiteralPath $logPath -PathType Leaf) {
            Copy-Item -LiteralPath $logPath -Destination (Join-Path $DiagnosticsDir "create-infobase.log") -Force
        }
        if (Test-Path -LiteralPath $resultPath -PathType Leaf) {
            Copy-Item -LiteralPath $resultPath -Destination (Join-Path $DiagnosticsDir "create-infobase.result") -Force
        }
    }

    if (Test-Path -LiteralPath $RunRoot) {
        Write-Host "Cleaning temporary test directory: $RunRoot"
        Remove-Item -LiteralPath $RunRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
