param(
    [string]$OneCBin = $env:ONEC_BIN,
    [string]$CfPath = $env:PRIVATE_CF_PATH,
    [string]$Profile = $env:PRIVATE_CF_PROFILE,
    [string]$DiagnosticsDir = "",
    [int]$PhaseTimeoutMilliseconds = 1800000,
    [switch]$PreservePreparedRun
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$ExpectedCfPath = [System.IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')
$TrustedRoot = [System.IO.Path]::GetFullPath('C:\1c-ai-sources')
$RunMarkerName = ".onec-ai-private-cf-run"
$RunMarkerValue = "onec-ai-private-cf-run-v1"
$CacheMarkerName = ".onec-ai-private-cf-cache"
$CacheMarkerValue = "onec-ai-private-cf-cache-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint
$MaxSanitizedCreateLogChars = 4000
$MaxSanitizedCreateResultChars = 256

if ($Profile -ne $ExpectedProfile) {
    throw "Private CF profile is not trusted."
}
if ([string]::IsNullOrWhiteSpace($CfPath)) {
    throw "Private CF source is not configured."
}
if ($PhaseTimeoutMilliseconds -lt 1000 -or $PhaseTimeoutMilliseconds -gt 1800000) {
    throw "PhaseTimeoutMilliseconds must be between 1000 and 1800000."
}

$resolvedCf = [System.IO.Path]::GetFullPath($CfPath)
if (-not [string]::Equals(
    $resolvedCf,
    $ExpectedCfPath,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF source does not match the trusted profile."
}
$rootPrefix = $TrustedRoot.TrimEnd('\') + '\'
if (-not $resolvedCf.StartsWith(
    $rootPrefix,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private CF source is outside the trusted source root."
}
if (-not [string]::Equals(
    [System.IO.Path]::GetExtension($resolvedCf),
    ".cf",
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Private source must be a CF file."
}

$trustedRootItem = Get-Item -LiteralPath $TrustedRoot -Force -ErrorAction Stop
if (
    -not $trustedRootItem.PSIsContainer -or
    ($trustedRootItem.Attributes -band $ReparsePoint)
) {
    throw "Trusted private source root is unsafe."
}
$cfItem = Get-Item -LiteralPath $resolvedCf -Force -ErrorAction Stop
if (
    $cfItem.PSIsContainer -or
    ($cfItem.Attributes -band $ReparsePoint)
) {
    throw "Private CF source must be a real file."
}

if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
    $DiagnosticsDir = [System.IO.Path]::GetFullPath($DiagnosticsDir)
    if (-not (Test-Path -LiteralPath $DiagnosticsDir -PathType Container)) {
        throw "Private CF diagnostics directory is unavailable."
    }
}

$baseRoot = if ($env:RUNNER_TEMP) {
    [System.IO.Path]::GetFullPath($env:RUNNER_TEMP)
} else {
    [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
}
$cacheBase = if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "1c-ai-agent\private-cf-cache"))
} else {
    [System.IO.Path]::GetFullPath((Join-Path $baseRoot "onec-private-cf-cache"))
}
$RunRoot = Join-Path $baseRoot ("private-cf-" + [guid]::NewGuid().ToString("N"))
$infobaseDir = Join-Path $RunRoot "infobase"
$dumpDir = Join-Path $RunRoot "source"
$markerPath = Join-Path $RunRoot $RunMarkerName
$timings = [ordered]@{}
$phase = "preflight"
$cleanup = "not-run"
$failure = $null
$beforeHash = ""
$afterHash = ""
$fileCount = 0
$totalBytes = [int64]0
$createLog = ""
$createResult = ""
$createExit = $null
$createNativeRaw = "<not-run>"
$createNative = "<not-run>"
$createMaterialized = $null
$createEvidenceStatus = "not-run"
$createLogTail = ""
$cacheState = if ($PreservePreparedRun) { "miss" } else { "disabled" }
$defenderState = "not-attempted"
$summaryPersistence = if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) { "not-requested" } else { "pending" }

function Get-NativeResult {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return "<missing>"
    }
    return (Get-Content -LiteralPath $Path -Raw).Trim()
}

function Invoke-OwnedProcess {
    param(
        [string]$Name,
        [string]$FilePath,
        [string[]]$Arguments
    )

    $process = $null
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $process = Start-Process `
            -FilePath $FilePath `
            -ArgumentList $Arguments `
            -PassThru `
            -NoNewWindow

        try {
            $processHandle = $process.Handle
        }
        catch {
            throw "$Name could not cache its native process handle: $($_.Exception.Message)"
        }
        if ($processHandle -eq [IntPtr]::Zero) {
            throw "$Name returned an invalid native process handle."
        }

        if (-not $process.WaitForExit($PhaseTimeoutMilliseconds)) {
            $ownedPid = $process.Id
            if (-not $process.HasExited) {
                Stop-Process -Id $ownedPid -Force -ErrorAction SilentlyContinue
            }
            [void]$process.WaitForExit(5000)
            throw "$Name timed out."
        }

        $process.WaitForExit()
        $process.Refresh()
        if (-not $process.HasExited) {
            throw "$Name completed its timed wait without a finalized process state."
        }
        try {
            $exitCode = $process.ExitCode
        }
        catch {
            throw "$Name completed but its process exit code is unavailable: $($_.Exception.Message)"
        }
        if ($null -eq $exitCode) {
            throw "$Name completed but its process exit code is unavailable."
        }
        return [int]$exitCode
    }
    finally {
        $watch.Stop()
        $timings[$Name] = [math]::Round($watch.Elapsed.TotalSeconds, 3)
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
}

function Invoke-DesignerPhase {
    param(
        [string]$Name,
        [string[]]$BatchArguments
    )

    $script:phase = $Name
    $logPath = Join-Path $RunRoot "$Name.log"
    $resultPath = Join-Path $RunRoot "$Name.result"
    $arguments = @("DESIGNER", "/F", "`"$infobaseDir`"") + $BatchArguments + @(
        "/Out", "`"$logPath`"",
        "/DumpResult", "`"$resultPath`"",
        "/DisableStartupDialogs"
    )
    $exitCode = Invoke-OwnedProcess $Name $oneCExe $arguments
    $native = Get-NativeResult $resultPath
    if ($exitCode -ne 0 -or $native -ne "0") {
        throw "$Name failed."
    }
}

function Assert-TreeHasNoLinksAndMeasure {
    param([string]$Root)

    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($Root)
    $count = 0
    $bytes = [int64]0

    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Dumped private source contains an unsafe reparse point."
            }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
            } else {
                $count++
                $bytes += [int64]$item.Length
            }
        }
    }
    return @($count, $bytes)
}

function Get-TreeShapeFingerprint {
    param([string]$Root)

    $rootFull = [IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
    $rootItem = Get-Item -LiteralPath $rootFull -Force -ErrorAction Stop
    if (-not $rootItem.PSIsContainer -or ($rootItem.Attributes -band $ReparsePoint)) {
        throw "Cached private CF tree must be a real directory."
    }
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($rootFull)
    $files = New-Object System.Collections.Generic.List[object]
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Cached private CF tree contains an unsafe reparse point."
            }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
            } else {
                $files.Add($item)
            }
        }
    }
    $records = New-Object System.Collections.Generic.List[string]
    $bytes = [int64]0
    foreach ($file in ($files | Sort-Object FullName)) {
        $relative = $file.FullName.Substring($rootFull.Length).TrimStart('\', '/').Replace('\', '/')
        $bytes += [int64]$file.Length
        $records.Add("$relative|$($file.Length)")
    }
    if ($records.Count -lt 1) {
        throw "Cached private CF tree is empty."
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
        total_bytes = $bytes
    }
}

function Copy-TreeFast {
    param([string]$Source, [string]$Destination)

    if (Test-Path -LiteralPath $Destination) {
        throw "Fast-copy destination already exists."
    }
    $robocopy = Get-Command robocopy.exe -ErrorAction SilentlyContinue
    if ($null -eq $robocopy) {
        Copy-Item -LiteralPath $Source -Destination $Destination -Recurse -Force -ErrorAction Stop
    }
    else {
        & $robocopy.Source $Source $Destination /E /COPY:DAT /DCOPY:DAT /R:1 /W:1 /MT:16 /NFL /NDL /NJH /NJS /NP | Out-Null
        $code = $LASTEXITCODE
        if ($code -gt 7) {
            throw "robocopy failed with exit code $code."
        }
    }
    # GitHub's PowerShell wrapper exits with the last native status. Robocopy
    # codes 1-7 are successful, so do not leak them past this trusted helper.
    $global:LASTEXITCODE = 0
}

function Enable-BenchmarkDefenderExclusions {
    param([string[]]$Paths)

    $add = Get-Command Add-MpPreference -ErrorAction SilentlyContinue
    $get = Get-Command Get-MpPreference -ErrorAction SilentlyContinue
    if ($null -eq $add -or $null -eq $get) {
        return "unavailable"
    }
    try {
        $existing = @((Get-MpPreference -ErrorAction Stop).ExclusionPath)
        $missing = @(
            $Paths |
                Where-Object {
                    -not [string]::IsNullOrWhiteSpace($_) -and
                    $_ -notin $existing
                }
        )
        if ($missing.Count -gt 0) {
            Add-MpPreference -ExclusionPath $missing -ErrorAction Stop
        }
        return "enabled"
    }
    catch {
        Write-Warning "Windows Defender benchmark exclusions could not be configured; continuing."
        return "unavailable"
    }
}

function Get-SanitizedCreateInfobaseResult {
    param([string]$Value)

    $text = [string]$Value
    foreach ($sensitivePath in @($resolvedCf, $TrustedRoot, $RunRoot, $infobaseDir, $dumpDir)) {
        if (-not [string]::IsNullOrWhiteSpace($sensitivePath)) {
            $text = [regex]::Replace(
                $text,
                [regex]::Escape($sensitivePath),
                "<redacted-path>",
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
        }
    }
    $text = [regex]::Replace($text, '[\x00-\x1F\x7F]+', " ").Trim()
    if ($text.Length -gt $MaxSanitizedCreateResultChars) {
        return $text.Substring(0, $MaxSanitizedCreateResultChars)
    }
    return $text
}

function Get-SanitizedCreateInfobaseLogTail {
    if ([string]::IsNullOrWhiteSpace($createLog) -or -not (Test-Path -LiteralPath $createLog -PathType Leaf)) {
        return ""
    }

    $text = Get-Content -LiteralPath $createLog -Raw
    foreach ($sensitivePath in @($resolvedCf, $TrustedRoot, $RunRoot, $infobaseDir, $dumpDir)) {
        if (-not [string]::IsNullOrWhiteSpace($sensitivePath)) {
            $text = [regex]::Replace(
                $text,
                [regex]::Escape($sensitivePath),
                "<redacted-path>",
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
        }
    }
    if ($text.Length -gt $MaxSanitizedCreateLogChars) {
        return $text.Substring($text.Length - $MaxSanitizedCreateLogChars)
    }
    return $text
}

function Capture-CreateInfobaseEvidence {
    if ($script:createEvidenceStatus -eq "success") {
        return
    }

    $capturedAny = $false
    $captureFailed = $false
    if (-not [string]::IsNullOrWhiteSpace($createResult)) {
        try {
            $script:createNativeRaw = Get-NativeResult $createResult
            $script:createNative = Get-SanitizedCreateInfobaseResult $script:createNativeRaw
            $capturedAny = $true
        }
        catch {
            $script:createNativeRaw = "<unavailable>"
            $script:createNative = "<unavailable>"
            $captureFailed = $true
        }
    }
    if (
        [string]::IsNullOrWhiteSpace($createLog) -or
        -not (Test-Path -LiteralPath $createLog -PathType Leaf)
    ) {
        $captureFailed = $true
    } else {
        try {
            $script:createLogTail = Get-SanitizedCreateInfobaseLogTail
            $capturedAny = $true
        }
        catch {
            $script:createLogTail = ""
            $captureFailed = $true
        }
    }

    if ($captureFailed) {
        $script:createEvidenceStatus = if ($capturedAny) { "partial" } else { "failed" }
    } elseif ($capturedAny) {
        $script:createEvidenceStatus = "success"
    } else {
        $script:createEvidenceStatus = "not-run"
    }
}

function Remove-OwnedRunRoot {
    param([string]$OwnedRunRoot)

    if (-not (Test-Path -LiteralPath $OwnedRunRoot)) {
        return
    }
    $ownedMarkerPath = Join-Path $OwnedRunRoot $RunMarkerName
    if (-not (Test-Path -LiteralPath $ownedMarkerPath -PathType Leaf)) {
        throw "Private CF run ownership marker is missing."
    }
    $marker = Get-Item -LiteralPath $ownedMarkerPath -Force
    if (
        ($marker.Attributes -band $ReparsePoint) -or
        ((Get-Content -LiteralPath $ownedMarkerPath -Raw).Trim() -ne $RunMarkerValue)
    ) {
        throw "Private CF run ownership marker is invalid."
    }
    [void](Assert-TreeHasNoLinksAndMeasure $OwnedRunRoot)
    Remove-Item -LiteralPath $OwnedRunRoot -Recurse -Force -ErrorAction Stop
}

function Complete-PrivateCfDiagnostics {
    param(
        [string]$EvidenceDir,
        [string]$OwnedRunRoot,
        [System.Collections.IDictionary]$Summary,
        [string]$CleanupState
    )

    $persistence = "pending"
    try {
        $Summary["cleanup"] = $CleanupState
        $Summary | ConvertTo-Json -Depth 4 |
            Set-Content -LiteralPath (Join-Path $EvidenceDir "private-cf-summary.json") -Encoding UTF8
        $persistence = "success"
    }
    catch {
        $persistence = "failed"
        Write-Warning "Private CF sanitized summary persistence failed."
    }

    if ($persistence -eq "failed" -and $CleanupState -eq "deferred") {
        try {
            if (Test-Path -LiteralPath $OwnedRunRoot) {
                Remove-OwnedRunRoot $OwnedRunRoot
            }
            $CleanupState = "success"
        }
        catch {
            $CleanupState = "failed"
        }
    }

    return [pscustomobject]@{
        summary_persistence = $persistence
        cleanup = $CleanupState
    }
}

function Get-OneCVersion {
    param([string]$Executable)

    $version = [Diagnostics.FileVersionInfo]::GetVersionInfo($Executable).FileVersion
    if ([string]::IsNullOrWhiteSpace($version)) {
        throw "1C file version is unavailable for cache identity."
    }
    return ([string]$version).Trim()
}

function Get-CachePaths {
    param([string]$CfHash, [string]$OneCVersion)

    $safeVersion = $OneCVersion -replace '[^0-9A-Za-z._-]', '_'
    $key = "$CfHash-$safeVersion"
    $root = Join-Path $cacheBase $key
    return [pscustomobject]@{
        root = $root
        source = Join-Path $root "source"
        infobase = Join-Path $root "infobase"
        marker = Join-Path $root $CacheMarkerName
        manifest = Join-Path $root "cache.json"
        version = $OneCVersion
    }
}

function Test-PreparedCache {
    param($Cache, [string]$CfHash)

    if (-not (Test-Path -LiteralPath $Cache.root -PathType Container)) {
        return $false
    }
    try {
        $rootItem = Get-Item -LiteralPath $Cache.root -Force -ErrorAction Stop
        if ($rootItem.Attributes -band $ReparsePoint) {
            return $false
        }
        $markerItem = Get-Item -LiteralPath $Cache.marker -Force -ErrorAction Stop
        if (
            $markerItem.PSIsContainer -or
            ($markerItem.Attributes -band $ReparsePoint) -or
            ((Get-Content -LiteralPath $Cache.marker -Raw).Trim() -ne $CacheMarkerValue)
        ) {
            return $false
        }
        $manifestItem = Get-Item -LiteralPath $Cache.manifest -Force -ErrorAction Stop
        if ($manifestItem.PSIsContainer -or ($manifestItem.Attributes -band $ReparsePoint)) {
            return $false
        }
        $data = Get-Content -LiteralPath $Cache.manifest -Raw | ConvertFrom-Json
        if (
            [int]$data.schema_version -ne 1 -or
            [string]$data.profile -ne $ExpectedProfile -or
            ([string]$data.cf_sha256).ToLowerInvariant() -ne $CfHash -or
            [string]$data.onec_file_version -ne $Cache.version
        ) {
            return $false
        }
        if (-not (Test-Path -LiteralPath (Join-Path $Cache.source "Configuration.xml") -PathType Leaf)) {
            return $false
        }
        if (-not (Test-Path -LiteralPath (Join-Path $Cache.infobase "1Cv8.1CD") -PathType Leaf)) {
            return $false
        }
        $sourceShape = Get-TreeShapeFingerprint $Cache.source
        $infobaseShape = Get-TreeShapeFingerprint $Cache.infobase
        return (
            $sourceShape.sha256 -eq [string]$data.source_shape_sha256 -and
            $sourceShape.file_count -eq [int]$data.source_file_count -and
            $sourceShape.total_bytes -eq [int64]$data.source_total_bytes -and
            $infobaseShape.sha256 -eq [string]$data.infobase_shape_sha256 -and
            $infobaseShape.file_count -eq [int]$data.infobase_file_count -and
            $infobaseShape.total_bytes -eq [int64]$data.infobase_total_bytes
        )
    }
    catch {
        Write-Warning "Trusted private CF cache validation failed; treating it as a cache miss."
        return $false
    }
}

function Remove-InvalidPreparedCache {
    param($Cache)

    if (-not (Test-Path -LiteralPath $Cache.root -PathType Container)) {
        return
    }
    try {
        $rootItem = Get-Item -LiteralPath $Cache.root -Force -ErrorAction Stop
        $markerItem = Get-Item -LiteralPath $Cache.marker -Force -ErrorAction Stop
        if (
            ($rootItem.Attributes -band $ReparsePoint) -or
            $markerItem.PSIsContainer -or
            ($markerItem.Attributes -band $ReparsePoint) -or
            ((Get-Content -LiteralPath $Cache.marker -Raw).Trim() -ne $CacheMarkerValue)
        ) {
            return
        }
        [void](Get-TreeShapeFingerprint $Cache.root)
        Remove-Item -LiteralPath $Cache.root -Recurse -Force -ErrorAction Stop
    }
    catch {
        Write-Warning "Invalid trusted private CF cache could not be safely removed."
    }
}

function Publish-PreparedCache {
    param($Cache, [string]$CfHash)

    if (Test-Path -LiteralPath $Cache.root) {
        return
    }
    $staging = Join-Path $cacheBase (".staging-" + [guid]::NewGuid().ToString("N"))
    try {
        if (-not (Test-Path -LiteralPath $cacheBase)) {
            New-Item -ItemType Directory -Path $cacheBase -Force | Out-Null
        }
        $baseItem = Get-Item -LiteralPath $cacheBase -Force -ErrorAction Stop
        if (-not $baseItem.PSIsContainer -or ($baseItem.Attributes -band $ReparsePoint)) {
            throw "Trusted private CF cache root is unsafe."
        }
        New-Item -ItemType Directory -Path $staging | Out-Null
        Set-Content -LiteralPath (Join-Path $staging $CacheMarkerName) `
            -Value $CacheMarkerValue -Encoding ASCII -NoNewline
        $stagingSource = Join-Path $staging "source"
        $stagingInfobase = Join-Path $staging "infobase"
        Copy-TreeFast $dumpDir $stagingSource
        Copy-TreeFast $infobaseDir $stagingInfobase
        $sourceShape = Get-TreeShapeFingerprint $stagingSource
        $infobaseShape = Get-TreeShapeFingerprint $stagingInfobase
        [ordered]@{
            schema_version = 1
            profile = $ExpectedProfile
            cf_sha256 = $CfHash
            onec_file_version = $Cache.version
            source_shape_sha256 = $sourceShape.sha256
            source_file_count = $sourceShape.file_count
            source_total_bytes = $sourceShape.total_bytes
            infobase_shape_sha256 = $infobaseShape.sha256
            infobase_file_count = $infobaseShape.file_count
            infobase_total_bytes = $infobaseShape.total_bytes
        } | ConvertTo-Json -Depth 3 |
            Set-Content -LiteralPath (Join-Path $staging "cache.json") -Encoding UTF8
        Move-Item -LiteralPath $staging -Destination $Cache.root -ErrorAction Stop
        Write-Host "Trusted private CF cache published."
    }
    catch {
        Write-Warning "Trusted private CF cache publication failed; current run will continue uncached."
        if (Test-Path -LiteralPath $staging) {
            try {
                Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction Stop
            }
            catch {
                Write-Warning "Trusted private CF cache staging cleanup failed."
            }
        }
    }
}

function Write-PreparedManifest {
    param([string]$CfHash)

    [ordered]@{
        schema_version = 1
        profile = $ExpectedProfile
        cf_sha256 = $CfHash
        run_root = $RunRoot
        source_root = $dumpDir
        infobase_path = $infobaseDir
    } | ConvertTo-Json -Depth 3 |
        Set-Content -LiteralPath (
            Join-Path $DiagnosticsDir "private-cf-prepared-local.json"
        ) -Encoding UTF8
}

try {
    $beforeHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
    $resolved = & "$PSScriptRoot\resolve-onec.ps1" -OneCBin $OneCBin
    $oneCExe = $resolved.OneCExe
    $oneCVersion = Get-OneCVersion $oneCExe
    $cache = Get-CachePaths $beforeHash $oneCVersion
    $defenderState = Enable-BenchmarkDefenderExclusions @(
        $cacheBase,
        (Join-Path $baseRoot "private-cf-*"),
        (Join-Path $baseRoot "private-realistic-*")
    )

    $cacheHit = $false
    if ($PreservePreparedRun) {
        $cacheHit = Test-PreparedCache $cache $beforeHash
        if (-not $cacheHit -and (Test-Path -LiteralPath $cache.root)) {
            Remove-InvalidPreparedCache $cache
        }
    }

    if (Test-Path -LiteralPath $RunRoot) {
        throw "Private CF run root unexpectedly exists."
    }
    New-Item -ItemType Directory -Path $RunRoot | Out-Null
    Set-Content -LiteralPath $markerPath -Value $RunMarkerValue -Encoding ASCII -NoNewline

    if ($cacheHit) {
        $cacheState = "hit"
        $phase = "cache-materialize"
        $watch = [Diagnostics.Stopwatch]::StartNew()
        try {
            Copy-TreeFast $cache.source $dumpDir
            Copy-TreeFast $cache.infobase $infobaseDir
        }
        finally {
            $watch.Stop()
            $timings[$phase] = [math]::Round($watch.Elapsed.TotalSeconds, 3)
        }
        $createMaterialized = Test-Path -LiteralPath (Join-Path $infobaseDir "1Cv8.1CD") -PathType Leaf
        if (-not $createMaterialized) {
            throw "Cached disposable private CF infobase was not materialized."
        }
        if (-not (Test-Path -LiteralPath (Join-Path $dumpDir "Configuration.xml") -PathType Leaf)) {
            throw "Cached private CF source did not produce Configuration.xml."
        }
        $measurement = Assert-TreeHasNoLinksAndMeasure $dumpDir
        $fileCount = [int]$measurement[0]
        $totalBytes = [int64]$measurement[1]
        $createNativeRaw = "<cache-hit>"
        $createNative = "<cache-hit>"
        $createEvidenceStatus = "cache-hit"
    }
    else {
        $phase = "00-create-infobase"
        $createLog = Join-Path $RunRoot "$phase.log"
        $createResult = Join-Path $RunRoot "$phase.result"
        $connection = "File=`"$infobaseDir`";"
        $createExit = Invoke-OwnedProcess $phase $oneCExe @(
            "CREATEINFOBASE",
            $connection,
            "/Out", $createLog,
            "/DumpResult", $createResult
        )
        $createNativeRaw = Get-NativeResult $createResult
        $createNative = Get-SanitizedCreateInfobaseResult $createNativeRaw
        if ($createExit -ne 0 -or $createNativeRaw -ne "0") {
            Write-Host "CREATEINFOBASE failed: process_exit=$createExit dump_result=$createNative"
            throw "Disposable private CF infobase creation failed."
        }
        $createMaterialized = Test-Path -LiteralPath (Join-Path $infobaseDir "1Cv8.1CD") -PathType Leaf
        if (-not $createMaterialized) {
            throw "Disposable private CF infobase was not materialized."
        }
        Capture-CreateInfobaseEvidence

        Invoke-DesignerPhase "10-load-cf" @("/LoadCfg", "`"$resolvedCf`"")
        Invoke-DesignerPhase "20-update-database" @("/UpdateDBCfg")
        Invoke-DesignerPhase "30-check-configuration" @(
            "/CheckConfig",
            "-Server"
        )

        $phase = "40-dump-source"
        New-Item -ItemType Directory -Path $dumpDir | Out-Null
        Invoke-DesignerPhase $phase @(
            "/DumpConfigToFiles", "`"$dumpDir`"",
            "-Format", "Hierarchical"
        )

        if (-not (Test-Path -LiteralPath (Join-Path $dumpDir "Configuration.xml") -PathType Leaf)) {
            throw "Private CF source dump did not produce Configuration.xml."
        }
        $measurement = Assert-TreeHasNoLinksAndMeasure $dumpDir
        $fileCount = [int]$measurement[0]
        $totalBytes = [int64]$measurement[1]
        if ($fileCount -lt 1 -or $totalBytes -lt 1) {
            throw "Private CF source dump is unexpectedly empty."
        }
    }

    $afterHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($afterHash -ne $beforeHash) {
        throw "Private CF source changed during validation."
    }

    if ($PreservePreparedRun) {
        if ([string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
            throw "PreservePreparedRun requires a local diagnostics directory."
        }
        if (-not $cacheHit) {
            Publish-PreparedCache $cache $afterHash
        }
        Write-PreparedManifest $afterHash
        $cleanup = "deferred"
    } else {
        $phase = "cleanup"
        Remove-OwnedRunRoot $RunRoot
        $cleanup = "success"
    }
}
catch {
    $failure = $_
    Capture-CreateInfobaseEvidence

    try {
        if (Test-Path -LiteralPath $RunRoot) {
            Remove-OwnedRunRoot $RunRoot
        }
        $cleanup = "success"
    }
    catch {
        $cleanup = "failed"
    }
}
finally {
    if (-not [string]::IsNullOrWhiteSpace($DiagnosticsDir)) {
        $status = if ($null -eq $failure) { "success" } else { "failed" }
        $safeHash = if ($afterHash) { $afterHash } else { $beforeHash }
        $summary = [ordered]@{
            schema_version = 1
            profile = $ExpectedProfile
            status = $status
            failed_phase = if ($null -eq $failure) { $null } else { $phase }
            cf_sha256 = $safeHash
            dumped_file_count = $fileCount
            dumped_total_bytes = $totalBytes
            create_infobase_exit_code = $createExit
            create_infobase_result = $createNative
            create_infobase_materialized = $createMaterialized
            create_infobase_evidence = $createEvidenceStatus
            create_infobase_log_tail = $createLogTail
            cache = $cacheState
            defender_exclusions = $defenderState
            cleanup = $cleanup
            timings_seconds = $timings
        }
        $completion = Complete-PrivateCfDiagnostics `
            -EvidenceDir $DiagnosticsDir `
            -OwnedRunRoot $RunRoot `
            -Summary $summary `
            -CleanupState $cleanup
        $summaryPersistence = [string]$completion.summary_persistence
        $cleanup = [string]$completion.cleanup
    }
}

Write-Host "Private CF diagnostics: create_evidence=$createEvidenceStatus cache=$cacheState defender=$defenderState summary_persistence=$summaryPersistence cleanup=$cleanup"
if ($null -ne $failure) {
    if ($phase -eq "00-create-infobase") {
        $materializedStatus = if ($null -eq $createMaterialized) {
            "<unknown>"
        } else {
            [string]$createMaterialized
        }
        Write-Host (
            "CREATEINFOBASE sanitized failure: process_exit={0} dump_result={1} materialized={2}" -f `
                $createExit, $createNative, $materializedStatus
        )
    }
    throw "Private CF source smoke failed in phase '$phase'."
}
if ($cleanup -notin @("success", "deferred")) {
    throw "Private CF source cleanup failed."
}
if ($summaryPersistence -eq "failed") {
    throw "Private CF sanitized diagnostics persistence failed."
}
if ($PreservePreparedRun) {
    Write-Host "Private CF source preparation passed for trusted profile '$ExpectedProfile'."
} else {
    Write-Host "Private CF source smoke passed for trusted profile '$ExpectedProfile'."
}
