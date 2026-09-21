$ErrorActionPreference = "Continue"
$target = "https://api.github.com/repos/Adam-Rubinstein/1C_mcp/tarball/a838104bd9ed0083892fc5519d09662b821edeff"
$result = [ordered]@{
    utc = [DateTime]::UtcNow.ToString("o")
    identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    target = $target
    dns = @()
    tcp = @()
    http = $null
    markers = @()
}

foreach ($hostName in @("api.github.com", "codeload.github.com")) {
    try {
        $addresses = [System.Net.Dns]::GetHostAddresses($hostName) |
            ForEach-Object { $_.IPAddressToString }
        $result.dns += [ordered]@{ host=$hostName; ok=$true; addresses=@($addresses) }
    }
    catch {
        $result.dns += [ordered]@{ host=$hostName; ok=$false; error=$_.Exception.Message }
    }

    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($hostName, 443, $null, $null)
        $connected = $async.AsyncWaitHandle.WaitOne(10000)
        if (-not $connected) { throw "connect timeout after 10s" }
        $client.EndConnect($async)
        $result.tcp += [ordered]@{ host=$hostName; port=443; ok=$true }
    }
    catch {
        $result.tcp += [ordered]@{ host=$hostName; port=443; ok=$false; error=$_.Exception.Message }
    }
    finally {
        $client.Close()
    }
}

$handler = New-Object System.Net.Http.HttpClientHandler
$handler.AllowAutoRedirect = $true
$http = New-Object System.Net.Http.HttpClient($handler)
$http.Timeout = [TimeSpan]::FromSeconds(30)
$request = New-Object System.Net.Http.HttpRequestMessage([System.Net.Http.HttpMethod]::Get, $target)
$request.Headers.UserAgent.ParseAdd("onec-ai-agent-runner-ops-probe")
$request.Headers.Accept.ParseAdd("application/vnd.github+json")
try {
    $response = $http.SendAsync(
        $request,
        [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead
    ).GetAwaiter().GetResult()
    $result.http = [ordered]@{
        ok = $response.IsSuccessStatusCode
        status = [int]$response.StatusCode
        reason = $response.ReasonPhrase
        final_uri = $response.RequestMessage.RequestUri.AbsoluteUri
        content_length = if ($null -eq $response.Content.Headers.ContentLength) {
            $null
        } else {
            [int64]$response.Content.Headers.ContentLength
        }
    }
    $response.Dispose()
}
catch {
    $result.http = [ordered]@{
        ok = $false
        error_type = $_.Exception.GetType().FullName
        error = $_.Exception.Message
        inner = if ($null -eq $_.Exception.InnerException) {
            $null
        } else {
            $_.Exception.InnerException.Message
        }
    }
}
finally {
    $request.Dispose()
    $http.Dispose()
    $handler.Dispose()
}

$searchRoots = @(
    "C:\actions-runner\_work\1c-ai-agent",
    (Join-Path $env:TEMP "pytest-of-onec-ci")
)
foreach ($root in $searchRoots) {
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
    try {
        $found = Get-ChildItem -LiteralPath $root -Filter ".onec-mcp-revision" -File -Recurse -ErrorAction SilentlyContinue |
            Select-Object -First 20
        foreach ($marker in $found) {
            $revision = ""
            try { $revision = (Get-Content -LiteralPath $marker.FullName -Raw).Trim() } catch {}
            $result.markers += [ordered]@{
                path = $marker.FullName
                revision = $revision
            }
        }
    }
    catch {}
}

$result | ConvertTo-Json -Depth 8 | Write-Host
