$ErrorActionPreference = 'Stop'
$backupRoot = $PSScriptRoot
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
$repoRoot = $manifest.repository_root
foreach ($relative in $manifest.files) {
  $source = Join-Path $backupRoot (Join-Path 'original' $relative)
  $destination = Join-Path $repoRoot $relative
  if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw "Backup file missing: $relative" }
  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destination) | Out-Null
  Copy-Item -LiteralPath $source -Destination $destination -Force
  Write-Output "Restored $relative"
}
