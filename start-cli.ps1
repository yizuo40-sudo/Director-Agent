$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) { throw "请先运行 .\install.ps1" }
if (-not $env:DIRECTOR_V2_HOME) { $env:DIRECTOR_V2_HOME = Join-Path $root "data" }
& $pythonExe -m director_v2.cli @args
