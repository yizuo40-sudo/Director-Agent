[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidateSet('VoiceStudio','Blender','Hunyuan3DAssets','TripoSGAssets')] [string]$ModuleId,
    [Parameter(Mandatory)] [ValidateSet('Detect','InstallOrRepair')] [string]$Action,
    [Parameter(Mandatory)] [string]$ProgramRoot,
    [Parameter(Mandatory)] [string]$ModelRoot,
    [Parameter(Mandatory)] [string]$ConfigRoot,
    [AllowEmptyCollection()] [string[]]$AcceptedLicense = @(),
    [switch]$LaunchVendorInstaller
)

$ErrorActionPreference = 'Stop'
$ProgramRoot = [IO.Path]::GetFullPath($ProgramRoot)
$ModelRoot = [IO.Path]::GetFullPath($ModelRoot)
$ConfigRoot = [IO.Path]::GetFullPath($ConfigRoot)
$genericInstaller = Join-Path $PSScriptRoot 'Install-DirectorComponents.ps1'
$voiceManifestPath = Join-Path $PSScriptRoot 'voicestudio-0.5.6-component-manifest.json'
$blenderManifestPath = Join-Path $PSScriptRoot 'blender-5.2.3-component-manifest.json'
$threeDManifestPath = Join-Path $PSScriptRoot 'director-3d-production-model-components.json'
$threeDInstaller = Join-Path $PSScriptRoot 'Install-Director3DProductionAssets.ps1'

function Save-OptionalConfig([string]$Name,[pscustomobject]$Value) {
    $null = New-Item -ItemType Directory -Force -Path $ConfigRoot
    $path = Join-Path $ConfigRoot 'optional-modules.json'
    $data = if (Test-Path -LiteralPath $path -PathType Leaf) { Get-Content -LiteralPath $path -Raw | ConvertFrom-Json } else { [pscustomobject]@{} }
    $data | Add-Member -NotePropertyName $Name -NotePropertyValue $Value -Force
    $temp = "$path.partial"
    $data | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $temp -Encoding utf8
    Move-Item -LiteralPath $temp -Destination $path -Force
}

function Get-VoiceStudioRegistration {
    $roots = @('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')
    foreach ($root in $roots) {
        foreach ($entry in @(Get-ItemProperty -Path $root -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -match '^VoiceStudio($|\s)' })) {
            $exe = $null
            if ($entry.DisplayIcon) {
                $match = [regex]::Match([string]$entry.DisplayIcon, '^"?(.+?\.exe)"?(?:,\d+)?$')
                if ($match.Success) { $exe = $match.Groups[1].Value }
            }
            if (-not $exe -and $entry.InstallLocation) { $exe = Join-Path ([string]$entry.InstallLocation) 'VoiceStudio.exe' }
            return [pscustomobject]@{ displayName=[string]$entry.DisplayName; version=[string]$entry.DisplayVersion; installLocation=[string]$entry.InstallLocation; uninstallString=[string]$entry.UninstallString; executable=$exe }
        }
    }
    return $null
}

function Invoke-Download([string]$ManifestPath,[string]$Id) {
    & $genericInstaller -ManifestPath $ManifestPath -ModelRoot $ModelRoot -ProgramRoot $ProgramRoot -ComponentId $Id
    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "COMPONENT_DOWNLOAD_FAILED|$Id|exit=$LASTEXITCODE" }
}

