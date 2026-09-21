# retry 2026-09-21T10:10:00.000Z
$ErrorActionPreference = "Continue"
$result = [ordered]@{
  utc = [DateTime]::UtcNow.ToString("o")
  identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
  gh_present = $false
  gh_auth_ok = $false
  repo_api_ok = $false
  actions_api_ok = $false
  origin_lsremote_ok = $false
}
$gh = Get-Command gh -ErrorAction SilentlyContinue
if ($null -ne $gh) {
  $result.gh_present = $true
  & gh auth status 1>$null 2>$null
  $result.gh_auth_ok = ($LASTEXITCODE -eq 0)
  if ($result.gh_auth_ok) {
    & gh api repos/Lesha-man/1c-ai-agent 1>$null 2>$null
    $result.repo_api_ok = ($LASTEXITCODE -eq 0)
    & gh api repos/Lesha-man/1c-ai-agent/actions/workflows/targeted-golden.yml 1>$null 2>$null
    $result.actions_api_ok = ($LASTEXITCODE -eq 0)
  }
}
& git ls-remote origin HEAD 1>$null 2>$null
$result.origin_lsremote_ok = ($LASTEXITCODE -eq 0)
$result | ConvertTo-Json -Depth 5 | Write-Host
