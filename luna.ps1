$ErrorActionPreference = 'Stop'
$dist = Join-Path $PSScriptRoot 'dist\luna.pyz'
if (-not (Test-Path -LiteralPath $dist)) {
    throw 'Build first with python G:\luna-swarm\build.py'
}
& python -I $dist @args
exit $LASTEXITCODE
