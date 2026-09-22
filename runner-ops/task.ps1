$ErrorActionPreference = "Continue"

$cutoff = [DateTime]::UtcNow.AddHours(-8)
Write-Output "START"
Test-Path -LiteralPath "C:\actions-runner\_work\_temp\realistic-luna-canary-35724774953-1"

$roots = @("C:\actions-runner\_work\_temp", (Join-Path $env:LOCALAPPDATA "Temp"))
$count = 0
foreach ($root in $roots) {
  if (-not (Test-Path -LiteralPath $root)) { continue }
  Write-Output $root
  $files = Get-ChildItem -LiteralPath $root -Filter "onec.log" -Recurse -ErrorAction SilentlyContinue
  foreach ($file in $files) {
    if ($file.PSIsContainer) { continue }
    if ($file.LastWriteTimeUtc -lt $cutoff) { continue }
    if ($file.Length -gt 4194304) { continue }
    Write-Output "LOG"
    Write-Output $file.FullName
    Write-Output $file.LastWriteTimeUtc
    Write-Output $file.Length
    $tail = Get-Content -LiteralPath $file.FullName -Tail 300 -ErrorAction SilentlyContinue
    $tail | Select-String -Pattern "error","failed","failure","checkconfig","extension" -SimpleMatch | Select-Object -Last 40
    $count = $count + 1
    if ($count -ge 30) { break }
  }
  if ($count -ge 30) { break }
}
Write-Output "COUNT"
Write-Output $count
