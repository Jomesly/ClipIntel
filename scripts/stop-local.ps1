$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$statePath = Join-Path $projectRoot '.local\local-processes.json'
if (-not (Test-Path -LiteralPath $statePath)) { Write-Output 'No ClipIntel launcher record exists.'; exit 0 }
$state = Get-Content -Raw -LiteralPath $statePath | ConvertFrom-Json
if ($state.stopped) { Write-Output 'ClipIntel launcher processes are already stopped.'; exit 0 }
foreach ($kind in @('web','worker')) {
    $savedId = $state.($kind+'Pid')
    $process = Get-Process -Id $savedId -ErrorAction SilentlyContinue
    if ($null -eq $process) { continue }
    $savedTime = [datetime]::Parse($state.($kind+'Start')).ToUniversalTime()
    if ([Math]::Abs(($process.StartTime.ToUniversalTime()-$savedTime).TotalSeconds) -gt 0.01) { throw "Process $savedId was reused; refusing to stop it." }
    $expectedName = if ($kind -eq 'web') { 'node' } else { 'python' }
    if ($process.ProcessName -ne $expectedName) { throw "Unexpected process at $savedId; refusing to stop it." }
    # Windows venv python.exe is a redirector. Stop only its verified Uvicorn child first.
    if ($kind -eq 'worker') {
        $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $savedId"
        foreach ($child in $children) {
            if ($child.Name -eq 'python.exe' -and $child.CommandLine -match '-m uvicorn clipintel\.api:create_local_app --factory --host 127\.0\.0\.1 --port 8765') {
                $childProcess = Get-Process -Id $child.ProcessId -ErrorAction SilentlyContinue
                if ($null -ne $childProcess -and $childProcess.StartTime.ToUniversalTime() -ge $savedTime) { Stop-Process -Id $child.ProcessId }
            }
        }
    }
    $process = Get-Process -Id $savedId -ErrorAction SilentlyContinue
    if ($null -eq $process) { continue }
    Stop-Process -Id $savedId
}
$state.stopped = $true
$state | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8
Write-Output 'Stopped ClipIntel launcher processes. Data and logs retained.'
