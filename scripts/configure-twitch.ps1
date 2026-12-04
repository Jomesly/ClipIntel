param([string]$DataDirectory = (Join-Path $env:LOCALAPPDATA 'ClipIntel'))
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'The approved project Python environment is missing.' }
$DataDirectory = [IO.Path]::GetFullPath($DataDirectory)
if ($DataDirectory -eq [IO.Path]::GetPathRoot($DataDirectory)) { throw 'Choose a dedicated application-data directory.' }
$previousPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $projectRoot 'apps\local-worker'
    & $python -B -m clipintel.integrations.secrets --data-dir $DataDirectory
    $resultCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
exit $resultCode
