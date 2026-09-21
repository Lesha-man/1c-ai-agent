$ErrorActionPreference = "Stop"
$names = @(
    "OPENAI_API_KEY",
    "PAID_PROXY_OPENAI_API_KEY",
    "OPENAI_PROXY_URL",
    "ONEC_PAID_MODEL_BROKER_URL",
    "DEEPSEEK_API_KEY"
)
$result = [ordered]@{
    utc = [DateTime]::UtcNow.ToString("o")
    identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    process = [ordered]@{}
    user = [ordered]@{}
    machine = [ordered]@{}
}
foreach ($name in $names) {
    $result.process[$name] = -not [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name, "Process"))
    $result.user[$name] = -not [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name, "User"))
    $result.machine[$name] = -not [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name, "Machine"))
}
$result | ConvertTo-Json -Depth 5 | Write-Host
