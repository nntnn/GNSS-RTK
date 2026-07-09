param(
    [string]$Config = "",
    [int]$Port = 8765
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

New-Item -ItemType Directory -Force -Path "$data\logs" | Out-Null

& "$app\.venv\Scripts\python.exe" -m hi_edge_map --config $Config --port $Port
