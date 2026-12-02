[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$ProgramRoot,
    [Parameter(Mandatory)] [string]$ModelRoot,
    [Parameter(Mandatory)] [string]$ConfigRoot,
    [string]$VoiceStudioUrl,
    [switch]$VerifyModelHashes
)

$ErrorActionPreference = 'Stop'
$ProgramRoot = [IO.Path]::GetFullPath($ProgramRoot)
$ModelRoot = [IO.Path]::GetFullPath($ModelRoot)
$ConfigRoot = [IO.Path]::GetFullPath($ConfigRoot)
$configPath = Join-Path $ConfigRoot 'optional-modules.json'
$config = if (Test-Path -LiteralPath $configPath -PathType Leaf) { Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json } else { [pscustomobject]@{} }
if (-not $VoiceStudioUrl) { $VoiceStudioUrl = if ($config.voiceStudio.baseUrl) { [string]$config.voiceStudio.baseUrl } else { 'http://127.0.0.1:3900' } }

function Get-HttpState([string]$Url) {
    try {
        $response = Invoke-WebRequest -Uri $Url -Method Get -TimeoutSec 3 -UseBasicParsing
        return [pscustomobject]@{ reachable=$true; status=[int]$response.StatusCode; error=$null }
    } catch {
        $status = $null
        if ($_.Exception.Response) { try { $status = [int]$_.Exception.Response.StatusCode } catch {} }
        return [pscustomobject]@{ reachable=$false; status=$status; error=$_.Exception.Message }
    }
}

function Get-VoiceStudioRegistration {
    $uninstallRoots = @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    foreach ($root in $uninstallRoots) {
        foreach ($entry in @(Get-ItemProperty -Path $root -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -match '^VoiceStudio($|\s)' })) {
            $exe = $null
            if ($entry.DisplayIcon) {
                $match = [regex]::Match([string]$entry.DisplayIcon, '^"?(.+?\.exe)"?(?:,\d+)?$')
                if ($match.Success) { $exe = $match.Groups[1].Value }
            }
            if (-not $exe -and $entry.InstallLocation) { $exe = Join-Path ([string]$entry.InstallLocation) 'VoiceStudio.exe' }
            return [pscustomobject]@{ found=$true; displayName=[string]$entry.DisplayName; version=[string]$entry.DisplayVersion; installLocation=[string]$entry.InstallLocation; executable=$exe; executableExists=($exe -and (Test-Path -LiteralPath $exe -PathType Leaf)) }
        }
    }
    return [pscustomobject]@{ found=$false; displayName=$null; version=$null; installLocation=$null; executable=$null; executableExists=$false }
}

$voiceInstall = Get-VoiceStudioRegistration
$health = Get-HttpState "$($VoiceStudioUrl.TrimEnd('/'))/health"
$openapi = Get-HttpState "$($VoiceStudioUrl.TrimEnd('/'))/openapi.json"
$voiceModels = $null
$modelsError = $null
try { $voiceModels = Invoke-RestMethod -Uri "$($VoiceStudioUrl.TrimEnd('/'))/models" -Method Get -TimeoutSec 4 } catch { $modelsError = $_.Exception.Message }
$voiceInstallStatus = $null
$statusError = $null
try { $voiceInstallStatus = Invoke-RestMethod -Uri "$($VoiceStudioUrl.TrimEnd('/'))/models/install/status" -Method Get -TimeoutSec 4 } catch { $statusError = $_.Exception.Message }
$voiceState = if (-not $voiceInstall.found) { 'not_installed' } elseif (-not $health.reachable) { 'installed_api_not_ready' } elseif (-not $openapi.reachable -or $null -eq $voiceModels) { 'api_partial_or_auth_required' } else { 'api_ready_check_model_state' }

$blenderPath = if ($config.blender.executable) { [string]$config.blender.executable } else { $null }
if (-not $blenderPath) { $command = Get-Command blender.exe -ErrorAction SilentlyContinue; if ($command) { $blenderPath = $command.Source } }
$blenderState = if ($blenderPath -and (Test-Path -LiteralPath $blenderPath -PathType Leaf)) { 'executable_present_version_not_run' } else { 'not_detected' }

