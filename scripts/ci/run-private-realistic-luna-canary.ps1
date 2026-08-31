param(
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [Parameter(Mandatory = $true)][string]$TrustedPolicyRoot,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$ProductCommit,
    [Parameter(Mandatory = $true)][string]$PreparedManifest,
    [Parameter(Mandatory = $true)][string]$EvidenceRoot,
    [Parameter(Mandatory = $true)][string]$EffectiveProfile,
    [Parameter(Mandatory = $true)][int]$ExtensionCount
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$CanaryModel = "gpt-5.6-luna"
$CanaryReasoning = "low"
$MaxModelTurns = 4
$MaxInputTokens = 1000000
$MaxOutputTokens = 64000
$InputPerCall = 250000
$OutputPerCall = 16000

function Get-FullPath {
    param([string]$Path, [string]$Label)
    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw "$Label is empty."
    }
    return [IO.Path]::GetFullPath($Path)
}

function Stop-Broker {
    param([Diagnostics.Process]$Process)
    if ($null -eq $Process) {
        return
    }
    try {
        $Process.Refresh()
        if (-not $Process.HasExited) {
            Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
            [void]$Process.WaitForExit(5000)
        }
    }
    finally {
        $Process.Dispose()
    }
}

if ($ProductCommit -notmatch '^[0-9a-f]{40}$') {
    throw "ProductCommit must be one full lowercase 40-hex SHA."
}
if ($EffectiveProfile -notin @("base-only", "owner-real-effective-v1")) {
    throw "Luna canary effective profile is unsupported."
}
if ($ExtensionCount -lt 0 -or $ExtensionCount -gt 16) {
    throw "Luna canary extension count is outside policy."
}
if (($EffectiveProfile -eq "base-only") -ne ($ExtensionCount -eq 0)) {
    throw "Luna canary effective profile/count disagree."
}

$candidate = Get-FullPath $CandidateRoot "candidate root"
$trustedPolicy = Get-FullPath $TrustedPolicyRoot "trusted policy root"
$config = Get-FullPath $ConfigPath "runtime config"
$manifestPath = Get-FullPath $PreparedManifest "prepared manifest"
$evidence = Get-FullPath $EvidenceRoot "evidence root"
foreach ($path in @($candidate, $trustedPolicy, $evidence)) {
    if (-not (Test-Path -LiteralPath $path -PathType Container)) {
        throw "Luna canary required directory is unavailable."
    }
}
foreach ($path in @($config, $manifestPath)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Luna canary required file is unavailable."
    }
}
$brokerScript = Join-Path $trustedPolicy "scripts\ci\paid_model_budget_proxy.py"
if (-not (Test-Path -LiteralPath $brokerScript -PathType Leaf)) {
    throw "Trusted Luna canary broker script is unavailable."
}

$prepared = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ([string]$prepared.profile -ne $ExpectedProfile) {
    throw "Prepared private CF profile is not trusted."
}
$cfHash = ([string]$prepared.cf_sha256).ToLowerInvariant()
if ($cfHash -notmatch '^[0-9a-f]{64}$') {
    throw "Prepared private CF hash is malformed."
}
$sourceRoot = Get-FullPath ([string]$prepared.source_root) "prepared source root"
$infobasePath = Get-FullPath ([string]$prepared.infobase_path) "prepared infobase"
if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot "Configuration.xml") -PathType Leaf)) {
    throw "Prepared source is not a hierarchical 1C configuration dump."
}
if (-not (Test-Path -LiteralPath (Join-Path $infobasePath "1Cv8.1CD") -PathType Leaf)) {
    throw "Prepared baseline infobase is unavailable."
}

$readyFile = Join-Path $env:RUNNER_TEMP (
    "private-realistic-luna-broker-{0}-{1}.json" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT
)
$outputRoot = Join-Path $env:RUNNER_TEMP (
    "private-realistic-luna-output-{0}-{1}" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT
)
foreach ($path in @($readyFile, $outputRoot)) {
    if (Test-Path -LiteralPath $path) {
        throw "Refusing to reuse Luna canary state."
    }
}

$token = [Guid]::NewGuid().ToString("N")
$broker = $null
$canaryExit = -1
$usage = $null
$failure = $null

