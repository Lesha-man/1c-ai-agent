param(
    [string]$OneCBin = $env:ONEC_BIN,
    [Parameter(Mandatory = $true)][string]$PreparedManifest,
    [Parameter(Mandatory = $true)][string]$ExtensionsManifest,
    [Parameter(Mandatory = $true)][string]$OutputManifest,
    [int]$PhaseTimeoutMilliseconds = 1800000
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedBaseProfile = "owner-real-cf"
$ExpectedEffectiveProfile = "owner-real-effective-v1"
$ExpectedExtensionsManifest = [IO.Path]::GetFullPath('C:\1c-ai-sources\effective-extensions.json')
$TrustedExtensionsRoot = [IO.Path]::GetFullPath('C:\1c-ai-sources\extensions')
$ExpectedOutputName = "private-effective-prepared-local.json"
$RunMarkerName = ".onec-ai-private-cf-run"
$RunMarkerValue = "onec-ai-private-cf-run-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint
$MaxExtensions = 16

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

function Assert-RealFile {
    param([string]$Path, [string]$Label)
    $full = Get-FullPath $Path $Label
    $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop
    if ($item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "$Label must be a real file."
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

function Assert-OwnedPreparedRun {
    param([string]$RunRoot)
    $run = Assert-RealDirectory $RunRoot "prepared run root"
    $marker = Join-Path $run $RunMarkerName
    [void](Assert-RealFile $marker "prepared run ownership marker")
    if ((Get-Content -LiteralPath $marker -Raw).Trim() -ne $RunMarkerValue) {
        throw "Prepared run ownership marker is invalid."
    }
    return $run
}

function Get-SourceTreeFingerprint {
    param([string]$Root)
    $source = Assert-RealDirectory $Root "extension source"
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($source)
    $records = New-Object System.Collections.Generic.List[string]
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in (Get-ChildItem -LiteralPath $directory -Force)) {
            if ($item.Attributes -band $ReparsePoint) {
                throw "Extension source contains a reparse point."
            }
            $relative = $item.FullName.Substring($source.Length).TrimStart('\', '/').Replace('\', '/')
            if ($item.PSIsContainer) {
                $records.Add("D|$relative")
                $pending.Push($item.FullName)
                continue
            }
            $hash = (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
            $records.Add("F|$relative|$($item.Length)|$hash")
        }
    }
    [string[]]$orderedRecords = @($records)
    [Array]::Sort($orderedRecords, [StringComparer]::Ordinal)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $payload = [Text.Encoding]::UTF8.GetBytes(($orderedRecords -join "`n"))
        $digest = $sha.ComputeHash($payload)
    }
    finally {
        $sha.Dispose()
    }
    return ([BitConverter]::ToString($digest)).Replace("-", "").ToLowerInvariant()
}

function Assert-SanitizedIdentity {
    param([object]$Value, [string]$Label)
    if ($Value -isnot [string]) {
        throw "$Label must be a string."
    }
    $text = ([string]$Value).Trim()
    if (
        [string]::IsNullOrWhiteSpace($text) -or
        $text.Length -gt 256 -or
        $text.Contains('\') -or
        $text.Contains('/') -or
        $text.IndexOf([char]0) -ge 0 -or
        $text.IndexOf([char]9) -ge 0 -or
        $text.IndexOf([char]10) -ge 0 -or
        $text.IndexOf([char]13) -ge 0
    ) {
        throw "$Label is not a sanitized identity."
    }
    return $text
}

function Invoke-OwnedProcess {
    param(
        [string]$Name,
        [string]$FilePath,
        [string[]]$Arguments
    )
    $process = $null
    try {
        $process = Start-Process -FilePath $FilePath -ArgumentList $Arguments -PassThru -NoNewWindow
        try {
            $processHandle = $process.Handle
        }
        catch {
            throw "$Name could not cache its native process handle."
        }
        if ($processHandle -eq [IntPtr]::Zero) {
            throw "$Name returned an invalid native process handle."
        }
        if (-not $process.WaitForExit($PhaseTimeoutMilliseconds)) {
            if (-not $process.HasExited) {
                Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            }
            [void]$process.WaitForExit(5000)
            throw "$Name timed out."
        }
        $process.WaitForExit()
        $process.Refresh()
        if (-not $process.HasExited) {
            throw "$Name did not finalize."
        }
        return [int]$process.ExitCode
    }
    finally {
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
}

function Get-NativeResult {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return "<missing>"
    }
    return (Get-Content -LiteralPath $Path -Raw).Trim()
}

function Invoke-ExtensionDesignerPhase {
    param(
        [string]$Phase,
        [string]$ExtensionName,
        [string[]]$SemanticArguments,
        [string]$RunRoot,
        [string]$InfobasePath,
        [string]$OneCExe
    )
    $safeName = $ExtensionName -replace '[^A-Za-zА-Яа-яЁё0-9_]', '_'
    $logPath = Join-Path $RunRoot ("effective-{0}-{1}.log" -f $safeName, $Phase)
    $resultPath = Join-Path $RunRoot ("effective-{0}-{1}.result" -f $safeName, $Phase)
    $arguments = @("DESIGNER", "/F", "`"$InfobasePath`"") + $SemanticArguments + @(
        "/Out", "`"$logPath`"",
        "/DumpResult", "`"$resultPath`"",
        "/DisableStartupDialogs"
    )
    $exit = Invoke-OwnedProcess $Phase $OneCExe $arguments
    $native = Get-NativeResult $resultPath
    if ($exit -ne 0 -or $native -ne "0") {
        throw "Authoritative extension phase failed."
    }
}

if ($PhaseTimeoutMilliseconds -lt 1000 -or $PhaseTimeoutMilliseconds -gt 1800000) {
    throw "PhaseTimeoutMilliseconds must be between 1000 and 1800000."
}
$manifestPath = Assert-RealFile $PreparedManifest "prepared private source manifest"
$extensionsPath = Assert-RealFile $ExtensionsManifest "trusted effective extension manifest"
if (-not [string]::Equals(
    $extensionsPath,
    $ExpectedExtensionsManifest,
    [StringComparison]::OrdinalIgnoreCase
)) {
    throw "Effective extension manifest does not match the trusted fixed path."
}
$trustedExtensionRoot = Assert-RealDirectory $TrustedExtensionsRoot "trusted extension root"
$outputPath = Get-FullPath $OutputManifest "prepared effective manifest"
$manifestParent = [IO.Path]::GetDirectoryName($manifestPath)
if (
    -not [string]::Equals(
        [IO.Path]::GetDirectoryName($outputPath),
        $manifestParent,
        [StringComparison]::OrdinalIgnoreCase
    ) -or
    [IO.Path]::GetFileName($outputPath) -ne $ExpectedOutputName
) {
    throw "Prepared effective manifest must use its trusted local diagnostics path."
}
if (Test-Path -LiteralPath $outputPath) {
    throw "Prepared effective manifest unexpectedly exists."
}

$prepared = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ([int]$prepared.schema_version -ne 1 -or [string]$prepared.profile -ne $ExpectedBaseProfile) {
    throw "Prepared base manifest is not the trusted schema-v1 owner source."
}
$runRoot = Assert-OwnedPreparedRun ([string]$prepared.run_root)
$infobase = Assert-ContainedPath ([string]$prepared.infobase_path) $runRoot "prepared infobase"
[void](Assert-RealDirectory $infobase "prepared infobase")
if (-not (Test-Path -LiteralPath (Join-Path $infobase "1Cv8.1CD") -PathType Leaf)) {
    throw "Prepared disposable infobase is not materialized."
}
$input = Get-Content -LiteralPath $extensionsPath -Raw | ConvertFrom-Json
if ([int]$input.schema_version -ne 1 -or [string]$input.profile -ne $ExpectedEffectiveProfile) {
    throw "Trusted effective extension manifest schema/profile is invalid."
}
$rawExtensions = @($input.extensions)
if ($rawExtensions.Count -lt 1 -or $rawExtensions.Count -gt $MaxExtensions) {
    throw "Trusted effective extension list is outside the supported bound."
}
$resolved = & "$PSScriptRoot\resolve-onec.ps1" -OneCBin $OneCBin
$oneCExe = $resolved.OneCExe
$destinationRoot = Join-Path $runRoot "extensions"
if (Test-Path -LiteralPath $destinationRoot) {
    throw "Prepared extension destination unexpectedly exists."
}
New-Item -ItemType Directory -Path $destinationRoot | Out-Null
$seen = @{}
$preparedExtensions = New-Object System.Collections.Generic.List[object]
$sourceChecks = New-Object System.Collections.Generic.List[object]

try {
    foreach ($entry in ($rawExtensions | Sort-Object { ([string]$_.name).ToLowerInvariant() }, name)) {
        $name = ([string]$entry.name).Trim()
        if ($name -notmatch '^[\p{L}_][\p{L}\p{N}_]{0,127}$') {
            throw "Trusted extension name is invalid."
        }
        $nameKey = $name.ToLowerInvariant()
        if ($seen.ContainsKey($nameKey)) {
            throw "Trusted extension names are duplicated."
        }
        $seen[$nameKey] = $true
        if ([bool]$entry.active -ne $true -or [bool]$entry.safe_mode -ne $true) {
            throw "Trusted effective extension weakens the supported attachment/security policy."
        }
        $origin = Assert-SanitizedIdentity $entry.source_origin "extension source origin"
        $revision = Assert-SanitizedIdentity $entry.source_revision "extension source revision"
        $expectedFingerprint = ([string]$entry.source_fingerprint).ToLowerInvariant()
        if ($expectedFingerprint -notmatch '^[0-9a-f]{64}$') {
            throw "Trusted extension fingerprint is malformed."
        }
        $privateSource = Assert-ContainedPath ([string]$entry.source_root) $trustedExtensionRoot "trusted extension source"
        [void](Assert-RealDirectory $privateSource "trusted extension source")
        foreach ($prior in $sourceChecks) {
            $priorRoot = ([string]$prior.root).TrimEnd('\', '/')
            $currentRoot = $privateSource.TrimEnd('\', '/')
            if (
                $currentRoot.StartsWith(
                    $priorRoot + [IO.Path]::DirectorySeparatorChar,
                    [StringComparison]::OrdinalIgnoreCase
                ) -or
                $priorRoot.StartsWith(
                    $currentRoot + [IO.Path]::DirectorySeparatorChar,
                    [StringComparison]::OrdinalIgnoreCase
                )
            ) {
                throw "Trusted extension source roots must not overlap."
            }
        }
        if (-not (Test-Path -LiteralPath (Join-Path $privateSource "Configuration.xml") -PathType Leaf)) {
            throw "Trusted extension source is not a hierarchical 1C source dump."
        }
        $before = Get-SourceTreeFingerprint $privateSource
        if ($before -ne $expectedFingerprint) {
            throw "Trusted extension source fingerprint differs from its owner manifest."
        }

        $destination = Join-Path $destinationRoot $name
        if (Test-Path -LiteralPath $destination) {
            throw "Prepared extension destination collides by name."
        }
        Copy-Item -LiteralPath $privateSource -Destination $destination -Recurse -ErrorAction Stop
        $copied = Get-SourceTreeFingerprint $destination
        if ($copied -ne $before) {
            throw "Run-owned extension copy differs from trusted source."
        }

        Invoke-ExtensionDesignerPhase "load" $name @(
            "/LoadConfigFromFiles", "`"$destination`"",
            "-Extension", $name,
            "-Format", "Hierarchical"
        ) $runRoot $infobase $oneCExe
        Invoke-ExtensionDesignerPhase "check" $name @(
            "/CheckConfig",
            "-Extension", $name,
            "-ConfigLogIntegrity",
            "-Server"
        ) $runRoot $infobase $oneCExe
        Invoke-ExtensionDesignerPhase "update" $name @(
            "/UpdateDBCfg",
            "-Extension", $name
        ) $runRoot $infobase $oneCExe
        Invoke-ExtensionDesignerPhase "verify" $name @(
            "/CheckConfig",
            "-Extension", $name,
            "-ConfigLogIntegrity",
            "-Server"
        ) $runRoot $infobase $oneCExe

        $preparedExtensions.Add([ordered]@{
            name = $name
            source_root = [IO.Path]::GetFullPath($destination)
            source_origin = $origin
            source_revision = $revision
            source_fingerprint = $expectedFingerprint
            active = $true
            safe_mode = $true
        })
        $sourceChecks.Add([pscustomobject]@{
            root = $privateSource
            fingerprint = $expectedFingerprint
        })
    }

    foreach ($check in $sourceChecks) {
        if ((Get-SourceTreeFingerprint ([string]$check.root)) -ne [string]$check.fingerprint) {
            throw "Trusted extension source changed during effective preparation."
        }
    }

    $sidecar = [ordered]@{
        schema_version = 1
        profile = $ExpectedEffectiveProfile
        base_profile = $ExpectedBaseProfile
        run_root = [string]$prepared.run_root
        extensions = @($preparedExtensions)
    }
    $temporary = "$outputPath.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        $json = ($sidecar | ConvertTo-Json -Depth 8) + [Environment]::NewLine
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [IO.File]::WriteAllText($temporary, $json, $utf8NoBom)
        Move-Item -LiteralPath $temporary -Destination $outputPath
    }
    finally {
        Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
    }
}
catch {
    if (Test-Path -LiteralPath $destinationRoot) {
        $destinationItem = Get-Item -LiteralPath $destinationRoot -Force
        if ($destinationItem.PSIsContainer -and -not ($destinationItem.Attributes -band $ReparsePoint)) {
            Remove-Item -LiteralPath $destinationRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    throw
}

Write-Host "Trusted effective extension stack preparation completed."
