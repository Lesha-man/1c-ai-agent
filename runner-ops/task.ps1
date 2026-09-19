$ErrorActionPreference = "Stop"
$target = "938f5744ab40b2e15c440a8ca80b6089ef0a69dd"
$root = Join-Path $env:TEMP ("issue214-focused-" + [guid]::NewGuid().ToString("N"))
$repo = Join-Path $root "repo"
$summary = Join-Path $env:OPS_RESULTS "focused-pytest.json"
$workspace = $env:GITHUB_WORKSPACE
$testExit = $null
$tail = @()

try {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $ErrorActionPreference = "Continue"
    & git -C $workspace cat-file -e "$target^{commit}" 2>$null
    $objectExit = $LASTEXITCODE
    if ($objectExit -ne 0) {
        & git -C $workspace fetch --no-tags --depth=1 origin $target 2>&1 | ForEach-Object { [string]$_ | Write-Host }
        $fetchExit = $LASTEXITCODE
    }
    else {
        $fetchExit = 0
        "target object already available locally" | Write-Host
    }
    if ($fetchExit -eq 0) {
        & git -C $workspace worktree add --detach $repo $target 2>&1 | ForEach-Object { [string]$_ | Write-Host }
        $worktreeExit = $LASTEXITCODE
    }
    $ErrorActionPreference = "Stop"
    if ($fetchExit -ne 0) { throw "git fetch of target failed: $fetchExit" }
    if ($worktreeExit -ne 0) { throw "temporary worktree creation failed: $worktreeExit" }

    $bridgePath = Join-Path $repo "integrations\onec_runtime_diagnostics.ps1"
    $content = [IO.File]::ReadAllText($bridgePath, [Text.Encoding]::UTF8)
    $countPattern = 'function Get-Count\(\$Object\) \{\r?\n    return \[int\]\(Invoke-ComMethod \$Object @\("Count", "Количество"\) @\(\)\)\r?\n\}'
    $countReplacement = @'
function Get-Count($Object) {
    $methodError = $null
    try { return [int]$Object.Count() } catch { $methodError = $_.Exception.Message }
    try { return [int]$Object.Count } catch {
        throw ("COM count unavailable; type=" + $Object.GetType().FullName + "; com=" + [Runtime.InteropServices.Marshal]::IsComObject($Object) + "; method=" + $methodError + "; property=" + $_.Exception.Message)
    }
}
'@
    $escapedCountReplacement = $countReplacement.Replace('$', '$$')
    $updated = [regex]::Replace($content, $countPattern, $escapedCountReplacement)
    if ($updated -eq $content) { throw "Get-Count diagnostic fix target missing" }
    $content = $updated
    $content = $content.Replace(
        '$connector = $null',
        '$stage = "initialize"' + [Environment]::NewLine + '$connector = $null'
    )
    $markers = [ordered]@{
        '    $request = Get-Content' = '    $stage = "read_request"' + [Environment]::NewLine + '    $request = Get-Content'
        '    $connector = New-Object' = '    $stage = "create_connector"' + [Environment]::NewLine + '    $connector = New-Object'
        '    $connection = $connector.Connect' = '    $stage = "connect"' + [Environment]::NewLine + '    $connection = $connector.Connect'
        '        $query = New-OneCObject' = '        $stage = "new_query"' + [Environment]::NewLine + '        $query = New-OneCObject'
        '        Set-ComProperty $query' = '        $stage = "set_query_text"' + [Environment]::NewLine + '        Set-ComProperty $query'
        '        foreach ($parameter in @($request.parameters))' = '        $stage = "set_parameters"' + [Environment]::NewLine + '        foreach ($parameter in @($request.parameters))'
        '        $queryResult = Invoke-ComMethod' = '        $stage = "execute_query"' + [Environment]::NewLine + '        $queryResult = Invoke-ComMethod'
        '        $columns = Get-ComProperty $queryResult' = '        $stage = "get_columns"' + [Environment]::NewLine + '        $columns = Get-ComProperty $queryResult'
        '        $columnCount = Get-Count $columns' = '        $stage = "count_columns"' + [Environment]::NewLine + '        $columnCount = Get-Count $columns'
        '                $column = Get-Indexed $columns $i' = '                $stage = "get_column"' + [Environment]::NewLine + '                $column = Get-Indexed $columns $i'
        '                $name = [string](Get-ComProperty $column' = '                $stage = "get_column_name"' + [Environment]::NewLine + '                $name = [string](Get-ComProperty $column'
        '        $selection = Invoke-ComMethod $queryResult' = '        $stage = "select_rows"' + [Environment]::NewLine + '        $selection = Invoke-ComMethod $queryResult'
        '        while ([bool](Invoke-ComMethod $selection' = '        $stage = "next_row"' + [Environment]::NewLine + '        while ([bool](Invoke-ComMethod $selection'
        '                $value = Get-Indexed $selection $i' = '                $stage = "get_cell"' + [Environment]::NewLine + '                $value = Get-Indexed $selection $i'
        '                $cell = Convert-Cell' = '                $stage = "convert_cell"' + [Environment]::NewLine + '                $cell = Convert-Cell'
        '    $json = $payload | ConvertTo-Json' = '    $stage = "serialize_payload"' + [Environment]::NewLine + '    $json = $payload | ConvertTo-Json'
    }
    foreach ($entry in $markers.GetEnumerator()) {
        if (-not $content.Contains($entry.Key)) { throw "diagnostic marker target missing: $($entry.Key)" }
        $content = $content.Replace($entry.Key, $entry.Value)
    }
    $oldFailure = '        message=("runtime diagnostics bridge failed: " + $_.Exception.GetType().Name)'
    $newFailure = '        message=("runtime diagnostics bridge failed at " + $stage + ": " + $_.Exception.GetType().Name + " / " + $_.Exception.Message + " / inner=" + $(if ($null -eq $_.Exception.InnerException) { "none" } else { $_.Exception.InnerException.GetType().FullName + ": " + $_.Exception.InnerException.Message }))'
    if (-not $content.Contains($oldFailure)) { throw "failure diagnostic target missing" }
    $content = $content.Replace($oldFailure, $newFailure)
    [IO.File]::WriteAllText($bridgePath, $content, [Text.UTF8Encoding]::new($true))

    $env:ONEC_BIN = "C:\Program Files\1cv8\8.3.27.1644\bin"
    $env:ONEC_EXE = Join-Path $env:ONEC_BIN "1cv8.exe"
    $env:ONEC_IBCMD = Join-Path $env:ONEC_BIN "ibcmd.exe"
    $env:ONEC_TEST_PROFILE = "full"
    $log = Join-Path $env:OPS_RESULTS "focused-pytest.log"
    Push-Location $repo
    try {
        & python -u -m pytest -vv -s "tests/integration/test_runtime_diagnostics_onec_integration.py::test_runtime_diagnostics_query_rejection_and_event_log_on_disposable_test" 2>&1 |
            Tee-Object -FilePath $log
        $testExit = $LASTEXITCODE
    }
    finally { Pop-Location }
    $tail = @(Get-Content -LiteralPath $log -Tail 120)
    [ordered]@{
        target_sha = $target
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
catch {
    [ordered]@{
        target_sha = $target
        probe_error_type = $_.Exception.GetType().FullName
        probe_error = $_.Exception.Message
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
finally {
    if (Test-Path -LiteralPath $repo) {
        $savedPreference = $ErrorActionPreference
        $ErrorActionPreference = "SilentlyContinue"
        & git -C $workspace worktree remove --force $repo 2>$null | Out-Null
        $ErrorActionPreference = $savedPreference
    }
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Get-Content -LiteralPath $summary -Raw | Write-Host
, '$')
    $updated = [regex]::Replace($content, $countPattern, $escapedCountReplacement)
    if ($updated -eq $content) { throw "Get-Count diagnostic fix target missing" }
    $content = $updated
    $content = $content.Replace(
        '$connector = $null',
        '$stage = "initialize"' + [Environment]::NewLine + '$connector = $null'
    )
    $markers = [ordered]@{
        '    $request = Get-Content' = '    $stage = "read_request"' + [Environment]::NewLine + '    $request = Get-Content'
        '    $connector = New-Object' = '    $stage = "create_connector"' + [Environment]::NewLine + '    $connector = New-Object'
        '    $connection = $connector.Connect' = '    $stage = "connect"' + [Environment]::NewLine + '    $connection = $connector.Connect'
        '        $query = New-OneCObject' = '        $stage = "new_query"' + [Environment]::NewLine + '        $query = New-OneCObject'
        '        Set-ComProperty $query' = '        $stage = "set_query_text"' + [Environment]::NewLine + '        Set-ComProperty $query'
        '        foreach ($parameter in @($request.parameters))' = '        $stage = "set_parameters"' + [Environment]::NewLine + '        foreach ($parameter in @($request.parameters))'
        '        $queryResult = Invoke-ComMethod' = '        $stage = "execute_query"' + [Environment]::NewLine + '        $queryResult = Invoke-ComMethod'
        '        $columns = Get-ComProperty $queryResult' = '        $stage = "get_columns"' + [Environment]::NewLine + '        $columns = Get-ComProperty $queryResult'
        '        $columnCount = Get-Count $columns' = '        $stage = "count_columns"' + [Environment]::NewLine + '        $columnCount = Get-Count $columns'
        '                $column = Get-Indexed $columns $i' = '                $stage = "get_column"' + [Environment]::NewLine + '                $column = Get-Indexed $columns $i'
        '                $name = [string](Get-ComProperty $column' = '                $stage = "get_column_name"' + [Environment]::NewLine + '                $name = [string](Get-ComProperty $column'
        '        $selection = Invoke-ComMethod $queryResult' = '        $stage = "select_rows"' + [Environment]::NewLine + '        $selection = Invoke-ComMethod $queryResult'
        '        while ([bool](Invoke-ComMethod $selection' = '        $stage = "next_row"' + [Environment]::NewLine + '        while ([bool](Invoke-ComMethod $selection'
        '                $value = Get-Indexed $selection $i' = '                $stage = "get_cell"' + [Environment]::NewLine + '                $value = Get-Indexed $selection $i'
        '                $cell = Convert-Cell' = '                $stage = "convert_cell"' + [Environment]::NewLine + '                $cell = Convert-Cell'
        '    $json = $payload | ConvertTo-Json' = '    $stage = "serialize_payload"' + [Environment]::NewLine + '    $json = $payload | ConvertTo-Json'
    }
    foreach ($entry in $markers.GetEnumerator()) {
        if (-not $content.Contains($entry.Key)) { throw "diagnostic marker target missing: $($entry.Key)" }
        $content = $content.Replace($entry.Key, $entry.Value)
    }
    $oldFailure = '        message=("runtime diagnostics bridge failed: " + $_.Exception.GetType().Name)'
    $newFailure = '        message=("runtime diagnostics bridge failed at " + $stage + ": " + $_.Exception.GetType().Name + " / " + $_.Exception.Message + " / inner=" + $(if ($null -eq $_.Exception.InnerException) { "none" } else { $_.Exception.InnerException.GetType().FullName + ": " + $_.Exception.InnerException.Message }))'
    if (-not $content.Contains($oldFailure)) { throw "failure diagnostic target missing" }
    $content = $content.Replace($oldFailure, $newFailure)
    [IO.File]::WriteAllText($bridgePath, $content, [Text.UTF8Encoding]::new($true))

    $env:ONEC_BIN = "C:\Program Files\1cv8\8.3.27.1644\bin"
    $env:ONEC_EXE = Join-Path $env:ONEC_BIN "1cv8.exe"
    $env:ONEC_IBCMD = Join-Path $env:ONEC_BIN "ibcmd.exe"
    $env:ONEC_TEST_PROFILE = "full"
    $log = Join-Path $env:OPS_RESULTS "focused-pytest.log"
    Push-Location $repo
    try {
        & python -u -m pytest -vv -s "tests/integration/test_runtime_diagnostics_onec_integration.py::test_runtime_diagnostics_query_rejection_and_event_log_on_disposable_test" 2>&1 |
            Tee-Object -FilePath $log
        $testExit = $LASTEXITCODE
    }
    finally { Pop-Location }
    $tail = @(Get-Content -LiteralPath $log -Tail 120)
    [ordered]@{
        target_sha = $target
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
catch {
    [ordered]@{
        target_sha = $target
        probe_error_type = $_.Exception.GetType().FullName
        probe_error = $_.Exception.Message
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
finally {
    if (Test-Path -LiteralPath $repo) {
        $savedPreference = $ErrorActionPreference
        $ErrorActionPreference = "SilentlyContinue"
        & git -C $workspace worktree remove --force $repo 2>$null | Out-Null
        $ErrorActionPreference = $savedPreference
    }
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Get-Content -LiteralPath $summary -Raw | Write-Host
, '$')
    $updated = [regex]::Replace($content, $countPattern, $escapedCountReplacement)
    if ($updated -eq $content) { throw "Get-Count diagnostic fix target missing" }
    $content = $updated
    $content = $content.Replace(
        '$connector = $null',
        '$stage = "initialize"' + [Environment]::NewLine + '$connector = $null'
    )
    $markers = [ordered]@{
        '    $request = Get-Content' = '    $stage = "read_request"' + [Environment]::NewLine + '    $request = Get-Content'
        '    $connector = New-Object' = '    $stage = "create_connector"' + [Environment]::NewLine + '    $connector = New-Object'
        '    $connection = $connector.Connect' = '    $stage = "connect"' + [Environment]::NewLine + '    $connection = $connector.Connect'
        '        $query = New-OneCObject' = '        $stage = "new_query"' + [Environment]::NewLine + '        $query = New-OneCObject'
        '        Set-ComProperty $query' = '        $stage = "set_query_text"' + [Environment]::NewLine + '        Set-ComProperty $query'
        '        foreach ($parameter in @($request.parameters))' = '        $stage = "set_parameters"' + [Environment]::NewLine + '        foreach ($parameter in @($request.parameters))'
        '        $queryResult = Invoke-ComMethod' = '        $stage = "execute_query"' + [Environment]::NewLine + '        $queryResult = Invoke-ComMethod'
        '        $columns = Get-ComProperty $queryResult' = '        $stage = "get_columns"' + [Environment]::NewLine + '        $columns = Get-ComProperty $queryResult'
        '        $columnCount = Get-Count $columns' = '        $stage = "count_columns"' + [Environment]::NewLine + '        $columnCount = Get-Count $columns'
        '                $column = Get-Indexed $columns $i' = '                $stage = "get_column"' + [Environment]::NewLine + '                $column = Get-Indexed $columns $i'
        '                $name = [string](Get-ComProperty $column' = '                $stage = "get_column_name"' + [Environment]::NewLine + '                $name = [string](Get-ComProperty $column'
        '        $selection = Invoke-ComMethod $queryResult' = '        $stage = "select_rows"' + [Environment]::NewLine + '        $selection = Invoke-ComMethod $queryResult'
        '        while ([bool](Invoke-ComMethod $selection' = '        $stage = "next_row"' + [Environment]::NewLine + '        while ([bool](Invoke-ComMethod $selection'
        '                $value = Get-Indexed $selection $i' = '                $stage = "get_cell"' + [Environment]::NewLine + '                $value = Get-Indexed $selection $i'
        '                $cell = Convert-Cell' = '                $stage = "convert_cell"' + [Environment]::NewLine + '                $cell = Convert-Cell'
        '    $json = $payload | ConvertTo-Json' = '    $stage = "serialize_payload"' + [Environment]::NewLine + '    $json = $payload | ConvertTo-Json'
    }
    foreach ($entry in $markers.GetEnumerator()) {
        if (-not $content.Contains($entry.Key)) { throw "diagnostic marker target missing: $($entry.Key)" }
        $content = $content.Replace($entry.Key, $entry.Value)
    }
    $oldFailure = '        message=("runtime diagnostics bridge failed: " + $_.Exception.GetType().Name)'
    $newFailure = '        message=("runtime diagnostics bridge failed at " + $stage + ": " + $_.Exception.GetType().Name + " / " + $_.Exception.Message + " / inner=" + $(if ($null -eq $_.Exception.InnerException) { "none" } else { $_.Exception.InnerException.GetType().FullName + ": " + $_.Exception.InnerException.Message }))'
    if (-not $content.Contains($oldFailure)) { throw "failure diagnostic target missing" }
    $content = $content.Replace($oldFailure, $newFailure)
    [IO.File]::WriteAllText($bridgePath, $content, [Text.UTF8Encoding]::new($true))

    $env:ONEC_BIN = "C:\Program Files\1cv8\8.3.27.1644\bin"
    $env:ONEC_EXE = Join-Path $env:ONEC_BIN "1cv8.exe"
    $env:ONEC_IBCMD = Join-Path $env:ONEC_BIN "ibcmd.exe"
    $env:ONEC_TEST_PROFILE = "full"
    $log = Join-Path $env:OPS_RESULTS "focused-pytest.log"
    Push-Location $repo
    try {
        & python -u -m pytest -vv -s "tests/integration/test_runtime_diagnostics_onec_integration.py::test_runtime_diagnostics_query_rejection_and_event_log_on_disposable_test" 2>&1 |
            Tee-Object -FilePath $log
        $testExit = $LASTEXITCODE
    }
    finally { Pop-Location }
    $tail = @(Get-Content -LiteralPath $log -Tail 120)
    [ordered]@{
        target_sha = $target
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
catch {
    [ordered]@{
        target_sha = $target
        probe_error_type = $_.Exception.GetType().FullName
        probe_error = $_.Exception.Message
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
finally {
    if (Test-Path -LiteralPath $repo) {
        $savedPreference = $ErrorActionPreference
        $ErrorActionPreference = "SilentlyContinue"
        & git -C $workspace worktree remove --force $repo 2>$null | Out-Null
        $ErrorActionPreference = $savedPreference
    }
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Get-Content -LiteralPath $summary -Raw | Write-Host
, '$')
    $updated = [regex]::Replace($content, $countPattern, $escapedCountReplacement)
    if ($updated -eq $content) { throw "Get-Count diagnostic fix target missing" }
    $content = $updated
    $content = $content.Replace(
        '$connector = $null',
        '$stage = "initialize"' + [Environment]::NewLine + '$connector = $null'
    )
    $markers = [ordered]@{
        '    $request = Get-Content' = '    $stage = "read_request"' + [Environment]::NewLine + '    $request = Get-Content'
        '    $connector = New-Object' = '    $stage = "create_connector"' + [Environment]::NewLine + '    $connector = New-Object'
        '    $connection = $connector.Connect' = '    $stage = "connect"' + [Environment]::NewLine + '    $connection = $connector.Connect'
        '        $query = New-OneCObject' = '        $stage = "new_query"' + [Environment]::NewLine + '        $query = New-OneCObject'
        '        Set-ComProperty $query' = '        $stage = "set_query_text"' + [Environment]::NewLine + '        Set-ComProperty $query'
        '        foreach ($parameter in @($request.parameters))' = '        $stage = "set_parameters"' + [Environment]::NewLine + '        foreach ($parameter in @($request.parameters))'
        '        $queryResult = Invoke-ComMethod' = '        $stage = "execute_query"' + [Environment]::NewLine + '        $queryResult = Invoke-ComMethod'
        '        $columns = Get-ComProperty $queryResult' = '        $stage = "get_columns"' + [Environment]::NewLine + '        $columns = Get-ComProperty $queryResult'
        '        $columnCount = Get-Count $columns' = '        $stage = "count_columns"' + [Environment]::NewLine + '        $columnCount = Get-Count $columns'
        '                $column = Get-Indexed $columns $i' = '                $stage = "get_column"' + [Environment]::NewLine + '                $column = Get-Indexed $columns $i'
        '                $name = [string](Get-ComProperty $column' = '                $stage = "get_column_name"' + [Environment]::NewLine + '                $name = [string](Get-ComProperty $column'
        '        $selection = Invoke-ComMethod $queryResult' = '        $stage = "select_rows"' + [Environment]::NewLine + '        $selection = Invoke-ComMethod $queryResult'
        '        while ([bool](Invoke-ComMethod $selection' = '        $stage = "next_row"' + [Environment]::NewLine + '        while ([bool](Invoke-ComMethod $selection'
        '                $value = Get-Indexed $selection $i' = '                $stage = "get_cell"' + [Environment]::NewLine + '                $value = Get-Indexed $selection $i'
        '                $cell = Convert-Cell' = '                $stage = "convert_cell"' + [Environment]::NewLine + '                $cell = Convert-Cell'
        '    $json = $payload | ConvertTo-Json' = '    $stage = "serialize_payload"' + [Environment]::NewLine + '    $json = $payload | ConvertTo-Json'
    }
    foreach ($entry in $markers.GetEnumerator()) {
        if (-not $content.Contains($entry.Key)) { throw "diagnostic marker target missing: $($entry.Key)" }
        $content = $content.Replace($entry.Key, $entry.Value)
    }
    $oldFailure = '        message=("runtime diagnostics bridge failed: " + $_.Exception.GetType().Name)'
    $newFailure = '        message=("runtime diagnostics bridge failed at " + $stage + ": " + $_.Exception.GetType().Name + " / " + $_.Exception.Message + " / inner=" + $(if ($null -eq $_.Exception.InnerException) { "none" } else { $_.Exception.InnerException.GetType().FullName + ": " + $_.Exception.InnerException.Message }))'
    if (-not $content.Contains($oldFailure)) { throw "failure diagnostic target missing" }
    $content = $content.Replace($oldFailure, $newFailure)
    [IO.File]::WriteAllText($bridgePath, $content, [Text.UTF8Encoding]::new($true))

    $env:ONEC_BIN = "C:\Program Files\1cv8\8.3.27.1644\bin"
    $env:ONEC_EXE = Join-Path $env:ONEC_BIN "1cv8.exe"
    $env:ONEC_IBCMD = Join-Path $env:ONEC_BIN "ibcmd.exe"
    $env:ONEC_TEST_PROFILE = "full"
    $log = Join-Path $env:OPS_RESULTS "focused-pytest.log"
    Push-Location $repo
    try {
        & python -u -m pytest -vv -s "tests/integration/test_runtime_diagnostics_onec_integration.py::test_runtime_diagnostics_query_rejection_and_event_log_on_disposable_test" 2>&1 |
            Tee-Object -FilePath $log
        $testExit = $LASTEXITCODE
    }
    finally { Pop-Location }
    $tail = @(Get-Content -LiteralPath $log -Tail 120)
    [ordered]@{
        target_sha = $target
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
catch {
    [ordered]@{
        target_sha = $target
        probe_error_type = $_.Exception.GetType().FullName
        probe_error = $_.Exception.Message
        pytest_exit_code = $testExit
        log_tail = $tail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
}
finally {
    if (Test-Path -LiteralPath $repo) {
        $savedPreference = $ErrorActionPreference
        $ErrorActionPreference = "SilentlyContinue"
        & git -C $workspace worktree remove --force $repo 2>$null | Out-Null
        $ErrorActionPreference = $savedPreference
    }
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Get-Content -LiteralPath $summary -Raw | Write-Host
