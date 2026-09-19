param(
    [Parameter(Mandatory=$true)][string]$InfobasePath,
    [Parameter(Mandatory=$true)][string]$ExpectedComDll,
    [Parameter(Mandatory=$true)][string]$RequestPath,
    [Parameter(Mandatory=$true)][string]$ResultPath
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

function Invoke-ComMethod($Object, [string[]]$Names, [object[]]$Arguments) {
    $last = $null
    foreach ($name in $Names) {
        try {
            return ,$Object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::InvokeMethod,
                $null,
                $Object,
                $Arguments
            )
        }
        catch { $last = $_ }
    }
    throw $last
}

function Get-ComProperty($Object, [string[]]$Names) {
    $last = $null
    foreach ($name in $Names) {
        try {
            return ,$Object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::GetProperty,
                $null,
                $Object,
                $null
            )
        }
        catch { $last = $_ }
    }
    throw $last
}

function Set-ComProperty($Object, [string[]]$Names, $Value) {
    $last = $null
    foreach ($name in $Names) {
        try {
            [void]$Object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::SetProperty,
                $null,
                $Object,
                @($Value)
            )
            return
        }
        catch { $last = $_ }
    }
    throw $last
}

function Release-Com($Object) {
    if ($null -ne $Object -and [Runtime.InteropServices.Marshal]::IsComObject($Object)) {
        try { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($Object) } catch {}
    }
}

function New-OneCObject($Connection, [string[]]$TypeNames) {
    $last = $null
    foreach ($typeName in $TypeNames) {
        try {
            return Invoke-ComMethod $Connection @("NewObject", "НовыйОбъект") @($typeName)
        }
        catch { $last = $_ }
    }
    throw $last
}

function Get-Count($Object) {
    return [int](Invoke-ComMethod $Object @("Count", "Количество") @())
}

function Get-Indexed($Object, [int]$Index) {
    return Invoke-ComMethod $Object @("Get", "Получить") @($Index)
}

function Get-Sha256([string]$Text) {
    $bytes = [Text.Encoding]::UTF8.GetBytes($Text)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace("-", "").ToLowerInvariant()
    }
    finally { $sha.Dispose() }
}

function Add-Reason([Collections.Generic.List[string]]$Reasons, [string]$Reason) {
    if (-not $Reasons.Contains($Reason)) { [void]$Reasons.Add($Reason) }
}

function Convert-Cell($Value, [int]$MaxCellChars, [ref]$RemainingText) {
    if ($null -eq $Value) {
        return [ordered]@{ kind="null"; text=""; truncated=$false; full_sha256=$null }
    }
    $kind = "value"
    if ($Value -is [bool]) { $kind = "boolean" }
    elseif ($Value -is [byte] -or $Value -is [int16] -or $Value -is [int32] -or $Value -is [int64] -or
            $Value -is [uint16] -or $Value -is [uint32] -or $Value -is [uint64]) { $kind = "integer" }
    elseif ($Value -is [single] -or $Value -is [double] -or $Value -is [decimal]) { $kind = "number" }
    elseif ($Value -is [datetime]) { $kind = "datetime" }
    elseif ($Value -is [string]) { $kind = "string" }

    if ($Value -is [datetime]) {
        $full = $Value.ToString("o", [Globalization.CultureInfo]::InvariantCulture)
    }
    elseif ($Value -is [IFormattable]) {
        $full = $Value.ToString($null, [Globalization.CultureInfo]::InvariantCulture)
    }
    else {
        $full = [string]$Value
    }

    $limit = [Math]::Min($MaxCellChars, [Math]::Max(0, [int]$RemainingText.Value))
    $truncated = $full.Length -gt $limit
    $text = if ($limit -eq 0) { "" } elseif ($truncated) { $full.Substring(0, $limit) } else { $full }
    $RemainingText.Value = [Math]::Max(0, [int]$RemainingText.Value - $text.Length)
    $fullSha256 = $null
    if ($truncated) {
        $fullSha256 = Get-Sha256 $full
    }
    return [ordered]@{
        kind=$kind
        text=$text
        truncated=$truncated
        full_sha256=$fullSha256
    }
}

