param(
    [ValidateSet('start','status','stop')][string]$Action = 'start',
    [string]$Config = "$PSScriptRoot\config\settings.yaml",
    [string]$Python = ''
)
$ErrorActionPreference = 'Stop'
if (-not $Python) {
    $localPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    $Python = if (Test-Path -LiteralPath $localPython) { $localPython } else { 'python' }
}
& $Python -u "$PSScriptRoot\src\application.py" $Action --config $Config
exit $LASTEXITCODE
