param([Parameter(Mandatory=$true)][string]$Workspace)
$ErrorActionPreference='Stop'
$items=Get-Content (Join-Path $PSScriptRoot 'manifest.json') -Raw | ConvertFrom-Json
foreach($item in $items){
 $source=Join-Path (Join-Path $PSScriptRoot 'originals') $item.path
 if((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $item.sha256){throw "Backup checksum mismatch: $($item.path)"}
}
foreach($item in $items){$target=Join-Path $Workspace $item.path; New-Item -ItemType Directory -Path (Split-Path $target) -Force | Out-Null; Copy-Item -LiteralPath (Join-Path (Join-Path $PSScriptRoot 'originals') $item.path) -Destination $target -Force}
