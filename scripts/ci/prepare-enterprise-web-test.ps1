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
$PlaywrightVersion = "1.56.1"
$PlaywrightPackageIntegrity = "sha512-aFi5B0WovBHTEvpM3DzXTUaeN6eN0qWnTkKx4NQaH4Wvcmc153PdaY2UBdSYKaGYw+UyWXSVyxDUg5DoPEttjw=="
$PlaywrightCorePackageIntegrity = "sha512-hutraynyn31F+Bifme+Ps9Vq59hKuUCz7H1kDOcBs+2oGguKkWTU50bBWrtz34OUWmIwpBTWDxaRPXrIXkgvmQ=="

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

function Set-PinnedPlaywrightRuntime {
    param(
        [Parameter(Mandatory = $true)]
        [string]$WebTestRoot
    )

    $packageJson = Join-Path $WebTestRoot "package.json"
    $packageLock = Join-Path $WebTestRoot "package-lock.json"
    if (
        -not (Test-Path -LiteralPath $packageJson -PathType Leaf) -or
        -not (Test-Path -LiteralPath $packageLock -PathType Leaf)
    ) {
        throw "Pinned web-test package manifests are unavailable"
    }

    $env:ONEC_AI_PACKAGE_JSON = $packageJson
    $env:ONEC_AI_PACKAGE_LOCK = $packageLock
    $env:ONEC_AI_PLAYWRIGHT_VERSION = $PlaywrightVersion
    $env:ONEC_AI_PLAYWRIGHT_INTEGRITY = $PlaywrightPackageIntegrity
    $env:ONEC_AI_PLAYWRIGHT_CORE_INTEGRITY = $PlaywrightCorePackageIntegrity
    try {
        $pinScript = @'
import json
import os
from pathlib import Path

package_path = Path(os.environ["ONEC_AI_PACKAGE_JSON"])
lock_path = Path(os.environ["ONEC_AI_PACKAGE_LOCK"])
version = os.environ["ONEC_AI_PLAYWRIGHT_VERSION"]
playwright_integrity = os.environ["ONEC_AI_PLAYWRIGHT_INTEGRITY"]
core_integrity = os.environ["ONEC_AI_PLAYWRIGHT_CORE_INTEGRITY"]

package = json.loads(package_path.read_text(encoding="utf-8"))
lock = json.loads(lock_path.read_text(encoding="utf-8"))
if package.get("dependencies", {}).get("playwright") != "^1.50.0":
    raise SystemExit("unexpected upstream web-test Playwright dependency")
if lock.get("lockfileVersion") != 3 or not isinstance(lock.get("packages"), dict):
    raise SystemExit("unexpected upstream web-test lockfile shape")
packages = lock["packages"]
root = packages.get("")
playwright = packages.get("node_modules/playwright")
core = packages.get("node_modules/playwright-core")
if not all(isinstance(item, dict) for item in (root, playwright, core)):
    raise SystemExit("upstream web-test lockfile is missing Playwright packages")
if root.get("dependencies", {}).get("playwright") != "^1.50.0":
    raise SystemExit("unexpected upstream web-test root lock dependency")
if playwright.get("version") != "1.58.2" or core.get("version") != "1.58.2":
    raise SystemExit("unexpected upstream web-test resolved Playwright version")
if playwright.get("dependencies", {}).get("playwright-core") != "1.58.2":
    raise SystemExit("unexpected upstream Playwright core dependency")

package["dependencies"]["playwright"] = version
root["dependencies"]["playwright"] = version
playwright["version"] = version
playwright["resolved"] = f"https://registry.npmjs.org/playwright/-/playwright-{version}.tgz"
playwright["integrity"] = playwright_integrity
playwright["dependencies"]["playwright-core"] = version
core["version"] = version
core["resolved"] = f"https://registry.npmjs.org/playwright-core/-/playwright-core-{version}.tgz"
core["integrity"] = core_integrity

package_path.write_text(
    json.dumps(package, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
lock_path.write_text(
    json.dumps(lock, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
'@
        $pinScript | python -
        if ($LASTEXITCODE -ne 0) {
            throw "Run-owned Playwright pinning failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        $env:ONEC_AI_PACKAGE_JSON = $null
        $env:ONEC_AI_PACKAGE_LOCK = $null
        $env:ONEC_AI_PLAYWRIGHT_VERSION = $null
        $env:ONEC_AI_PLAYWRIGHT_INTEGRITY = $null
        $env:ONEC_AI_PLAYWRIGHT_CORE_INTEGRITY = $null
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
Set-PinnedPlaywrightRuntime -WebTestRoot $webTestRoot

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
        $installedPlaywright = Get-Content `
            -LiteralPath (Join-Path $webTestRoot "node_modules\playwright\package.json") `
            -Raw | ConvertFrom-Json
        $installedCore = Get-Content `
            -LiteralPath (Join-Path $webTestRoot "node_modules\playwright-core\package.json") `
            -Raw | ConvertFrom-Json
        if (
            [string]$installedPlaywright.version -ne $PlaywrightVersion -or
            [string]$installedCore.version -ne $PlaywrightVersion
        ) {
            throw "Pinned Playwright install did not produce the requested exact version"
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

# Dependency installation is allowed to differ in node_modules, but production safety attestation
# requires the copied web-test source itself to remain byte-for-byte identical to pinned cc-1c-skills.
Copy-Item `
    -LiteralPath (Join-Path $webTestSource "package.json") `
    -Destination (Join-Path $webTestRoot "package.json") `
    -Force
Copy-Item `
    -LiteralPath (Join-Path $webTestSource "package-lock.json") `
    -Destination (Join-Path $webTestRoot "package-lock.json") `
    -Force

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
    playwright_lock = $PlaywrightVersion
} | ConvertTo-Json -Compress
