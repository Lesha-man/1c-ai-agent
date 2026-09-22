$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$root = "C:\actions-runner\_work\_temp\realistic-luna-canary-35733552971-1"
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    Write-Host '{"status":"missing-run-root"}'
    exit 0
}
$matches = @(
    Get-ChildItem -LiteralPath $root -Directory -Recurse -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "check_configuration-*" -or $_.Name -like "*CheckConfig*" }
)
$result = @()
foreach ($dir in $matches) {
    $log = Join-Path $dir.FullName "onec.log"
    $native = Join-Path $dir.FullName "onec.result"
    $tail = @()
    $nativeText = $null
    if (Test-Path -LiteralPath $log -PathType Leaf) {
        $tail = @(Get-Content -LiteralPath $log -Encoding UTF8 -Tail 80 -ErrorAction SilentlyContinue)
    }
    if (Test-Path -LiteralPath $native -PathType Leaf) {
        try { $nativeText = [IO.File]::ReadAllText($native).Trim() } catch {}
    }
    $result += [pscustomobject]@{
        dir = $dir.FullName
        native_result = $nativeText
        log_tail = $tail
    }
}
[pscustomobject]@{
    status = "ok"
    match_count = $result.Count
    checks = $result
} | ConvertTo-Json -Depth 6 | Write-Host
