$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$manifest = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'manifest.json') | ConvertFrom-Json
foreach ($item in $manifest) {
  $source = Join-Path $PSScriptRoot $item.path
  $destination = Join-Path $repoRoot $item.path
  New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
  Copy-Item -LiteralPath $source -Destination $destination -Force
  $actual = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash
  if ($actual -ne $item.sha256) { throw "Restore verification failed for $($item.path)" }
}
Write-Host "Restored $($manifest.Count) files from $PSScriptRoot"