$pythonPath = if ($config.hunyuan.python) { [string]$config.hunyuan.python } else { Join-Path $ProgramRoot '3d-runtime\hunyuan\Scripts\python.exe' }
$hunyuanSource = if ($config.hunyuan.source) { [string]$config.hunyuan.source } else { Join-Path $ProgramRoot '3d-tools\Hunyuan3D-2.1' }
$tripoSource = if ($config.triposg.source) { [string]$config.triposg.source } else { Join-Path $ProgramRoot '3d-tools\TripoSG' }
$hunyuanState = if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) { 'runtime_missing' } elseif (-not (Test-Path -LiteralPath $hunyuanSource -PathType Container)) { 'source_missing' } elseif (-not (Test-Path -LiteralPath $tripoSource -PathType Container)) { 'triposg_source_missing' } else { 'paths_present_package_and_api_check_required' }

$manifestPath = Join-Path $PSScriptRoot 'director-3d-production-model-components.json'
$assetStates = @()
if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    foreach ($item in @($manifest.components | Where-Object { $_.required_by_default -eq $true })) {
        $root = if ($item.install_root -eq 'program') { $ProgramRoot } else { $ModelRoot }
        $path = Join-Path $root ([string]$item.install_relative_path)
        $exists = Test-Path -LiteralPath $path -PathType Leaf
        $length = if ($exists) { [int64](Get-Item -LiteralPath $path).Length } else { 0L }
        $valid = $false
        $hash = $null
        if ($exists -and $length -eq [int64]$item.size_bytes -and $VerifyModelHashes) {
            $hash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
            $valid = $hash -eq ([string]$item.sha256).ToLowerInvariant()
        }
        $state = if (-not $exists) { 'missing' } elseif ($length -ne [int64]$item.size_bytes) { 'wrong_size' } elseif (-not $VerifyModelHashes) { 'present_hash_not_checked' } elseif ($valid) { 'verified' } else { 'hash_mismatch' }
        $assetStates += [pscustomobject]@{ id=$item.id; name=$item.name; path=$path; state=$state; expected_bytes=[int64]$item.size_bytes; actual_bytes=$length; sha256=$hash; license_id=$item.license_id; license_acceptance_required=[bool]$item.license_acceptance_required }
    }
}

[ordered]@{
    schema='director-optional-readiness-v1'
    generated_at_utc=[DateTime]::UtcNow.ToString('o')
    program_root=$ProgramRoot
    model_root=$ModelRoot
    config_path=$configPath
    voiceStudio=[ordered]@{ state=$voiceState; registration=$voiceInstall; base_url=$VoiceStudioUrl; health=$health; openapi=$openapi; models=$voiceModels; models_error=$modelsError; install_status=$voiceInstallStatus; install_status_error=$statusError }
    blender=[ordered]@{ state=$blenderState; executable=$blenderPath }
    hunyuan=[ordered]@{ state=$hunyuanState; python=$pythonPath; source=$hunyuanSource; shape_url=if($config.hunyuan.shapeUrl){$config.hunyuan.shapeUrl}else{'http://127.0.0.1:7860'}; paint_url=if($config.hunyuan.paintUrl){$config.hunyuan.paintUrl}else{'http://127.0.0.1:7862'}; gpu_inference='NOT_TESTED_BY_READINESS_CHECK' }
    triposg=[ordered]@{ source=$tripoSource; ui_url=if($config.triposg.baseUrl){$config.triposg.baseUrl}else{'http://127.0.0.1:7863'}; state=if(Test-Path -LiteralPath $tripoSource -PathType Container){'source_present_runtime_not_checked'}else{'not_detected'} }
    models=$assetStates
    note='Read-only status probe. It does not start services, load models, install software, or change configuration.'
} | ConvertTo-Json -Depth 12
