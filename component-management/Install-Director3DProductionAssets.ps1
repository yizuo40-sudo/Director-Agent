[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$ModelRoot,
    [Parameter(Mandatory)] [string]$ProgramRoot,
    [Parameter(Mandatory)] [string]$ConfigRoot,
    [string]$HunyuanSourceDir,
    [string]$TripoSourceDir,
    [string]$RuntimePython,
    [string]$BlenderExe,
    [string[]]$ComponentId = @(),
    [string[]]$ReuseModelDirs = @(),
    [AllowEmptyCollection()] [string[]]$AcceptedLicense = @(),
    [switch]$AllProduction3D
)
$ErrorActionPreference = 'Stop'
$ModelRoot = [IO.Path]::GetFullPath($ModelRoot)
$ProgramRoot = [IO.Path]::GetFullPath($ProgramRoot)
$ConfigRoot = [IO.Path]::GetFullPath($ConfigRoot)
$manifestPath = Join-Path $PSScriptRoot 'director-3d-production-model-components.json'
$managerPath = Join-Path $PSScriptRoot 'Install-DirectorComponents.ps1'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw "3D_MANIFEST_NOT_FOUND|$manifestPath" }
if (-not (Test-Path -LiteralPath $managerPath -PathType Leaf)) { throw "COMPONENT_MANAGER_NOT_FOUND|$managerPath" }
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$selected = if ($AllProduction3D) { @($manifest.components | Where-Object { $_.required_by_default }) } else { @($manifest.components | Where-Object { $ComponentId -contains $_.id }) }
if ($selected.Count -eq 0) { throw 'NO_3D_COMPONENTS_SELECTED' }
$missingConsent = @($selected | Where-Object { $_.license_acceptance_required -and $AcceptedLicense -notcontains [string]$_.license_id } | Select-Object -ExpandProperty license_id -Unique)
if ($missingConsent.Count) { throw "LICENSE_ACCEPTANCE_REQUIRED|$($missingConsent -join ',')|Review pinned license documents before selecting these components." }
$managerParams = @{ ManifestPath=$manifestPath; ModelRoot=$ModelRoot; ProgramRoot=$ProgramRoot }
if ($AllProduction3D) { $managerParams.AllRequired=$true } else { $managerParams.ComponentId=$ComponentId }
if ($AcceptedLicense.Count) { $managerParams.AcceptedLicense=$AcceptedLicense }
if ($ReuseModelDirs.Count) { $managerParams.ReuseModelDirs=$ReuseModelDirs }
& $managerPath @managerParams

$assetStates = foreach ($item in $selected) {
    $base = if ($item.install_root -eq 'program') { $ProgramRoot } else { $ModelRoot }
    $path = Join-Path $base ([string]$item.install_relative_path)
    $exists = Test-Path -LiteralPath $path -PathType Leaf
    $bytes = if ($exists) { [int64](Get-Item -LiteralPath $path).Length } else { 0L }
    $sha = if ($exists -and $bytes -eq [int64]$item.size_bytes) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() } else { $null }
    [pscustomobject]@{ id=$item.id; path=$path; expected_bytes=[int64]$item.size_bytes; actual_bytes=$bytes; sha256=$sha; verified=($bytes -eq [int64]$item.size_bytes -and $sha -eq [string]$item.sha256) }
}
$expectedPackages = [ordered]@{
    torch='2.5.1+cu124'; torchvision='0.20.1+cu124'; torchaudio='2.5.1+cu124'; diffusers='0.30.0'; transformers='4.46.0'; gradio='5.33.0'; open3d='0.18.0'; trimesh='4.4.7'; 'scikit-image'='0.24.0'; 'huggingface-hub'='0.30.2'; accelerate='1.1.1'; numpy='1.24.4'; 'rembg'='2.0.65'
}
$runtime = [pscustomobject]@{ detected=$false; python=$RuntimePython; packages=@{}; exact_environment_match=$false; gpu_started=$false }
if ($RuntimePython -and (Test-Path -LiteralPath $RuntimePython -PathType Leaf)) {
    $probe = 'import importlib.metadata as m,json; names='+($expectedPackages.Keys | ConvertTo-Json -Compress)+'; print(json.dumps({n:(next((d.version for d in m.distributions() if (d.metadata.get("Name") or "").lower()==n.lower()),None)) for n in names}))'
    $raw = & $RuntimePython -I -c $probe 2>&1
    if ($LASTEXITCODE -eq 0) {
        $found = $raw | ConvertFrom-Json
        $matches = $true
        foreach ($name in $expectedPackages.Keys) { if ([string]$found.$name -ne [string]$expectedPackages[$name]) { $matches=$false } }
        $runtime = [pscustomobject]@{ detected=$true; python=[IO.Path]::GetFullPath($RuntimePython); packages=$found; exact_environment_match=$matches; gpu_started=$false }
    }
}
$blender = [pscustomobject]@{ detected=$false; path=$BlenderExe; version=$null }
if ($BlenderExe -and (Test-Path -LiteralPath $BlenderExe -PathType Leaf)) {
    $v = @(& $BlenderExe --version 2>&1)
    $firstVersionLine = [string]$v[0]
    $blender = [pscustomobject]@{ detected=($firstVersionLine -match '^Blender [0-9]'); path=[IO.Path]::GetFullPath($BlenderExe); version=$firstVersionLine }
}
$sources = [ordered]@{ hunyuan=$HunyuanSourceDir; hunyuan_exists=($HunyuanSourceDir -and (Test-Path -LiteralPath $HunyuanSourceDir -PathType Container)); triposg=$TripoSourceDir; triposg_exists=($TripoSourceDir -and (Test-Path -LiteralPath $TripoSourceDir -PathType Container)) }
$assetsOk = @($assetStates | Where-Object { -not $_.verified }).Count -eq 0
$runtimeOk = $runtime.detected -and $runtime.exact_environment_match -and $blender.detected -and $sources.hunyuan_exists -and $sources.triposg_exists
$ready = $assetsOk -and $runtimeOk
$configDir = Join-Path $ConfigRoot '.director-3d'
$null = New-Item -ItemType Directory -Force -Path $configDir
$result = [ordered]@{
    schema_version=1; generated_at_utc=[DateTime]::UtcNow.ToString('o'); manifest_id=$manifest.manifest_id; selected_component_count=$selected.Count
    assets_verified=$assetsOk; selected_assets=$assetStates; install_config=@{ HF_HOME=(Join-Path $ModelRoot 'cache\huggingface'); HY3DGEN_MODELS=(Join-Path $ModelRoot 'cache\hy3dgen'); U2NET_HOME=(Join-Path $ModelRoot 'cache\u2net'); REAL_ESRGAN=(Join-Path $ProgramRoot '3d-tools\Hunyuan3D-2.1\hy3dpaint\ckpt\RealESRGAN_x4plus.pth') }
    blender=$blender; python_runtime=$runtime; source_roots=$sources; gpu_inference='NOT_TESTED_GPU_NOT_STARTED'; ready=$ready
    status=if ($ready) { 'RUNTIME_AND_MODEL_FILES_PRESENT_GPU_INFERENCE_STILL_NOT_TESTED' } else { 'PARTIAL_RUNTIME_OR_SOURCE_OR_ASSETS_MISSING' }
}
$result | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $configDir 'production-readiness.json') -Encoding utf8
$result | ConvertTo-Json -Depth 12
