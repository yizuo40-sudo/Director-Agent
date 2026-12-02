[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$ManifestPath,
    [Parameter(Mandatory)] [string]$ModelRoot,
    [string]$ProgramRoot,
    [string[]]$ComponentId = @(),
    [string[]]$ReuseModelDirs = @(),
    [string]$ReuseModelInventoryPath,
    [AllowEmptyCollection()] [string[]]$AcceptedLicense = @(),
    [switch]$AllRequired
)
$ErrorActionPreference = 'Stop'
$module = Join-Path $PSScriptRoot 'DirectorComponentManager.psm1'
Import-Module -Name $module -Force
function Get-DirectorSha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose(); $stream.Dispose() }
}
$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
$selected = if ($AllRequired) { @($manifest.components | Where-Object { $_.required_by_default -eq $true }) } else { @($manifest.components | Where-Object { $ComponentId -contains $_.id }) }
$selectedCount = @($selected).Count
Write-Output "COMPONENT_SELECTION|all_required=$($AllRequired.IsPresent)|manifest_count=$(@($manifest.components).Count)|selected_count=$selectedCount"
if ($selectedCount -eq 0) { throw 'No components selected.' }

# Fail before changing any destination when even one selected component cannot be
# reproduced from pinned metadata. In particular, do not fetch >100 GB of models
# and only then discover that a required runtime wheel has no verified digest.
$uninstallable = @($selected | Where-Object {
    -not $_.download_url -or -not $_.sha256 -or [int64]$_.size_bytes -le 0
})
if ($uninstallable.Count -gt 0) {
    $ids = ($uninstallable | ForEach-Object { [string]$_.id }) -join ','
    throw "PINNED_COMPONENT_METADATA_INCOMPLETE|$ids|No downloads were started. Resolve official hashes and runtime wiring first."
}
if (@($selected | Where-Object { $_.install_root -eq 'program' }).Count -gt 0 -and [string]::IsNullOrWhiteSpace($ProgramRoot)) {
    throw 'PROGRAM_ROOT_REQUIRED|Selected runtime components install under the program directory; pass -ProgramRoot.'
}

