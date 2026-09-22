$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$result = [ordered]@{
  utc = [DateTime]::UtcNow.ToString("o")
  cache_roots = @()
  recent_baseform_files = @()
}
$cacheBase = Join-Path $env:LOCALAPPDATA "1c-ai-agent\private-cf-cache"
if (Test-Path -LiteralPath $cacheBase -PathType Container) {
  foreach ($dir in Get-ChildItem -LiteralPath $cacheBase -Directory -Force -ErrorAction Stop) {
    $manifest = Join-Path $dir.FullName "cache.json"
    $source = Join-Path $dir.FullName "source"
    $entry = [ordered]@{
      name = $dir.Name
      has_manifest = Test-Path -LiteralPath $manifest -PathType Leaf
      has_source = Test-Path -LiteralPath $source -PathType Container
      source_form_count = 0
    }
    if ($entry.has_source) {
      $entry.source_form_count = @(
        Get-ChildItem -LiteralPath $source -Filter Form.xml -File -Recurse -ErrorAction SilentlyContinue
      ).Count
    }
    $result.cache_roots += [pscustomobject]$entry
  }
}
$roots = @(
  $env:RUNNER_TEMP,
  (Join-Path $env:LOCALAPPDATA "Temp"),
  "C:\actions-runner\_work"
) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Container) } | Select-Object -Unique
$cutoff = [DateTime]::UtcNow.AddDays(-2)
$seen = New-Object 'System.Collections.Generic.HashSet[string]'
foreach ($root in $roots) {
  foreach ($file in Get-ChildItem -LiteralPath $root -Filter Form.xml -File -Recurse -ErrorAction SilentlyContinue) {
    if ($file.LastWriteTimeUtc -lt $cutoff) { continue }
    if (-not $seen.Add($file.FullName)) { continue }
    try {
      $text = [IO.File]::ReadAllText($file.FullName)
      if ($text -notmatch '<(?:[A-Za-z0-9_]+:)?BaseForm(?:\s|>)') { continue }
      [xml]$xml = $text
      $all = @($xml.SelectNodes("//*"))
      $ui = @("InputField","CheckBoxField","LabelDecoration","LabelField","PictureDecoration","PictureField","Table","UsualGroup","Button","ButtonGroup","Pages","Page")
      $names = @{}
      foreach ($node in $all) {
        $local = $node.LocalName
        if ($ui -notcontains $local) { continue }
        $name = $null
        if ($node.Attributes["name"]) { $name = $node.Attributes["name"].Value }
        elseif ($node.Attributes["Name"]) { $name = $node.Attributes["Name"].Value }
        elseif ($node.SelectSingleNode("./*[local-name()='Name']")) { $name = $node.SelectSingleNode("./*[local-name()='Name']").InnerText }
        if ([string]::IsNullOrWhiteSpace($name)) { continue }
        $key = $name.Trim().ToLowerInvariant()
        if (-not $names.ContainsKey($key)) { $names[$key] = @() }
        $anc = @()
        $p = $node.ParentNode
        while ($null -ne $p -and $p.NodeType -eq [System.Xml.XmlNodeType]::Element) {
          $anc = @($p.LocalName) + $anc
          $p = $p.ParentNode
        }
        $names[$key] += (($anc + @($local)) -join "/")
      }
      $dups = @($names.GetEnumerator() | Where-Object { $_.Value.Count -gt 1 })
      $result.recent_baseform_files += [pscustomobject]@{
        path = $file.FullName
        bytes = $file.Length
        duplicate_name_count = $dups.Count
        duplicate_locations = @($dups | Select-Object -First 10 | ForEach-Object { @($_.Value) })
      }
      if ($result.recent_baseform_files.Count -ge 20) { break }
    } catch {}
  }
  if ($result.recent_baseform_files.Count -ge 20) { break }
}
$result | ConvertTo-Json -Depth 8 | Write-Host
