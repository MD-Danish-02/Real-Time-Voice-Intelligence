$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -Raw (Join-Path $backupRoot 'manifest.json') | ConvertFrom-Json
foreach ($entry in $manifest.modified_files) {
  $source = Join-Path $backupRoot (Join-Path 'originals' $entry.path)
  $target = $entry.path
  if (-not (Test-Path -LiteralPath $source)) { throw "Backup missing: $source" }
  Copy-Item -LiteralPath $source -Destination $target -Force
}
foreach ($relative in $manifest.created_files) {
  if (Test-Path -LiteralPath $relative) { Remove-Item -LiteralPath $relative -Force }
}
Write-Output "Restored originals from $backupRoot"
