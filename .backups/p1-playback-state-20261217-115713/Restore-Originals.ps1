$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -Raw -LiteralPath (Join-Path $backupRoot 'manifest.json') | ConvertFrom-Json
$repoRoot = (Resolve-Path (Join-Path $backupRoot '..\..')).Path
foreach ($relative in $manifest.files) {
  $source = Join-Path $backupRoot $relative
  $destination = Join-Path $repoRoot $relative
  New-Item -ItemType Directory -Path (Split-Path $destination) -Force | Out-Null
  Copy-Item -LiteralPath $source -Destination $destination -Force
}
