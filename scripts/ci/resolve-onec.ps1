param(
    [string]$OneCBin = $env:ONEC_BIN
)

$ErrorActionPreference = "Stop"

$defaultBin = "C:\Program Files\1cv8\8.3.27.1644\bin"
if ([string]::IsNullOrWhiteSpace($OneCBin)) {
    $OneCBin = $defaultBin
}

$OneCBin = [System.IO.Path]::GetFullPath($OneCBin)
$oneCExe = Join-Path $OneCBin "1cv8.exe"
$ibcmdExe = Join-Path $OneCBin "ibcmd.exe"

if (-not (Test-Path -LiteralPath $oneCExe -PathType Leaf)) {
    throw "1C platform executable not found: $oneCExe. Set ONEC_BIN to the installed 1C bin directory."
}

Write-Host "1C bin: $OneCBin"
Write-Host "1cv8.exe: $oneCExe"
if (Test-Path -LiteralPath $ibcmdExe -PathType Leaf) {
    Write-Host "ibcmd.exe: $ibcmdExe"
} else {
    Write-Warning "ibcmd.exe was not found. CREATEINFOBASE smoke tests can still use 1cv8.exe."
}

if ($env:GITHUB_ENV) {
    "ONEC_BIN=$OneCBin" | Out-File -FilePath $env:GITHUB_ENV -Encoding utf8 -Append
    "ONEC_EXE=$oneCExe" | Out-File -FilePath $env:GITHUB_ENV -Encoding utf8 -Append
    if (Test-Path -LiteralPath $ibcmdExe -PathType Leaf) {
        "ONEC_IBCMD=$ibcmdExe" | Out-File -FilePath $env:GITHUB_ENV -Encoding utf8 -Append
    }
}

[pscustomobject]@{
    Bin = $OneCBin
    OneCExe = $oneCExe
    IbcmdExe = if (Test-Path -LiteralPath $ibcmdExe -PathType Leaf) { $ibcmdExe } else { $null }
}
