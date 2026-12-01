$ErrorActionPreference = 'Stop'
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
Get-Content -LiteralPath (Join-Path $PSScriptRoot 'manifest.json') -Raw | ConvertFrom-Json | ForEach-Object {
  Copy-Item -LiteralPath (Join-Path $PSScriptRoot $_.path) -Destination (Join-Path $root $_.path) -Force
}
Write-Host 'Original frontend files restored. Newly added Porcelain files are retained for review.'
