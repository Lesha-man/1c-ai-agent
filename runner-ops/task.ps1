$ErrorActionPreference = "Stop"
$root = Join-Path $env:TEMP ("issue214-query-probe-" + [guid]::NewGuid().ToString("N"))
$ib = Join-Path $root "ib"
$summaryPath = Join-Path $env:OPS_RESULTS "query-probe.json"
$stage = "start"
$connector = $null
$connection = $null
$query = $null
$result = $null
$columns = $null
$selection = $null

function Exception-Chain($ErrorRecord) {
    $items = New-Object 'Collections.Generic.List[object]'
    $current = $ErrorRecord.Exception
    $depth = 0
    while ($null -ne $current -and $depth -lt 8) {
        [void]$items.Add([ordered]@{
            type = $current.GetType().FullName
            message = ([string]$current.Message).Substring(0, [Math]::Min(1024, ([string]$current.Message).Length))
            hresult = $current.HResult
        })
        $current = $current.InnerException
        $depth++
    }
    return @($items)
}

function Invoke-Candidate($Object, [string[]]$Names, [object[]]$Arguments) {
    $errors = @()
    foreach ($name in $Names) {
        try {
            return [pscustomobject]@{
                name = $name
                value = $Object.GetType().InvokeMember(
                    $name,
                    [Reflection.BindingFlags]::InvokeMethod,
                    $null,
                    $Object,
                    $Arguments
                )
            }
        }
        catch {
            $errors += [ordered]@{ name=$name; chain=(Exception-Chain $_) }
        }
    }
    throw ($errors | ConvertTo-Json -Depth 8 -Compress)
}

function Get-Candidate($Object, [string[]]$Names) {
    $errors = @()
    foreach ($name in $Names) {
        try {
            return [pscustomobject]@{
                name = $name
                value = $Object.GetType().InvokeMember(
                    $name,
                    [Reflection.BindingFlags]::GetProperty,
                    $null,
                    $Object,
                    $null
                )
            }
        }
        catch {
            $errors += [ordered]@{ name=$name; chain=(Exception-Chain $_) }
        }
    }
    throw ($errors | ConvertTo-Json -Depth 8 -Compress)
}

function Set-Candidate($Object, [string[]]$Names, $Value) {
    $errors = @()
    foreach ($name in $Names) {
        try {
            [void]$Object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::SetProperty,
                $null,
                $Object,
                @($Value)
            )
            return $name
        }
        catch {
            $errors += [ordered]@{ name=$name; chain=(Exception-Chain $_) }
        }
    }
    throw ($errors | ConvertTo-Json -Depth 8 -Compress)
}

function Release-Com($Object) {
    if ($null -ne $Object -and [Runtime.InteropServices.Marshal]::IsComObject($Object)) {
        try { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($Object) } catch {}
    }
}

try {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $onec = "C:\Program Files\1cv8\8.3.27.1644\bin\1cv8.exe"
    if (-not (Test-Path -LiteralPath $onec -PathType Leaf)) { throw "1C executable unavailable" }
    $stage = "create_infobase"
    $connectionString = "File=`"$ib`";"
    $process = Start-Process -FilePath $onec -ArgumentList @(
        "CREATEINFOBASE", $connectionString, "/DisableStartupDialogs"
    ) -Wait -PassThru -NoNewWindow
    if ($process.ExitCode -ne 0) { throw "CREATEINFOBASE failed: $($process.ExitCode)" }

    $stage = "connect"
    $connector = New-Object -ComObject "V83.COMConnector"
    $connection = $connector.Connect($connectionString)

    $stage = "new_query"
    $newQueryErrors = @()
    foreach ($typeName in @("Query", "Запрос")) {
        try {
            $created = Invoke-Candidate $connection @("NewObject", "НовыйОбъект") @($typeName)
            $query = $created.value
            $newQuery = [ordered]@{ method=$created.name; type_name=$typeName }
            break
        }
        catch { $newQueryErrors += [ordered]@{ type_name=$typeName; detail=$_.Exception.Message } }
    }
    if ($null -eq $query) { throw ($newQueryErrors | ConvertTo-Json -Depth 8 -Compress) }

    $stage = "set_text"
    $textProperty = Set-Candidate $query @("Text", "Текст") "SELECT 1 AS ProbeValue"

    $stage = "execute"
    $executed = Invoke-Candidate $query @("Execute", "Выполнить") @()
    $result = $executed.value

    $stage = "columns"
    $gotColumns = Get-Candidate $result @("Columns", "Колонки")
    $columns = $gotColumns.value

    $stage = "column_count"
    $countResult = Invoke-Candidate $columns @("Count", "Количество") @()
    $columnCount = [int]$countResult.value

    $stage = "select"
    $selected = Invoke-Candidate $result @("Select", "Выбрать") @()
    $selection = $selected.value

    $stage = "next"
    $next = Invoke-Candidate $selection @("Next", "Следующий") @()
    $hasRow = [bool]$next.value

    $cell = $null
    if ($hasRow) {
        $stage = "cell"
        $got = Invoke-Candidate $selection @("Get", "Получить") @(0)
        $cell = [string]$got.value
    }

    [ordered]@{
        success = $true
        stage = "complete"
        new_query = $newQuery
        text_property = $textProperty
        execute_method = $executed.name
        columns_property = $gotColumns.name
        count_method = $countResult.name
        select_method = $selected.name
        next_method = $next.name
        column_count = $columnCount
        has_row = $hasRow
        first_cell = $cell
    } | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $summaryPath -Encoding UTF8
}
catch {
    [ordered]@{
        success = $false
        stage = $stage
        chain = Exception-Chain $_
    } | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $summaryPath -Encoding UTF8
}
finally {
    foreach ($obj in @($selection, $columns, $result, $query, $connection, $connector)) {
        Release-Com $obj
    }
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Get-Content -LiteralPath $summaryPath -Raw | Write-Host
