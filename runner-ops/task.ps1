$ErrorActionPreference = "Stop"
Set-Location $env:GITHUB_WORKSPACE

function Get-LineMetrics([string]$Path) {
    [string[]]$lines = @(Get-Content -LiteralPath $Path)
    $physical = $lines.Count
    $blank = 0
    $commentOnly = 0
    $ext = [IO.Path]::GetExtension($Path).ToLowerInvariant()
    $inPsBlock = $false

    foreach ($line in $lines) {
        $s = $line.Trim()
        if ([string]::IsNullOrWhiteSpace($s)) {
            $blank++
            continue
        }

        if ($ext -eq ".py") {
            if ($s.StartsWith("#")) { $commentOnly++ }
        }
        elseif ($ext -eq ".bsl") {
            if ($s.StartsWith("//")) { $commentOnly++ }
        }
        elseif ($ext -eq ".ps1") {
            if ($inPsBlock) {
                $commentOnly++
                if ($s.Contains("#>")) { $inPsBlock = $false }
                continue
            }
            if ($s.StartsWith("<#")) {
                $commentOnly++
                if (-not $s.Contains("#>")) { $inPsBlock = $true }
                continue
            }
            if ($s.StartsWith("#")) { $commentOnly++ }
        }
    }

    [pscustomobject]@{
        Physical = $physical
        Blank = $blank
        CommentOnly = $commentOnly
        NonBlank = $physical - $blank
        Code = $physical - $blank - $commentOnly
    }
}

$tracked = @(& git -c core.quotepath=false ls-files)
$codeExts = @(".py", ".ps1", ".bsl")
$textExts = @(".py", ".ps1", ".bsl", ".yml", ".yaml", ".json", ".toml", ".xml", ".md", ".txt")
$rows = @()

foreach ($rel in $tracked) {
    if ($rel -eq "runner-ops/task.ps1") { continue }
    $ext = [IO.Path]::GetExtension($rel).ToLowerInvariant()
    if ($textExts -notcontains $ext) { continue }
    if (-not (Test-Path -LiteralPath $rel -PathType Leaf)) { continue }

    $m = Get-LineMetrics $rel
    $top = if ($rel.Contains("/")) { $rel.Split("/")[0] } else { "[root]" }
    $kind = if ($codeExts -contains $ext) { "code" } else { "other-text" }

    $rows += [pscustomobject]@{
        Path = $rel
        Top = $top
        Ext = $ext
        Kind = $kind
        Physical = $m.Physical
        Blank = $m.Blank
        CommentOnly = $m.CommentOnly
        NonBlank = $m.NonBlank
        Code = $m.Code
    }
}

$codeRows = @($rows | Where-Object Kind -eq "code")
$productRows = @($codeRows | Where-Object { $_.Top -notin @("tests", "fixtures") })

function Summarize($items) {
    $a = @($items)
    [pscustomobject]@{
        Files = $a.Count
        Physical = [int](($a | Measure-Object Physical -Sum).Sum)
        Blank = [int](($a | Measure-Object Blank -Sum).Sum)
        CommentOnly = [int](($a | Measure-Object CommentOnly -Sum).Sum)
        NonBlank = [int](($a | Measure-Object NonBlank -Sum).Sum)
        Code = [int](($a | Measure-Object Code -Sum).Sum)
    }
}

$byTop = @()
foreach ($g in ($codeRows | Group-Object Top | Sort-Object Name)) {
    $s = Summarize $g.Group
    $byTop += [pscustomobject]@{ Group=$g.Name; Files=$s.Files; Physical=$s.Physical; NonBlank=$s.NonBlank; CommentOnly=$s.CommentOnly; Code=$s.Code }
}

$byExt = @()
foreach ($g in ($codeRows | Group-Object Ext | Sort-Object Name)) {
    $s = Summarize $g.Group
    $byExt += [pscustomobject]@{ Ext=$g.Name; Files=$s.Files; Physical=$s.Physical; NonBlank=$s.NonBlank; CommentOnly=$s.CommentOnly; Code=$s.Code }
}

$allText = Summarize $rows
$result = [pscustomobject]@{
    Commit = (& git rev-parse HEAD).Trim()
    TrackedFiles = $tracked.Count
    CodeAll = Summarize $codeRows
    CodeProduct = Summarize $productRows
    ByTop = $byTop
    ByExt = $byExt
    TextAll = $allText
}
$result | ConvertTo-Json -Depth 6 -Compress
