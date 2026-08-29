param(
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$ProductCommit,
    [Parameter(Mandatory = $true)][string]$PreparedManifest,
    [Parameter(Mandatory = $true)][string]$EvidenceRoot,
    [Parameter(Mandatory = $true)][int64]$MaxModelTurns,
    [Parameter(Mandatory = $true)][int64]$MaxPaidInputTokens,
    [Parameter(Mandatory = $true)][int64]$MaxPaidOutputTokens,
    [Parameter(Mandatory = $true)][ValidateSet("base-only", "owner-real-effective-v1")]
    [string]$EffectiveProfile,
    [Parameter(Mandatory = $true)][ValidateRange(0, 16)][int]$ExtensionCount,
    [Parameter(Mandatory = $true)][int64]$InputTokenAllowancePerCall,
    [Parameter(Mandatory = $true)][int64]$OutputTokenAllowancePerCall
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ExpectedProfile = "owner-real-cf"
$ExpectedCfPath = [IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')
$RunMarkerName = ".onec-ai-private-cf-run"
$RunMarkerValue = "onec-ai-private-cf-run-v1"
$ReparsePoint = [IO.FileAttributes]::ReparsePoint
$FingerprintHeartbeatSeconds = 30
$CandidateTimeoutSeconds = 6300
$CandidateHeartbeatSeconds = 60
$CandidateLogPollMilliseconds = 100
$MaxCandidateLiveLogBytes = 64 * 1024 * 1024
$MaxRetainedCandidateLogBytes = 4 * 1024 * 1024
$BrokerRequestTimeoutSeconds = 10
$IntegrityTimeoutSeconds = 180
$CleanupTimeoutSeconds = 300
$MaxCandidateReportBytes = 4 * 1024 * 1024
$MaxRunMarkerBytes = 128
$BrokerShutdownTimeoutMilliseconds = 5000

Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;

public sealed class OnecAiProcessJob : IDisposable
{
    private const uint JobObjectExtendedLimitInformation = 9;
    private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    private IntPtr _handle;
    private int _terminated;

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct IO_COUNTERS
    {
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateJobObject(IntPtr jobAttributes, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(
        IntPtr job,
        uint informationClass,
        ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION information,
        uint informationLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateJobObject(IntPtr job, uint exitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr handle);

    public OnecAiProcessJob()
    {
        _handle = CreateJobObject(IntPtr.Zero, null);
        if (_handle == IntPtr.Zero)
        {
            throw new Win32Exception(Marshal.GetLastWin32Error());
        }

        JOBOBJECT_EXTENDED_LIMIT_INFORMATION information =
            new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        information.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        uint length = (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
        if (!SetInformationJobObject(
            _handle,
            JobObjectExtendedLimitInformation,
            ref information,
            length))
        {
            int error = Marshal.GetLastWin32Error();
            CloseHandle(_handle);
            _handle = IntPtr.Zero;
            throw new Win32Exception(error);
        }
    }

    public void Assign(Process process)
    {
        if (process == null)
        {
            throw new ArgumentNullException("process");
        }
        if (_handle == IntPtr.Zero)
        {
            throw new ObjectDisposedException("OnecAiProcessJob");
        }
        if (Thread.VolatileRead(ref _terminated) != 0)
        {
            throw new InvalidOperationException("job is already terminated");
        }
        if (!AssignProcessToJobObject(_handle, process.Handle))
        {
            throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }

    public void Terminate()
    {
        if (_handle == IntPtr.Zero)
        {
            throw new ObjectDisposedException("OnecAiProcessJob");
        }
        if (Interlocked.CompareExchange(ref _terminated, 1, 0) != 0)
        {
            return;
        }
        if (!TerminateJobObject(_handle, 1))
        {
            Interlocked.Exchange(ref _terminated, 0);
            throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }

    public void Dispose()
    {
        IntPtr handle = _handle;
        _handle = IntPtr.Zero;
        if (handle != IntPtr.Zero)
        {
            CloseHandle(handle);
        }
        GC.SuppressFinalize(this);
    }
}

public sealed class OnecAiBoundedOutputQuota
{
    private readonly long _maxBytes;
    private long _totalBytes;
    private int _exceeded;

    public OnecAiBoundedOutputQuota(long maxBytes)
    {
        if (maxBytes <= 0)
        {
            throw new ArgumentOutOfRangeException("maxBytes");
        }
        _maxBytes = maxBytes;
    }

    public bool Exceeded
    {
        get { return Thread.VolatileRead(ref _exceeded) != 0; }
    }

    public long TotalBytes
    {
        get { return Interlocked.Read(ref _totalBytes); }
    }

    public int Claim(int requested)
    {
        if (requested <= 0)
        {
            return 0;
        }
        while (true)
        {
            long current = Interlocked.Read(ref _totalBytes);
            long remaining = _maxBytes - current;
            if (remaining <= 0)
            {
                Interlocked.Exchange(ref _exceeded, 1);
                return 0;
            }
            int allowed = (int)Math.Min((long)requested, remaining);
            if (Interlocked.CompareExchange(ref _totalBytes, current + allowed, current) == current)
            {
                if (allowed < requested)
                {
                    Interlocked.Exchange(ref _exceeded, 1);
                }
                return allowed;
            }
        }
    }
}

public static class OnecAiBoundedStreamCapture
{
    public static Task Start(Stream source, string destinationPath, OnecAiBoundedOutputQuota quota)
    {
        if (source == null)
        {
            throw new ArgumentNullException("source");
        }
        if (String.IsNullOrWhiteSpace(destinationPath))
        {
            throw new ArgumentException("destination path is required", "destinationPath");
        }
        if (quota == null)
        {
            throw new ArgumentNullException("quota");
        }
        return Task.Factory.StartNew(
            delegate
            {
                using (source)
                using (FileStream destination = new FileStream(
                    destinationPath,
                    FileMode.CreateNew,
                    FileAccess.Write,
                    FileShare.Read))
                {
                    byte[] buffer = new byte[65536];
                    while (true)
                    {
                        int read = source.Read(buffer, 0, buffer.Length);
                        if (read <= 0)
                        {
                            break;
                        }
                        int allowed = quota.Claim(read);
                        if (allowed > 0)
                        {
                            destination.Write(buffer, 0, allowed);
                        }
                    }
                }
            },
            CancellationToken.None,
            TaskCreationOptions.LongRunning,
            TaskScheduler.Default);
    }
}
'@

$AllowedCategories = @(
    "product-bug",
    "unsupported-breadth",
    "safety-boundary",
    "needs-human",
    "upstream-tool",
    "benchmark-environment"
)
$AllowedBrokerStopReasons = @(
    "max-model-turns",
    "max-paid-input-tokens",
    "max-paid-output-tokens",
    "request-input-reservation-exceeds-budget",
    "provider-output-limit-exceeds-reservation"
)
$AllowedFailurePhases = @(
    "preconditions",
    "broker-startup",
    "candidate-execution",
    "broker-budget-read",
    "candidate-report-validation",
    "trusted-summary-validation",
    "cleanup-integrity"
)
$FailureDiagnosticCodes = @{
    "Trusted paid-budget broker exited during startup." = "broker-startup-exit"
    "Timed out starting trusted paid-budget broker." = "broker-startup-timeout"
    "Trusted broker returned an invalid loopback endpoint." = "broker-endpoint-invalid"
    "Candidate realistic benchmark did not produce its machine report." = "candidate-report-missing"
    "Candidate report product commit differs from the trusted SHA." = "candidate-product-sha-mismatch"
    "Candidate report source profile differs from trusted private source." = "candidate-source-profile-mismatch"
    "Candidate report CF hash differs from trusted private source." = "candidate-cf-hash-mismatch"
    "Private realistic benchmark must score 5..10 tasks." = "candidate-task-count-invalid"
    "Candidate realistic benchmark terminated unexpectedly." = "candidate-unexpected-exit"
    "Candidate realistic benchmark exceeded trusted wall-time limit." = "candidate-wall-timeout"
    "Candidate realistic benchmark log exceeded trusted byte limit." = "candidate-log-limit"
    "Candidate output capture failed." = "candidate-output-capture-failed"
    "Trusted candidate process-tree termination was not confirmed." = "candidate-tree-termination-unconfirmed"
    "Trusted paid-budget broker budget read failed." = "broker-budget-read-failed"
    "Candidate benchmark exit code disagrees with harness_passed." = "candidate-exit-report-mismatch"
    "Trusted paid-budget broker limits differ from requested limits." = "broker-limit-mismatch"
    "Candidate paid-budget report differs from trusted limits." = "candidate-budget-limit-mismatch"
    "Candidate model dispatch count differs from trusted transport count." = "candidate-dispatch-count-mismatch"
    "Trusted paid-budget broker exceeded a hard limit." = "broker-hard-limit-exceeded"
    "Candidate follow-up task id is unsafe." = "candidate-follow-up-id-invalid"
    "Candidate follow-up category is unsupported." = "candidate-follow-up-category-invalid"
    "Candidate follow-up list exceeds the task bound." = "candidate-follow-up-count-invalid"
}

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

function Assert-RealDirectory {
    param([string]$Path, [string]$Label)
    $full = Get-FullPath $Path $Label
    $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop
    if (-not $item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "$Label must be a real directory."
    }
    return $full
}

function Assert-CleanupDeadline {
    param([DateTime]$DeadlineUtc)
    if ([DateTime]::UtcNow -ge $DeadlineUtc) {
        throw "Run-owned cleanup exceeded trusted wall-time limit."
    }
}

function Get-DeadlineBoundedFileSha256 {
    param(
        [string]$Path,
        [DateTime]$DeadlineUtc
    )
    Assert-CleanupDeadline $DeadlineUtc
    $full = [IO.Path]::GetFullPath($Path)
    $attributes = [IO.File]::GetAttributes($full)
    if (
        ($attributes -band [IO.FileAttributes]::ReparsePoint) -or
        ($attributes -band [IO.FileAttributes]::Directory)
    ) {
        throw "Owner CF changed during candidate execution."
    }
    $stream = [IO.FileStream]::new(
        $full,
        [IO.FileMode]::Open,
        [IO.FileAccess]::Read,
        [IO.FileShare]::Read,
        1048576,
        [IO.FileOptions]::Asynchronous
    )
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $buffer = New-Object byte[] 1048576
        while ($true) {
            Assert-CleanupDeadline $DeadlineUtc
            $remainingMilliseconds = [Math]::Ceiling(
                ($DeadlineUtc - [DateTime]::UtcNow).TotalMilliseconds
            )
            if ($remainingMilliseconds -le 0) {
                Assert-CleanupDeadline $DeadlineUtc
            }
            $waitMilliseconds = if ($remainingMilliseconds -gt [int]::MaxValue) {
                [int]::MaxValue
            }
            else {
                [int][Math]::Max(1, $remainingMilliseconds)
            }
            $readTask = $stream.ReadAsync($buffer, 0, $buffer.Length)
            if (-not $readTask.Wait($waitMilliseconds)) {
                throw "Run-owned cleanup exceeded trusted wall-time limit."
            }
            $read = $readTask.Result
            if ($read -le 0) {
                break
            }
            [void]$sha.TransformBlock($buffer, 0, $read, $buffer, 0)
        }
        Assert-CleanupDeadline $DeadlineUtc
        [void]$sha.TransformFinalBlock([byte[]]@(), 0, 0)
        return ([BitConverter]::ToString($sha.Hash)).Replace("-", "").ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
        $stream.Dispose()
    }
}

function Get-TreeFingerprint {
    param(
        [string]$Root,
        [string]$PhaseLabel = "tree-fingerprint",
        [int64]$MaxEntries = 0,
        [int64]$MaxTotalBytes = 0,
        [DateTime]$DeadlineUtc = [DateTime]::MaxValue
    )
    if ($MaxEntries -lt 0 -or $MaxTotalBytes -lt 0) {
        throw "Private realistic source shape bounds are invalid."
    }
    Assert-CleanupDeadline $DeadlineUtc
    $rootFull = Assert-RealDirectory $Root "private realistic source"
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($rootFull)
    $records = New-Object System.Collections.Generic.List[string]
    $entryCount = [int64]0
    $totalBytes = [int64]0
    $phaseTimer = [Diagnostics.Stopwatch]::StartNew()
    $heartbeat = [Diagnostics.Stopwatch]::StartNew()
    Write-Host "Paid benchmark phase: phase=$PhaseLabel state=started"

    while ($pending.Count -gt 0) {
        Assert-CleanupDeadline $DeadlineUtc
        $directory = $pending.Pop()
        foreach ($entryPath in [IO.Directory]::EnumerateFileSystemEntries($directory)) {
            Assert-CleanupDeadline $DeadlineUtc
            $entryCount++
            if ($MaxEntries -gt 0 -and $entryCount -gt $MaxEntries) {
                throw "Private realistic source exceeded trusted shape bounds."
            }
            $attributes = [IO.File]::GetAttributes($entryPath)
            if ($attributes -band $ReparsePoint) {
                throw "Private realistic source contains a reparse point."
            }
            if ($attributes -band [IO.FileAttributes]::Directory) {
                $pending.Push($entryPath)
            }
            else {
                $length = [int64]([IO.FileInfo]::new($entryPath).Length)
                $relative = $entryPath.Substring($rootFull.Length).TrimStart('\', '/').Replace('\', '/')
                $totalBytes += $length
                if ($MaxTotalBytes -gt 0 -and $totalBytes -gt $MaxTotalBytes) {
                    throw "Private realistic source exceeded trusted shape bounds."
                }
                $records.Add("$relative|$length")
            }
            if ($heartbeat.Elapsed.TotalSeconds -ge $FingerprintHeartbeatSeconds) {
                Write-Host (
                    "Paid benchmark heartbeat: phase={0} elapsed_seconds={1}" -f
                    $PhaseLabel,
                    [int][Math]::Floor($phaseTimer.Elapsed.TotalSeconds)
                )
                $heartbeat.Restart()
            }
        }
    }
    if ($records.Count -lt 1) {
        throw "Private realistic source is empty."
    }

    # Sort compact path+size records directly in .NET.  This preserves a deterministic
    # shape contract without retaining heavyweight PowerShell FileInfo objects.
    Assert-CleanupDeadline $DeadlineUtc
    $records.Sort([StringComparer]::Ordinal)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $newline = [byte[]]@(10)
        for ($index = 0; $index -lt $records.Count; $index++) {
            Assert-CleanupDeadline $DeadlineUtc
            if ($index -gt 0) {
                [void]$sha.TransformBlock($newline, 0, $newline.Length, $newline, 0)
            }
            $recordBytes = [Text.Encoding]::UTF8.GetBytes($records[$index])
            [void]$sha.TransformBlock($recordBytes, 0, $recordBytes.Length, $recordBytes, 0)
        }
        [void]$sha.TransformFinalBlock([byte[]]@(), 0, 0)
        $digest = $sha.Hash
        Write-Host (
            "Paid benchmark phase: phase={0} state=completed elapsed_seconds={1}" -f
            $PhaseLabel,
            [int][Math]::Floor($phaseTimer.Elapsed.TotalSeconds)
        )
    }
    finally {
        $sha.Dispose()
        $heartbeat.Stop()
        $phaseTimer.Stop()
    }
    return [pscustomobject]@{
        sha256 = ([BitConverter]::ToString($digest)).Replace("-", "").ToLowerInvariant()
        file_count = $records.Count
        entry_count = $entryCount
        total_bytes = $totalBytes
    }
}

function Clear-ReadOnlyAttribute {
    param([string]$Path, [IO.FileAttributes]$Attributes)
    if ($Attributes -band [IO.FileAttributes]::ReadOnly) {
        $writable = [IO.FileAttributes]($Attributes -bxor [IO.FileAttributes]::ReadOnly)
        [IO.File]::SetAttributes($Path, $writable)
    }
}

function Remove-TreeWithoutFollowingReparsePoints {
    param(
        [string]$Root,
        [string]$PreserveFile = "",
        [DateTime]$DeadlineUtc = [DateTime]::MaxValue
    )
    Assert-CleanupDeadline $DeadlineUtc
    $rootFull = Assert-RealDirectory $Root "run-owned cleanup root"
    $pending = New-Object System.Collections.Generic.Stack[string]
    $directories = New-Object System.Collections.Generic.List[string]
    $pending.Push($rootFull)

    while ($pending.Count -gt 0) {
        Assert-CleanupDeadline $DeadlineUtc
        $directory = $pending.Pop()
        foreach ($entryPath in [IO.Directory]::EnumerateFileSystemEntries($directory)) {
            Assert-CleanupDeadline $DeadlineUtc
            if (
                -not [string]::IsNullOrEmpty($PreserveFile) -and
                $entryPath.Equals($PreserveFile, [StringComparison]::OrdinalIgnoreCase)
            ) {
                continue
            }
            $attributes = [IO.File]::GetAttributes($entryPath)
            if ($attributes -band $ReparsePoint) {
                throw "Run-owned cleanup tree contains a reparse point."
            }
            if ($attributes -band [IO.FileAttributes]::Directory) {
                $directories.Add($entryPath)
                $pending.Push($entryPath)
            }
            else {
                Clear-ReadOnlyAttribute $entryPath $attributes
                [IO.File]::Delete($entryPath)
            }
        }
    }

    for ($index = $directories.Count - 1; $index -ge 0; $index--) {
        Assert-CleanupDeadline $DeadlineUtc
        $directory = $directories[$index]
        $attributes = [IO.File]::GetAttributes($directory)
        if ($attributes -band $ReparsePoint) {
            throw "Run-owned cleanup tree contains a reparse point."
        }
        Clear-ReadOnlyAttribute $directory $attributes
        [IO.Directory]::Delete($directory, $false)
    }

    Assert-CleanupDeadline $DeadlineUtc
    if (-not [string]::IsNullOrEmpty($PreserveFile)) {
        $preservedAttributes = [IO.File]::GetAttributes($PreserveFile)
        if (
            ($preservedAttributes -band $ReparsePoint) -or
            ($preservedAttributes -band [IO.FileAttributes]::Directory)
        ) {
            throw "Run-owned cleanup preserved file became unsafe."
        }
        Clear-ReadOnlyAttribute $PreserveFile $preservedAttributes
        [IO.File]::Delete($PreserveFile)
    }
    Assert-CleanupDeadline $DeadlineUtc
    [IO.Directory]::Delete($rootFull, $false)
}

function Remove-OwnedPreparedRun {
    param(
        [string]$RunRoot,
        [string]$RunnerTemp,
        [DateTime]$DeadlineUtc = [DateTime]::MaxValue
    )
    Assert-CleanupDeadline $DeadlineUtc
    if (-not (Test-Path -LiteralPath $RunRoot)) {
        return
    }
    $run = Assert-ContainedPath $RunRoot $RunnerTemp "private CF prepared run"
    $item = Get-Item -LiteralPath $run -Force -ErrorAction Stop
    if (-not $item.PSIsContainer -or ($item.Attributes -band $ReparsePoint)) {
        throw "Private CF prepared run is unsafe."
    }
    $marker = Join-Path $run $RunMarkerName
    $markerItem = Get-Item -LiteralPath $marker -Force -ErrorAction Stop
    if (
        $markerItem.PSIsContainer -or
        ($markerItem.Attributes -band $ReparsePoint) -or
        [int64]$markerItem.Length -gt $MaxRunMarkerBytes
    ) {
        throw "Private CF prepared run ownership marker is invalid."
    }
    Assert-CleanupDeadline $DeadlineUtc
    if (([IO.File]::ReadAllText($marker).Trim()) -ne $RunMarkerValue) {
        throw "Private CF prepared run ownership marker is invalid."
    }
    Assert-CleanupDeadline $DeadlineUtc
    Remove-TreeWithoutFollowingReparsePoints `
        -Root $run `
        -PreserveFile $marker `
        -DeadlineUtc $DeadlineUtc
}

function Remove-RunOwnedLocalState {
    param(
        [string]$Path,
        [string]$RunnerTemp,
        [DateTime]$DeadlineUtc = [DateTime]::MaxValue
    )
    Assert-CleanupDeadline $DeadlineUtc
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    $full = Assert-ContainedPath $Path $RunnerTemp "private realistic local state"
    $attributes = [IO.File]::GetAttributes($full)
    if ($attributes -band $ReparsePoint) {
        throw "Refusing to clean reparse-point private realistic state."
    }
    if ($attributes -band [IO.FileAttributes]::Directory) {
        Remove-TreeWithoutFollowingReparsePoints -Root $full -DeadlineUtc $DeadlineUtc
        return
    }
    Assert-CleanupDeadline $DeadlineUtc
    Clear-ReadOnlyAttribute $full $attributes
    [IO.File]::Delete($full)
}

function Get-RunOwnedFileLength {
    param([string]$Path, [string]$RunnerTemp, [string]$Label)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return [int64]0
    }
    $full = Assert-ContainedPath $Path $RunnerTemp $Label
    $attributes = [IO.File]::GetAttributes($full)
    if (
        ($attributes -band $ReparsePoint) -or
        ($attributes -band [IO.FileAttributes]::Directory)
    ) {
        throw "$Label is unsafe."
    }
    return [int64]([IO.FileInfo]::new($full).Length)
}

function ConvertTo-NativeArgument {
    param([string]$Value)
    if ($Value.Contains('"')) {
        throw "Trusted candidate argument contains an unsupported quote."
    }
    if ($Value -match '\s') {
        return '"' + $Value + '"'
    }
    return $Value
}

function Stop-OwnedProcessTree {
    param(
        [Diagnostics.Process]$Process,
        [OnecAiProcessJob]$Job
    )
    if ($null -ne $Job) {
        try {
            $Job.Terminate()
            return
        }
        catch {
            # Fall through to taskkill while the root process is still alive.
        }
    }

    $Process.Refresh()
    if ($Process.HasExited) {
        throw "Trusted candidate process-tree termination was not confirmed."
    }
    $taskkill = Join-Path $env:SystemRoot "System32\taskkill.exe"
    if (-not (Test-Path -LiteralPath $taskkill -PathType Leaf)) {
        throw "Trusted process-tree terminator is unavailable."
    }
    $killer = Start-Process `
        -FilePath $taskkill `
        -ArgumentList @("/PID", [string]$Process.Id, "/T", "/F") `
        -PassThru `
        -NoNewWindow
    $treeKillFailed = $false
    try {
        if (-not $killer.WaitForExit(5000)) {
            $treeKillFailed = $true
            $killer.Kill()
            [void]$killer.WaitForExit(5000)
        }
        elseif ($killer.ExitCode -ne 0) {
            $treeKillFailed = $true
        }
        $Process.Refresh()
        if (-not $Process.HasExited) {
            $Process.Kill()
            if (-not $Process.WaitForExit(5000)) {
                throw "Trusted candidate process did not terminate."
            }
        }
        if ($treeKillFailed) {
            throw "Trusted candidate process-tree termination was not confirmed."
        }
    }
    finally {
        $killer.Dispose()
    }
}

function Test-CandidateCaptureFailure {
    param([Threading.Tasks.Task[]]$Tasks)
    if ($null -eq $Tasks -or $Tasks.Count -eq 0) {
        return $false
    }
    foreach ($task in $Tasks) {
        if ($null -ne $task -and ($task.IsFaulted -or $task.IsCanceled)) {
            return $true
        }
    }
    return $false
}

function Complete-CandidateCaptures {
    param([Threading.Tasks.Task[]]$Tasks)
    if ($null -eq $Tasks -or $Tasks.Count -eq 0) {
        return
    }
    try {
        if (-not [Threading.Tasks.Task]::WaitAll($Tasks, 10000)) {
            throw "Candidate output capture failed."
        }
    }
    catch {
        throw "Candidate output capture failed."
    }
}

function Copy-FileTail {
    param(
        [string]$Source,
        [IO.Stream]$Destination,
        [int64]$MaxBytes
    )
    if ($MaxBytes -le 0 -or -not (Test-Path -LiteralPath $Source -PathType Leaf)) {
        return
    }
    $sourceStream = [IO.File]::Open(
        $Source,
        [IO.FileMode]::Open,
        [IO.FileAccess]::Read,
        [IO.FileShare]::ReadWrite
    )
    try {
        $bytesToCopy = [Math]::Min([int64]$sourceStream.Length, $MaxBytes)
        if ($sourceStream.Length -gt $bytesToCopy) {
            [void]$sourceStream.Seek(-$bytesToCopy, [IO.SeekOrigin]::End)
        }
        $buffer = New-Object byte[] 65536
        $remaining = $bytesToCopy
        while ($remaining -gt 0) {
            $requested = [int][Math]::Min([int64]$buffer.Length, $remaining)
            $read = $sourceStream.Read($buffer, 0, $requested)
            if ($read -le 0) {
                break
            }
            $Destination.Write($buffer, 0, $read)
            $remaining -= $read
        }
    }
    finally {
        $sourceStream.Dispose()
    }
}

function Write-BoundedCandidateLog {
    param(
        [string]$StdoutPath,
        [string]$StderrPath,
        [string]$Destination,
        [string]$RunnerTemp,
        [int64]$MaxBytes
    )
    if ($MaxBytes -lt 1024) {
        throw "Trusted retained candidate log budget is too small."
    }
    [void](Get-RunOwnedFileLength $StdoutPath $RunnerTemp "private realistic candidate stdout")
    [void](Get-RunOwnedFileLength $StderrPath $RunnerTemp "private realistic candidate stderr")
    $stream = [IO.File]::Open(
        $Destination,
        [IO.FileMode]::CreateNew,
        [IO.FileAccess]::Write,
        [IO.FileShare]::None
    )
    try {
        $perStream = [int64](($MaxBytes - 256) / 2)
        foreach ($entry in @(
            @("stdout", $StdoutPath),
            @("stderr", $StderrPath)
        )) {
            $header = [Text.Encoding]::UTF8.GetBytes(
                ("--- {0} tail (bounded) ---`n" -f [string]$entry[0])
            )
            $stream.Write($header, 0, $header.Length)
            Copy-FileTail -Source ([string]$entry[1]) -Destination $stream -MaxBytes $perStream
            $newline = [byte[]]@(10)
            $stream.Write($newline, 0, 1)
        }
    }
    finally {
        $stream.Dispose()
    }
}

function Get-SanitizedFailureCode {
    param($Failure)
    $message = ""
    if ($null -ne $Failure -and $null -ne $Failure.Exception) {
        $message = [string]$Failure.Exception.Message
    }
    if ($message -eq "Candidate realistic benchmark report exceeded trusted byte limit.") {
        return "candidate-report-limit"
    }
    if ($FailureDiagnosticCodes.ContainsKey($message)) {
        return [string]$FailureDiagnosticCodes[$message]
    }
    return "trusted-validation-failure"
}

function Get-SanitizedBrokerUsage {
    param($ProxyState)
    if ($null -eq $ProxyState) {
        return [ordered]@{ available = $false }
    }
    try {
        $calls = [int64]$ProxyState.dispatched_calls
        $prevented = [int64]$ProxyState.prevented_calls
        $inputTokens = [int64]$ProxyState.charged.input_tokens
        $outputTokens = [int64]$ProxyState.charged.output_tokens
        $stopReason = [string]$ProxyState.stop_reason
        if (
            $calls -lt 0 -or
            $prevented -lt 0 -or
            $inputTokens -lt 0 -or
            $outputTokens -lt 0
        ) {
            return [ordered]@{ available = $false }
        }
        if ($stopReason -notin $AllowedBrokerStopReasons) {
            $stopReason = if ([string]::IsNullOrWhiteSpace($stopReason)) { "none" } else { "other" }
        }
        return [ordered]@{
            available = $true
            dispatched_calls = $calls
            prevented_calls = $prevented
            charged_input_tokens = $inputTokens
            charged_output_tokens = $outputTokens
            stop_reason = $stopReason
        }
    }
    catch {
        return [ordered]@{ available = $false }
    }
}

function Write-SanitizedFailureDiagnostic {
    param([string]$Code, [string]$Phase, $BrokerUsage)
    if ($Phase -notin $AllowedFailurePhases) {
        throw "Paid benchmark failure phase is outside the trusted allowlist."
    }
    Write-Host "Paid benchmark diagnostic: code=$Code phase=$Phase"
    if (-not [bool]$BrokerUsage.available) {
        Write-Host "Paid benchmark broker usage: unavailable"
        return
    }
    Write-Host (
        "Paid benchmark broker usage: calls={0} prevented={1} charged_input={2} charged_output={3} stop_reason={4}" -f
        [int64]$BrokerUsage.dispatched_calls,
        [int64]$BrokerUsage.prevented_calls,
        [int64]$BrokerUsage.charged_input_tokens,
        [int64]$BrokerUsage.charged_output_tokens,
        [string]$BrokerUsage.stop_reason
    )
}

function Write-SanitizedFailureSummary {
    param(
        [string]$Code,
        [string]$Phase,
        [bool]$CandidateStarted,
        [bool]$CandidateCompleted,
        [int]$CandidateExitCode,
        [bool]$BrokerReady,
        $BrokerUsage,
        [bool]$CleanupIntegrityPassed
    )
    if ($Phase -notin $AllowedFailurePhases) {
        throw "Paid benchmark failure phase is outside the trusted allowlist."
    }
    $safeExitCode = $null
    if ($CandidateCompleted) {
        $safeExitCode = [int]$CandidateExitCode
    }
    $paidCalls = $null
    $paidInput = $null
    $paidOutput = $null
    if ([bool]$BrokerUsage.available) {
        $paidCalls = [int64]$BrokerUsage.dispatched_calls
        $paidInput = [int64]$BrokerUsage.charged_input_tokens
        $paidOutput = [int64]$BrokerUsage.charged_output_tokens
    }
    $summary = [ordered]@{
        schema_version = 1
        product_commit = $safeProductCommit
        source = [ordered]@{
            profile = $ExpectedProfile
            effective_profile = $EffectiveProfile
            extension_count = $ExtensionCount
            cf_sha256 = $cfHash
        }
        aggregate = [ordered]@{
            tasks_run = 0
            verified_passes = 0
            verified_pass_rate = 0.0
            multi_attempt_successes = 0
            performance_cliffs = 0
        }
        harness_passed = $false
        follow_up_candidates = @()
        paid_budget = [ordered]@{
            dispatched_calls = $paidCalls
            charged_input_tokens = $paidInput
            charged_output_tokens = $paidOutput
        }
        failure = [ordered]@{
            code = $Code
            phase = $Phase
            candidate_started = $CandidateStarted
            candidate_completed = $CandidateCompleted
            candidate_exit_code = $safeExitCode
            broker_ready = $BrokerReady
            broker_usage = $BrokerUsage
            cleanup_integrity_passed = $CleanupIntegrityPassed
        }
    }
    $summary | ConvertTo-Json -Depth 8 |
        Set-Content -LiteralPath (Join-Path $evidence "trusted-realistic-summary.json") -Encoding UTF8
}

$evidence = Assert-RealDirectory $EvidenceRoot "trusted evidence root"
$safeProductCommit = $null
if ($ProductCommit -match '^[0-9a-f]{40}$') {
    $safeProductCommit = $ProductCommit
}
$cfHash = $null
$preconditionFailure = $null
try {
if ($null -eq $safeProductCommit) {
    throw "ProductCommit must be one full lowercase 40-hex SHA."
}
if (($EffectiveProfile -eq "base-only") -ne ($ExtensionCount -eq 0)) {
    throw "Trusted effective profile/count disagree."
}
if (
    $MaxModelTurns -le 0 -or
    $MaxPaidInputTokens -le 0 -or
    $MaxPaidOutputTokens -le 0 -or
    $InputTokenAllowancePerCall -le 0 -or
    $OutputTokenAllowancePerCall -le 0 -or
    $InputTokenAllowancePerCall -gt $MaxPaidInputTokens -or
    $OutputTokenAllowancePerCall -gt $MaxPaidOutputTokens
) {
    throw "Paid benchmark limits are invalid."
}

$candidate = Assert-RealDirectory $CandidateRoot "candidate checkout"
$config = Get-FullPath $ConfigPath "runtime config"
if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
    throw "Runner-local runtime config is unavailable."
}
$evidence = Assert-RealDirectory $EvidenceRoot "trusted evidence root"
$manifestPath = Get-FullPath $PreparedManifest "prepared private CF manifest"
$manifestItem = Get-Item -LiteralPath $manifestPath -Force -ErrorAction Stop
if ($manifestItem.PSIsContainer -or ($manifestItem.Attributes -band $ReparsePoint)) {
    throw "Prepared private CF manifest must be a real file."
}
$prepared = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ([string]$prepared.profile -ne $ExpectedProfile) {
    throw "Prepared private CF profile is not trusted."
}
$preparedCfHash = ([string]$prepared.cf_sha256).ToLowerInvariant()
if ($preparedCfHash -notmatch '^[0-9a-f]{64}$') {
    throw "Prepared private CF hash is malformed."
}
$cfHash = $preparedCfHash
$runnerTemp = Assert-RealDirectory $env:RUNNER_TEMP "RUNNER_TEMP"
$runRoot = Assert-ContainedPath ([string]$prepared.run_root) $runnerTemp "prepared run root"
$sourceRoot = Assert-ContainedPath ([string]$prepared.source_root) $runRoot "prepared source root"
$infobasePath = Assert-ContainedPath ([string]$prepared.infobase_path) $runRoot "prepared infobase"
[void](Assert-RealDirectory $sourceRoot "prepared source root")
[void](Assert-RealDirectory $infobasePath "prepared infobase")
if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot "Configuration.xml") -PathType Leaf)) {
    throw "Prepared source is not a hierarchical 1C configuration dump."
}
$cfItemBefore = Get-Item -LiteralPath $ExpectedCfPath -Force -ErrorAction Stop
if ($cfItemBefore.PSIsContainer -or ($cfItemBefore.Attributes -band $ReparsePoint)) {
    throw "Owner CF must be a real file."
}
$cfLengthBefore = [int64]$cfItemBefore.Length
$currentCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($currentCfHash -ne $cfHash) {
    throw "Owner CF changed after trusted preparation."
}
$sourceBefore = Get-TreeFingerprint $sourceRoot "source-fingerprint-before"

$output = Join-Path $runnerTemp ("private-realistic-paid-{0}-{1}" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$localLog = Join-Path $runnerTemp ("private-realistic-local-{0}-{1}.log" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$localStdout = Join-Path $runnerTemp ("private-realistic-stdout-{0}-{1}.log" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$localStderr = Join-Path $runnerTemp ("private-realistic-stderr-{0}-{1}.log" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$readyFile = Join-Path $runnerTemp ("private-realistic-broker-{0}-{1}.json" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
$candidateGate = Join-Path $runnerTemp ("private-realistic-candidate-gate-{0}-{1}.ready" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT)
foreach ($path in @($output, $localLog, $localStdout, $localStderr, $readyFile, $candidateGate)) {
    if (Test-Path -LiteralPath $path) {
        throw "Refusing to reuse private realistic run state."
    }
}
}
catch {
    $preconditionFailure = $_
}

if ($null -ne $preconditionFailure) {
    $code = Get-SanitizedFailureCode $preconditionFailure
    $brokerUsage = Get-SanitizedBrokerUsage $null
    Write-SanitizedFailureDiagnostic $code "preconditions" $brokerUsage
    try {
        Write-SanitizedFailureSummary `
            -Code $code `
            -Phase "preconditions" `
            -CandidateStarted $false `
            -CandidateCompleted $false `
            -CandidateExitCode -1 `
            -BrokerReady $false `
            -BrokerUsage $brokerUsage `
            -CleanupIntegrityPassed $false
    }
    catch {
        throw "Private realistic paid benchmark sanitized failure evidence persistence failed."
    }
    throw "Private realistic paid benchmark failed trusted validation."
}

$broker = $null
$brokerStartedTicks = [int64]0
$brokerToken = [Guid]::NewGuid().ToString("N")
$brokerUrl = ""
$proxyState = $null
$benchmarkExit = -1
$failure = $null
$failurePhase = "preconditions"
$cleanupFailure = $null
$phase = "broker-startup"
$brokerReady = $false
$candidateStarted = $false
$candidateCompleted = $false

try {
    $env:PAID_PROXY_TOKEN = $brokerToken
    $env:PAID_PROXY_READY_FILE = $readyFile
    $env:PAID_PROXY_MAX_MODEL_TURNS = [string]$MaxModelTurns
    $env:PAID_PROXY_MAX_INPUT_TOKENS = [string]$MaxPaidInputTokens
    $env:PAID_PROXY_MAX_OUTPUT_TOKENS = [string]$MaxPaidOutputTokens
    $env:PAID_PROXY_INPUT_PER_CALL = [string]$InputTokenAllowancePerCall
    $env:PAID_PROXY_OUTPUT_PER_CALL = [string]$OutputTokenAllowancePerCall
    $env:PAID_PROXY_MAX_LIFETIME_SECONDS = "7200"
    $brokerScript = Join-Path $PSScriptRoot "paid_model_budget_proxy.py"
    $broker = Start-Process -FilePath "python" -ArgumentList @($brokerScript) -PassThru
    $brokerStartedTicks = $broker.StartTime.ToUniversalTime().Ticks

    # Real provider keys are only inherited by the trusted broker process.
    $env:PAID_PROXY_OPENAI_API_KEY = $null
    $env:PAID_PROXY_DEEPSEEK_API_KEY = $null

    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    while (-not (Test-Path -LiteralPath $readyFile -PathType Leaf)) {
        $broker.Refresh()
        if ($broker.HasExited) {
            throw "Trusted paid-budget broker exited during startup."
        }
        if ([DateTime]::UtcNow -ge $deadline) {
            throw "Timed out starting trusted paid-budget broker."
        }
        Start-Sleep -Milliseconds 200
    }
    $ready = Get-Content -LiteralPath $readyFile -Raw | ConvertFrom-Json
    $brokerUrl = [string]$ready.base_url
    if ($brokerUrl -notmatch '^http://127\.0\.0\.1:[0-9]+$') {
        throw "Trusted broker returned an invalid loopback endpoint."
    }
    $brokerReady = $true

    $env:OPENAI_API_KEY = $brokerToken
    $env:DEEPSEEK_API_KEY = $brokerToken
    $env:OPENAI_PROXY_URL = $null
    $env:NO_PROXY = "127.0.0.1,localhost"
    $env:no_proxy = "127.0.0.1,localhost"
    $env:ONEC_PAID_MODEL_BROKER_URL = $brokerUrl
    $env:ONEC_REALISTIC_TRUSTED_PRODUCT_SHA = $ProductCommit
    $env:ONEC_REALISTIC_SOURCE_PROFILE = $ExpectedProfile
    $env:ONEC_REALISTIC_CF_SHA256 = $cfHash

    $phase = "candidate-execution"
    $candidateProcess = $null
    $candidateJob = $null
    $candidateJobAssigned = $false
    $candidateError = $null
    $captureQuota = $null
    $captureTasks = [Threading.Tasks.Task[]]@()
    try {
        try {
            $candidateJob = [OnecAiProcessJob]::new()
        }
        catch {
            throw "Trusted candidate job ownership could not be established."
        }
        $candidateBootstrap = "import os,runpy,site,sys,time;gate=os.environ['ONEC_CANDIDATE_JOB_GATE'];deadline=time.monotonic()+30;exec('while not os.path.isfile(gate):\n if time.monotonic()>=deadline: raise TimeoutError()\n time.sleep(0.01)');site.main();sys.path.insert(0,os.getcwd());sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')"
        $candidateArgs = @(
            "-I",
            "-S",
            "-c", (ConvertTo-NativeArgument $candidateBootstrap),
            (ConvertTo-NativeArgument ".\scripts\run-realistic-benchmark.py"),
            "--config", (ConvertTo-NativeArgument $config),
            "--source-checkout", (ConvertTo-NativeArgument $sourceRoot),
            "--output", (ConvertTo-NativeArgument $output),
            "--product-commit", (ConvertTo-NativeArgument $ProductCommit),
            "--max-model-turns", [string]$MaxModelTurns,
            "--max-paid-input-tokens", [string]$MaxPaidInputTokens,
            "--max-paid-output-tokens", [string]$MaxPaidOutputTokens,
            "--input-token-allowance-per-call", [string]$InputTokenAllowancePerCall,
            "--output-token-allowance-per-call", [string]$OutputTokenAllowancePerCall,
            "--confirm-paid-live-run"
        )
        $trustedStdout = Assert-ContainedPath `
            $localStdout $runnerTemp "private realistic candidate stdout"
        $trustedStderr = Assert-ContainedPath `
            $localStderr $runnerTemp "private realistic candidate stderr"
        $candidateStartInfo = [Diagnostics.ProcessStartInfo]::new()
        $candidateStartInfo.FileName = "python"
        $candidateStartInfo.Arguments = ($candidateArgs -join " ")
        $candidateStartInfo.WorkingDirectory = $candidate
        $candidateStartInfo.UseShellExecute = $false
        $candidateStartInfo.RedirectStandardOutput = $true
        $candidateStartInfo.RedirectStandardError = $true
        $candidateStartInfo.CreateNoWindow = $true
        $candidateProcess = [Diagnostics.Process]::new()
        $candidateProcess.StartInfo = $candidateStartInfo
        $previousCandidateJobGate = $env:ONEC_CANDIDATE_JOB_GATE
        $env:ONEC_CANDIDATE_JOB_GATE = $candidateGate
        try {
            if (-not $candidateProcess.Start()) {
                throw "Candidate realistic benchmark terminated unexpectedly."
            }
            $candidateStarted = $true
        }
        finally {
            $env:ONEC_CANDIDATE_JOB_GATE = $previousCandidateJobGate
        }
        try {
            $candidateHandle = $candidateProcess.Handle
        }
        catch {
            throw "Candidate realistic benchmark could not cache its native process handle."
        }
        if ($candidateHandle -eq [IntPtr]::Zero) {
            throw "Candidate realistic benchmark returned an invalid native process handle."
        }
        try {
            $candidateJob.Assign($candidateProcess)
            $candidateJobAssigned = $true
        }
        catch {
            throw "Trusted candidate job ownership could not be established."
        }
        $gateStream = [IO.File]::Open(
            $candidateGate,
            [IO.FileMode]::CreateNew,
            [IO.FileAccess]::Write,
            [IO.FileShare]::Read
        )
        try {
            $gateBytes = [Text.Encoding]::ASCII.GetBytes("assigned")
            $gateStream.Write($gateBytes, 0, $gateBytes.Length)
        }
        finally {
            $gateStream.Dispose()
        }
        $captureQuota = [OnecAiBoundedOutputQuota]::new([int64]$MaxCandidateLiveLogBytes)
        $stdoutCapture = [OnecAiBoundedStreamCapture]::Start(
            $candidateProcess.StandardOutput.BaseStream,
            $trustedStdout,
            $captureQuota
        )
        $stderrCapture = [OnecAiBoundedStreamCapture]::Start(
            $candidateProcess.StandardError.BaseStream,
            $trustedStderr,
            $captureQuota
        )
        $captureTasks = [Threading.Tasks.Task[]]@($stdoutCapture, $stderrCapture)

        $candidateDeadline = [DateTime]::UtcNow.AddSeconds($CandidateTimeoutSeconds)
        $candidateStartedAt = [DateTime]::UtcNow
        $nextHeartbeat = $candidateStartedAt.AddSeconds($CandidateHeartbeatSeconds)
        Write-Host "Paid benchmark heartbeat: phase=candidate-execution elapsed_seconds=0"

        while (-not $candidateProcess.WaitForExit($CandidateLogPollMilliseconds)) {
            $now = [DateTime]::UtcNow
            if (Test-CandidateCaptureFailure $captureTasks) {
                Stop-OwnedProcessTree -Process $candidateProcess -Job $candidateJob
                throw "Candidate output capture failed."
            }
            if ($captureQuota.Exceeded) {
                Stop-OwnedProcessTree -Process $candidateProcess -Job $candidateJob
                throw "Candidate realistic benchmark log exceeded trusted byte limit."
            }
            if ($now -ge $candidateDeadline) {
                Stop-OwnedProcessTree -Process $candidateProcess -Job $candidateJob
                throw "Candidate realistic benchmark exceeded trusted wall-time limit."
            }
            if ($now -ge $nextHeartbeat) {
                $elapsed = [int][Math]::Floor(($now - $candidateStartedAt).TotalSeconds)
                Write-Host (
                    "Paid benchmark heartbeat: phase=candidate-execution elapsed_seconds={0}" -f
                    $elapsed
                )
                $nextHeartbeat = $now.AddSeconds($CandidateHeartbeatSeconds)
            }
        }
        $candidateProcess.WaitForExit()
        $benchmarkExit = $candidateProcess.ExitCode
        $candidateCompleted = $true
        try {
            $candidateJob.Terminate()
        }
        catch {
            throw "Trusted candidate process-tree termination was not confirmed."
        }
        Complete-CandidateCaptures $captureTasks
        $captureTasks = [Threading.Tasks.Task[]]@()
        if ($captureQuota.Exceeded) {
            throw "Candidate realistic benchmark log exceeded trusted byte limit."
        }
        $stdoutBytes = Get-RunOwnedFileLength `
            $localStdout $runnerTemp "private realistic candidate stdout"
        $stderrBytes = Get-RunOwnedFileLength `
            $localStderr $runnerTemp "private realistic candidate stderr"
        if (($stdoutBytes + $stderrBytes) -gt $MaxCandidateLiveLogBytes) {
            throw "Candidate realistic benchmark log exceeded trusted byte limit."
        }
    }
    catch {
        $candidateError = $_
    }
    finally {
        if ($null -ne $candidateProcess) {
            try {
                if ($candidateJobAssigned) {
                    Stop-OwnedProcessTree -Process $candidateProcess -Job $candidateJob
                }
                else {
                    $candidateProcess.Refresh()
                    if (-not $candidateProcess.HasExited) {
                        Stop-OwnedProcessTree -Process $candidateProcess -Job $null
                    }
                }
            }
            catch {
                if ($candidateStarted -or $null -eq $candidateError) {
                    $candidateError = $_
                }
            }
            try {
                Complete-CandidateCaptures $captureTasks
                $captureTasks = [Threading.Tasks.Task[]]@()
            }
            catch {
                if ($null -eq $candidateError) {
                    $candidateError = $_
                }
            }
            $candidateProcess.Dispose()
        }
        if ($null -ne $candidateJob) {
            $candidateJob.Dispose()
        }

        try {
            Write-BoundedCandidateLog `
                -StdoutPath $localStdout `
                -StderrPath $localStderr `
                -Destination $localLog `
                -RunnerTemp $runnerTemp `
                -MaxBytes $MaxRetainedCandidateLogBytes
            $trustedLocalLog = Assert-ContainedPath `
                $localLog $runnerTemp "private realistic candidate log"
            $logItem = Get-Item -LiteralPath $trustedLocalLog -Force -ErrorAction Stop
            if ($logItem.PSIsContainer -or ($logItem.Attributes -band $ReparsePoint)) {
                throw "Candidate local log is unsafe."
            }
            if ([int64]$logItem.Length -gt $MaxRetainedCandidateLogBytes) {
                throw "Candidate retained log exceeds trusted byte limit."
            }
            $retainedLog = Assert-ContainedPath `
                (Join-Path $evidence "candidate-raw.log") `
                $evidence `
                "private realistic retained candidate log"
            if (Test-Path -LiteralPath $retainedLog) {
                throw "Refusing to overwrite retained private candidate log."
            }
            Copy-Item -LiteralPath $trustedLocalLog -Destination $retainedLog -ErrorAction Stop
        }
        catch {
            if ($null -eq $candidateError) {
                $candidateError = $_
            }
        }

        $env:OPENAI_API_KEY = $null
        $env:DEEPSEEK_API_KEY = $null
        $env:ONEC_PAID_MODEL_BROKER_URL = $null
        $env:ONEC_REALISTIC_TRUSTED_PRODUCT_SHA = $null
        $env:ONEC_REALISTIC_SOURCE_PROFILE = $null
        $env:ONEC_REALISTIC_CF_SHA256 = $null
    }
    if ($null -ne $candidateError) {
        throw $candidateError.Exception
    }

    $phase = "broker-budget-read"
    try {
        $proxyState = Invoke-RestMethod `
            -Uri "$brokerUrl/__budget" `
            -Method Get `
            -Headers @{ Authorization = "Bearer $brokerToken" } `
            -TimeoutSec $BrokerRequestTimeoutSeconds
    }
    catch {
        throw "Trusted paid-budget broker budget read failed."
    }

    $phase = "candidate-report-validation"
    $reportPath = Join-Path $output "realistic-benchmark.json"
    if (-not (Test-Path -LiteralPath $reportPath -PathType Leaf)) {
        throw "Candidate realistic benchmark did not produce its machine report."
    }
    $outputRoot = Assert-RealDirectory $output "candidate realistic output"
    $reportBytes = Get-RunOwnedFileLength `
        $reportPath $outputRoot "candidate realistic machine report"
    if ($reportBytes -gt $MaxCandidateReportBytes) {
        throw "Candidate realistic benchmark report exceeded trusted byte limit."
    }
    $report = Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json
    if ([string]$report.product_commit -ne $ProductCommit) {
        throw "Candidate report product commit differs from the trusted SHA."
    }
    if ([string]$report.source.profile -ne $ExpectedProfile) {
        throw "Candidate report source profile differs from trusted private source."
    }
    if (([string]$report.source.cf_sha256).ToLowerInvariant() -ne $cfHash) {
        throw "Candidate report CF hash differs from trusted private source."
    }
    $tasksRun = [int]$report.aggregate.tasks_run
    if ($tasksRun -lt 5 -or $tasksRun -gt 10) {
        throw "Private realistic benchmark must score 5..10 tasks."
    }
    $harnessPassed = [bool]$report.harness_passed
    if ($benchmarkExit -notin @(0, 1)) {
        throw "Candidate realistic benchmark terminated unexpectedly."
    }
    if (($benchmarkExit -eq 0) -ne $harnessPassed) {
        throw "Candidate benchmark exit code disagrees with harness_passed."
    }

    $expected = @{
        max_model_turns = $MaxModelTurns
        max_input_tokens = $MaxPaidInputTokens
        max_output_tokens = $MaxPaidOutputTokens
        input_token_allowance_per_call = $InputTokenAllowancePerCall
        output_token_allowance_per_call = $OutputTokenAllowancePerCall
    }
    foreach ($name in $expected.Keys) {
        if ([int64]$proxyState.limits.$name -ne [int64]$expected[$name]) {
            throw "Trusted paid-budget broker limits differ from requested limits."
        }
        if ([int64]$report.controls.paid_budget.limits.$name -ne [int64]$expected[$name]) {
            throw "Candidate paid-budget report differs from trusted limits."
        }
    }
    if ([int64]$proxyState.dispatched_calls -ne [int64]$report.controls.paid_budget.dispatched_calls) {
        throw "Candidate model dispatch count differs from trusted transport count."
    }
    if (
        [int64]$proxyState.dispatched_calls -gt $MaxModelTurns -or
        [int64]$proxyState.charged.input_tokens -gt $MaxPaidInputTokens -or
        [int64]$proxyState.charged.output_tokens -gt $MaxPaidOutputTokens
    ) {
        throw "Trusted paid-budget broker exceeded a hard limit."
    }

    $safeCandidates = @()
    foreach ($candidateItem in @($report.follow_up_candidates)) {
        $taskId = [string]$candidateItem.task_id
        $category = [string]$candidateItem.category
        if ($taskId -notmatch '^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$') {
            throw "Candidate follow-up task id is unsafe."
        }
        if ($category -notin $AllowedCategories) {
            throw "Candidate follow-up category is unsupported."
        }
        $safeCandidates += [ordered]@{
            task_id = $taskId
            category = $category
        }
    }
    if ($safeCandidates.Count -gt 10) {
        throw "Candidate follow-up list exceeds the task bound."
    }

    $phase = "trusted-summary-validation"
    $summary = [ordered]@{
        schema_version = 1
        product_commit = $ProductCommit
        source = [ordered]@{
            profile = $ExpectedProfile
            effective_profile = $EffectiveProfile
            extension_count = $ExtensionCount
            cf_sha256 = $cfHash
        }
        aggregate = [ordered]@{
            tasks_run = $tasksRun
            verified_passes = [int]$report.aggregate.verified_passes
            verified_pass_rate = [double]$report.aggregate.verified_pass_rate
            multi_attempt_successes = [int]$report.aggregate.multi_attempt_successes
            performance_cliffs = [int]$report.aggregate.performance_cliffs
        }
        harness_passed = $harnessPassed
        follow_up_candidates = $safeCandidates
        paid_budget = [ordered]@{
            dispatched_calls = [int64]$proxyState.dispatched_calls
            charged_input_tokens = [int64]$proxyState.charged.input_tokens
            charged_output_tokens = [int64]$proxyState.charged.output_tokens
        }
    }
    $summary | ConvertTo-Json -Depth 8 |
        Set-Content -LiteralPath (Join-Path $evidence "trusted-realistic-summary.json") -Encoding UTF8
}
catch {
    $failure = $_
    $failurePhase = $phase
}
finally {
    $integrityDeadlineUtc = [DateTime]::UtcNow.AddSeconds($IntegrityTimeoutSeconds)
    if ($null -ne $broker) {
        try {
            $process = Get-Process -Id $broker.Id -ErrorAction SilentlyContinue
            if (
                $null -ne $process -and
                $process.StartTime.ToUniversalTime().Ticks -eq $brokerStartedTicks
            ) {
                Assert-CleanupDeadline $integrityDeadlineUtc
                Stop-Process -Id $process.Id -Force
                if (-not $process.WaitForExit($BrokerShutdownTimeoutMilliseconds)) {
                    throw "Trusted paid-budget broker did not terminate during cleanup."
                }
                Assert-CleanupDeadline $integrityDeadlineUtc
            }
        }
        catch {
            if ($null -eq $cleanupFailure) { $cleanupFailure = $_ }
        }
        $broker.Dispose()
    }
    try {
        if (-not (Test-Path -LiteralPath $sourceRoot -PathType Container)) {
            throw "Candidate changed the trusted prepared source."
        }
        $sourceAfter = Get-TreeFingerprint `
            -Root $sourceRoot `
            -PhaseLabel "source-fingerprint-after" `
            -MaxEntries ([int64]$sourceBefore.entry_count) `
            -MaxTotalBytes ([int64]$sourceBefore.total_bytes) `
            -DeadlineUtc $integrityDeadlineUtc
        if (
            $sourceAfter.sha256 -ne $sourceBefore.sha256 -or
            $sourceAfter.file_count -ne $sourceBefore.file_count -or
            $sourceAfter.total_bytes -ne $sourceBefore.total_bytes
        ) {
            throw "Candidate changed the trusted prepared source."
        }
        Assert-CleanupDeadline $integrityDeadlineUtc
        $finalCfItem = Get-Item -LiteralPath $ExpectedCfPath -Force -ErrorAction Stop
        if (
            $finalCfItem.PSIsContainer -or
            ($finalCfItem.Attributes -band $ReparsePoint) -or
            [int64]$finalCfItem.Length -ne $cfLengthBefore
        ) {
            throw "Owner CF changed during candidate execution."
        }
        $finalCfHash = Get-DeadlineBoundedFileSha256 `
            -Path $ExpectedCfPath `
            -DeadlineUtc $integrityDeadlineUtc
        if ($finalCfHash -ne $cfHash) {
            throw "Owner CF changed during candidate execution."
        }
    }
    catch {
        if ($null -eq $cleanupFailure) { $cleanupFailure = $_ }
    }

    $cleanupDeadlineUtc = [DateTime]::UtcNow.AddSeconds($CleanupTimeoutSeconds)
    try {
        Remove-OwnedPreparedRun -RunRoot $runRoot -RunnerTemp $runnerTemp -DeadlineUtc $cleanupDeadlineUtc
    }
    catch {
        if ($null -eq $cleanupFailure) { $cleanupFailure = $_ }
    }
    foreach ($localPath in @($output, $localLog, $localStdout, $localStderr, $readyFile, $candidateGate)) {
        try {
            Remove-RunOwnedLocalState -Path $localPath -RunnerTemp $runnerTemp -DeadlineUtc $cleanupDeadlineUtc
        }
        catch {
            if ($null -eq $cleanupFailure) { $cleanupFailure = $_ }
        }
    }
}

if ($null -ne $failure) {
    $code = Get-SanitizedFailureCode $failure
    $brokerUsage = Get-SanitizedBrokerUsage $proxyState
    Write-SanitizedFailureDiagnostic $code $failurePhase $brokerUsage
    try {
        Write-SanitizedFailureSummary `
            -Code $code `
            -Phase $failurePhase `
            -CandidateStarted $candidateStarted `
            -CandidateCompleted $candidateCompleted `
            -CandidateExitCode $benchmarkExit `
            -BrokerReady $brokerReady `
            -BrokerUsage $brokerUsage `
            -CleanupIntegrityPassed ($null -eq $cleanupFailure)
    }
    catch {
        throw "Private realistic paid benchmark sanitized failure evidence persistence failed."
    }
    throw "Private realistic paid benchmark failed trusted validation."
}
if ($null -ne $cleanupFailure) {
    $brokerUsage = Get-SanitizedBrokerUsage $proxyState
    Write-SanitizedFailureDiagnostic "cleanup-integrity-failure" "cleanup-integrity" $brokerUsage
    try {
        Write-SanitizedFailureSummary `
            -Code "cleanup-integrity-failure" `
            -Phase "cleanup-integrity" `
            -CandidateStarted $candidateStarted `
            -CandidateCompleted $candidateCompleted `
            -CandidateExitCode $benchmarkExit `
            -BrokerReady $brokerReady `
            -BrokerUsage $brokerUsage `
            -CleanupIntegrityPassed $false
    }
    catch {
        throw "Private realistic paid benchmark sanitized failure evidence persistence failed."
    }
    throw "Private realistic paid benchmark cleanup/integrity verification failed."
}
Write-Host "Trusted private realistic benchmark completed; task failures, if any, are benchmark results."
