[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RunRoot
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$NodeVersion = "22.18.0"
$NodeArchiveSha256 = "C95D8A7E1C99E669CC08C9F1176E068C1F50847C37908FCB8C35B62482366511"
$ApacheBuild = "2.4.68-260617"
$ApacheArchiveSha256 = "EAC38A9F8D21B6BA0817CD1576A3D291CC771AFD3C6A210D120BDEA6F4AA4AEB"

function Invoke-PinnedDownload {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Uri,
        [Parameter(Mandatory = $true)]
        [string]$Destination,
        [Parameter(Mandatory = $true)]
        [string]$Sha256
    )

    $downloadHelper = Join-Path $PSScriptRoot "pinned_https_download.py"
    if (-not (Test-Path -LiteralPath $downloadHelper -PathType Leaf)) {
        throw "Repository pinned HTTPS download helper is unavailable"
    }
    & python -S $downloadHelper `
        --url $Uri `
        --destination $Destination `
        --sha256 $Sha256 `
        --timeout-seconds 120
    if ($LASTEXITCODE -ne 0) {
        throw "Repository pinned HTTPS download failed with exit code $LASTEXITCODE"
    }

    $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $Destination).Hash
    if ($actual -ne $Sha256) {
        Remove-Item -LiteralPath $Destination -Force -ErrorAction SilentlyContinue
        throw "Pinned download checksum mismatch"
    }
}

$RunRoot = [System.IO.Path]::GetFullPath($RunRoot)
if (-not (Test-Path -LiteralPath $RunRoot -PathType Container)) {
    throw "RunRoot must already exist: $RunRoot"
}

$ccSkillsRoot = Join-Path $RunRoot "cc-1c-skills"
$runtimeRoot = Join-Path $RunRoot "enterprise-runtime"
if (Test-Path -LiteralPath $runtimeRoot) {
    throw "Enterprise runtime destination already exists: $runtimeRoot"
}

& python -m integrations.cc_1c_skills.bootstrap materialize $ccSkillsRoot
if ($LASTEXITCODE -ne 0) {
    throw "Pinned cc-1c-skills materialization failed with exit code $LASTEXITCODE"
}

$webTestSource = Join-Path $ccSkillsRoot ".claude\skills\web-test\scripts"
$webPublishSource = Join-Path $ccSkillsRoot ".claude\skills\web-publish\scripts"
if (
    -not (Test-Path -LiteralPath $webTestSource -PathType Container) -or
    -not (Test-Path -LiteralPath $webPublishSource -PathType Container)
) {
    throw "Pinned cc-1c-skills materialization does not contain required web scripts"
}

$webTestRoot = Join-Path $runtimeRoot "web-test"
$webPublishRoot = Join-Path $runtimeRoot "web-publish"
New-Item -ItemType Directory -Force -Path $webTestRoot, $webPublishRoot | Out-Null
Copy-Item -Path (Join-Path $webTestSource "*") -Destination $webTestRoot -Recurse
Copy-Item -Path (Join-Path $webPublishSource "*") -Destination $webPublishRoot -Recurse

$nodeArchive = Join-Path $RunRoot "node-v$NodeVersion-win-x64.zip"
$nodeExtract = Join-Path $RunRoot "node-extract"
$nodeRoot = Join-Path $runtimeRoot "node"
Invoke-PinnedDownload `
    -Uri "https://nodejs.org/dist/v$NodeVersion/node-v$NodeVersion-win-x64.zip" `
    -Destination $nodeArchive `
    -Sha256 $NodeArchiveSha256
Expand-Archive -LiteralPath $nodeArchive -DestinationPath $nodeExtract
$nodeSource = Join-Path $nodeExtract "node-v$NodeVersion-win-x64"
if (-not (Test-Path -LiteralPath (Join-Path $nodeSource "node.exe") -PathType Leaf)) {
    throw "Pinned Node archive has an unexpected layout"
}
Move-Item -LiteralPath $nodeSource -Destination $nodeRoot
Remove-Item -LiteralPath $nodeArchive -Force
Remove-Item -LiteralPath $nodeExtract -Recurse -Force

$browserRoot = Join-Path $runtimeRoot "playwright-browsers"
$nodeExe = Join-Path $nodeRoot "node.exe"
$npm = Join-Path $nodeRoot "npm.cmd"
$oldPath = $env:PATH
$oldBrowserPath = $env:PLAYWRIGHT_BROWSERS_PATH
try {
    $env:PATH = "$nodeRoot;$oldPath"
    $env:PLAYWRIGHT_BROWSERS_PATH = $browserRoot
    Push-Location $webTestRoot
    try {
        & $npm ci --ignore-scripts --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) {
            throw "npm ci failed with exit code $LASTEXITCODE"
        }
        $playwrightCli = Join-Path $webTestRoot "node_modules\playwright\cli.js"
        & $nodeExe $playwrightCli install chromium
        if ($LASTEXITCODE -ne 0) {
            throw "Playwright Chromium bootstrap failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
}
finally {
    $env:PATH = $oldPath
    $env:PLAYWRIGHT_BROWSERS_PATH = $oldBrowserPath
}

$apacheArchive = Join-Path $RunRoot "httpd-$ApacheBuild-Win64-VS18.zip"
$apacheExtract = Join-Path $RunRoot "apache-extract"
$apacheSeed = Join-Path $runtimeRoot "apache-seed"
Invoke-PinnedDownload `
    -Uri "https://www.apachelounge.com/download/VS18/binaries/httpd-$ApacheBuild-Win64-VS18.zip" `
    -Destination $apacheArchive `
    -Sha256 $ApacheArchiveSha256
Expand-Archive -LiteralPath $apacheArchive -DestinationPath $apacheExtract
$apacheSource = Get-ChildItem `
    -LiteralPath $apacheExtract `
    -Directory `
    -Recurse `
    -Filter "Apache24" |
    Select-Object -First 1
if ($null -eq $apacheSource) {
    throw "Pinned Apache archive has an unexpected layout"
}
Move-Item -LiteralPath $apacheSource.FullName -Destination $apacheSeed
Remove-Item -LiteralPath $apacheArchive -Force
Remove-Item -LiteralPath $apacheExtract -Recurse -Force

if (-not (Test-Path -LiteralPath (Join-Path $apacheSeed "bin\httpd.exe") -PathType Leaf)) {
    throw "Pinned Apache bootstrap did not produce httpd.exe"
}
if (-not (Test-Path -LiteralPath (Join-Path $browserRoot ".") -PathType Container)) {
    throw "Pinned Playwright bootstrap did not produce a browser directory"
}

[ordered]@{
    cc_skills_root = $ccSkillsRoot
    runtime_root = $runtimeRoot
    node_version = $NodeVersion
    apache_build = $ApacheBuild
    playwright_lock = "1.58.2"
} | ConvertTo-Json -Compress
