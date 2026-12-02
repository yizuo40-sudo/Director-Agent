param(
    [string]$InstallDir = "",
    [string]$ModelDir = "",
    [string]$ResourceDir = "",
    [string]$WorkbenchDir = "",
    [string[]]$ReuseModelDirs = @(),
    [string]$MediaToolsDir = "",
    [switch]$SkipSourceCopy,
    [switch]$UseGlobalWorkbenchDiscovery
)

$ErrorActionPreference = 'Stop'
$sourceRoot = (Resolve-Path -LiteralPath $PSScriptRoot).Path
if (-not $InstallDir) { $InstallDir = $sourceRoot }
$installRoot = [IO.Path]::GetFullPath($InstallDir)
$existingInstallMarker = Join-Path $installRoot 'config\installation.json'
if ((Test-Path -LiteralPath $installRoot -PathType Container) -and -not (Test-Path -LiteralPath $existingInstallMarker -PathType Leaf) -and (Get-ChildItem -LiteralPath $installRoot -Force | Select-Object -First 1)) { throw 'Install directory is not empty and has no Director installation record. Choose an empty folder to protect existing files.' }
if (-not $ModelDir) { $ModelDir = Join-Path $env:USERPROFILE 'DirectorModels' }
$modelRoot = [IO.Path]::GetFullPath($ModelDir)
$reuseModelRoots = @($ReuseModelDirs | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | ForEach-Object { [IO.Path]::GetFullPath($_) } | Select-Object -Unique)
foreach ($reuseRoot in $reuseModelRoots) { if (-not (Test-Path -LiteralPath $reuseRoot -PathType Container)) { throw "Reuse model directory not found: $reuseRoot" } }
$MediaToolsDir = if ($MediaToolsDir) { [IO.Path]::GetFullPath($MediaToolsDir) } else { '' }
if ($MediaToolsDir -and -not (Test-Path -LiteralPath $MediaToolsDir -PathType Container)) { throw "Media tools directory not found: $MediaToolsDir" }
if (-not $ResourceDir) { $ResourceDir = Join-Path $env:LOCALAPPDATA 'DirectorProduction\ResourceCoordinator' }
$resourceRoot = [IO.Path]::GetFullPath($ResourceDir)
if (-not $WorkbenchDir -and $env:DIRECTOR_WORKBENCH_HOME) { $WorkbenchDir = $env:DIRECTOR_WORKBENCH_HOME }
$workbenchRegistryPath = Join-Path $env:LOCALAPPDATA 'DirectorWorkbench\installation.json'
$workbenchDiscovery = 'not_configured'
if (-not $WorkbenchDir -and $UseGlobalWorkbenchDiscovery -and (Test-Path -LiteralPath $workbenchRegistryPath -PathType Leaf)) {
    try {
        $registry = Get-Content -LiteralPath $workbenchRegistryPath -Raw | ConvertFrom-Json
        if ($registry.schema -eq 1 -and $registry.install_dir) {
            $WorkbenchDir = [string]$registry.install_dir
            if ($registry.bridge_url) { $env:DIRECTOR_WORKBENCH_DISCOVERED_URL = [string]$registry.bridge_url }
            if ($registry.bridge_token_file) { $env:DIRECTOR_WORKBENCH_DISCOVERED_TOKEN_FILE = [string]$registry.bridge_token_file }
            $workbenchDiscovery = 'registry_found'
        }
    } catch { $workbenchDiscovery = 'registry_invalid' }
}

