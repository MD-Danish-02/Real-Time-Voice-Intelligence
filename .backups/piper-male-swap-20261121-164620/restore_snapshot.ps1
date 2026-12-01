$ErrorActionPreference = "Stop"
$snapshot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = (Resolve-Path (Join-Path $snapshot "..\..")).Path
$sourceRoot = Join-Path $snapshot "files"
$manifest = Get-Content -Raw (Join-Path $snapshot "manifest.json") | ConvertFrom-Json
foreach ($entry in $manifest) {
  $source = Join-Path $sourceRoot $entry.path
  $target = Join-Path $repo $entry.path
  New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
  Copy-Item -LiteralPath $source -Destination $target -Force
}
Write-Output "Restored pre-edit snapshot files."
