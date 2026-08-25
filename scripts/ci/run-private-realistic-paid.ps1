param(
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$ProductCommit,
    [Parameter(Mandatory = $true)][string]$PreparedManifest,
    [Parameter(Mandatory = $true)][string]$EvidenceRoot,
    [Parameter(Mandatory = $true)][int64]$MaxModelTurns,
    [Parameter(Mandatory = $true)][int64]$MaxPaidInputTokens,
    [Parameter(Mandatory = $true)][int64]$MaxPaidOutputTokens,
    [Parameter(Mandatory = $true)][ValidateSet("base-only", "owner-real-effective-v1")]
    [string]$EffectiveProfile,
    [Parameter(Mandatory = $true)][ValidateRange(0, 16)][int]$ExtensionCount,
    [Parameter(Mandatory = $true)][int64]$InputTokenAllowancePerCall,
    [Parameter(Mandatory = $true)][int64]$OutputTokenAllowancePerCall
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$ExpectedCfPath = [IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')
$RunMarkerName = ".onec-ai-private-cf-run"
$RunMarkerValue = "onec-ai-private-cf-run-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint
$AllowedCategories = @(
    "product-bug",
    "unsupported-breadth",
    "safety-boundary",
    "needs-human",
    "upstream-tool",
    "benchmark-environment"
)

function Get-FullPath {
    param([string]$Path, [string]$Label)
    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw "$Label is empty."
    }
    return [IO.Path]::GetFullPath($Path)
}

function Assert-ContainedPath {
    param([string]$Path, [string]$Root, [string]$Label)
    $full = Get-FullPath $Path $Label
    $base = (Get-FullPath $Root "$Label root").TrimEnd('\', '/')
    $prefix = $base + [IO.Path]::DirectorySeparatorChar
    if (-not $full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "$Label is outside its trusted root."
    }
    return $full
}

function Assert-RealDirectory {
    param([string]$Path, [string]$Label)
    $full = Get-FullPath $Path $Label
    $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop
    if (-not $item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "$Label must be a real directory."
    }
    return $full
}

function Get-TreeFingerprint {
    param([string]$Root)
    $rootFull = Assert-RealDirectory $Root "private realistic source"
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($rootFull)
    $files = New-Object System.Collections.Generic.List[object]
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Private realistic source contains a reparse point."
            }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
            } else {
                $files.Add($item)
            }
        }
    }
    $records = New-Object System.Collections.Generic.List[string]
    $totalBytes = [int64]0
    foreach ($file in ($files | Sort-Object FullName)) {
        $relative = $file.FullName.Substring($rootFull.Length).TrimStart('\', '/').Replace('\', '/')
        $hash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $totalBytes += [int64]$file.Length
        $records.Add("$relative|$hash|$($file.Length)")
    }
    if ($records.Count -lt 1) {
        throw "Private realistic source is empty."
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $payload = [Text.Encoding]::UTF8.GetBytes(($records -join "`n"))
        $digest = $sha.ComputeHash($payload)
    }
    finally {
        $sha.Dispose()
    }
    return [pscustomobject]@{
        sha256 = ([BitConverter]::ToString($digest)).Replace("-", "").ToLowerInvariant()
        file_count = $records.Count
        total_bytes = $totalBytes
    }
}

function Remove-OwnedPreparedRun {
    param([string]$RunRoot, [string]$RunnerTemp)
    if (-not (Test-Path -LiteralPath $RunRoot)) {
        return
    }
    $run = Assert-ContainedPath $RunRoot $RunnerTemp "private CF prepared run"
    $item = Get-Item -LiteralPath $run -Force -ErrorAction Stop
    if (-not $item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "Private CF prepared run is unsafe."
    }
    $marker = Join-Path $run $RunMarkerName
    $markerItem = Get-Item -LiteralPath $marker -Force -ErrorAction Stop
    if (
        $markerItem.PSIsContainer -or
        ($markerItem.Attributes -band $ReparsePoint) -or
        ((Get-Content -LiteralPath $marker -Raw).Trim() -ne $RunMarkerValue)
    ) {
        throw "Private CF prepared run ownership marker is invalid."
    }
    [void](Get-TreeFingerprint $run)
    Remove-Item -LiteralPath $run -Recurse -Force -ErrorAction Stop
}

