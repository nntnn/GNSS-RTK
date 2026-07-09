param(
    [string]$Config = ""
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$app = Split-Path -Parent $scriptDir
$root = Split-Path -Parent $app
$data = Join-Path $root "data"
if (-not $Config) {
    $Config = Join-Path $root "config\edge-map.yaml"
}

$env:HI_EDGE_ROOT = $root
$env:HI_EDGE_CONFIG = $Config
$env:TMP = "$data\tmp"
$env:TEMP = "$data\tmp"
$env:PIP_CACHE_DIR = "$data\cache\pip"
$env:npm_config_cache = "$data\cache\npm"
$env:PYTHONPATH = $app

Write-Host "Drive status"
Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Name -in @("C", "D") } | Select-Object Name,Root,Used,Free | Format-Table -AutoSize

Write-Host "Serial ports"
Get-ItemProperty 'HKLM:\HARDWARE\DEVICEMAP\SERIALCOMM' -ErrorAction SilentlyContinue | Format-List

Write-Host "Config and storage preflight"
$code = "from hi_edge_map.config import configure_process_environment, load_config; from hi_edge_map.storage import StoragePolicy; cfg = load_config(); configure_process_environment(cfg.root); policy = StoragePolicy(cfg); policy.ensure(); print(policy.status())"
& "$app\.venv\Scripts\python.exe" -c $code
