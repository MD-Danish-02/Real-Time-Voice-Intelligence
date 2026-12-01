$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $backupRoot '../..')).Path
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
foreach ($entry in $manifest) {
  $target = Join-Path $repoRoot $entry.Path
  $saved = Join-Path $backupRoot $entry.Backup
  New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
  Copy-Item -LiteralPath $saved -Destination $target -Force
  if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $entry.SHA256) { throw "Checksum mismatch: $($entry.Path)" }
}
Write-Host "Restored $($manifest.Count) files from $backupRoot"