$missing = @()
$reusedExternal = @{}
$reuseRoots = @($ReuseModelDirs | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | ForEach-Object { [IO.Path]::GetFullPath($_) } | Select-Object -Unique)
foreach ($reuseRoot in $reuseRoots) { if (-not (Test-Path -LiteralPath $reuseRoot -PathType Container)) { throw "REUSE_MODEL_DIRECTORY_NOT_FOUND|$reuseRoot" } }
$reuseInventory = @()
if ($ReuseModelInventoryPath -and (Test-Path -LiteralPath $ReuseModelInventoryPath -PathType Leaf)) { $reuseInventory = @(Get-Content -LiteralPath $ReuseModelInventoryPath -Raw | ConvertFrom-Json) }
foreach ($item in $selected) {
    if ($item.license_acceptance_required -and $AcceptedLicense -notcontains [string]$item.license_id) {
        throw "LICENSE_REQUIRED|$($item.license_id)|$($item.license_url)"
    }
    $targetRoot = if ($item.install_root -eq 'program') { $ProgramRoot } else { $ModelRoot }
    $dest = Join-Path $targetRoot ([string]$item.install_relative_path)
    $valid = $false
    if (Test-Path -LiteralPath $dest -PathType Leaf) {
        $file = Get-Item -LiteralPath $dest
        if ([int64]$file.Length -eq [int64]$item.size_bytes) {
            $hash = Get-DirectorSha256 $dest
            $valid = $hash -eq ([string]$item.sha256).ToLowerInvariant()
        }
    }
    if (-not $valid -and $reuseRoots.Count -gt 0) {
        $relative = [string]$item.install_relative_path
        foreach ($reuseRoot in $reuseRoots) {
            $candidatePaths = @()
            foreach ($cached in @($reuseInventory | Where-Object { $_.required_by_default -eq $true -and $_.name -eq [string]$item.name -and ([string]$_.sha256).ToLowerInvariant() -eq ([string]$item.sha256).ToLowerInvariant() })) {
                $cachedPath = [IO.Path]::GetFullPath([string]$cached.path)
                $rootPrefix = $reuseRoot.TrimEnd('\') + '\'
                if (-not $cachedPath.StartsWith($rootPrefix,[StringComparison]::OrdinalIgnoreCase)) { continue }
                if (-not (Test-Path -LiteralPath $cachedPath -PathType Leaf)) { continue }
                $cachedFile = Get-Item -LiteralPath $cachedPath
                if ([int64]$cachedFile.Length -eq [int64]$item.size_bytes -and [int64]$cachedFile.LastWriteTimeUtc.Ticks -eq [int64]$cached.last_write_utc_ticks) { $candidatePaths += $cachedPath }
            }
            if ($candidatePaths.Count -eq 0) {
                $candidate = Join-Path $reuseRoot $relative
                $candidatePaths = if (Test-Path -LiteralPath $candidate -PathType Leaf) { @($candidate) } else { @([IO.Directory]::EnumerateFiles($reuseRoot,[string]$item.name,[IO.SearchOption]::AllDirectories)) }
            }
            foreach ($candidatePath in $candidatePaths) {
                $source = Get-Item -LiteralPath $candidatePath -ErrorAction Stop
                if ([int64]$source.Length -ne [int64]$item.size_bytes) { continue }
                $cachedMatch = @($reuseInventory | Where-Object { [string]$_.path -eq $source.FullName -and ([string]$_.sha256).ToLowerInvariant() -eq ([string]$item.sha256).ToLowerInvariant() -and [int64]$_.last_write_utc_ticks -eq [int64]$source.LastWriteTimeUtc.Ticks }).Count -gt 0
                if (-not $cachedMatch -and (Get-DirectorSha256 $source.FullName) -ne ([string]$item.sha256).ToLowerInvariant()) { continue }
                $reusedExternal[[string]$item.id] = [pscustomobject]@{ path=$source.FullName; bytes=[int64]$source.Length; sha256=[string]$item.sha256; source_root=$reuseRoot }
                break
            }
            if ($reusedExternal.ContainsKey([string]$item.id)) { break }
        }
    }
    if (-not $valid -and -not $reusedExternal.ContainsKey([string]$item.id)) { $missing += $item }
}
$rootChecks = @()
foreach ($group in @($missing | Group-Object { if ($_.install_root -eq 'program') { 'program' } else { 'models' } })) {
    $targetRoot = if ($group.Name -eq 'program') { $ProgramRoot } else { $ModelRoot }
    $required = [int64](($group.Group | Measure-Object -Property size_bytes -Sum).Sum)
    $driveRoot = [IO.Path]::GetPathRoot([IO.Path]::GetFullPath($targetRoot))
    $drive = [IO.DriveInfo]::new($driveRoot)
    if ([int64]$drive.AvailableFreeSpace -lt ($required + 5GB)) {
        throw "INSUFFICIENT_SPACE|required_bytes=$($required+5GB)|available_bytes=$($drive.AvailableFreeSpace)|root=$driveRoot"
    }
    $rootChecks += [pscustomobject]@{ root=$targetRoot; required_bytes=$required; available_bytes=$drive.AvailableFreeSpace }
}
Write-Output "PREFLIGHT|selected=$selectedCount|already_verified=$($selectedCount-$missing.Count-$reusedExternal.Count)|reused_external=$($reusedExternal.Count)|download_bytes=$([int64](($missing | Measure-Object -Property size_bytes -Sum).Sum))|roots=$($rootChecks.Count)"
foreach ($id in $reusedExternal.Keys) { $reuse = $reusedExternal[$id]; Write-Output "COMPONENT_RESULT|$id|reused_external_verified|$($reuse.bytes)|$($reuse.sha256)|$($reuse.path)" }
foreach ($item in $missing) {
    $targetRoot = if ($item.install_root -eq 'program') { $ProgramRoot } else { $ModelRoot }
    $result = Invoke-DirectorComponentDownload -Component $item -ModelRoot $targetRoot -AcceptedLicenses $AcceptedLicense -ReplaceInvalidExisting
    Write-Output "COMPONENT_RESULT|$($result.id)|$($result.status)|$($result.bytes)|$($result.sha256)|$($result.path)"
}
