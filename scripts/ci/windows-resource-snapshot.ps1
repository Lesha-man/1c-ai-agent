param(
    [Parameter(Mandatory = $true)]
    [string]$OutputPath,
    [string]$Label = "snapshot"
)

$ErrorActionPreference = "Continue"
$errors = New-Object System.Collections.Generic.List[string]

function Add-SnapshotError([string]$Stage, [System.Exception]$Exception) {
    $errors.Add("$Stage:$($Exception.GetType().Name)")
}

try {
    if (-not ("OneCAiGuiResources" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class OneCAiGuiResources {
    [DllImport("user32.dll")]
    public static extern uint GetGuiResources(IntPtr hProcess, uint uiFlags);
}
"@
    }
}
catch {
    Add-SnapshotError "gui-api" $_.Exception
}

$osState = $null
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    $osState = [ordered]@{
        total_visible_memory_kb = [uint64]$os.TotalVisibleMemorySize
        free_physical_memory_kb = [uint64]$os.FreePhysicalMemory
        total_virtual_memory_kb = [uint64]$os.TotalVirtualMemorySize
        free_virtual_memory_kb = [uint64]$os.FreeVirtualMemory
        last_boot_utc = if ($os.LastBootUpTime) { $os.LastBootUpTime.ToUniversalTime().ToString("o") } else { $null }
    }
}
catch {
    Add-SnapshotError "operating-system" $_.Exception
}

$memoryState = $null
try {
    $memory = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory -ErrorAction Stop
    $memoryState = [ordered]@{
        available_mb = [uint64]$memory.AvailableMBytes
        committed_bytes = [uint64]$memory.CommittedBytes
        commit_limit_bytes = [uint64]$memory.CommitLimit
        percent_committed_in_use = [uint64]$memory.PercentCommittedBytesInUse
        pool_paged_bytes = [uint64]$memory.PoolPagedBytes
        pool_nonpaged_bytes = [uint64]$memory.PoolNonpagedBytes
    }
}
catch {
    Add-SnapshotError "perf-memory" $_.Exception
}

$systemState = $null
try {
    $system = Get-CimInstance Win32_PerfFormattedData_PerfOS_System -ErrorAction Stop
    $systemState = [ordered]@{
        processes = [uint64]$system.Processes
        threads = [uint64]$system.Threads
        system_up_time_seconds = [uint64]$system.SystemUpTime
    }
}
catch {
    Add-SnapshotError "perf-system" $_.Exception
}

$pageFiles = @()
try {
    $pageFiles = @(Get-CimInstance Win32_PageFileUsage -ErrorAction Stop | ForEach-Object {
        [ordered]@{
            name = $_.Name
            allocated_mb = [uint64]$_.AllocatedBaseSize
            current_usage_mb = [uint64]$_.CurrentUsage
            peak_usage_mb = [uint64]$_.PeakUsage
            temporary = [bool]$_.TempPageFile
        }
    })
}
catch {
    Add-SnapshotError "page-file" $_.Exception
}

$desktopHeapConfig = $null
try {
    $desktopHeapConfig = Get-ItemPropertyValue `
        -LiteralPath "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\SubSystems" `
        -Name "Windows" `
        -ErrorAction Stop
}
catch {
    Add-SnapshotError "desktop-heap-config" $_.Exception
}

$processRows = @()
try {
    $processRows = @(Get-Process -ErrorAction SilentlyContinue | ForEach-Object {
        $process = $_
        $gdi = $null
        $user = $null
        $path = $null
        $handles = $null
        $sessionId = $null
        $workingSet = $null
        $privateBytes = $null
        try { $path = $process.Path } catch { }
        try { $handles = [int64]$process.HandleCount } catch { }
        try { $sessionId = [int]$process.SessionId } catch { }
        try { $workingSet = [math]::Round($process.WorkingSet64 / 1MB, 2) } catch { }
        try { $privateBytes = [math]::Round($process.PrivateMemorySize64 / 1MB, 2) } catch { }
        try {
            if ("OneCAiGuiResources" -as [type]) {
                $handle = $process.Handle
                $gdi = [uint64][OneCAiGuiResources]::GetGuiResources($handle, 0)
                $user = [uint64][OneCAiGuiResources]::GetGuiResources($handle, 1)
            }
        }
        catch { }
        [ordered]@{
            name = $process.ProcessName
            pid = [int]$process.Id
            session_id = $sessionId
            handles = $handles
            gdi_objects = $gdi
            user_objects = $user
            working_set_mb = $workingSet
            private_mb = $privateBytes
            path = $path
        }
    })
}
catch {
    Add-SnapshotError "process-list" $_.Exception
}

$relevantNames = @(
    "chrome", "chromium", "node", "1cv8", "1cv8c", "rphost", "httpd",
    "powershell", "python", "runner.listener", "runner.worker", "conhost",
    "dwm", "csrss", "explorer"
)
$relevant = @($processRows | Where-Object { $relevantNames -contains $_.name })
$topHandles = @($processRows | Where-Object { $null -ne $_.handles } | Sort-Object handles -Descending | Select-Object -First 30)
$topPrivate = @($processRows | Where-Object { $null -ne $_.private_mb } | Sort-Object private_mb -Descending | Select-Object -First 30)
$topUser = @($processRows | Where-Object { $null -ne $_.user_objects } | Sort-Object user_objects -Descending | Select-Object -First 30)
$topGdi = @($processRows | Where-Object { $null -ne $_.gdi_objects } | Sort-Object gdi_objects -Descending | Select-Object -First 30)
$totalHandles = ($processRows | Where-Object { $null -ne $_.handles } | Measure-Object -Property handles -Sum).Sum
$totalUserObjects = ($processRows | Where-Object { $null -ne $_.user_objects } | Measure-Object -Property user_objects -Sum).Sum
$totalGdiObjects = ($processRows | Where-Object { $null -ne $_.gdi_objects } | Measure-Object -Property gdi_objects -Sum).Sum

$currentSessionId = $null
try { $currentSessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId } catch { }

$snapshot = [ordered]@{
    schema_version = 1
    label = $Label
    captured_utc = [DateTime]::UtcNow.ToString("o")
    machine = $env:COMPUTERNAME
    runner_name = $env:RUNNER_NAME
    current_session_id = $currentSessionId
    desktop_heap_config = $desktopHeapConfig
    operating_system = $osState
    memory = $memoryState
    page_files = $pageFiles
    system = $systemState
    aggregate = [ordered]@{
        enumerated_processes = $processRows.Count
        total_handles = $totalHandles
        total_user_objects = $totalUserObjects
        total_gdi_objects = $totalGdiObjects
    }
    relevant_processes = $relevant
    top_by_handles = $topHandles
    top_by_private_memory = $topPrivate
    top_by_user_objects = $topUser
    top_by_gdi_objects = $topGdi
    collection_errors = @($errors)
}

$fullPath = [IO.Path]::GetFullPath($OutputPath)
$parent = Split-Path -Parent $fullPath
New-Item -ItemType Directory -Force -Path $parent | Out-Null
$snapshot | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $fullPath -Encoding UTF8
Write-Host "Windows resource snapshot written: $fullPath"
