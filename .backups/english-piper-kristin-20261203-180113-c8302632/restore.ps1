$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -Raw -LiteralPath (Join-Path $backupRoot 'manifest.json') | ConvertFrom-Json
$repoRoot = (Resolve-Path (Join-Path $backupRoot '..\..')).Path
foreach ($entry in $manifest.files) {
    $source = Join-Path $backupRoot $entry.snapshot.Replace('/', [IO.Path]::DirectorySeparatorChar)
    $destination = Join-Path $repoRoot $entry.path
    $parent = Split-Path -Parent $destination
    New-Item -ItemType Directory -Path $parent -Force | Out-Null
    Copy-Item -LiteralPath $source -Destination $destination -Force
}
Write-Host "Restored $($manifest.files.Count) files from $backupRoot"
