$ErrorActionPreference = "Stop"

$root = Join-Path $env:TEMP ("issue214-eventlog-probe-" + [guid]::NewGuid().ToString("N"))
$ib = Join-Path $root "ib"
$summary = Join-Path $env:OPS_RESULTS "summary.json"

function Resolve-OneCExecutable {
    if (-not [String]::IsNullOrWhiteSpace($env:ONEC_BIN)) {
        $candidate = Join-Path $env:ONEC_BIN "1cv8.exe"
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    $candidate = "C:\Program Files\1cv8\8.3.27.1644\bin\1cv8.exe"
    if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    throw "1C executable unavailable"
}

function Invoke-OneC([string]$OneC, [string[]]$SemanticArgs, [string]$LogName) {
    $out = Join-Path $env:OPS_RESULTS ($LogName + ".onec.log")
    $result = Join-Path $env:OPS_RESULTS ($LogName + ".result")
    $arguments = @($SemanticArgs + @("/Out", $out, "/DumpResult", $result, "/DisableStartupDialogs"))
    $process = Start-Process -FilePath $OneC -ArgumentList $arguments -Wait -PassThru -NoNewWindow
    $native = if (Test-Path $result) { (Get-Content $result -Raw).Trim() } else { "<missing>" }
    if ($process.ExitCode -ne 0 -or $native -ne "0") {
        throw "$LogName failed: process=$($process.ExitCode) native=$native"
    }
}

function Invoke-OneCMethod($Object, [string[]]$Names, [object[]]$Arguments) {
    $last = $null
    foreach ($name in $Names) {
        try {
            return [pscustomobject]@{
                Name = $name
                Value = $Object.GetType().InvokeMember(
                    $name,
                    [Reflection.BindingFlags]::InvokeMethod,
                    $null,
                    $Object,
                    $Arguments
                )
            }
        }
        catch {
            $last = $_
        }
    }
    throw "method unavailable: $($Names -join ', ') / $($last.Exception.GetType().Name)"
}

function Get-OneCProperty($Object, [string[]]$Names) {
    $last = $null
    foreach ($name in $Names) {
        try {
            return [pscustomobject]@{
                Name = $name
                Value = $Object.GetType().InvokeMember(
                    $name,
                    [Reflection.BindingFlags]::GetProperty,
                    $null,
                    $Object,
                    $null
                )
            }
        }
        catch {
            $last = $_
        }
    }
    throw "property unavailable: $($Names -join ', ') / $($last.Exception.GetType().Name)"
}

function Release-Com($Object) {
    if ($null -ne $Object -and [Runtime.InteropServices.Marshal]::IsComObject($Object)) {
        try { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($Object) } catch {}
    }
}

$onec = Resolve-OneCExecutable
$connector = $null
$connection = $null
$table = $null
$filter = $null
$columns = $null
try {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $connectionString = "File=`"$ib`";"
    Invoke-OneC $onec @("CREATEINFOBASE", $connectionString) "00-create"

    $connector = New-Object -ComObject "V83.COMConnector"
    $connection = $connector.Connect($connectionString)
    $table = (Invoke-OneCMethod $connection @("NewObject", "НовыйОбъект") @("ValueTable")).Value
    $filter = (Invoke-OneCMethod $connection @("NewObject", "НовыйОбъект") @("Structure")).Value

    $call = Invoke-OneCMethod $connection @(
        "UnloadEventLog",
        "ВыгрузитьЖурналРегистрации"
    ) @($table, $filter, $null, $null, 20)

    $count = [int](Invoke-OneCMethod $table @("Count", "Количество") @()).Value
    $columns = (Get-OneCProperty $table @("Columns", "Колонки")).Value
    $columnCount = [int](Invoke-OneCMethod $columns @("Count", "Количество") @()).Value
    $columnNames = @()
    $limit = [Math]::Min($columnCount, 32)
    for ($i = 0; $i -lt $limit; $i++) {
        $column = $null
        try {
            $column = (Invoke-OneCMethod $columns @("Get", "Получить") @($i)).Value
            $name = [string](Get-OneCProperty $column @("Name", "Имя")).Value
            if ($name.Length -gt 128) { $name = $name.Substring(0, 128) }
            $columnNames += $name
        }
        finally { Release-Com $column }
    }

    [ordered]@{
        platform_executable = $onec
        disposable_test = $true
        event_log_method = $call.Name
        rows = $count
        columns = $columnCount
        first_column_names = $columnNames
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $summary -Encoding UTF8
    Get-Content -LiteralPath $summary | Write-Host
}
finally {
    foreach ($obj in @($columns, $filter, $table, $connection, $connector)) { Release-Com $obj }
    $columns = $null; $filter = $null; $table = $null; $connection = $null; $connector = $null
    [GC]::Collect(); [GC]::WaitForPendingFinalizers()
    if (Test-Path -LiteralPath $root) { Remove-Item -Recurse -Force $root -ErrorAction SilentlyContinue }
}
