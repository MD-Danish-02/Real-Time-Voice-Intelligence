param([switch]$WhatIf)
$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -Raw -LiteralPath (Join-Path $backupRoot 'manifest.json') | ConvertFrom-Json
$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $backupRoot $manifest.repository_root))
foreach ($entry in $manifest.files) {
  $source = Join-Path $backupRoot $entry.path
  $destination = Join-Path $repoRoot $entry.path
  if (-not (Test-Path -LiteralPath $source)) { throw "Backup copy missing: $($entry.path)" }
  if ($WhatIf) { Write-Output "Would restore $($entry.path)"; continue }
  New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force | Out-Null
  Copy-Item -LiteralPath $source -Destination $destination -Force
  Write-Output "Restored $($entry.path)"
}
