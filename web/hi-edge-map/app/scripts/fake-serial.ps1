param(
    [ValidateSet("nofix", "track", "malformed")]
    [string]$Fixture = "nofix"
)

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$app = Split-Path -Parent $scriptDir
$path = Join-Path $app "tests\fixtures\$Fixture.nmea"
if (!(Test-Path $path)) {
    throw "Fixture not found: $path"
}
Get-Content $path -Wait