if ($ModuleId -eq 'VoiceStudio') {
    $registration = Get-VoiceStudioRegistration
    $api = [pscustomobject]@{ reachable=$false; url='http://127.0.0.1:3900'; status='not_probed' }
    if ($Action -eq 'Detect') {
        if ($registration) { $state='installed_detected'; if ($registration.version -ne '0.5.6') { $state='installed_version_differs' } }
        else { $state='not_installed' }
        [ordered]@{ module=$ModuleId; action=$Action; state=$state; installation=$registration; api=$api; model_license='OmniVoice pretrained weights are CC-BY-NC and require separate acceptance in VoiceStudio.' } | ConvertTo-Json -Depth 6
        exit 0
    }
    if ($registration) {
        if ($registration.version -eq '0.5.6') { Save-OptionalConfig 'voiceStudio' ([ordered]@{ version='0.5.6'; baseUrl='http://127.0.0.1:3900'; modelRoot=$ModelRoot; executable=$registration.executable; modelAutoInstall=$false; apiState='not_probed' }); [ordered]@{ module=$ModuleId; action=$Action; state='reused_existing'; installation=$registration; api=$api } | ConvertTo-Json -Depth 6; exit 0 }
        throw "EXISTING_INSTALLATION_PRESERVED|VoiceStudio $($registration.version) is registered at '$($registration.installLocation)'. Review or upgrade it manually; this installer will not replace it."
    }
    if ($AcceptedLicense -notcontains 'AGPL-3.0-only') { throw 'LICENSE_ACCEPTANCE_REQUIRED|AGPL-3.0-only|Review the bundled VoiceStudio license before installation.' }
    Invoke-Download $voiceManifestPath 'voicestudio-electron-windows-x64-0.5.6'
    $installer = Join-Path $ProgramRoot 'downloads\VoiceStudio-Electron-0.5.6-win-x64.exe'
    if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) { throw "VERIFIED_INSTALLER_MISSING|$installer" }
    if (-not $LaunchVendorInstaller) { [ordered]@{ module=$ModuleId; action=$Action; state='downloaded_verified_waiting_for_visible_vendor_installer'; installer=$installer; trust='Authenticode is unsigned; Windows trust prompt must remain visible.' } | ConvertTo-Json -Depth 5; exit 0 }
    $process = Start-Process -FilePath $installer -PassThru -Wait
    $after = Get-VoiceStudioRegistration
    if ($after -and $after.version -eq '0.5.6') { Save-OptionalConfig 'voiceStudio' ([ordered]@{ version='0.5.6'; baseUrl='http://127.0.0.1:3900'; modelRoot=$ModelRoot; executable=$after.executable; modelAutoInstall=$false; apiState='not_probed' }) }
    [ordered]@{ module=$ModuleId; action=$Action; state=if($after){'vendor_installer_closed_registration_detected'}else{'vendor_installer_closed_registration_not_detected'}; installer_exit_code=$process.ExitCode; installation=$after; api='NOT_TESTED' } | ConvertTo-Json -Depth 6
    exit 0
}

if ($ModuleId -eq 'Blender') {
    $manifest = Get-Content -LiteralPath $blenderManifestPath -Raw | ConvertFrom-Json
    $item = $manifest.components[0]
    $targetDir = Join-Path $ProgramRoot '3d-tools\Blender-5.2.3'
    $exe = Join-Path $targetDir 'blender-5.2.3-windows-x64\blender.exe'
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { $exe = Join-Path $targetDir 'blender.exe' }
    if ($Action -eq 'Detect') {
        $state = if (Test-Path -LiteralPath $exe -PathType Leaf) { 'executable_present_version_check_required' } else { 'not_detected' }
        [ordered]@{ module=$ModuleId; action=$Action; state=$state; executable=$exe; version_expected=$item.version } | ConvertTo-Json -Depth 4
        exit 0
    }
    $license = [string]$item.license_id
    if ($item.license_acceptance_required -and $AcceptedLicense -notcontains $license) { throw "LICENSE_ACCEPTANCE_REQUIRED|$license|$($item.license_url)" }
    if (Test-Path -LiteralPath $exe -PathType Leaf) { Save-OptionalConfig 'blender' ([ordered]@{ version_expected=[string]$item.version; executable=$exe }); [ordered]@{ module=$ModuleId; action=$Action; state='reused_existing_executable_version_check_required'; executable=$exe } | ConvertTo-Json -Depth 4; exit 0 }
    Invoke-Download $blenderManifestPath 'blender-windows-x64-5.2.3'
    $zip = Join-Path $ProgramRoot 'downloads\blender-5.2.3-windows-x64.zip'
    $null = New-Item -ItemType Directory -Force -Path $targetDir
    Expand-Archive -LiteralPath $zip -DestinationPath $targetDir -Force
    $found = Get-ChildItem -LiteralPath $targetDir -Filter blender.exe -File -Recurse | Select-Object -First 1
    if (-not $found) { throw "BLENDER_EXTRACTION_FAILED|$targetDir" }
    $result = @(& $found.FullName --version 2>&1)
    if ([string]$result[0] -notmatch ('^Blender ' + [regex]::Escape([string]$item.version))) { throw "BLENDER_VERSION_MISMATCH|expected=$($item.version)|actual=$($result[0])" }
    Save-OptionalConfig 'blender' ([ordered]@{ version=[string]$item.version; executable=$found.FullName })
    [ordered]@{ module=$ModuleId; action=$Action; state='installed_from_verified_official_archive'; executable=$found.FullName; version=$result[0] } | ConvertTo-Json -Depth 4
    exit 0
}