if ($ProductCommit -notmatch '^[0-9a-f]{40}$') {
    throw "ProductCommit must be one full lowercase 40-hex SHA."
}
if (($EffectiveProfile -eq "base-only") -ne ($ExtensionCount -eq 0)) {
    throw "Trusted effective profile/count disagree."
}
if (
    $MaxModelTurns -le 0 -or
    $MaxPaidInputTokens -le 0 -or
    $MaxPaidOutputTokens -le 0 -or
    $InputTokenAllowancePerCall -le 0 -or
    $OutputTokenAllowancePerCall -le 0 -or
    $InputTokenAllowancePerCall -gt $MaxPaidInputTokens -or
    $OutputTokenAllowancePerCall -gt $MaxPaidOutputTokens
) {
    throw "Paid benchmark limits are invalid."
}

$candidate = Assert-RealDirectory $CandidateRoot "candidate checkout"
$config = Get-FullPath $ConfigPath "runtime config"
if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
    throw "Runner-local runtime config is unavailable."
}
$evidence = Assert-RealDirectory $EvidenceRoot "trusted evidence root"
$manifestPath = Get-FullPath $PreparedManifest "prepared private CF manifest"
$manifestItem = Get-Item -LiteralPath $manifestPath -Force -ErrorAction Stop
if ($manifestItem.PSIsContainer -or ($manifestItem.Attributes -band $ReparsePoint)) {
    throw "Prepared private CF manifest must be a real file."
}
$prepared = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ([string]$prepared.profile -ne $ExpectedProfile) {
    throw "Prepared private CF profile is not trusted."
}
$cfHash = ([string]$prepared.cf_sha256).ToLowerInvariant()
if ($cfHash -notmatch '^[0-9a-f]{64}$') {
    throw "Prepared private CF hash is malformed."
}
$runnerTemp = Assert-RealDirectory $env:RUNNER_TEMP "RUNNER_TEMP"
$runRoot = Assert-ContainedPath ([string]$prepared.run_root) $runnerTemp "prepared run root"
$sourceRoot = Assert-ContainedPath ([string]$prepared.source_root) $runRoot "prepared source root"
$infobasePath = Assert-ContainedPath ([string]$prepared.infobase_path) $runRoot "prepared infobase"
[void](Assert-RealDirectory $sourceRoot "prepared source root")
[void](Assert-RealDirectory $infobasePath "prepared infobase")
if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot "Configuration.xml") -PathType Leaf)) {
    throw "Prepared source is not a hierarchical 1C configuration dump."
}
$currentCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($currentCfHash -ne $cfHash) {
    throw "Owner CF changed after trusted preparation."
}
$sourceBefore = Get-TreeFingerprint $sourceRoot

