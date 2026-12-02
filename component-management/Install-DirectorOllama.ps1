[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$ProgramRoot,
    [Parameter(Mandatory)] [string]$ModelRoot,
    [Parameter(Mandatory)] [string]$AgentInstallRoot,
    [string]$ManifestPath
)
$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($ManifestPath)) { $ManifestPath = Join-Path $PSScriptRoot 'ollama-qwen38-27b-component-manifest.json' }
Import-Module (Join-Path $PSScriptRoot 'DirectorComponentManager.psm1') -Force
function Get-DirectorOllamaSha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path); $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose(); $stream.Dispose() }
}
$ProgramRoot = [IO.Path]::GetFullPath($ProgramRoot)
$ModelRoot = [IO.Path]::GetFullPath($ModelRoot)
$AgentInstallRoot = [IO.Path]::GetFullPath($AgentInstallRoot)
if (-not (Test-Path -LiteralPath (Join-Path $AgentInstallRoot 'config\installation.json') -PathType Leaf)) { throw 'AGENT_INSTALLATION_CONFIG_NOT_FOUND|Install Director Agent before provisioning its Ollama runtime.' }
$items = ConvertFrom-Json -InputObject (Get-Content -LiteralPath $ManifestPath -Raw)
if ($items -isnot [array]) { $items = @($items) }
if ($items.Count -ne 7) { throw "OLLAMA_MANIFEST_EXPECTED_7_COMPONENTS|$($items.Count)" }
$ids = @('ollama-windows-amd64','ollama-qwen38-projector','ollama-qwen38-model','ollama-qwen38-license','ollama-qwen38-params','ollama-qwen38-config','ollama-qwen38-manifest')
foreach ($id in $ids) {
    $item = @($items | Where-Object id -eq $id)
    if ($item.Count -ne 1 -or -not $item[0].download_url -or -not $item[0].sha256 -or [int64]$item[0].size_bytes -le 0) { throw "OLLAMA_COMPONENT_LOCK_INVALID|$id" }
}
$pendingByRoot = @{}
foreach ($item in $items) {
    $targetRoot = if ($item.install_root -eq 'model') { $ModelRoot } else { $ProgramRoot }
    $target = Join-Path $targetRoot ([string]$item.install_relative_path)
    $valid = $false
    if (Test-Path -LiteralPath $target -PathType Leaf) {
        $file = Get-Item -LiteralPath $target
        if ([int64]$file.Length -eq [int64]$item.size_bytes) {
            $hash = Get-DirectorOllamaSha256 $target
            $valid = $hash -eq ([string]$item.sha256).ToLowerInvariant()
        }
    }
    if (-not $valid) {
        $key = [IO.Path]::GetPathRoot($targetRoot)
        if (-not $pendingByRoot.ContainsKey($key)) { $pendingByRoot[$key] = [int64]0 }
        $pendingByRoot[$key] += [int64]$item.size_bytes
    }
}
foreach ($driveRoot in $pendingByRoot.Keys) {
    $drive = [IO.DriveInfo]::new($driveRoot)
    if ($drive.AvailableFreeSpace -lt ([int64]$pendingByRoot[$driveRoot] + 5GB)) { throw "INSUFFICIENT_SPACE|required_download_bytes=$($pendingByRoot[$driveRoot])|available_bytes=$($drive.AvailableFreeSpace)|root=$driveRoot" }
}
New-Item -ItemType Directory -Force -Path $ProgramRoot,$ModelRoot | Out-Null
$results = @()
foreach ($item in $items) {
    $targetRoot = if ($item.install_root -eq 'model') { $ModelRoot } else { $ProgramRoot }
    $result = Invoke-DirectorComponentDownload -Component $item -ModelRoot $targetRoot -AcceptedLicenses @() -ReplaceInvalidExisting
    $results += $result
    Write-Output "COMPONENT_RESULT|$($result.id)|$($result.status)|$($result.bytes)|$($result.sha256)|$($result.path)"
}