if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'Director Agent installer currently supports Windows only.' }
if ([Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne [Runtime.InteropServices.Architecture]::X64) { throw 'Director Agent installer currently requires Windows x64.' }

New-Item -ItemType Directory -Force -Path $installRoot, $modelRoot | Out-Null
$drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($installRoot))
if ($drive.AvailableFreeSpace -lt 10GB) { throw "Install volume needs at least 10 GiB free; found $([Math]::Round($drive.AvailableFreeSpace / 1GB, 1)) GiB." }
$modelDrive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($modelRoot))
$ramBytes = [int64](Get-CimInstance -ClassName Win32_ComputerSystem).TotalPhysicalMemory
$gpuInventory = @()
$nvidiaSmi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
if ($nvidiaSmi) {
    $gpuLines = & $nvidiaSmi.Source '--query-gpu=name,memory.total' '--format=csv,noheader,nounits' 2>$null
    if ($LASTEXITCODE -eq 0) {
        foreach ($line in $gpuLines) {
            $parts = [string]$line -split ',', 2
            if ($parts.Count -eq 2) { $gpuInventory += [pscustomobject]@{ name = $parts[0].Trim(); vram_mib = [int]($parts[1].Trim() -replace '[^0-9]',''); source = 'nvidia-smi' } }
        }
    }
}
if (-not $gpuInventory) {
    $gpuInventory = @(Get-CimInstance -ClassName Win32_VideoController | ForEach-Object {
        [pscustomobject]@{ name = [string]$_.Name; vram_mib = if ($_.AdapterRAM) { [int][Math]::Floor([double]$_.AdapterRAM / 1MB) } else { $null }; source = 'Win32_VideoController (may be capped)' }
    })
}
$hardware = [pscustomobject]@{
    checked_at_utc = [DateTime]::UtcNow.ToString('o')
    os_architecture = [string][Runtime.InteropServices.RuntimeInformation]::OSArchitecture
    system_ram_bytes = $ramBytes
    gpus = @($gpuInventory)
    install_volume_free_bytes = [int64]$drive.AvailableFreeSpace
    model_volume_free_bytes = [int64]$modelDrive.AvailableFreeSpace
    note = 'Inventory only; no model was loaded and no GPU generation was started.'
}
Write-Host ("Detected RAM: {0:N1} GiB; GPU(s): {1}; install free: {2:N1} GiB; model free: {3:N1} GiB" -f ($ramBytes / 1GB), (($gpuInventory | ForEach-Object { "$($_.name) ($($_.vram_mib) MiB)" }) -join '; '), ($drive.AvailableFreeSpace / 1GB), ($modelDrive.AvailableFreeSpace / 1GB))

