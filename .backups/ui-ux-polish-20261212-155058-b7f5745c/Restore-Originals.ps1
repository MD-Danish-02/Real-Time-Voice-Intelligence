$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
$workspace = $manifest.workspace_root
foreach ($entry in $manifest.files) {
  $source = Join-Path $backupRoot $entry.backup_path
  $target = Join-Path $workspace $entry.original_path
  $targetParent = Split-Path -Parent $target
  New-Item -ItemType Directory -Path $targetParent -Force | Out-Null
  Copy-Item -LiteralPath $source -Destination $target -Force
  $restoredHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash
  if ($restoredHash -ne $entry.sha256) { throw "Restore hash mismatch for $($entry.original_path)" }
}
Write-Output "Restored $($manifest.files.Count) files from $backupRoot"
