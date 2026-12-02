[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$ModelRoot,
    [string[]]$ReuseModelDirs = @(),
    [string]$ConfigRoot,
    [string]$BlenderExe,
    [string]$RuntimePython
)
$ErrorActionPreference = 'Stop'
$ModelRoot = [IO.Path]::GetFullPath($ModelRoot)
$manifest = Join-Path $PSScriptRoot 'triposg-3d-model-components.json'
$manager = Join-Path $PSScriptRoot 'Install-DirectorComponents.ps1'
if (-not (Test-Path -LiteralPath $manifest -PathType Leaf)) { throw "3D_MODEL_MANIFEST_MISSING|$manifest" }
if (-not (Test-Path -LiteralPath $manager -PathType Leaf)) { throw "COMPONENT_MANAGER_MISSING|$manager" }
$args = @('-NoProfile','-ExecutionPolicy','RemoteSigned','-File',$manager,'-ManifestPath',$manifest,'-ModelRoot',$ModelRoot,'-AllRequired')
if ($ReuseModelDirs.Count) { $args += @('-ReuseModelDirs') + $ReuseModelDirs }
& powershell.exe @args
if ($LASTEXITCODE -ne 0) { throw "TRIPOSG_ASSET_INSTALL_FAILED|exit=$LASTEXITCODE" }

$items = @((Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).components)
$assetStates = foreach ($item in $items) {
    $path = Join-Path $ModelRoot ([string]$item.install_relative_path)
    $exists = Test-Path -LiteralPath $path -PathType Leaf
    $sizeOk = $exists -and (Get-Item -LiteralPath $path).Length -eq [int64]$item.size_bytes
    $hash = if ($sizeOk) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() } else { $null }
    [pscustomobject]@{ id=$item.id; path=$path; size_bytes=[int64]$item.size_bytes; installed=$sizeOk; sha256=$hash; verified=($sizeOk -and $hash -eq [string]$item.sha256) }
}
$blender = [pscustomobject]@{ detected=$false; path=$BlenderExe; version=$null }
if ($BlenderExe -and (Test-Path -LiteralPath $BlenderExe -PathType Leaf)) {
    $versionText = (& $BlenderExe --version 2>&1 | Select-Object -First 1)
    $blender = [pscustomobject]@{ detected=($LASTEXITCODE -eq 0 -and $versionText -match '^Blender '); path=[IO.Path]::GetFullPath($BlenderExe); version=[string]$versionText }
}
$runtime = [pscustomobject]@{ detected=$false; python=$RuntimePython; packages=@(); gpu_started=$false }
if ($RuntimePython -and (Test-Path -LiteralPath $RuntimePython -PathType Leaf)) {
    $probe = 'import importlib.metadata as m,json; names=["torch","diffusers","transformers","gradio","trimesh","scikit-image"]; print(json.dumps({n:(m.version(n) if any(d.metadata.get("Name","").lower()==n.lower() for d in m.distributions()) else None) for n in names}))'
    $probeOut = & $RuntimePython -I -c $probe 2>&1
    if ($LASTEXITCODE -eq 0) { $runtime = [pscustomobject]@{ detected=$true; python=[IO.Path]::GetFullPath($RuntimePython); packages=($probeOut | ConvertFrom-Json); gpu_started=$false } }
}
$missingAssets = @($assetStates | Where-Object { -not $_.verified })
$runtimeReady = $runtime.detected -and @('torch','diffusers','transformers','gradio','trimesh','scikit-image' | Where-Object { -not $runtime.packages.$_ }).Count -eq 0
$ready = $missingAssets.Count -eq 0 -and $runtimeReady -and $blender.detected
$result = [ordered]@{
    schema_version=1; checked_at_utc=[DateTime]::UtcNow.ToString('o'); product='Director 3D'; model='VAST-AI/TripoSG'; revision='2c1c516d22d58db486a058d98d31bb6177344e06'
    assets_verified=($missingAssets.Count -eq 0); assets=$assetStates; model_download_bytes=[int64](($items | Measure-Object -Property size_bytes -Sum).Sum)
    blender=$blender; python_runtime=$runtime; inference='NOT_TESTED_GPU_NOT_STARTED'; ready=$ready
    status=if ($ready) { 'READY_FOR_EXTERNAL_GPU_ACCEPTANCE' } else { 'PARTIAL_ASSETS_OR_RUNTIME_MISSING' }
}
$configRootPath = if ($ConfigRoot) { [IO.Path]::GetFullPath($ConfigRoot) } else { $ModelRoot }
$configDir = Join-Path $configRootPath '.director-3d'
$null = New-Item -ItemType Directory -Force -Path $configDir
$result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $configDir 'installation-readiness.json') -Encoding utf8
$result | ConvertTo-Json -Depth 8
if (-not $ready) { Write-Output '3D_STATUS|PARTIAL|Model assets can be installed independently; source/runtime are not declared production-ready.' }
