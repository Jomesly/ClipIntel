param([string]$DataDirectory = (Join-Path $env:LOCALAPPDATA 'ClipIntel'), [switch]$SessionOnly,
    [ValidateSet('Twitch','YouTube')][string]$Provider = 'Twitch', [string]$ProjectReference = '', [int]$YouTubeConsoleLimit = 10000)
$ErrorActionPreference = 'Stop'
if ($Provider -eq 'YouTube' -and (-not $SessionOnly -or $ProjectReference -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$' -or $YouTubeConsoleLimit -lt 1)) {
    throw 'YouTube requires -SessionOnly, a stable nonsecret -ProjectReference and a positive console quota.'
}
$projectRoot = Split-Path -Parent $PSScriptRoot
$DataDirectory = [IO.Path]::GetFullPath($DataDirectory)
if ($DataDirectory -eq [IO.Path]::GetPathRoot($DataDirectory)) { throw 'Choose a dedicated application-data directory.' }
foreach ($portNumber in @(3000,8765)) {
    if (Get-NetTCPConnection -State Listen -LocalPort $portNumber -ErrorAction SilentlyContinue) {
        throw "Port $portNumber is occupied. Stop the previous local instance before starting."
    }
}
$buildPointer = Join-Path $projectRoot '.local\web-build.json'
if (-not (Test-Path -LiteralPath $buildPointer)) { throw 'Run npm.cmd run build first.' }
$build = Get-Content -Raw -LiteralPath $buildPointer | ConvertFrom-Json
$output = [IO.Path]::GetFullPath($build.output)
$artifactRoot = [IO.Path]::GetFullPath((Join-Path $projectRoot '.local\test-artifacts'))
if (-not $output.StartsWith($artifactRoot + '\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Build output is outside the approved artifact root.' }
$current = $output
while ($current -and $current -ne $projectRoot) {
    if (Test-Path -LiteralPath $current) {
        if ((Get-Item -LiteralPath $current -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Build path cannot use a junction or symlink.' }
    }
    $current = Split-Path -Parent $current
}
if (-not (Test-Path -LiteralPath (Join-Path $output 'BUILD_ID'))) { throw 'Production build is incomplete. Run npm.cmd run build.' }
$launchId = [guid]::NewGuid().ToString('N')
$logs = Join-Path $artifactRoot "launch-$launchId"
New-Item -ItemType Directory -Path $logs | Out-Null
$env:CLIPINTEL_DATA_DIR = $DataDirectory
$env:CLIPINTEL_API_ORIGIN = 'http://127.0.0.1:8765'
$env:CLIPINTEL_WEB_ORIGIN = 'http://127.0.0.1:3000'
$env:CLIPINTEL_BUILD_DIR = $output
$env:NEXT_TELEMETRY_DISABLED = '1'
$env:PYTHONPATH = Join-Path $projectRoot 'apps\local-worker'
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$next = Join-Path $projectRoot 'node_modules\next\dist\bin\next'
$webDirectory = Join-Path $projectRoot 'apps\web'
$worker = $null
$web = $null
if ($SessionOnly) {
    try {
        $web = Start-Process -FilePath (Get-Command node.exe).Source -ArgumentList @(('"' + $next + '"'),'start',('"' + $webDirectory + '"'),'--hostname','127.0.0.1','--port','3000') -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs 'web-out.log') -RedirectStandardError (Join-Path $logs 'web-error.log')
        Write-Output 'Open http://127.0.0.1:3000/creators after private terminal entry.'
        Write-Output "Read the one-time code locally from: $(Join-Path $DataDirectory 'bootstrap.json')"
        Write-Output 'The code expires in five minutes and is consumed once. Do not paste it into chat.'
        Write-Output 'Keep this terminal open. Ctrl+C stops this session and its frontend.'
        Write-Output "Frontend logs: $logs"
        $sessionArguments = @('-B','-m','clipintel.integrations.session','--data-dir',$DataDirectory,'--web-origin',$env:CLIPINTEL_WEB_ORIGIN,'--api-origin',$env:CLIPINTEL_API_ORIGIN)
        if ($Provider -eq 'YouTube') { $sessionArguments += @('--provider','youtube','--project-reference',$ProjectReference,'--youtube-console-limit',"$YouTubeConsoleLimit") }
        & $python @sessionArguments
        if ($LASTEXITCODE -ne 0) { throw 'The private worker session did not complete.' }
    } finally {
        # Own only this invocation's frontend. Never use the shared process record.
        if ($null -ne $web -and -not $web.HasExited) { Stop-Process -Id $web.Id }
    }
    return
}
try {
    $worker = Start-Process -FilePath $python -ArgumentList @('-B','-m','uvicorn','clipintel.api:create_local_app','--factory','--host','127.0.0.1','--port','8765','--no-access-log') -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs 'worker-out.log') -RedirectStandardError (Join-Path $logs 'worker-error.log')
    $ready = $false
    for ($attempt = 0; $attempt -lt 80; $attempt++) {
        if ($worker.HasExited) { throw "Worker exited. Inspect $logs" }
        try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/api/v1/health' -TimeoutSec 1; if ($health.status -eq 'ready') { $ready = $true; break } } catch { Start-Sleep -Milliseconds 250 }
    }
    if (-not $ready) { throw "Worker did not become ready. Inspect $logs" }
    $web = Start-Process -FilePath (Get-Command node.exe).Source -ArgumentList @(('"' + $next + '"'),'start',('"' + $webDirectory + '"'),'--hostname','127.0.0.1','--port','3000') -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs 'web-out.log') -RedirectStandardError (Join-Path $logs 'web-error.log')
    $state = @{ workerPid=$worker.Id; workerStart=$worker.StartTime.ToUniversalTime().ToString('o'); webPid=$web.Id; webStart=$web.StartTime.ToUniversalTime().ToString('o'); stopped=$false; dataDirectory=$DataDirectory; logs=$logs }
    $state | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $projectRoot '.local\local-processes.json') -Encoding UTF8
    Write-Output 'Open http://127.0.0.1:3000/creators'
    Write-Output "Read the one-time code locally from: $(Join-Path $DataDirectory 'bootstrap.json')"
    Write-Output 'The code expires in five minutes and is consumed once. Do not paste it into chat.'
    Write-Output "Stop both processes: powershell -NoProfile -File `"$PSScriptRoot\stop-local.ps1`""
    Write-Output "Logs: $logs"
} catch {
    foreach ($process in @($web,$worker)) { if ($null -ne $process -and -not $process.HasExited) { Stop-Process -Id $process.Id } }
    throw
}
