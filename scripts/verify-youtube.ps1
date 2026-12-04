param([switch]$Live)
$ErrorActionPreference = 'Stop'
if ($Live) { throw 'Live checks require approved sources/policy and the authenticated running worker. This separate process cannot access its session key.' }
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'The approved project Python environment is missing.' }
$previousPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $projectRoot 'apps\local-worker'
    @'
import json
from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore
print(json.dumps(dict(MemoryYouTubeKeyStore().status(), scope='separate-process', live_verification='NOT RUN')))
'@ | & $python -B -
    $resultCode = $LASTEXITCODE
} finally { $env:PYTHONPATH = $previousPythonPath }
exit $resultCode
