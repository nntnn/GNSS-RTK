$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$app = Split-Path -Parent $scriptDir
$root = Split-Path -Parent $app
$data = Join-Path $root "data"

$paths = @(
    "$app\.venv",
    "$data\tmp",
    "$data\cache\pip",
    "$data\cache\npm",
    "$data\cache\browser",
    "$data\db",
    "$data\exports",
    "$data\logs",
    "$data\sessions"
)

foreach ($path in $paths) {
    New-Item -ItemType Directory -Force -Path $path | Out-Null
}

$env:HI_EDGE_ROOT = $root
$env:TMP = "$data\tmp"
$env:TEMP = "$data\tmp"
$env:PIP_CACHE_DIR = "$data\cache\pip"
$env:npm_config_cache = "$data\cache\npm"

if (!(Test-Path "$app\.venv\Scripts\python.exe")) {
    $pythonLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pythonLauncher) {
        py -3.8 -m venv "$app\.venv"
    } else {
        python -m venv "$app\.venv"
    }
}

& "$app\.venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input --upgrade "pip<24"
& "$app\.venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input -r "$app\requirements.txt"

Write-Host "HI-EDGE setup complete"
Write-Host "Root: $root"
Write-Host "Python: $app\.venv\Scripts\python.exe"
