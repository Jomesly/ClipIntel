[CmdletBinding()]
param(
    # Omit this argument to write JSON only to stdout. No output directories are created.
    [string]$OutputPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-PassiveProbe {
    param([string]$Name, [string[]]$Arguments, [string]$InputText)
    $command = Get-Command $Name -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { return [ordered]@{ status = 'missing'; exit_code = $null; text = $null } }
    if ($command.Source -like '*\WindowsApps\*') {
        return [ordered]@{ status = 'store_alias_not_executed'; exit_code = $null; text = $null }
    }
    if ($command.CommandType -eq 'ExternalScript') {
        $command = Get-Command ($Name + '.cmd') -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $command) { return [ordered]@{ status = 'script_not_executed'; exit_code = $null; text = $null } }
    }
    # Arguments are fixed literals below, never creator text, URLs, or other untrusted input.
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.RedirectStandardInput = $true
    if ($command.Source -like '*.cmd') {
        $startInfo.FileName = $env:ComSpec
        $startInfo.Arguments = '/d /s /c ""' + $command.Source + '" ' + ($Arguments -join ' ') + '"'
    } else {
        $startInfo.FileName = $command.Source
        $startInfo.Arguments = $Arguments -join ' '
    }
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    try {
        $null = $process.Start()
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if ($InputText) { $process.StandardInput.Write($InputText) }
        $process.StandardInput.Close()
        if (-not $process.WaitForExit(15000)) {
            $process.Kill()
            return [ordered]@{ status = 'timeout'; exit_code = $null; text = $null }
        }
        $probeText = ($stdout.GetAwaiter().GetResult() + "`n" + $stderr.GetAwaiter().GetResult()).Replace([string][char]0, '').Trim()
        return [ordered]@{ status = if ($process.ExitCode -eq 0) { 'detected' } else { 'error' }; exit_code = $process.ExitCode; text = $probeText }
    } catch {
        # Do not persist raw exceptions: they may include usernames or local paths.
        return [ordered]@{ status = 'probe_failed'; exit_code = $null; text = $null }
    } finally { $process.Dispose() }
}

$osInfo = Get-CimInstance Win32_OperatingSystem
$systemInfo = Get-CimInstance Win32_ComputerSystem
$cpuInfo = @(Get-CimInstance Win32_Processor | ForEach-Object {
    [ordered]@{ name = $_.Name.Trim(); physical_cores = $_.NumberOfCores; logical_processors = $_.NumberOfLogicalProcessors; reported_max_mhz = $_.MaxClockSpeed }
})
$gpuInfo = @(Get-CimInstance Win32_VideoController | ForEach-Object {
    [ordered]@{ name = $_.Name; driver_version = $_.DriverVersion; cim_adapter_ram_bytes = [long]$_.AdapterRAM; memory_note = 'CIM AdapterRAM is not reliable total VRAM, especially for integrated/shared GPUs.' }
})
$diskInfo = @(Get-CimInstance Win32_LogicalDisk -Filter 'DriveType = 3' | ForEach-Object {
    [ordered]@{ drive = $_.DeviceID; file_system = $_.FileSystem; size_bytes = [long]$_.Size; free_bytes = [long]$_.FreeSpace; size_decimal_gb = [math]::Round($_.Size / 1e9, 3); free_decimal_gb = [math]::Round($_.FreeSpace / 1e9, 3); free_gib = [math]::Round($_.FreeSpace / 1GB, 3) }
})
$toolArguments = [ordered]@{
    python = @('--version'); py = @('--list'); node = @('--version'); npm = @('--version')
    pnpm = @('--version'); git = @('--version'); ffmpeg = @('-version'); ffprobe = @('-version')
    docker = @('--version'); wsl = @('--status'); nvcc = @('--version'); 'nvidia-smi' = @('--query-gpu=name,memory.total,driver_version', '--format=csv,noheader')
    uv = @('--version')
}
$toolInfo = [ordered]@{}
foreach ($toolName in $toolArguments.Keys) {
    $probe = Invoke-PassiveProbe -Name $toolName -Arguments $toolArguments[$toolName]
    $versionText = $probe.text
    if ($versionText -and $toolName -in @('ffmpeg', 'ffprobe')) { $versionText = ($versionText -split "`r?`n")[0] }
    $toolInfo[$toolName] = [ordered]@{ status = $probe.status; exit_code = $probe.exit_code; version_or_status = $versionText }
}

