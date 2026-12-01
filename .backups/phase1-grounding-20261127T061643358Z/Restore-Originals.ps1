$ErrorActionPreference = 'Stop'
$backupRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent (Split-Path -Parent $backupRoot)
$manifest = Get-Content -LiteralPath (Join-Path $backupRoot 'manifest.json') -Raw | ConvertFrom-Json
function Get-Sha256([string]$Path) { (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash }
foreach ($entry in $manifest.files) {
    $target = [IO.Path]::GetFullPath((Join-Path $repoRoot $entry.original_path))
    $root = [IO.Path]::GetFullPath($repoRoot) + [IO.Path]::DirectorySeparatorChar
    if (-not $target.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw "Refusing restore outside repository: $($entry.original_path)" }
    $saved = Join-Path $backupRoot $entry.backup_path
    if ((Get-Sha256 $saved) -ne $entry.sha256_original) { throw "Backup checksum mismatch: $($entry.backup_path)" }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
    Copy-Item -LiteralPath $saved -Destination $target -Force
    Write-Output "Restored $($entry.original_path)"
}
foreach ($entry in $manifest.created_files) {
    $target = Join-Path $repoRoot $entry.path
    if (Test-Path -LiteralPath $target) {
        if (-not $entry.sha256_after_creation) { throw "No recorded checksum; refusing to remove $($entry.path)" }
        if ((Get-Sha256 $target) -ne $entry.sha256_after_creation) { throw "File changed since creation; refusing to remove $($entry.path)" }
        Remove-Item -LiteralPath $target
        Write-Output "Removed created file $($entry.path)"
    }
}