$output = Join-Path $runnerTemp ("private-realistic-paid-{0}-{1}" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$localLog = Join-Path $runnerTemp ("private-realistic-local-{0}-{1}.log" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$readyFile = Join-Path $runnerTemp ("private-realistic-broker-{0}-{1}.json" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
foreach ($path in @($output, $localLog, $readyFile)) {
    if (Test-Path -LiteralPath $path) {
        throw "Refusing to reuse private realistic run state."
    }
}

$broker = $null
$brokerStartedTicks = [int64]0
$brokerToken = [Guid]::NewGuid().ToString("N")
$brokerUrl = ""
$proxyState = $null
$benchmarkExit = -1
$failure = $null
$failureStage = "broker-startup"
$failureCode = "broker-startup"
$cleanupFailure = $null
$cleanupStage = "complete"
$cleanupCode = "none"
$trustedReportValidated = $false
$tasksRun = $null
$verifiedPasses = $null
$verifiedPassRate = $null
$multiAttemptSuccesses = $null
$performanceCliffs = $null
$harnessPassed = $null
$safeCandidates = @()
$sanitizedCandidates = @()
$summary = $null

try {
    $env:PAID_PROXY_TOKEN = $brokerToken
    $env:PAID_PROXY_READY_FILE = $readyFile
    $env:PAID_PROXY_MAX_MODEL_TURNS = [string]$MaxModelTurns
    $env:PAID_PROXY_MAX_INPUT_TOKENS = [string]$MaxPaidInputTokens
    $env:PAID_PROXY_MAX_OUTPUT_TOKENS = [string]$MaxPaidOutputTokens
    $env:PAID_PROXY_INPUT_PER_CALL = [string]$InputTokenAllowancePerCall
    $env:PAID_PROXY_OUTPUT_PER_CALL = [string]$OutputTokenAllowancePerCall
    $env:PAID_PROXY_MAX_LIFETIME_SECONDS = "7200"
    $brokerScript = Join-Path $PSScriptRoot "paid_model_budget_proxy.py"
    $broker = Start-Process -FilePath "python" -ArgumentList @($brokerScript) -PassThru
    $brokerStartedTicks = $broker.StartTime.ToUniversalTime().Ticks

    # Real provider keys are only inherited by the trusted broker process.
    $env:PAID_PROXY_OPENAI_API_KEY = $null
    $env:PAID_PROXY_DEEPSEEK_API_KEY = $null

    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    while (-not (Test-Path -LiteralPath $readyFile -PathType Leaf)) {
        $broker.Refresh()
        if ($broker.HasExited) {
            throw "Trusted paid-budget broker exited during startup."
        }
        if ([DateTime]::UtcNow -ge $deadline) {
            throw "Timed out starting trusted paid-budget broker."
        }
        Start-Sleep -Milliseconds 200
    }
    $ready = Get-Content -LiteralPath $readyFile -Raw | ConvertFrom-Json
    $brokerUrl = [string]$ready.base_url
    if ($brokerUrl -notmatch '^http://127\.0\.0\.1:[0-9]+$') {
        throw "Trusted broker returned an invalid loopback endpoint."
    }

    $failureStage = "candidate-execution"
    $failureCode = "candidate-execution"
    $env:OPENAI_API_KEY = $brokerToken
    $env:DEEPSEEK_API_KEY = $brokerToken
    $env:OPENAI_PROXY_URL = $null
    $env:NO_PROXY = "127.0.0.1,localhost"
    $env:no_proxy = "127.0.0.1,localhost"
    $env:ONEC_PAID_MODEL_BROKER_URL = $brokerUrl
    $env:ONEC_REALISTIC_TRUSTED_PRODUCT_SHA = $ProductCommit
    $env:ONEC_REALISTIC_SOURCE_PROFILE = $ExpectedProfile
    $env:ONEC_REALISTIC_CF_SHA256 = $cfHash

    Push-Location $candidate
    try {
        & python .\scripts\run-realistic-benchmark.py `
            --config $config `
            --source-checkout $sourceRoot `
            --output $output `
            --product-commit $ProductCommit `
            --max-model-turns $MaxModelTurns `
            --max-paid-input-tokens $MaxPaidInputTokens `
            --max-paid-output-tokens $MaxPaidOutputTokens `
            --input-token-allowance-per-call $InputTokenAllowancePerCall `
            --output-token-allowance-per-call $OutputTokenAllowancePerCall `
            --confirm-paid-live-run *> $localLog
        $benchmarkExit = $LASTEXITCODE
    }
    finally {
        Pop-Location
        $env:OPENAI_API_KEY = $null
        $env:DEEPSEEK_API_KEY = $null
        $env:ONEC_PAID_MODEL_BROKER_URL = $null
        $env:ONEC_REALISTIC_TRUSTED_PRODUCT_SHA = $null
        $env:ONEC_REALISTIC_SOURCE_PROFILE = $null
        $env:ONEC_REALISTIC_CF_SHA256 = $null
    }

    if ($benchmarkExit -notin @(0, 1)) {
        $failureStage = "candidate-execution"
        $failureCode = "unexpected-exit"
        throw "Candidate realistic benchmark terminated unexpectedly."
    }

    $failureStage = "candidate-report"
    $failureCode = "missing-report"
    $reportPath = Join-Path $output "realistic-benchmark.json"
    if (-not (Test-Path -LiteralPath $reportPath -PathType Leaf)) {
        throw "Candidate realistic benchmark did not produce its machine report."
    }
    $failureCode = "invalid-report"
    $report = Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json
    $failureCode = "report-contract"
    if ([string]$report.product_commit -ne $ProductCommit) {
        throw "Candidate report product commit differs from the trusted SHA."
    }
    if ([string]$report.source.profile -ne $ExpectedProfile) {
        throw "Candidate report source profile differs from trusted private source."
    }
    if (([string]$report.source.cf_sha256).ToLowerInvariant() -ne $cfHash) {
        throw "Candidate report CF hash differs from trusted private source."
    }
    $tasksRun = [int]$report.aggregate.tasks_run
    if ($tasksRun -lt 5 -or $tasksRun -gt 10) {
        throw "Private realistic benchmark must score 5..10 tasks."
    }
    $harnessPassed = [bool]$report.harness_passed
    if (($benchmarkExit -eq 0) -ne $harnessPassed) {
        throw "Candidate benchmark exit code disagrees with harness_passed."
    }
    $verifiedPasses = [int]$report.aggregate.verified_passes
    $verifiedPassRate = [double]$report.aggregate.verified_pass_rate
    $multiAttemptSuccesses = [int]$report.aggregate.multi_attempt_successes
    $performanceCliffs = [int]$report.aggregate.performance_cliffs

    $failureStage = "broker-state"
    $failureCode = "broker-state-unavailable"
    $proxyState = Invoke-RestMethod `
        -Uri "$brokerUrl/__budget" `
        -Method Get `
        -Headers @{ Authorization = "Bearer $brokerToken" }

    $failureStage = "budget-contract"
    $failureCode = "budget-contract"
    $expected = @{
        max_model_turns = $MaxModelTurns
        max_input_tokens = $MaxPaidInputTokens
        max_output_tokens = $MaxPaidOutputTokens
        input_token_allowance_per_call = $InputTokenAllowancePerCall
        output_token_allowance_per_call = $OutputTokenAllowancePerCall
    }
    foreach ($name in $expected.Keys) {
        if ([int64]$proxyState.limits.$name -ne [int64]$expected[$name]) {
            throw "Trusted paid-budget broker limits differ from requested limits."
        }
        if ([int64]$report.controls.paid_budget.limits.$name -ne [int64]$expected[$name]) {
            throw "Candidate paid-budget report differs from trusted limits."
        }
    }
    if (
        [int64]$proxyState.dispatched_calls -lt 0 -or
        [int64]$proxyState.charged.input_tokens -lt 0 -or
        [int64]$proxyState.charged.output_tokens -lt 0
    ) {
        throw "Trusted paid-budget broker returned invalid counters."
    }
    if ([int64]$proxyState.dispatched_calls -ne [int64]$report.controls.paid_budget.dispatched_calls) {
        throw "Candidate model dispatch count differs from trusted transport count."
    }
    if (
        [int64]$proxyState.dispatched_calls -gt $MaxModelTurns -or
        [int64]$proxyState.charged.input_tokens -gt $MaxPaidInputTokens -or
        [int64]$proxyState.charged.output_tokens -gt $MaxPaidOutputTokens
    ) {
        throw "Trusted paid-budget broker exceeded a hard limit."
    }

    $failureStage = "follow-up-contract"
    $failureCode = "follow-up-contract"
    foreach ($candidateItem in @($report.follow_up_candidates)) {
        $taskId = [string]$candidateItem.task_id
        $category = [string]$candidateItem.category
        if ($taskId -notmatch '^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$') {
            throw "Candidate follow-up task id is unsafe."
        }
        if ($category -notin $AllowedCategories) {
            throw "Candidate follow-up category is unsupported."
        }
        $safeCandidates += [ordered]@{
            task_id = $taskId
            category = $category
        }
    }
    if ($safeCandidates.Count -gt 10) {
        throw "Candidate follow-up list exceeds the task bound."
    }

    $sanitizedCandidates = @($safeCandidates)
    $trustedReportValidated = $true
    $failureStage = "complete"
    $failureCode = "none"
}
catch {
    $failure = $_
}
finally {
    if (
        $null -eq $proxyState -and
        $brokerUrl -match '^http://127\.0\.0\.1:[0-9]+$'
    ) {
        try {
            $proxyState = Invoke-RestMethod `
                -Uri "$brokerUrl/__budget" `
                -Method Get `
                -Headers @{ Authorization = "Bearer $brokerToken" }
        }
        catch {
            $proxyState = $null
        }
    }

    $brokerCountersAvailable = $false
    $dispatchedCalls = $null
    $chargedInputTokens = $null
    $chargedOutputTokens = $null
    if ($null -ne $proxyState) {
        try {
            $dispatchedCalls = [int64]$proxyState.dispatched_calls
            $chargedInputTokens = [int64]$proxyState.charged.input_tokens
            $chargedOutputTokens = [int64]$proxyState.charged.output_tokens
            if (
                $dispatchedCalls -lt 0 -or
                $chargedInputTokens -lt 0 -or
                $chargedOutputTokens -lt 0
            ) {
                throw "Trusted broker counters are invalid."
            }
            $brokerCountersAvailable = $true
        }
        catch {
            $dispatchedCalls = $null
            $chargedInputTokens = $null
            $chargedOutputTokens = $null
        }
    }

    $summary = [ordered]@{
        schema_version = 1
        product_commit = $ProductCommit
        source = [ordered]@{
            profile = $ExpectedProfile
            effective_profile = $EffectiveProfile
            extension_count = $ExtensionCount
            cf_sha256 = $cfHash
        }
        validation = [ordered]@{
            status = $(if ($null -eq $failure) { "passed" } else { "failed" })
            stage = $(if ($null -eq $failure) { "complete" } else { $failureStage })
            code = $(if ($null -eq $failure) { "none" } else { $failureCode })
        }
        cleanup = [ordered]@{
            status = "pending"
            stage = "complete"
            code = "none"
        }
        aggregate = [ordered]@{
            trusted_report = [bool]$trustedReportValidated
            tasks_run = $(if ($trustedReportValidated) { $tasksRun } else { $null })
            verified_passes = $(if ($trustedReportValidated) { $verifiedPasses } else { $null })
            verified_pass_rate = $(if ($trustedReportValidated) { $verifiedPassRate } else { $null })
            multi_attempt_successes = $(if ($trustedReportValidated) { $multiAttemptSuccesses } else { $null })
            performance_cliffs = $(if ($trustedReportValidated) { $performanceCliffs } else { $null })
        }
        harness_passed = $(if ($trustedReportValidated) { $harnessPassed } else { $null })
        follow_up_candidates = $sanitizedCandidates
        paid_budget = [ordered]@{
            counters_available = [bool]$brokerCountersAvailable
            dispatched_calls = $dispatchedCalls
            charged_input_tokens = $chargedInputTokens
            charged_output_tokens = $chargedOutputTokens
        }
    }

    if ($null -ne $broker) {
        try {
            $process = Get-Process -Id $broker.Id -ErrorAction SilentlyContinue
            if (
                $null -ne $process -and
                $process.StartTime.ToUniversalTime().Ticks -eq $brokerStartedTicks
            ) {
                Stop-Process -Id $process.Id -Force
                Wait-Process -Id $process.Id -ErrorAction SilentlyContinue
            }
        }
        catch {
            if ($null -eq $cleanupFailure) {
                $cleanupFailure = $_
                $cleanupStage = "broker-stop"
                $cleanupCode = "broker-stop"
            }
        }
        try {
            $broker.Dispose()
        }
        catch {
            if ($null -eq $cleanupFailure) {
                $cleanupFailure = $_
                $cleanupStage = "broker-stop"
                $cleanupCode = "broker-stop"
            }
        }
    }

    try {
        if (Test-Path -LiteralPath $sourceRoot) {
            $sourceAfter = Get-TreeFingerprint $sourceRoot
            if (
                $sourceAfter.sha256 -ne $sourceBefore.sha256 -or
                $sourceAfter.file_count -ne $sourceBefore.file_count -or
                $sourceAfter.total_bytes -ne $sourceBefore.total_bytes
            ) {
                throw "Candidate changed the trusted prepared source."
            }
        }
        $finalCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($finalCfHash -ne $cfHash) {
            throw "Owner CF changed during candidate execution."
        }
    }
    catch {
        $cleanupFailure = $_
        $cleanupStage = "source-integrity"
        $cleanupCode = "source-integrity"
    }

    try {
        Remove-OwnedPreparedRun $runRoot $runnerTemp
    }
    catch {
        if ($null -eq $cleanupFailure) {
            $cleanupFailure = $_
            $cleanupStage = "prepared-run-cleanup"
            $cleanupCode = "prepared-run-cleanup"
        }
    }

    foreach ($localPath in @($output, $localLog, $readyFile)) {
        try {
            if (Test-Path -LiteralPath $localPath) {
                $fullLocal = Assert-ContainedPath $localPath $runnerTemp "private realistic local state"
                $item = Get-Item -LiteralPath $fullLocal -Force
                if ($item.Attributes -band $ReparsePoint) {
                    throw "Refusing to clean reparse-point private realistic state."
                }
                Remove-Item -LiteralPath $fullLocal -Recurse -Force -ErrorAction Stop
            }
        }
        catch {
            if ($null -eq $cleanupFailure) {
                $cleanupFailure = $_
                $cleanupStage = "local-state-cleanup"
                $cleanupCode = "local-state-cleanup"
            }
        }
    }
}

$summary.cleanup.status = $(if ($null -eq $cleanupFailure) { "passed" } else { "failed" })
$summary.cleanup.stage = $(if ($null -eq $cleanupFailure) { "complete" } else { $cleanupStage })
$summary.cleanup.code = $(if ($null -eq $cleanupFailure) { "none" } else { $cleanupCode })
$summaryPath = Join-Path $evidence "trusted-realistic-summary.json"
$summaryJson = ($summary | ConvertTo-Json -Depth 10) + [Environment]::NewLine
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText($summaryPath, $summaryJson, $utf8NoBom)

if ($null -ne $cleanupFailure) {
    throw "Private realistic paid benchmark cleanup/integrity verification failed."
}
if ($null -ne $failure) {
    throw "Private realistic paid benchmark failed trusted validation."
}
Write-Host "Trusted private realistic benchmark completed; task failures, if any, are benchmark results."