$packageCode = @'
import importlib.metadata as metadata
import json
import sys
names = ["fastapi", "pydantic", "pytest", "faster-whisper", "ctranslate2", "torch", "opencv-python", "mediapipe", "scenedetect", "numpy", "uvicorn", "httpx"]
packages = {}
for name in names:
    try:
        packages[name] = metadata.version(name)
    except metadata.PackageNotFoundError:
        packages[name] = None
print(json.dumps({"python_version": sys.version.split()[0], "is_virtual_environment": sys.prefix != sys.base_prefix, "packages": packages}))
'@
$pythonMetadata = [ordered]@{}
foreach ($pythonChoice in @('path', '3.11', '3.12', '3.13')) {
    $pythonProbe = if ($pythonChoice -eq 'path') {
        Invoke-PassiveProbe -Name 'python' -Arguments @('-') -InputText $packageCode
    } else {
        Invoke-PassiveProbe -Name 'py' -Arguments @(('-' + $pythonChoice), '-') -InputText $packageCode
    }
    $pythonMetadata[$pythonChoice] = [ordered]@{ status = $pythonProbe.status; metadata = $null }
    if ($pythonProbe.status -eq 'detected') {
        try { $pythonMetadata[$pythonChoice].metadata = $pythonProbe.text | ConvertFrom-Json }
        catch { $pythonMetadata[$pythonChoice].status = 'metadata_parse_failed' }
    }
}

