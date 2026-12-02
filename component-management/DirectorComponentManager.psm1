Set-StrictMode -Version Latest
Add-Type -AssemblyName System.Net.Http

function Get-Sha256Hex([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
        finally { $sha.Dispose() }
    } finally { $stream.Dispose() }
}

function Invoke-DirectorComponentDownload {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [pscustomobject]$Component,
        [Parameter(Mandatory)] [string]$ModelRoot,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]]$AcceptedLicenses,
        [switch]$ReplaceInvalidExisting
    )

    if ($Component.license_acceptance_required -and $AcceptedLicenses -notcontains [string]$Component.license_id) {
        throw "License not accepted: $($Component.license_id). Review $($Component.license_url) before downloading."
    }
    if (-not $Component.download_url -or -not $Component.sha256 -or [int64]$Component.size_bytes -le 0) {
        throw "Component lacks a pinned URL, exact byte length, or SHA-256: $($Component.id)"
    }
    $relative = [string]$Component.install_relative_path
    if ([IO.Path]::IsPathRooted($relative) -or $relative.Split([char[]]@('/', '\')) -contains '..') { throw "Unsafe install path in component manifest: $relative" }
    $destination = [IO.Path]::GetFullPath((Join-Path $ModelRoot $relative))
    $base = [IO.Path]::GetFullPath($ModelRoot).TrimEnd('\') + '\'
    if (-not $destination.StartsWith($base, [StringComparison]::OrdinalIgnoreCase)) { throw "Component path escapes model root: $destination" }
    $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destination)

    if (Test-Path -LiteralPath $destination -PathType Leaf) {
        $existing = Get-Item -LiteralPath $destination
        if ([int64]$existing.Length -eq [int64]$Component.size_bytes -and (Get-Sha256Hex $destination) -eq ([string]$Component.sha256).ToLowerInvariant()) {
            return [pscustomobject]@{ id=$Component.id; status='reused_verified'; path=$destination; bytes=[int64]$existing.Length; sha256=$Component.sha256 }
        }
        if (-not $ReplaceInvalidExisting) { throw "Existing file differs from the pinned artifact; preserved without overwrite: $destination" }
        $backup = "$destination.invalid-$(Get-Date -Format 'yyyyMMddTHHmmssfff')"
        Move-Item -LiteralPath $destination -Destination $backup
    }

    $partial = "$destination.partial"
    $clientHandler = [Net.Http.HttpClientHandler]::new()
    $clientHandler.AllowAutoRedirect = $true
    $client = [Net.Http.HttpClient]::new($clientHandler)
    $client.Timeout = [TimeSpan]::FromHours(12)
    $client.DefaultRequestHeaders.UserAgent.ParseAdd('Director-OpenSource-ComponentManager/1.0')
    $attempt = 0
    try {
        while ($true) {
            $attempt++
            $offset = if (Test-Path -LiteralPath $partial) { [IO.FileInfo]::new($partial).Length } else { 0L }
            if ($offset -gt [int64]$Component.size_bytes) { Move-Item -LiteralPath $partial -Destination "$partial.oversize-$attempt"; $offset=0L }
            $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, [string]$Component.download_url)
            if ($offset -gt 0) { $request.Headers.Range = [Net.Http.Headers.RangeHeaderValue]::new($offset, $null) }
            try {
                $response = $client.SendAsync($request, [Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
                if ($offset -gt 0 -and $response.StatusCode -eq [Net.HttpStatusCode]::OK) {
                    $response.Dispose(); $offset=0L
                    $response = $client.GetAsync([string]$Component.download_url, [Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
                }
                $response.EnsureSuccessStatusCode()
                if ($offset -gt 0 -and $response.StatusCode -ne [Net.HttpStatusCode]::PartialContent) { throw "Server did not honor resume range (HTTP $([int]$response.StatusCode))." }
                $input = $response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
                $mode = if ($offset -gt 0) { [IO.FileMode]::Append } else { [IO.FileMode]::Create }
                $output = [IO.FileStream]::new($partial, $mode, [IO.FileAccess]::Write, [IO.FileShare]::Read, 1048576, [IO.FileOptions]::SequentialScan)
                try {
                    $buffer = New-Object byte[] (1048576)
                    $lastReport = [DateTime]::UtcNow
                    $lastBytes = $offset
                    while (($read = $input.Read($buffer, 0, $buffer.Length)) -gt 0) {
                        while ((Test-Path -LiteralPath "$partial.pause") -or (Test-Path -LiteralPath (Join-Path $ModelRoot '.director-download.pause'))) { Start-Sleep -Milliseconds 350 }
                        if (Test-Path -LiteralPath "$partial.cancel") { throw 'Download cancelled by user; partial data retained for resume.' }
                        $output.Write($buffer, 0, $read)
                        $now = [DateTime]::UtcNow
                        if (($now - $lastReport).TotalSeconds -ge 0.5) {
                            $current = $output.Length
                            $speed = [Math]::Max(0, ($current - $lastBytes) / [Math]::Max(0.1, ($now - $lastReport).TotalSeconds))
                            $percent = [Math]::Min(100, [Math]::Floor(100 * $current / [double]$Component.size_bytes))
                            $remaining = if ($speed -gt 0) { [TimeSpan]::FromSeconds(([int64]$Component.size_bytes - $current) / $speed).ToString('hh\:mm\:ss') } else { 'calculating' }
                            Write-Progress -Activity "Downloading $($Component.name)" -Status ("{0:N2}/{1:N2} GiB | {2:N1} MiB/s | remaining {3}" -f ($current/1GB),([int64]$Component.size_bytes/1GB),($speed/1MB),$remaining) -PercentComplete $percent
                            Write-Information ("DIRECTOR_PROGRESS|{0}|{1}|{2}|{3}" -f $Component.id,$current,[int64]$Component.size_bytes,[int][Math]::Round($speed)) -InformationAction Continue
                            $lastReport=$now; $lastBytes=$current
                        }
                    }
                    $output.Flush($true)
                } finally { $output.Dispose(); $input.Dispose(); $response.Dispose() }
                break
            } catch {
                if ($attempt -ge 5) { throw }
                Start-Sleep -Seconds ([Math]::Min(30, 2 * $attempt))
            } finally { $request.Dispose() }
        }
        Write-Progress -Activity "Downloading $($Component.name)" -Completed
        $info = Get-Item -LiteralPath $partial
        if ([int64]$info.Length -ne [int64]$Component.size_bytes) { throw "Size mismatch for $($Component.id): expected $($Component.size_bytes), received $($info.Length). Partial data retained." }
        $actualHash = Get-Sha256Hex $partial
        if ($actualHash -ne ([string]$Component.sha256).ToLowerInvariant()) { throw "SHA-256 mismatch for $($Component.id): expected $($Component.sha256), received $actualHash. Partial data retained." }
        Move-Item -LiteralPath $partial -Destination $destination
        if (Test-Path -LiteralPath "$partial.cancel") { Remove-Item -LiteralPath "$partial.cancel" -Force }
        return [pscustomobject]@{ id=$Component.id; status='downloaded_verified'; path=$destination; bytes=[int64]$info.Length; sha256=$actualHash }
    } catch {
        if ($_.Exception.Message -like 'Download cancelled by user*' -and (Test-Path -LiteralPath "$partial.cancel")) { Remove-Item -LiteralPath "$partial.cancel" -Force }
        throw
    } finally { $client.Dispose(); $clientHandler.Dispose() }
}

Export-ModuleMember -Function Invoke-DirectorComponentDownload
