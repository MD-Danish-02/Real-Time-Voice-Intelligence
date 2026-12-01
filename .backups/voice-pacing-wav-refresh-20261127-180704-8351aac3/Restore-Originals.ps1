$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
$repoRoot = Resolve-Path (Join-Path $backupRoot '..\..')
foreach ($entry in $manifest.originals) {
    $relative = [string]$entry.path
    $source = Join-Path $backupRoot ([string]$entry.backup.Replace('/', '\'))
    $target = Join-Path $repoRoot $relative
    $targetDirectory = Split-Path -Parent $target
    New-Item -ItemType Directory -Force -Path $targetDirectory | Out-Null
    Copy-Item -LiteralPath $source -Destination $target -Force
    $restoredHash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash
    if ($restoredHash -ne [string]$entry.sha256) { throw "Restore checksum mismatch: $relative" }
}
Write-Output "Restored original files from $backupRoot"