$encoderProbe = Invoke-PassiveProbe -Name 'ffmpeg' -Arguments @('-hide_banner', '-encoders')
$filterProbe = Invoke-PassiveProbe -Name 'ffmpeg' -Arguments @('-hide_banner', '-filters')
$accelProbe = Invoke-PassiveProbe -Name 'ffmpeg' -Arguments @('-hide_banner', '-hwaccels')
$compiledEncoders = @()
if ($encoderProbe.status -eq 'detected') {
    foreach ($line in ($encoderProbe.text -split "`r?`n")) {
        if ($line -match '^\s*[A-Z.]{6}\s+(libx264|h264_nvenc|hevc_nvenc|av1_nvenc|h264_amf|hevc_amf|av1_amf)\s') { $compiledEncoders += $Matches[1] }
    }
}
$compiledFilters = @()
if ($filterProbe.status -eq 'detected') {
    foreach ($line in ($filterProbe.text -split "`r?`n")) {
        if ($line -match '^\s*[A-Z.]{2,4}\s+(ass|subtitles|loudnorm)\s') { $compiledFilters += $Matches[1] }
    }
}
$hardwareAccelerators = @()
if ($accelProbe.status -eq 'detected') {
    $hardwareAccelerators = @(($accelProbe.text -split "`r?`n") | Where-Object { $_ -match '^(cuda|vaapi|dxva2|qsv|d3d11va|d3d12va|amf|vulkan|opencl)$' })
}
$nvidiaDetected = @($gpuInfo | Where-Object { $_.name -match 'NVIDIA' }).Count -gt 0
$cachedModelCandidates = @()
$defaultModelCache = Join-Path $env:USERPROFILE '.cache\huggingface\hub'
if (Test-Path -LiteralPath $defaultModelCache) {
    foreach ($modelDirectory in @(Get-ChildItem -LiteralPath $defaultModelCache -Directory -Filter 'models--Systran--faster-whisper-*')) {
        $snapshotRoot = Join-Path $modelDirectory.FullName 'snapshots'
        $snapshotCount = 0
        $snapshotWithWeights = 0
        if (Test-Path -LiteralPath $snapshotRoot) {
            foreach ($snapshotDirectory in @(Get-ChildItem -LiteralPath $snapshotRoot -Directory)) {
                $snapshotCount++
                if (Test-Path -LiteralPath (Join-Path $snapshotDirectory.FullName 'model.bin') -PathType Leaf) { $snapshotWithWeights++ }
            }
        }
        $cachedModelCandidates += [ordered]@{ cache_directory_name = $modelDirectory.Name; snapshots = $snapshotCount; snapshots_with_model_bin = $snapshotWithWeights; runtime_load_validated = $false }
    }
}
$report = [ordered]@{
    schema_version = 1
    captured_utc = [DateTime]::UtcNow.ToString('o')
    audit_scope = 'Passive local inspection; no network, installs, model downloads, media processing, service starts, or settings changes. Only an explicitly supplied JSON OutputPath is written.'
    powershell_version = $PSVersionTable.PSVersion.ToString()
    os = [ordered]@{ name = $osInfo.Caption; version = $osInfo.Version; build = $osInfo.BuildNumber; architecture = $osInfo.OSArchitecture }
    cpu = $cpuInfo
    memory = [ordered]@{ physical_bytes = [long]$systemInfo.TotalPhysicalMemory; physical_gib = [math]::Round($systemInfo.TotalPhysicalMemory / 1GB, 3); available_kib_at_capture = [long]$osInfo.FreePhysicalMemory }
    gpus = $gpuInfo
    local_disks = $diskInfo
    tools = $toolInfo
    python_environments = $pythonMetadata
    default_huggingface_cache_candidates = $cachedModelCandidates
    ffmpeg_compiled_capabilities = [ordered]@{ encoders = $compiledEncoders; filters = $compiledFilters; hardware_acceleration_backends = $hardwareAccelerators; runtime_encoding_validated = $false; note = 'Compile-time listings do not prove usable hardware acceleration or successful rendering.' }
    cuda = [ordered]@{ nvidia_gpu_detected = $nvidiaDetected; toolkit_cli_detected = ($toolInfo.nvcc.status -eq 'detected'); nvidia_driver_cli_detected = ($toolInfo.'nvidia-smi'.status -eq 'detected'); runtime_validated = $false; note = 'AMD integrated graphics does not provide the NVIDIA CUDA path required by faster-whisper GPU mode.' }
    recommended_initial_profile = [ordered]@{ transcription_device = 'cpu'; transcription_compute_type = 'int8'; proposed_model = 'small (existing cache candidate; validate locally before any download)'; alternative_model = 'base/base.en only after approval for an absent model download and measured accuracy/latency tradeoff'; maximum_active_heavy_jobs = 1; memory_preflight = 'Defer model loading while available memory is about 1.7 GiB; benchmark after closing other heavy workloads.'; proposed_ffmpeg_video_encoder = 'libx264'; optional_amd_amf = 'Benchmark separately after CPU baseline; not yet validated'; optional_local_llm = 'defer'; speed_claims = 'none; representative authorized media and compatible runtime are required for benchmarks' }
    unverified = @('Real authorized media decode/render, captions and audio validation', 'faster-whisper model/runtime compatibility, accuracy, memory and throughput', 'AMD AMF runtime encoding', 'Docker engine health and container operation', 'WSL distro health; no Linux command or service was started', 'Application-specific dependency version compatibility and security audits', 'User-selected writable media root and application-data root', 'API credentials, permissions, cloud accounts, quotas and overnight cloud execution')
}
$json = $report | ConvertTo-Json -Depth 12
if ($OutputPath) {
    $fullOutputPath = [System.IO.Path]::GetFullPath($OutputPath)
    $parentDirectory = [System.IO.Path]::GetDirectoryName($fullOutputPath)
    if (-not [System.IO.Directory]::Exists($parentDirectory)) { throw 'OutputPath parent directory must already exist.' }
    [System.IO.File]::WriteAllText($fullOutputPath, $json + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
}
$json
