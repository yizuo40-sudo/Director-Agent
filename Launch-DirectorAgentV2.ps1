$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $root 'data\logs'
$url = 'http://127.0.0.1:8790/'
if (-not (Test-Path -LiteralPath $python)) { throw 'Director Agent V2 runtime is missing. Run install.ps1.' }
$installConfig = Join-Path $root 'config\installation.json'
if (Test-Path -LiteralPath $installConfig) {
    $settings = Get-Content -LiteralPath $installConfig -Raw | ConvertFrom-Json
    if (-not $env:DIRECTOR_MODEL_DIR -and $settings.model_dir) { $env:DIRECTOR_MODEL_DIR = [string]$settings.model_dir }
    if (-not $env:DIRECTOR_RESOURCE_HOME -and $settings.resource_home) { $env:DIRECTOR_RESOURCE_HOME = [string]$settings.resource_home }
    if (-not $env:DIRECTOR_V2_WORKBENCH_URL -and $settings.workbench_url) { $env:DIRECTOR_V2_WORKBENCH_URL = [string]$settings.workbench_url }
    if (-not $env:DIRECTOR_V2_WORKBENCH_TOKEN_FILE -and $settings.workbench_token_file) { $env:DIRECTOR_V2_WORKBENCH_TOKEN_FILE = [string]$settings.workbench_token_file }
    if (-not $env:DIRECTOR_OLLAMA_EXE -and $settings.ollama_exe) { $env:DIRECTOR_OLLAMA_EXE = [string]$settings.ollama_exe }
    if (-not $env:DIRECTOR_V2_FFMPEG -and $settings.ffmpeg_exe) { $env:DIRECTOR_V2_FFMPEG = [string]$settings.ffmpeg_exe }
    if (-not $env:DIRECTOR_PERSON_REGION_MODEL -and $settings.person_region_model) { $env:DIRECTOR_PERSON_REGION_MODEL = [string]$settings.person_region_model }
}
if (-not $env:DIRECTOR_RESOURCE_HOME) { $env:DIRECTOR_RESOURCE_HOME = Join-Path $env:LOCALAPPDATA 'DirectorProduction\ResourceCoordinator' }
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$env:DIRECTOR_V2_HOME = Join-Path $root 'data'
# Some managed shells inject a non-existent loopback proxy. Never pass that
# sentinel to the user's local web research process.
foreach ($proxyName in @('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY')) {
    $value = [Environment]::GetEnvironmentVariable($proxyName)
    if ($value -match '^https?://127\.0\.0\.1:9/?$') {
        [Environment]::SetEnvironmentVariable($proxyName, $null)
    }
}

function Test-LocalApi([string]$uri) {
    try { $null = Invoke-RestMethod -Uri $uri -TimeoutSec 3; return $true }
    catch { return $false }
}

if (-not (Test-LocalApi 'http://127.0.0.1:11435/api/version')) {
    $ollama = $env:DIRECTOR_OLLAMA_EXE
    if (-not $ollama) { $ollama = (Get-Command ollama.exe -ErrorAction Stop).Source }
    $env:OLLAMA_HOST = '127.0.0.1:11435'
    if (-not $env:DIRECTOR_MODEL_DIR) { $env:DIRECTOR_MODEL_DIR = Join-Path $root 'data\models' }
    New-Item -ItemType Directory -Force -Path $env:DIRECTOR_MODEL_DIR | Out-Null
    $env:OLLAMA_MODELS = $env:DIRECTOR_MODEL_DIR
    $env:OLLAMA_NUM_PARALLEL = '1'
    $env:OLLAMA_MAX_LOADED_MODELS = '1'
    Start-Process -FilePath $ollama -ArgumentList @('serve') -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logDir 'ollama-11435.out.log') -RedirectStandardError (Join-Path $logDir 'ollama-11435.err.log') | Out-Null
    for ($attempt = 0; $attempt -lt 60 -and -not (Test-LocalApi 'http://127.0.0.1:11435/api/version'); $attempt++) { Start-Sleep -Milliseconds 500 }
    if (-not (Test-LocalApi 'http://127.0.0.1:11435/api/version')) { throw 'Ollama 11435 did not start; check data\logs.' }
}

