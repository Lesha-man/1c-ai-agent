$ErrorActionPreference = "Continue"
Set-StrictMode -Version Latest

$cutoff = [DateTime]::UtcNow.AddHours(-8)
Write-Host ("utc=" + ([DateTime]::UtcNow.ToString("o")))
$failedRoot = "C:\actions-runner\_work\_temp\realistic-luna-canary-35724774953-1"
Write-Host ("failed_canary_root_exists=" + (Test-Path -LiteralPath $failedRoot))

$roots = @(
  "C:\actions-runner\_work\_temp",
  (Join-Path $env:LOCALAPPDATA "Temp")
)
$seen = New-Object 'System.Collections.Generic.HashSet[string]'
$count = 0
foreach ($root in $roots) {
  if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
  Write-Host ("scan_root=" + $root)
  $files = @(Get-ChildItem -LiteralPath $root -Filter "onec.log" -File -Recurse -ErrorAction SilentlyContinue)
  foreach ($file in $files) {
    if ($file.LastWriteTimeUtc -lt $cutoff) { continue }
    if ($file.Length -gt 4194304) { continue }
    if (-not $seen.Add($file.FullName)) { continue }
    Write-Host ("LOG path=" + $file.FullName)
    Write-Host ("LOG utc=" + ("{0:o}" -f $file.LastWriteTimeUtc) + " bytes=" + $file.Length)
    try {
      $matches = @(
        Get-Content -LiteralPath $file.FullName -Tail 300 -ErrorAction Stop |
          Where-Object { $_ -match '(?i)error|failed|failure|checkconfig|extension|ошиб|не найден|недопуст|конфликт|предупреж' } |
          Select-Object -Last 40
      )
      foreach ($line in $matches) {
        Write-Host ("DIAG " + $line)
      }
    } catch {
      Write-Host ("READ_ERROR " + $_.Exception.Message)
    }
    $count++
    if ($count -ge 30) { break }
  }
  if ($count -ge 30) { break }
}
Write-Host ("recent_onec_logs_count=" + $count)
exit 0
