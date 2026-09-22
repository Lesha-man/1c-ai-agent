$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$targetProductHead = "fb48251dc446ae2c0c6f6efeeadb72b462096890"
$repoRoot = "C:\actions-runner\_work\1c-ai-agent\1c-ai-agent"
$cutoff = [DateTime]::UtcNow.AddHours(-8)
$result = [ordered]@{
  utc = [DateTime]::UtcNow.ToString("o")
  product_expected_head = $targetProductHead
  product_checkout_exists = Test-Path -LiteralPath $repoRoot -PathType Container
  product_checkout_head = $null
  product_checkout_status = @()
  failed_canary_root_exists = Test-Path -LiteralPath "C:\actions-runner\_work\_temp\realistic-luna-canary-35724774953-1"
  recent_onec_logs = @()
}
if ($result.product_checkout_exists) {
  $result.product_checkout_head = (& git -C $repoRoot rev-parse HEAD 2>$null | Select-Object -First 1)
  $result.product_checkout_status = @(& git -C $repoRoot status --short 2>$null | Select-Object -First 20)
}

$roots = @(
  "C:\actions-runner\_work\_temp",
  $repoRoot,
  (Join-Path $env:LOCALAPPDATA "Temp")
) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Container) } | Select-Object -Unique

$seen = New-Object 'System.Collections.Generic.HashSet[string]'
foreach ($root in $roots) {
  foreach ($file in Get-ChildItem -LiteralPath $root -Filter "onec.log" -File -Recurse -ErrorAction SilentlyContinue) {
    if ($file.LastWriteTimeUtc -lt $cutoff) { continue }
    if ($file.Length -gt 4MB) { continue }
    if (-not $seen.Add($file.FullName)) { continue }
    $lines = @()
    try {
      $tail = @(Get-Content -LiteralPath $file.FullName -Tail 250 -ErrorAction Stop)
      $lines = @(
        $tail |
          Where-Object { $_ -match '(?i)error|failed|failure|checkconfig|extension|ошиб|не найден|недопуст|конфликт|предупреж' } |
          Select-Object -Last 30
      )
    } catch {
      $lines = @("READ_ERROR: " + $_.Exception.GetType().Name)
    }
    $result.recent_onec_logs += [pscustomobject]@{
      path = $file.FullName
      last_write_utc = $($file.LastWriteTimeUtc.ToString("o"))
      bytes = $file.Length
      diagnostic_lines = $lines
    }
    if ($result.recent_onec_logs.Count -ge 30) { break }
  }
  if ($result.recent_onec_logs.Count -ge 30) { break }
}
$result | ConvertTo-Json -Depth 7 | Write-Host