if (-not (Test-LocalApi 'http://127.0.0.1:18790/health')) {
    $bridgeStart = $env:DIRECTOR_BRIDGE_START_SCRIPT
    if (-not $bridgeStart) { $bridgeStart = Join-Path $root 'integrations\DirectorBridge\Start-DirectorBridge.ps1' }
    if (-not (Test-Path -LiteralPath $bridgeStart)) { throw 'Director Bridge start script is missing. Set DIRECTOR_BRIDGE_START_SCRIPT to its installed path.' }
    & $bridgeStart
}

$portable = $env:DIRECTOR_COMFY_HOME
if (-not $portable) { $portable = Join-Path $root 'runtime\ComfyUI_windows_portable' }
$env:DIRECTOR_COMFY_HOME = $portable
if (-not $env:DIRECTOR_COMFY_PYTHON) { $env:DIRECTOR_COMFY_PYTHON = Join-Path $portable 'python_embeded\python.exe' }
if (-not (Test-LocalApi 'http://127.0.0.1:8188/queue')) {
    $comfy = Join-Path $portable 'ComfyUI'
    $runtime = $env:DIRECTOR_COMFY_RUNTIME
    if (-not $runtime) { $runtime = Join-Path $root 'data\comfy' }
    if (-not (Test-Path -LiteralPath (Join-Path $comfy 'main.py'))) { throw 'ComfyUI runtime is missing. Set DIRECTOR_COMFY_HOME or install ComfyUI under runtime.' }
    foreach ($folder in @('input','output','temp','user')) { New-Item -ItemType Directory -Force -Path (Join-Path $runtime $folder) | Out-Null }
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PYTHONUTF8 = '1'
    # Match the proven H3 pread loader used by the Workbench cold-start path.
    $env:COMFY_H3_UNET_PREAD = '1'
    Start-Process -FilePath (Join-Path $portable 'python_embeded\python.exe') -WorkingDirectory $comfy -WindowStyle Hidden -ArgumentList @(
        '-s', (Join-Path $comfy 'main.py'), '--windows-standalone-build', '--listen', '127.0.0.1', '--port', '8188',
        '--input-directory', (Join-Path $runtime 'input'), '--output-directory', (Join-Path $runtime 'output'),
        '--temp-directory', (Join-Path $runtime 'temp'), '--user-directory', (Join-Path $runtime 'user'),
        '--disable-async-offload', '--disable-dynamic-vram', '--disable-pinned-memory')
    for ($attempt = 0; $attempt -lt 240 -and -not (Test-LocalApi 'http://127.0.0.1:8188/queue'); $attempt++) { Start-Sleep -Milliseconds 500 }
    if (-not (Test-LocalApi 'http://127.0.0.1:8188/queue')) { throw 'ComfyUI 8188 did not start; check ComfyUI logs.' }
}

function Test-DirectorV2 {
    try {
        $health = Invoke-RestMethod -Uri ($url + 'api/health') -TimeoutSec 2
        return ($health.ok -eq $true -and $health.component -eq 'director-v2')
    } catch { return $false }
}

# A per-port Windows mutex makes repeated desktop launches safe. The watchdog
# adopts an existing API and only starts another after the listening port closes.
$supervisorScript = Join-Path $root 'Supervise-DirectorAgentV2.py'
Start-Process -FilePath $python -ArgumentList @('-X', 'faulthandler', ('"' + $supervisorScript + '"')) -WorkingDirectory $root -WindowStyle Hidden | Out-Null

if (-not (Test-DirectorV2)) {
    $ready = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        if (Test-DirectorV2) { $ready = $true; break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $ready) {
        $errorLog = Join-Path $logDir 'supervisor.log'
        throw "Director Agent V2 failed to start. Check $errorLog"
    }
}
Start-Process -FilePath $url