function Normalize-Level([string]$Value) {
    switch -Regex ($Value.Trim()) {
        "^(Error|Ошибка)$" { return "error" }
        "^(Warning|Предупреждение)$" { return "warning" }
        "^(Information|Информация)$" { return "information" }
        "^(Note|Примечание)$" { return "note" }
        default { return $null }
    }
}

function Normalize-Transaction([string]$Value) {
    switch -Regex ($Value.Trim()) {
        "^(Committed|Зафиксирована)$" { return "committed" }
        "^(RolledBack|Rolled back|Отменена)$" { return "rolled_back" }
        "^(NotFinished|Not finished|Не завершена)$" { return "not_finished" }
        "^(NoTransaction|No transaction|Нет транзакции)$" { return "no_transaction" }
        default { return $null }
    }
}

function Normalize-Date([datetime]$Value) {
    $offset = [TimeZoneInfo]::Local.GetUtcOffset($Value)
    return ([DateTimeOffset]::new($Value, $offset)).ToString("o")
}

function Make-Filter($Connection, $FilterPayload, [bool]$English) {
    $filter = New-OneCObject $Connection @("Structure", "Структура")
    $start = [DateTimeOffset]::Parse([string]$FilterPayload.start, [Globalization.CultureInfo]::InvariantCulture).LocalDateTime
    $startKey = if ($English) { "DateStart" } else { "ДатаНачала" }
    [void](Invoke-ComMethod $filter @("Insert", "Вставить") @($startKey, $start))
    if ($null -ne $FilterPayload.end) {
        $end = [DateTimeOffset]::Parse([string]$FilterPayload.end, [Globalization.CultureInfo]::InvariantCulture).LocalDateTime
        $endKey = if ($English) { "DateEnd" } else { "ДатаОкончания" }
        [void](Invoke-ComMethod $filter @("Insert", "Вставить") @($endKey, $end))
    }
    return $filter
}

function Get-RowValue($Row, $ColumnMap, [string[]]$Aliases) {
    foreach ($alias in $Aliases) {
        $key = $alias.ToLowerInvariant()
        if ($ColumnMap.ContainsKey($key)) {
            return Get-Indexed $Row ([int]$ColumnMap[$key])
        }
    }
    return $null
}

function Bound-Text($Value, [int]$PerValue, [ref]$Remaining, [ref]$Truncated) {
    if ($null -eq $Value) { return "" }
    $full = [string]$Value
    $limit = [Math]::Min($PerValue, [Math]::Max(0, [int]$Remaining.Value))
    if ($full.Length -gt $limit) { $Truncated.Value = $true }
    $text = if ($limit -eq 0) { "" } elseif ($full.Length -gt $limit) { $full.Substring(0, $limit) } else { $full }
    $Remaining.Value = [Math]::Max(0, [int]$Remaining.Value - $text.Length)
    return $text
}

function Get-TextSha256($Value, [bool]$IgnoreCase) {
    $text = if ($null -eq $Value) { "" } else { [string]$Value }
    if ($IgnoreCase) { $text = $text.ToLowerInvariant() }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($text)
        return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace("-", "").ToLowerInvariant()
    }
    finally { $sha.Dispose() }
}

function Bound-FailureMessage($ErrorRecord) {
    $message = [string]$ErrorRecord.Exception.Message
    if ([string]::IsNullOrWhiteSpace($message)) {
        $message = $ErrorRecord.Exception.GetType().Name
    }
    $message = (($message -replace "\s+", " ").Trim())
    if ($message.Length -gt 2048) { $message = $message.Substring(0, 2048) }
    return $message
}

function Test-QueryValidationFailure([string]$Message) {
    return $Message -match "(?i)(syntax|синтакс|ожидается|expected|parameter.+not.+set|параметр.+не.+установ)"
}

$request = $null
$phase = "startup"
$connector = $null
$connection = $null
$query = $null
$queryResult = $null
$selection = $null
$columns = $null
$table = $null
$filter = $null

