$ErrorActionPreference = 'Stop'
$backupRoot = $PSScriptRoot
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
$workspaceRoot = [string]$manifest.workspace_root
foreach ($entry in $manifest.files) {
  $destination = Join-Path $workspaceRoot ([string]$entry.path)
  if ([bool]$entry.existed) {
    $source = Join-Path (Join-Path $backupRoot 'originals') ([string]$entry.path)
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw "Backup missing: $source" }
    New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
    Copy-Item -LiteralPath $source -Destination $destination -Force
  } elseif (Test-Path -LiteralPath $destination -PathType Leaf) {
    Remove-Item -LiteralPath $destination -Force
  }
}
Write-Output "Restored files listed in $((Join-Path $backupRoot 'manifest.json'))"
