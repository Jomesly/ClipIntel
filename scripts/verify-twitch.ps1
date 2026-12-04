param(
    [string]$DataDirectory = (Join-Path $env:LOCALAPPDATA 'ClipIntel'),
    [switch]$Live,
    [string[]]$SourceId = @()
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'The approved project Python environment is missing.' }
$DataDirectory = [IO.Path]::GetFullPath($DataDirectory)
if ($DataDirectory -eq [IO.Path]::GetPathRoot($DataDirectory)) { throw 'Choose a dedicated application-data directory.' }
$verifyArguments = @('-B','-m','clipintel.integrations.twitch_auth','--data-dir',$DataDirectory)
if ($Live) { $verifyArguments += '--live' }
foreach ($sourceIdentifier in $SourceId) { $verifyArguments += @('--source-id',$sourceIdentifier) }
$previousPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $projectRoot 'apps\local-worker'
    & $python @verifyArguments
    $resultCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
exit $resultCode
