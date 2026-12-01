param([switch]$WhatIf)
$ErrorActionPreference = 'Stop'
$backupRoot = $PSScriptRoot
$repoRoot = Split-Path -Parent (Split-Path -Parent $backupRoot)
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
foreach ($entry in $manifest) {
  $target = Join-Path $repoRoot $entry.relativePath
  if ($entry.existedBefore) {
    $source = Join-Path $backupRoot $entry.backupPath
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw "Backup copy missing: $($entry.backupPath)" }
    if ($WhatIf) { Write-Host "Would restore $($entry.relativePath)" }
    else {
      $parent = Split-Path -Parent $target
      if (-not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
      Copy-Item -LiteralPath $source -Destination $target -Force
      Write-Host "Restored $($entry.relativePath)"
    }
  } elseif (Test-Path -LiteralPath $target -PathType Leaf) {
    if ($WhatIf) { Write-Host "Would remove newly created $($entry.relativePath)" }
    else { Remove-Item -LiteralPath $target -Force; Write-Host "Removed newly created $($entry.relativePath)" }
  }
}
