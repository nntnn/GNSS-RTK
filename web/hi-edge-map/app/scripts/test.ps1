$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$app = Split-Path -Parent $scriptDir
$root = Split-Path -Parent $app
$data = Join-Path $root "data"

$env:HI_EDGE_ROOT = $root
$env:TMP = "$data\tmp"
$env:TEMP = "$data\tmp"
$env:PIP_CACHE_DIR = "$data\cache\pip"
$env:npm_config_cache = "$data\cache\npm"
$env:PYTHONPATH = $app

& "$app\.venv\Scripts\python.exe" -m pytest "$app\tests" -q