$runtimeItem = @($items | Where-Object id -eq 'ollama-windows-amd64')[0]
$archive = Join-Path $ProgramRoot ([string]$runtimeItem.install_relative_path)
$appRoot = Join-Path $ProgramRoot 'ollama\app\0.40.19'
$ollamaExe = Join-Path $appRoot 'ollama.exe'
if (-not (Test-Path -LiteralPath $ollamaExe -PathType Leaf)) {
    if (Test-Path -LiteralPath $appRoot) { throw "OLLAMA_APP_DIRECTORY_EXISTS_WITHOUT_EXECUTABLE|$appRoot" }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $appRoot) | Out-Null
    $stage = Join-Path $ProgramRoot ('ollama\staging-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        $root = [IO.Path]::GetFullPath($stage).TrimEnd('\') + '\'
        foreach ($entry in $zip.Entries) {
            if ($entry.FullName -match '(^|/)\.\.(/|$)' -or [IO.Path]::IsPathRooted($entry.FullName)) { throw "UNSAFE_OLLAMA_ZIP_ENTRY|$($entry.FullName)" }
            $target = [IO.Path]::GetFullPath((Join-Path $stage $entry.FullName.Replace('/','\')))
            if (-not $target.StartsWith($root,[StringComparison]::OrdinalIgnoreCase)) { throw "OLLAMA_ZIP_PATH_TRAVERSAL_BLOCKED|$($entry.FullName)" }
        }
        [IO.Compression.ZipFileExtensions]::ExtractToDirectory($zip,$stage)
    } finally { $zip.Dispose() }
    $sourceExe = Get-ChildItem -LiteralPath $stage -Filter 'ollama.exe' -File -Recurse | Select-Object -First 1
    if (-not $sourceExe) { throw 'OLLAMA_EXE_MISSING_FROM_PINNED_ARCHIVE' }
    Move-Item -LiteralPath $stage -Destination $appRoot
}
$previousOllamaHost = $env:OLLAMA_HOST
try {
    # Keep the version check independent of any pre-existing user or formal Ollama service.
    $env:OLLAMA_HOST = '127.0.0.1:11496'
    $versionOutput = (& $ollamaExe --version 2>&1 | Out-String).Trim()
} finally {
    if ($null -eq $previousOllamaHost) { Remove-Item Env:OLLAMA_HOST -ErrorAction SilentlyContinue }
    else { $env:OLLAMA_HOST = $previousOllamaHost }
}
if ($LASTEXITCODE -ne 0 -or $versionOutput -notmatch 'client version is 0\.40\.19') { throw "OLLAMA_RUNTIME_VERSION_CHECK_FAILED|$versionOutput" }

$agentConfigPath = Join-Path $AgentInstallRoot 'config\installation.json'
$settings = Get-Content -LiteralPath $agentConfigPath -Raw | ConvertFrom-Json
$settings | Add-Member -NotePropertyName ollama_exe -NotePropertyValue $ollamaExe -Force
$settings | Add-Member -NotePropertyName ollama_model -NotePropertyValue 'qwen3.8:27b' -Force
$settings | Add-Member -NotePropertyName ollama_models_root -NotePropertyValue $ModelRoot -Force
$settings | Add-Member -NotePropertyName ollama_base_url -NotePropertyValue 'http://127.0.0.1:11435/v1' -Force
$settings | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $agentConfigPath -Encoding UTF8
$manifestPath = Join-Path $ModelRoot 'manifests\registry.ollama.ai\library\qwen3.8\27b'
$manifestComponent = @($items | Where-Object id -eq 'ollama-qwen38-manifest')[0]
$manifestActual = Get-DirectorOllamaSha256 $manifestPath
if ($manifestActual -ne ([string]$manifestComponent.sha256).ToLowerInvariant()) { throw "OLLAMA_MODEL_MANIFEST_HASH_MISMATCH|$manifestActual" }
$ready = [pscustomobject]@{
    checked_at_utc = [DateTime]::UtcNow.ToString('o')
    runtime = [pscustomobject]@{ status='installed_verified'; version='0.40.19'; executable=$ollamaExe; version_check=$versionOutput }
    model = [pscustomobject]@{ status='registered_files_verified_not_loaded'; name='qwen3.8:27b'; manifest=$manifestPath; manifest_sha256=$manifestActual; layers=@($items|Where-Object {$_.component_type -like 'ollama-oci-*'}|ForEach-Object{[pscustomobject]@{name=$_.id;size_bytes=[int64]$_.size_bytes;sha256=$_.sha256;path=(Join-Path $ModelRoot $_.install_relative_path)}}) }
    agent = [pscustomobject]@{ configured=$true; base_url='http://127.0.0.1:11435/v1'; model_dir=$ModelRoot }
    service_started = $false
    inference_started = $false
}
$agentLogs = Join-Path $AgentInstallRoot 'data\logs\installer'
New-Item -ItemType Directory -Force -Path $agentLogs | Out-Null
$ready | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $agentLogs 'ollama-model-readiness.json') -Encoding UTF8
Write-Output "OLLAMA_INSTALL_READY|runtime=0.40.19|model=qwen3.8:27b|service_started=false|inference_started=false"
