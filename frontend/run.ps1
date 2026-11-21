param(
    [string]$BackendUrl = $env:MEMORY_API_URL,
    [int]$Port = 18762,
    [string]$Python = "$PSScriptRoot\.venv\Scripts\python.exe",
    [switch]$Show
)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $arguments = @('-B', '-m', 'frontend', '--port', $Port)
    if ($BackendUrl) { $arguments += @('--backend-url', $BackendUrl) }
    if ($Show) { $arguments += '--show' }
    & $Python @arguments
    $result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $result
