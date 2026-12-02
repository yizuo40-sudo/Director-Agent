[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$ManifestPath,
    [Parameter(Mandatory)] [string]$ModelRoot,
    [string]$ProgramRoot,
    [string]$AgentConfigPath,
    [string]$OutputPath
)
$ErrorActionPreference = 'Stop'
$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
if ($null -eq $manifest.components) { throw 'Invalid component manifest: components array missing.' }
function Get-Sha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path); $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose(); $stream.Dispose() }
}
$checks = foreach ($component in $manifest.components) {
    $base = if ($component.install_root -eq 'program') { $ProgramRoot } else { $ModelRoot }
    if ([string]::IsNullOrWhiteSpace($base)) {
        [pscustomobject]@{ id=$component.id; name=$component.name; state='missing'; path=$null; expected_bytes=[int64]$component.size_bytes; actual_bytes=$null; sha256=$null; reason='INSTALL_ROOT_NOT_CONFIGURED' }
        continue
    }
    $path = Join-Path $base ([string]$component.install_relative_path)
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        $partial = Test-Path -LiteralPath ($path + '.partial') -PathType Leaf
        [pscustomobject]@{ id=$component.id; name=$component.name; state=$(if($partial){'missing_download_in_progress'}else{'missing'}); path=$path; expected_bytes=[int64]$component.size_bytes; actual_bytes=$null; sha256=$null; reason=$(if($partial){'PARTIAL_DOWNLOAD_CAN_RESUME'}else{'NOT_FOUND'}) }
        continue
    }
    $file = Get-Item -LiteralPath $path
    if ([int64]$file.Length -ne [int64]$component.size_bytes) {
        [pscustomobject]@{ id=$component.id; name=$component.name; state='configuration_error'; path=$path; expected_bytes=[int64]$component.size_bytes; actual_bytes=[int64]$file.Length; sha256=$null; reason='SIZE_MISMATCH' }
        continue
    }
    $actual = Get-Sha256 $path
    $expected = ([string]$component.sha256).ToLowerInvariant()
    if ($actual -ne $expected) {
        [pscustomobject]@{ id=$component.id; name=$component.name; state='configuration_error'; path=$path; expected_bytes=[int64]$component.size_bytes; actual_bytes=[int64]$file.Length; sha256=$actual; reason='SHA256_MISMATCH' }
        continue
    }
    $state = if ([string]$component.status -match 'hardware_inference_unverified') { 'installed_verified_gpu_acceptance_pending' } else { 'installed_verified' }
    [pscustomobject]@{ id=$component.id; name=$component.name; state=$state; path=$path; expected_bytes=[int64]$component.size_bytes; actual_bytes=[int64]$file.Length; sha256=$actual; reason=$component.status }
}
$agentState = 'not_checked'
if ($AgentConfigPath) {
    if (-not (Test-Path -LiteralPath $AgentConfigPath -PathType Leaf)) { $agentState='configuration_error' }
    else {
        try {
            $cfg = Get-Content -LiteralPath $AgentConfigPath -Raw | ConvertFrom-Json
            if ($cfg.ollama_model -and $cfg.ollama_models_root -and $cfg.ollama_base_url) { $agentState='configured_service_not_started' }
            else { $agentState='configuration_error' }
        } catch { $agentState='configuration_error' }
    }
}
$states = @($checks | Group-Object state | ForEach-Object { [pscustomobject]@{ state=$_.Name; count=$_.Count } })
$result = [pscustomobject]@{
    schema='director-production-readiness-v1'
    generated_utc=[DateTime]::UtcNow.ToString('o')
    manifest=(Resolve-Path -LiteralPath $ManifestPath).Path
    roots=[pscustomobject]@{ model=(Resolve-Path -LiteralPath $ModelRoot -ErrorAction SilentlyContinue).Path; program=$ProgramRoot }
    summary=[pscustomobject]@{ components=$checks.Count; states=$states; agent_configuration=$agentState; inference_started=$false; gpu_acceptance='pending_external_hardware_test' }
    components=@($checks)
}
$json = $result | ConvertTo-Json -Depth 8
if ($OutputPath) { $parent=Split-Path -Parent $OutputPath; if($parent){New-Item -ItemType Directory -Force -Path $parent|Out-Null}; Set-Content -LiteralPath $OutputPath -Value $json -Encoding UTF8 }
$json