if ($ModuleId -in @('Hunyuan3DAssets','TripoSGAssets')) {
    if ($Action -eq 'Detect') {
        $expected = if ($ModuleId -eq 'Hunyuan3DAssets') { 'hunyuan' } else { 'tripo' }
        $selected = @((Get-Content -LiteralPath $threeDManifestPath -Raw | ConvertFrom-Json).components | Where-Object { $_.id -match $expected })
        $present = @($selected | Where-Object { Test-Path -LiteralPath (Join-Path $(if($_.install_root -eq 'program'){$ProgramRoot}else{$ModelRoot}) ([string]$_.install_relative_path)) -PathType Leaf }).Count
        $hunyuan = $null
        [ordered]@{ module=$ModuleId; action=$Action; state='asset_presence_detected_hash_check_on_repair'; expected_count=$selected.Count; present_count=$present; license_ids=@($selected | Where-Object license_acceptance_required | Select-Object -ExpandProperty license_id -Unique) } | ConvertTo-Json -Depth 4
        exit 0
    }
    $ids = @((Get-Content -LiteralPath $threeDManifestPath -Raw | ConvertFrom-Json).components | Where-Object { if($ModuleId -eq 'Hunyuan3DAssets'){$_.id -match 'model-tencent-hunyuan3d-2-1|hunyuan3d-license|hunyuan3d-notice'}else{$_.id -match '^tripo-' } } | Select-Object -ExpandProperty id)
    $installerParams = @{ ModelRoot=$ModelRoot; ProgramRoot=$ProgramRoot; ConfigRoot=$ConfigRoot; ComponentId=$ids; ReuseModelDirs=@($ModelRoot) }
    if ($AcceptedLicense.Count) { $installerParams.AcceptedLicense=$AcceptedLicense }
    & $threeDInstaller @installerParams
    if ($ModuleId -eq 'Hunyuan3DAssets') { Save-OptionalConfig 'hunyuan' ([ordered]@{ modelRoot=$ModelRoot; source=(Join-Path $ProgramRoot '3d-tools\Hunyuan3D-2.1'); python=(Join-Path $ProgramRoot '3d-runtime\hunyuan\Scripts\python.exe'); shapeUrl='http://127.0.0.1:7860'; paintUrl='http://127.0.0.1:7862'; license_id='tencent-hunyuan-community-license'; runtimeState='not_installed_by_asset_module' }) }
    else { Save-OptionalConfig 'triposg' ([ordered]@{ source=(Join-Path $ProgramRoot '3d-tools\TripoSG'); modelRoot=$ModelRoot; uiUrl='http://127.0.0.1:7863'; license_id='MIT' }) }
    exit $LASTEXITCODE
}
