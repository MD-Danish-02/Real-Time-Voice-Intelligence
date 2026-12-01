param(
  [switch]$RemoveFilesCreatedByThisChange
)
$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $backupRoot '..\..')).Path
$entries = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
foreach ($entry in $entries) {
  $target = Join-Path $repoRoot $entry.path
  if ($entry.existed_before) {
    $source = Join-Path $backupRoot $entry.backup_path
    New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
    Copy-Item -LiteralPath $source -Destination $target -Force
    Write-Host "Restored $($entry.path)"
  } elseif ($RemoveFilesCreatedByThisChange -and (Test-Path -LiteralPath $target)) {
    Remove-Item -LiteralPath $target -Force
    Write-Host "Removed newly created $($entry.path)"
  } elseif (-not $entry.existed_before) {
    Write-Host "Kept newly created file (pass -RemoveFilesCreatedByThisChange to remove): $($entry.path)"
  }
}
