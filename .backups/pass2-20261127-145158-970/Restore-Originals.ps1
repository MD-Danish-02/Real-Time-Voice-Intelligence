$ErrorActionPreference = 'Stop'
$backupRoot = $PSScriptRoot
$repoRoot = (Resolve-Path (Join-Path $backupRoot '..\..')).Path
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
foreach ($entry in $manifest.original_files) {
    $source = Join-Path $backupRoot $entry.backup_relative_path
    $target = Join-Path $repoRoot $entry.relative_path
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw "Backup missing: $($entry.backup_relative_path)" }
    $backupHash = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($backupHash -ne $entry.sha256) { throw "Backup checksum mismatch: $($entry.relative_path)" }
    New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
    Copy-Item -LiteralPath $source -Destination $target -Force
    Write-Output "Restored $($entry.relative_path)"
}
foreach ($entry in $manifest.created_files) {
    if (-not $entry.expected_post_sha256) {
        Write-Output "Skipped removal of $($entry.relative_path): no post-edit checksum recorded."
        continue
    }
    $target = Join-Path $repoRoot $entry.relative_path
    if (Test-Path -LiteralPath $target -PathType Leaf) {
        $currentHash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($currentHash -eq $entry.expected_post_sha256) {
            Remove-Item -LiteralPath $target
            Write-Output "Removed created file $($entry.relative_path)"
        } else {
            Write-Output "Preserved changed created file $($entry.relative_path)"
        }
    }
}