if ($installRoot.TrimEnd('\') -ne $sourceRoot.TrimEnd('\') -and -not $SkipSourceCopy) {
    $excludedDirectories = @('.venv', 'runtime', 'data', 'models', 'logs', 'assets', 'exports', 'cache', 'downloads')
    $robocopyArgs = @($sourceRoot, $installRoot, '/E', '/COPY:DAT', '/DCOPY:DAT', '/R:3', '/W:2', '/NFL', '/NDL', '/NP', '/XF', '.env')
    foreach ($directory in $excludedDirectories) { $robocopyArgs += @('/XD', (Join-Path $sourceRoot $directory)) }
    & robocopy @robocopyArgs
    if ($LASTEXITCODE -ge 8) { throw "Project file staging failed (robocopy exit $LASTEXITCODE). Rerun the installer to resume." }
}

$configDir = Join-Path $installRoot 'config'
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
$installerLog = Join-Path $installRoot 'logs\installer'
New-Item -ItemType Directory -Force -Path $installerLog | Out-Null
$hardware | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $installerLog ("hardware-{0}.json" -f [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ'))) -Encoding UTF8
$configPath = Join-Path $configDir 'installation.json'
$settings = if (Test-Path -LiteralPath $configPath) { Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json } else { [pscustomobject]@{} }
if (-not $PSBoundParameters.ContainsKey('ModelDir') -and $settings.model_dir) { $modelRoot = [IO.Path]::GetFullPath([string]$settings.model_dir) }
if (-not $PSBoundParameters.ContainsKey('ResourceDir') -and $settings.resource_home) { $resourceRoot = [IO.Path]::GetFullPath([string]$settings.resource_home) }
if (-not $PSBoundParameters.ContainsKey('WorkbenchDir') -and $settings.workbench_home) { $WorkbenchDir = [string]$settings.workbench_home }
if (-not $PSBoundParameters.ContainsKey('ReuseModelDirs') -and $settings.reuse_model_dirs) { $reuseModelRoots = @($settings.reuse_model_dirs | ForEach-Object { [IO.Path]::GetFullPath([string]$_) }) }
if (-not $PSBoundParameters.ContainsKey('MediaToolsDir') -and $settings.media_tools_dir) { $MediaToolsDir = [IO.Path]::GetFullPath([string]$settings.media_tools_dir) }
foreach ($reuseRoot in $reuseModelRoots) { if (-not (Test-Path -LiteralPath $reuseRoot -PathType Container)) { throw "Reuse model directory not found: $reuseRoot" } }
if ($MediaToolsDir -and -not (Test-Path -LiteralPath $MediaToolsDir -PathType Container)) { throw "Media tools directory not found: $MediaToolsDir" }
New-Item -ItemType Directory -Force -Path $modelRoot | Out-Null
$settings | Add-Member -NotePropertyName resource_home -NotePropertyValue $resourceRoot -Force
$settings | Add-Member -NotePropertyName model_dir -NotePropertyValue $modelRoot -Force
$settings | Add-Member -NotePropertyName reuse_model_dirs -NotePropertyValue @($reuseModelRoots) -Force
$settings | Add-Member -NotePropertyName media_tools_dir -NotePropertyValue $MediaToolsDir -Force
$workbenchUrl = if ($settings.workbench_url) { [string]$settings.workbench_url } else { 'http://127.0.0.1:18790/mcp' }
$tokenFile = if ($settings.workbench_token_file) { [string]$settings.workbench_token_file } else { '' }
if ($WorkbenchDir) {
    $workbenchRoot = [IO.Path]::GetFullPath($WorkbenchDir)
    $workbenchConfig = Join-Path $workbenchRoot 'config\installation.json'
    $candidateToken = if ($env:DIRECTOR_WORKBENCH_DISCOVERED_TOKEN_FILE) { [string]$env:DIRECTOR_WORKBENCH_DISCOVERED_TOKEN_FILE } else { Join-Path $workbenchRoot 'data\bridge\secrets\director-bridge.token' }
    if (-not (Test-Path -LiteralPath $workbenchConfig -PathType Leaf)) {
        if ($PSBoundParameters.ContainsKey('WorkbenchDir') -or $env:DIRECTOR_WORKBENCH_HOME) { throw "Workbench installation config not found: $workbenchConfig" }
        Write-Warning 'A Workbench install record exists, but its install config is missing. Installing Agent without an automatic Workbench connection.'
        $WorkbenchDir = ''; $candidateToken = ''; $workbenchDiscovery = 'stale_registry_config_missing'
    }
    if ($WorkbenchDir -and -not (Test-Path -LiteralPath $candidateToken -PathType Leaf)) {
        if ($PSBoundParameters.ContainsKey('WorkbenchDir') -or $env:DIRECTOR_WORKBENCH_HOME) { throw "Workbench Bridge token file not found: $candidateToken. Run the Workbench installer first." }
        Write-Warning 'A Workbench install record exists, but its Bridge token file is missing. Installing Agent without an automatic Workbench connection.'
        $WorkbenchDir = ''; $workbenchDiscovery = 'stale_registry_token_missing'
    }
    if ($WorkbenchDir) {
    if (-not (Test-Path -LiteralPath $candidateToken -PathType Leaf)) { throw "Workbench Bridge token file not found: $candidateToken. Run the Workbench installer first." }
    $workbenchSettings = Get-Content -LiteralPath $workbenchConfig -Raw | ConvertFrom-Json
    if ($env:DIRECTOR_WORKBENCH_DISCOVERED_URL) { $workbenchUrl = [string]$env:DIRECTOR_WORKBENCH_DISCOVERED_URL }
    elseif ($workbenchSettings.bridge_url) { $workbenchUrl = [string]$workbenchSettings.bridge_url }
    $settings | Add-Member -NotePropertyName workbench_home -NotePropertyValue $workbenchRoot -Force
    $tokenFile = $candidateToken
    }
}
$settings | Add-Member -NotePropertyName workbench_discovery -NotePropertyValue $workbenchDiscovery -Force
$settings | Add-Member -NotePropertyName workbench_url -NotePropertyValue $workbenchUrl -Force
if ($tokenFile) { $settings | Add-Member -NotePropertyName workbench_token_file -NotePropertyValue ([IO.Path]::GetFullPath($tokenFile)) -Force }
$settings | Add-Member -NotePropertyName install_schema -NotePropertyValue 1 -Force
$settings | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $configPath -Encoding UTF8

$toolsRoot = Join-Path $installRoot 'tools'
$downloadRoot = Join-Path $toolsRoot 'downloads'
$uvRoot = Join-Path $toolsRoot 'uv-0.13.10'
New-Item -ItemType Directory -Force -Path $downloadRoot, $uvRoot | Out-Null
$uvExe = Join-Path $uvRoot 'uv.exe'
if (-not (Test-Path -LiteralPath $uvExe)) {
    $archive = Join-Path $downloadRoot 'uv-x86_64-pc-windows-msvc.zip'
    $archiveUrl = 'https://releases.astral.sh/github/uv/releases/download/0.13.10/uv-x86_64-pc-windows-msvc.zip'
    $checksumUrl = "$archiveUrl.sha256"
    $expected = ((Invoke-WebRequest -Uri $checksumUrl -UseBasicParsing -TimeoutSec 60).Content.Trim() -split '\s+')[0].ToLowerInvariant()
    if ($expected -ne '297b3881fe1adfb922becc2c1613202abb41dc83ea5ff43d472aa087ca1f8683') { throw 'uv checksum metadata does not match the audited release pin.' }
    $existingValid = (Test-Path -LiteralPath $archive) -and ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -eq $expected)
    if (-not $existingValid) {
        try {
            if (Test-Path -LiteralPath $archive) { Start-BitsTransfer -Source $archiveUrl -Destination $archive -Resume -ErrorAction Stop }
            else { Start-BitsTransfer -Source $archiveUrl -Destination $archive -ErrorAction Stop }
        } catch {
            Invoke-WebRequest -Uri $archiveUrl -OutFile ($archive + '.partial') -UseBasicParsing -TimeoutSec 600
            Move-Item -LiteralPath ($archive + '.partial') -Destination $archive -Force
        }
        $actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $expected) { throw "uv archive SHA-256 mismatch. Download retained at $archive for recovery." }
    }
    Expand-Archive -LiteralPath $archive -DestinationPath $uvRoot -Force
    $nestedUv = Get-ChildItem -LiteralPath $uvRoot -Filter 'uv.exe' -File -Recurse | Select-Object -First 1
    if (-not $nestedUv) { throw 'Verified uv archive did not contain uv.exe.' }
    if ($nestedUv.FullName -ne $uvExe) { Copy-Item -LiteralPath $nestedUv.FullName -Destination $uvExe -Force }
}

$env:UV_PYTHON_INSTALL_DIR = Join-Path $installRoot 'runtime'
$env:UV_CACHE_DIR = Join-Path $installRoot 'cache\uv'
$env:UV_PROJECT_ENVIRONMENT = Join-Path $installRoot '.venv'
$runtimePython = Join-Path $env:UV_PYTHON_INSTALL_DIR 'cpython-3.14.7-windows-x86_64-none\python.exe'
if (-not (Test-Path -LiteralPath $runtimePython)) {
    & $uvExe python install 3.14.7 --install-dir $env:UV_PYTHON_INSTALL_DIR --no-bin --no-registry
    if ($LASTEXITCODE -ne 0) { throw "Python runtime download failed (uv exit $LASTEXITCODE). Rerun to continue using the uv cache." }
}
& $uvExe sync --project $installRoot --locked --no-dev --python $runtimePython
if ($LASTEXITCODE -ne 0) { throw "Locked dependency installation failed (uv exit $LASTEXITCODE). Rerun to resume using the uv cache." }
$pythonExe = Join-Path $env:UV_PROJECT_ENVIRONMENT 'Scripts\python.exe'
& $pythonExe -c "import director_v2, httpx, jsonschema, fastapi, uvicorn; print('Agent environment imports OK')"
if ($LASTEXITCODE -ne 0) { throw 'Post-install import check failed.' }
& $uvExe pip check --python $pythonExe
if ($LASTEXITCODE -ne 0) { throw 'Post-install dependency consistency check failed.' }

# Index only the directories the user selected; existing weight files remain in place.
$modelRoots = @($modelRoot) + $reuseModelRoots
$weightExtensions = @('.safetensors', '.gguf', '.pt', '.pth', '.bin', '.onnx')
$yoloModelHash = '0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1'
$reuseInventory = @()
foreach ($reuseRoot in $modelRoots) {
    Write-Host "Scanning reusable model directory: $reuseRoot"
    foreach ($file in Get-ChildItem -LiteralPath $reuseRoot -File -Recurse -ErrorAction Stop | Where-Object { $weightExtensions -contains $_.Extension.ToLowerInvariant() }) {
        $hash = if ($file.Name -eq 'yolo11n.pt') { (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant() } else { '' }
        $status = if (-not $hash) { 'catalogued_not_hashed_optional_or_non_agent_model' } elseif ($hash -eq $yoloModelHash) { 'pinned_model_hash_match_license_choice_required' } else { 'person_detector_filename_hash_mismatch' }
        $reuseInventory += [pscustomobject]@{ name=$file.Name; path=$file.FullName; bytes=[int64]$file.Length; sha256=$hash; source_root=$reuseRoot; reused_in_place=$true; local_fingerprint_status=$status; redistribution_rights='not_asserted_by_local_file_ownership' }
    }
}
$reuseInventoryPath = Join-Path $configDir 'reused-model-inventory.json'
$reuseInventory | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $reuseInventoryPath -Encoding UTF8
$mediaInventory = [ordered]@{ scanned_root=$MediaToolsDir; checked_at_utc=[DateTime]::UtcNow.ToString('o'); tools=@() }
if ($MediaToolsDir) {
    foreach ($toolName in @('ffmpeg.exe', 'ffprobe.exe', 'ollama.exe')) {
        $tool = Get-ChildItem -LiteralPath $MediaToolsDir -Filter $toolName -File -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($tool) { $mediaInventory.tools += [pscustomobject]@{ name=$toolName; path=$tool.FullName; bytes=[int64]$tool.Length; sha256=(Get-FileHash -LiteralPath $tool.FullName -Algorithm SHA256).Hash.ToLowerInvariant() } }
    }
}
$mediaInventoryPath = Join-Path $configDir 'media-tools-inventory.json'
$mediaInventory | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $mediaInventoryPath -Encoding UTF8
$ollamaTool = $mediaInventory.tools | Where-Object { $_.name -eq 'ollama.exe' } | Select-Object -First 1
if ($ollamaTool) { $settings | Add-Member -NotePropertyName ollama_exe -NotePropertyValue $ollamaTool.path -Force }
$ffmpegTool = $mediaInventory.tools | Where-Object { $_.name -eq 'ffmpeg.exe' } | Select-Object -First 1
if ($ffmpegTool) { $settings | Add-Member -NotePropertyName ffmpeg_exe -NotePropertyValue $ffmpegTool.path -Force }
$personModel = $reuseInventory | Where-Object { $_.name -eq 'yolo11n.pt' -and $_.sha256 -eq $yoloModelHash } | Select-Object -First 1
if ($personModel) {
    $settings | Add-Member -NotePropertyName person_region_model -NotePropertyValue $personModel.path -Force
    $settings | Add-Member -NotePropertyName person_region_model_status -NotePropertyValue 'available_sha256_verified_optional_license_review_required' -Force
} else {
    $settings | Add-Member -NotePropertyName person_region_model_status -NotePropertyValue 'not_installed' -Force
}
$settings | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $configPath -Encoding UTF8
$readiness = [pscustomobject]@{
    checked_at_utc = [DateTime]::UtcNow.ToString('o')
    program_runtime_ready = $true
    ollama_executable_detected = [bool]$ollamaTool
    workbench_auth_configured = [bool]($settings.workbench_home -and $settings.workbench_token_file -and (Test-Path -LiteralPath $settings.workbench_token_file -PathType Leaf))
    person_region_optional_model_ready = [bool]$personModel
    production_ready = $false
    production_readiness_reason = 'Ollama model/API, authenticated Workbench tasks, ComfyUI queue ownership and hardware resource handoff are not probed or started during installation.'
}
$readiness | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $configDir 'production-readiness.json') -Encoding UTF8

$protectedDirectories = @('config','data','models','assets','exports','work','logs','cache','downloads')
$ownedFiles = @()
foreach ($file in Get-ChildItem -LiteralPath $installRoot -File -Recurse -Force) {
    if (($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
    $relative = $file.FullName.Substring($installRoot.TrimEnd('\').Length).TrimStart('\')
    if ($protectedDirectories -contains (($relative -split '[\\/]')[0].ToLowerInvariant())) { continue }
    $ownedFiles += [pscustomobject]@{ relative_path=$relative; bytes=[int64]$file.Length; last_write_utc_ticks=[int64]$file.LastWriteTimeUtc.Ticks }
}
[pscustomobject]@{schema=1;product='Director-Agent';updated_at_utc=[DateTime]::UtcNow.ToString('o');owned_files=$ownedFiles} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $configDir 'install-owned-files.json') -Encoding UTF8

$installed = Get-Item -LiteralPath $pythonExe
Write-Host "Director Agent environment ready: $($installed.FullName)"
Write-Host "Model storage directory: $modelRoot"
Write-Host "Shared GPU coordinator: $resourceRoot"
Write-Host ("Reusable model directories: {0}; indexed weight files: {1}" -f $reuseModelRoots.Count, $reuseInventory.Count)
Write-Host "Media tools inventory: $mediaInventoryPath"
Write-Host 'No models were downloaded and no services were started.'
