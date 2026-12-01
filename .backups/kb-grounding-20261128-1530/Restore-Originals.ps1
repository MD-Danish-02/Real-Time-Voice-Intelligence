$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$manifest = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'manifest.json') | ConvertFrom-Json
foreach ($entry in $manifest) {
  $source = Join-Path $PSScriptRoot $entry.snapshot_path
  $target = Join-Path $root $entry.original_path
  $targetParent = Split-Path -Parent $target
  New-Item -ItemType Directory -Force -Path $targetParent | Out-Null
  Copy-Item -LiteralPath $source -Destination $target -Force
}
Write-Host 'Original scoped files restored from this snapshot.'

