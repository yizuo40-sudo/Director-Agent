$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) { throw "请先运行 .\install.ps1" }
if (-not $env:DIRECTOR_V2_HOME) { $env:DIRECTOR_V2_HOME = Join-Path $root "data" }
& $pythonExe -m uvicorn director_v2.api:app --host 127.0.0.1 --port 8790
