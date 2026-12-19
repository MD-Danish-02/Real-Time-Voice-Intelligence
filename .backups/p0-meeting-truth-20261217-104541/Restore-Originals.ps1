$backup = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -LiteralPath (Join-Path $backup 'manifest.json') -Raw | ConvertFrom-Json
$root = (Resolve-Path (Join-Path $backup '..\..')).Path
foreach ($relative in $manifest.files) {
  $source = Join-Path $backup $relative
  $target = Join-Path $root $relative
  New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force | Out-Null
  Copy-Item -LiteralPath $source -Destination $target -Force
}