try {
    $request = Get-Content -LiteralPath $RequestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ([int]$request.schema_version -ne 1) { throw "unsupported request schema" }
    if (-not (Test-Path -LiteralPath $InfobasePath -PathType Container)) {
        throw "disposable TEST infobase directory is unavailable"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $InfobasePath "1Cv8.1CD") -PathType Leaf)) {
        throw "disposable TEST 1Cv8.1CD is unavailable"
    }

    $expectedComDllPath = [IO.Path]::GetFullPath($ExpectedComDll)
    if (-not (Test-Path -LiteralPath $expectedComDllPath -PathType Leaf)) {
        throw "configured 1C COM connector library is unavailable"
    }
    $phase = "platform_startup"
    $connector = New-Object -ComObject "V83.COMConnector"
    $loadedComModule = @(
        ([Diagnostics.Process]::GetCurrentProcess()).Modules |
            Where-Object { $_.ModuleName -ieq "comcntr.dll" } |
            Select-Object -First 1
    )
    if ($loadedComModule.Count -ne 1) {
        throw "configured 1C COM connector module could not be attested"
    }
    $loadedComPath = [IO.Path]::GetFullPath([string]$loadedComModule[0].FileName)
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($loadedComPath, $expectedComDllPath)) {
        throw "configured 1C COM connector registration mismatch"
    }
    $escaped = $InfobasePath.Replace('"', '""')
    $connection = $connector.Connect("File=`"$escaped`";")
    $phase = "connected"

    if ($request.kind -eq "query") {
        $query = New-OneCObject $connection @("Query", "Запрос")
        Set-ComProperty $query @("Text", "Текст") ([string]$request.text)
        foreach ($parameter in @($request.parameters)) {
            [void](Invoke-ComMethod $query @("SetParameter", "УстановитьПараметр") @(
                [string]$parameter.name,
                $parameter.value
            ))
        }
        $phase = "query_execute"
        $queryResult = Invoke-ComMethod $query @("Execute", "Выполнить") @()
        $phase = "query_result"
        $columns = Get-ComProperty $queryResult @("Columns", "Колонки")
        $columnCount = Get-Count $columns
        $takeColumns = [Math]::Min($columnCount, [int]$request.limits.max_columns)
        $columnNames = @()
        for ($i = 0; $i -lt $takeColumns; $i++) {
            $column = $null
            try {
                $column = Get-Indexed $columns $i
                $name = [string](Get-ComProperty $column @("Name", "Имя"))
                if ($name.Length -gt 256) { $name = $name.Substring(0, 256) }
                $columnNames += $name
            }
            finally { Release-Com $column }
        }
        $reasons = New-Object 'Collections.Generic.List[string]'
        if ($columnCount -gt $takeColumns) { Add-Reason $reasons "column_limit" }
        $remainingText = [int]$request.limits.max_result_text_chars
        $selection = Invoke-ComMethod $queryResult @("Select", "Выбрать") @()
        $rows = @()
        $rowLimit = [int]$request.limits.max_rows
        while ([bool](Invoke-ComMethod $selection @("Next", "Следующий") @())) {
            if ($rows.Count -ge $rowLimit) {
                Add-Reason $reasons "row_limit"
                break
            }
            $cells = @()
            for ($i = 0; $i -lt $takeColumns; $i++) {
                $value = Get-Indexed $selection $i
                $before = $remainingText
                $cell = Convert-Cell $value ([int]$request.limits.max_cell_chars) ([ref]$remainingText)
                if ($cell.truncated) {
                    $maxCellChars = [int]$request.limits.max_cell_chars
                    if ($before -le $maxCellChars) {
                        Add-Reason $reasons "result_text_limit"
                    }
                    if ($before -ge $maxCellChars) {
                        Add-Reason $reasons "cell_text_limit"
                    }
                }
                $cells += $cell
            }
            $rows += ,$cells
        }
        $payload = [ordered]@{
            ok=$true
            kind="query"
            columns=$columnNames
            rows=$rows
            truncated=($reasons.Count -gt 0)
            truncation_reasons=@($reasons)
        }
    }
    elseif ($request.kind -eq "event_log") {
        $table = New-OneCObject $connection @("ValueTable", "ТаблицаЗначений")
        $nativeSucceeded = $false
        $lastError = $null
        foreach ($english in @($false, $true)) {
            Release-Com $filter
            $filter = $null
            try {
                $filter = Make-Filter $connection $request.filter $english
                $nativeRecordLimit = [Math]::Min(
                    4096,
                    [Math]::Max(
                        128,
                        ([int]$request.limits.max_records * 8) + 1
                    )
                )
                [void](Invoke-ComMethod $connection @("UnloadEventLog", "ВыгрузитьЖурналРегистрации") @(
                    $table, $filter, $null, $null, $nativeRecordLimit
                ))
                $nativeSucceeded = $true
                break
            }
            catch { $lastError = $_ }
        }
        if (-not $nativeSucceeded) { throw $lastError }

        $columns = Get-ComProperty $table @("Columns", "Колонки")
        $columnMap = @{}
        $columnCount = Get-Count $columns
        for ($i = 0; $i -lt $columnCount; $i++) {
            $column = $null
            try {
                $column = Get-Indexed $columns $i
                $name = [string](Get-ComProperty $column @("Name", "Имя"))
                $columnMap[$name.ToLowerInvariant()] = $i
            }
            finally { Release-Com $column }
        }
        $wantedEvents = @{}
        foreach ($item in @($request.filter.event_names)) {
            $key = ([string]$item).ToLowerInvariant()
            $wantedEvents[$key] = $true
        }
        $wantedApps = @{}
        foreach ($item in @($request.filter.application_names)) {
            $key = ([string]$item).ToLowerInvariant()
            $wantedApps[$key] = $true
        }
        $wantedLevels = @{}
        foreach ($item in @($request.filter.levels)) { $wantedLevels[[string]$item] = $true }
        $wantedStatuses = @{}
        foreach ($item in @($request.filter.transaction_statuses)) { $wantedStatuses[[string]$item] = $true }
        $wantedMetadata = @{}
        foreach ($item in @($request.filter.metadata_names)) {
            $key = ([string]$item).ToLowerInvariant()
            $wantedMetadata[$key] = $true
        }
        $wantedData = @{}
        foreach ($item in @($request.filter.data_references)) {
            $key = ([string]$item).ToLowerInvariant()
            $wantedData[$key] = $true
        }

        $requestedStart = [DateTimeOffset]::Parse(
            [string]$request.filter.start,
            [Globalization.CultureInfo]::InvariantCulture
        ).LocalDateTime
        $requestedEnd = if ($null -eq $request.filter.end) {
            $null
        }
        else {
            [DateTimeOffset]::Parse(
                [string]$request.filter.end,
                [Globalization.CultureInfo]::InvariantCulture
            ).LocalDateTime
        }
        $records = @()
        $reasons = New-Object 'Collections.Generic.List[string]'
        $remainingText = [int]$request.limits.max_total_text_chars
        $count = Get-Count $table
        if ($count -ge $nativeRecordLimit) {
            Add-Reason $reasons "native_record_limit"
        }
        for ($rowIndex = 0; $rowIndex -lt $count; $rowIndex++) {
            $row = $null
            try {
                $row = Get-Indexed $table $rowIndex
                $momentValue = Get-RowValue $row $columnMap @("Date", "Дата")
                $eventValue = Get-RowValue $row $columnMap @("Event", "Событие")
                if ($null -eq $momentValue -or $null -eq $eventValue) { continue }
                $recordMoment = [datetime]$momentValue
                if ($recordMoment -lt $requestedStart) { continue }
                if ($null -ne $requestedEnd -and $recordMoment -gt $requestedEnd) { continue }
                $eventName = [string]$eventValue
                $level = Normalize-Level ([string](Get-RowValue $row $columnMap @("Level", "Уровень")))
                $application = [string](Get-RowValue $row $columnMap @("Application", "Приложение"))
                $session = [string](Get-RowValue $row $columnMap @("Session", "Сеанс"))
                $transaction = Normalize-Transaction ([string](Get-RowValue $row $columnMap @("TransactionStatus", "СтатусТранзакции")))
                $metadataValue = [string](Get-RowValue $row $columnMap @("Metadata", "Метаданные"))
                $dataValue = [string](Get-RowValue $row $columnMap @("Data", "Данные", "DataPresentation", "ПредставлениеДанных"))

                if ($wantedEvents.Count -gt 0 -and -not $wantedEvents.ContainsKey($eventName.ToLowerInvariant())) { continue }
                if ($wantedApps.Count -gt 0 -and -not $wantedApps.ContainsKey($application.ToLowerInvariant())) { continue }
                if ($wantedLevels.Count -gt 0 -and ($null -eq $level -or -not $wantedLevels.ContainsKey($level))) { continue }
                if ($wantedStatuses.Count -gt 0 -and ($null -eq $transaction -or -not $wantedStatuses.ContainsKey($transaction))) { continue }
                if ($null -ne $request.filter.session -and $session -ne [string]$request.filter.session) { continue }
                if ($wantedMetadata.Count -gt 0 -and -not $wantedMetadata.ContainsKey($metadataValue.ToLowerInvariant())) { continue }
                if ($wantedData.Count -gt 0 -and -not $wantedData.ContainsKey($dataValue.ToLowerInvariant())) { continue }

                if ($records.Count -ge [int]$request.limits.max_records) {
                    Add-Reason $reasons "record_limit"
                    break
                }
                $textTruncated = $false
                $user = Bound-Text (Get-RowValue $row $columnMap @("User", "Пользователь")) ([int]$request.limits.max_text_chars) ([ref]$remainingText) ([ref]$textTruncated)
                $metadata = Bound-Text $metadataValue ([int]$request.limits.max_text_chars) ([ref]$remainingText) ([ref]$textTruncated)
                $comment = Bound-Text (Get-RowValue $row $columnMap @("Comment", "Комментарий")) ([int]$request.limits.max_text_chars) ([ref]$remainingText) ([ref]$textTruncated)
                $data = Bound-Text $dataValue ([int]$request.limits.max_text_chars) ([ref]$remainingText) ([ref]$textTruncated)
                $boundedApplication = Bound-Text $application ([int]$request.limits.max_text_chars) ([ref]$remainingText) ([ref]$textTruncated)
                $boundedSession = Bound-Text $session ([int]$request.limits.max_text_chars) ([ref]$remainingText) ([ref]$textTruncated)
                if ($textTruncated) { Add-Reason $reasons "text_limit" }
                $records += [ordered]@{
                    moment=Normalize-Date ([datetime]$momentValue)
                    level=$level
                    event_name=$eventName
                    application_name=$boundedApplication
                    user=$user
                    session=$boundedSession
                    transaction_status=$transaction
                    metadata=$metadata
                    comment=$comment
                    data=$data
                    text_truncated=$textTruncated
                    filter_identity=[ordered]@{
                        application_name_sha256=(Get-TextSha256 $application $true)
                        session_sha256=(Get-TextSha256 $session $false)
                        metadata_sha256=(Get-TextSha256 $metadataValue $true)
                        data_sha256=(Get-TextSha256 $dataValue $true)
                    }
                }
            }
            finally { Release-Com $row }
        }
        $payload = [ordered]@{
            ok=$true
            kind="event_log"
            records=$records
            truncated=($reasons.Count -gt 0)
            truncation_reasons=@($reasons)
        }
    }
    else {
        $payload = [ordered]@{
            ok=$false
            failure_kind="invalid_input"
            message="unsupported runtime diagnostics request kind"
        }
    }

    $json = $payload | ConvertTo-Json -Depth 8 -Compress
    [IO.File]::WriteAllText($ResultPath, $json, [Text.UTF8Encoding]::new($false))
}
catch {
    $nativeMessage = Bound-FailureMessage $_
    $failureKind = "internal"
    $failureMessage = "runtime diagnostics bridge failed: " + $nativeMessage
    if ($phase -eq "query_execute" -and (Test-QueryValidationFailure $nativeMessage)) {
        $failureKind = "invalid_input"
        $failureMessage = "1C query rejected: " + $nativeMessage
    }
    elseif ($null -eq $connector -or $null -eq $connection -or $phase -eq "platform_startup") {
        $failureKind = "platform_startup"
    }
    $failure = [ordered]@{
        ok=$false
        failure_kind=$failureKind
        message=$failureMessage
    } | ConvertTo-Json -Compress
    try { [IO.File]::WriteAllText($ResultPath, $failure, [Text.UTF8Encoding]::new($false)) } catch {}
    exit 0
}
finally {
    foreach ($object in @($columns, $selection, $queryResult, $query, $filter, $table, $connection, $connector)) {
        Release-Com $object
    }
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
}
