param([string]$InstallDir = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
$marker = Join-Path $root 'config\installation.json'
$ownership = Join-Path $root 'config\install-owned-files.json'
if (-not (Test-Path -LiteralPath $marker -PathType Leaf) -or -not (Test-Path -LiteralPath $ownership -PathType Leaf)) { throw 'Install record or ownership manifest is missing; refusing to guess which files are safe to remove.' }
$manifest = Get-Content -LiteralPath $ownership -Raw | ConvertFrom-Json
$removed = 0; $preserved = 0
foreach ($entry in $manifest.owned_files) {
    $relative = [string]$entry.relative_path
    if (-not $relative -or [IO.Path]::IsPathRooted($relative) -or $relative -match '(^|[\\/])\.\.([\\/]|$)') { throw "Unsafe path in ownership manifest: $relative" }
    $target = [IO.Path]::GetFullPath((Join-Path $root $relative))
    if (-not $target.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw "Ownership path escapes installation directory: $relative" }
    if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { continue }
    $file = Get-Item -LiteralPath $target -Force
    if (($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { $preserved++; continue }
    if ([int64]$file.Length -ne [int64]$entry.bytes -or $file.LastWriteTimeUtc.Ticks -ne [int64]$entry.last_write_utc_ticks) { $preserved++; continue }
    Remove-Item -LiteralPath $target -Force
    $removed++
}
Write-Host "Agent program files removed: $removed; changed/linked files preserved: $preserved. User data, models, configuration, logs, assets and output directories were kept under $root."