try {
    $env:PAID_PROXY_TOKEN = $token
    $env:PAID_PROXY_READY_FILE = $readyFile
    $env:PAID_PROXY_MAX_MODEL_TURNS = [string]$MaxModelTurns
    $env:PAID_PROXY_MAX_INPUT_TOKENS = [string]$MaxInputTokens
    $env:PAID_PROXY_MAX_OUTPUT_TOKENS = [string]$MaxOutputTokens
    $env:PAID_PROXY_INPUT_PER_CALL = [string]$InputPerCall
    $env:PAID_PROXY_OUTPUT_PER_CALL = [string]$OutputPerCall
    $env:PAID_PROXY_MAX_LIFETIME_SECONDS = "900"
    $env:PAID_PROXY_OPENAI_MODEL = $CanaryModel
    $env:PAID_PROXY_OPENAI_REASONING_EFFORT = $CanaryReasoning

    # The provider credential is consumed only by the trusted-main broker process.
    $broker = Start-Process -FilePath "python" -ArgumentList @($brokerScript) -PassThru
    $env:PAID_PROXY_OPENAI_API_KEY = $null
    $env:PAID_PROXY_DEEPSEEK_API_KEY = $null
    $env:OPENAI_PROXY_URL = $null

    $readyDeadline = [DateTime]::UtcNow.AddSeconds(20)
    while (-not (Test-Path -LiteralPath $readyFile -PathType Leaf)) {
        $broker.Refresh()
        if ($broker.HasExited) {
            throw "Luna canary broker exited during startup."
        }
        if ([DateTime]::UtcNow -ge $readyDeadline) {
            throw "Timed out starting Luna canary broker."
        }
        Start-Sleep -Milliseconds 200
    }
    $ready = Get-Content -LiteralPath $readyFile -Raw | ConvertFrom-Json
    $brokerUrl = [string]$ready.base_url
    if ($brokerUrl -notmatch '^http://127\.0\.0\.1:[0-9]+$') {
        throw "Luna canary broker returned an invalid loopback endpoint."
    }

    $env:OPENAI_API_KEY = $token
    $env:ONEC_PAID_MODEL_BROKER_URL = $brokerUrl
    $env:ONEC_REALISTIC_SOURCE_PROFILE = $ExpectedProfile
    $env:ONEC_REALISTIC_CF_SHA256 = $cfHash
    $env:NO_PROXY = "127.0.0.1,localhost"
    $env:no_proxy = "127.0.0.1,localhost"

    Write-Host (
        "Luna canary: model={0} reasoning={1} task=add-catalog-attribute max_attempts=1" -f
        $CanaryModel,
        $CanaryReasoning
    )
    Push-Location $candidate
    try {
        & python .\scripts\run_realistic_luna_canary.py `
            --config $config `
            --source-checkout $sourceRoot `
            --baseline-infobase $infobasePath `
            --output $outputRoot `
            --product-commit $ProductCommit
        $canaryExit = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }

    try {
        $usage = Invoke-RestMethod `
            -Uri "$brokerUrl/__budget" `
            -Method Get `
            -Headers @{ Authorization = "Bearer $token" } `
            -TimeoutSec 10
    }
    catch {
        throw "Luna canary broker usage read failed."
    }

    Write-Host (
        "Luna canary broker usage: calls={0} prevented={1} charged_input={2} charged_output={3}" -f
        [int64]$usage.dispatched_calls,
        [int64]$usage.prevented_calls,
        [int64]$usage.charged.input_tokens,
        [int64]$usage.charged.output_tokens
    )
    if ($canaryExit -ne 0) {
        throw "Luna canary task did not verify successfully."
    }
    if ([int64]$usage.dispatched_calls -lt 1) {
        throw "Luna canary completed without a provider dispatch."
    }
}
catch {
    $failure = $_
}
finally {
    $env:OPENAI_API_KEY = $null
    $env:ONEC_PAID_MODEL_BROKER_URL = $null
    $env:ONEC_REALISTIC_SOURCE_PROFILE = $null
    $env:ONEC_REALISTIC_CF_SHA256 = $null
    $env:PAID_PROXY_TOKEN = $null
    $env:PAID_PROXY_READY_FILE = $null
    $env:PAID_PROXY_MAX_MODEL_TURNS = $null
    $env:PAID_PROXY_MAX_INPUT_TOKENS = $null
    $env:PAID_PROXY_MAX_OUTPUT_TOKENS = $null
    $env:PAID_PROXY_INPUT_PER_CALL = $null
    $env:PAID_PROXY_OUTPUT_PER_CALL = $null
    $env:PAID_PROXY_MAX_LIFETIME_SECONDS = $null
    $env:PAID_PROXY_OPENAI_MODEL = $null
    $env:PAID_PROXY_OPENAI_REASONING_EFFORT = $null
    Stop-Broker $broker

    $calls = if ($null -eq $usage) { 0 } else { [int64]$usage.dispatched_calls }
    $chargedInput = if ($null -eq $usage) { 0 } else { [int64]$usage.charged.input_tokens }
    $chargedOutput = if ($null -eq $usage) { 0 } else { [int64]$usage.charged.output_tokens }
    $summary = [ordered]@{
        schema_version = 1
        product_commit = $ProductCommit
        source = [ordered]@{
            profile = $ExpectedProfile
            effective_profile = $EffectiveProfile
            extension_count = $ExtensionCount
            cf_sha256 = $cfHash
        }
        aggregate = [ordered]@{
            tasks_run = 1
            verified_passes = if ($canaryExit -eq 0) { 1 } else { 0 }
            verified_pass_rate = if ($canaryExit -eq 0) { 1.0 } else { 0.0 }
            multi_attempt_successes = 0
            performance_cliffs = 0
        }
        harness_passed = ($canaryExit -eq 0 -and $calls -gt 0)
        follow_up_candidates = @()
        paid_budget = [ordered]@{
            dispatched_calls = $calls
            charged_input_tokens = $chargedInput
            charged_output_tokens = $chargedOutput
        }
        diagnostic = [ordered]@{
            kind = "luna-single-task-metadata-canary"
            model = $CanaryModel
            reasoning_effort = $CanaryReasoning
            task = "add BenchmarkCanary String(20) to one existing Catalog"
            max_attempts = 1
            task_wall_seconds = 240
        }
    }
    $summary | ConvertTo-Json -Depth 8 |
        Set-Content -LiteralPath (Join-Path $evidence "trusted-realistic-summary.json") -Encoding UTF8

    if (Test-Path -LiteralPath $outputRoot) {
        Remove-Item -LiteralPath $outputRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $readyFile) {
        Remove-Item -LiteralPath $readyFile -Force -ErrorAction SilentlyContinue
    }
}

if ($null -ne $failure) {
    throw $failure
}
Write-Host "Luna metadata canary completed successfully."
