$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'manifest.json') -Raw | ConvertFrom-Json
foreach ($entry in $manifest.entries) {
  $target = [System.IO.Path]::GetFullPath((Join-Path $root $entry.path))
  if (-not $target.StartsWith($root + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to restore outside the repository: $($entry.path)"
  }
  if ($entry.original_exists) {
    $snapshot = Join-Path (Join-Path $PSScriptRoot 'originals') $entry.path
    if (-not (Test-Path -LiteralPath $snapshot)) { throw "Backup copy missing: $($entry.path)" }
    New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
    Copy-Item -LiteralPath $snapshot -Destination $target -Force
  } elseif (Test-Path -LiteralPath $target) {
    Remove-Item -LiteralPath $target -Force
  }
}
Write-Output "Restored pre-edit files from $PSScriptRoot"
