param(
    [Parameter(Mandatory = $true)][string]$Directory,
    [long]$LimitBytes = 134217728
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($LimitBytes -le 1048576 -or $LimitBytes -gt 134217728) { throw 'Invalid capacity archive reservation' }
$artifactRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../.local/test-artifacts'))
$targetDirectory = [IO.Path]::GetFullPath($Directory).TrimEnd([IO.Path]::DirectorySeparatorChar)
$prefix = $artifactRoot.TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
if (-not $targetDirectory.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { throw 'Outside generated capacity artifacts' }
$first = $targetDirectory.Substring($prefix.Length).Split([IO.Path]::DirectorySeparatorChar)[0]
if (-not $first.StartsWith('sync-capacity-', [StringComparison]::Ordinal)) { throw 'Outside owned capacity pool' }

function Assert-SafePath([string]$Path) {
    $absolute = [IO.Path]::GetFullPath($Path)
    if ($absolute -ne $targetDirectory -and -not $absolute.StartsWith($targetDirectory + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'Archive target escaped its unique directory' }
    $current = $absolute
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Links and junctions are refused' }
        }
        $parent = [IO.Directory]::GetParent($current)
        $current = if ($parent) { $parent.FullName } else { $null }
    }
    return $absolute
}

function Get-SafeFiles([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Linked artifact refused' }
    if (-not $item.PSIsContainer) { return ,$item }
    $result = @()
    foreach ($child in Get-ChildItem -LiteralPath $Path -Force) { $result += @(Get-SafeFiles $child.FullName) }
    return $result
}

function Get-RetainedBytes {
    $total = [long]0
    foreach ($pool in Get-ChildItem -LiteralPath $artifactRoot -Directory -Filter 'sync-capacity-*') {
        foreach ($file in @(Get-SafeFiles $pool.FullName)) { $total += $file.Length }
    }
    return $total
}

function Get-ExpandedHash([string]$Path) {
    $inputStream = [IO.File]::OpenRead($Path)
    $gzip = [IO.Compression.GZipStream]::new($inputStream, [IO.Compression.CompressionMode]::Decompress)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($gzip)).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose(); $gzip.Dispose(); $inputStream.Dispose() }
}

$null = Assert-SafePath $targetDirectory
$before = Get-RetainedBytes
$peak = $before
$entries = @()
foreach ($file in @(Get-SafeFiles $targetDirectory | Where-Object { $_.Extension -eq '.sqlite3' })) {
    $original = Assert-SafePath $file.FullName
    if ((Test-Path -LiteralPath ($original + '-wal')) -or (Test-Path -LiteralPath ($original + '-shm'))) { throw 'Open or uncheckpointed database refused' }
    $archive = Assert-SafePath ($original + '.gz')
    if (Test-Path -LiteralPath $archive) { throw 'Archive already exists; refusing overwrite' }
    $originalHash = (Get-FileHash -LiteralPath $original -Algorithm SHA256).Hash.ToLowerInvariant()
    # Compress in bounded process memory first, then reserve exact compressed
    # bytes before disk write. Logical database measurements remain unchanged.
    if ($file.Length -gt $LimitBytes) { throw 'Archive input exceeds task memory/disk bound' }
    $inputStream = [IO.File]::OpenRead($original)
    $memoryStream = [IO.MemoryStream]::new()
    $gzip = [IO.Compression.GZipStream]::new($memoryStream, [IO.Compression.CompressionLevel]::Optimal, $true)
    try { $inputStream.CopyTo($gzip) }
    finally { $gzip.Dispose(); $inputStream.Dispose() }
    $compressedBytes = $memoryStream.ToArray()
    $memoryStream.Dispose()
    if ((Get-RetainedBytes) + $compressedBytes.Length + 1048576 -gt $LimitBytes) { throw 'Archive reservation exhausted before write' }
    $outputStream = [IO.File]::Open($archive, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try { $outputStream.Write($compressedBytes, 0, $compressedBytes.Length) }
    finally { $outputStream.Dispose() }
    $peak = [Math]::Max($peak, (Get-RetainedBytes))
    $restoredHash = Get-ExpandedHash $archive
    if ($restoredHash -ne $originalHash -or (Get-FileHash -LiteralPath $original -Algorithm SHA256).Hash.ToLowerInvariant() -ne $originalHash) { throw 'Archive round-trip hash mismatch; original retained' }
    $compressed = (Get-Item -LiteralPath $archive).Length
    $entry = [ordered]@{ original_path = $original; archive_path = $archive; original_bytes = $file.Length; compressed_bytes = $compressed; original_sha256 = $originalHash; restored_sha256 = $restoredHash; archive_sha256 = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() }
    $receipt = Assert-SafePath ($original + '.archive.json')
    [IO.File]::WriteAllText($receipt, ($entry | ConvertTo-Json -Depth 4) + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
    $peak = [Math]::Max($peak, (Get-RetainedBytes))
    $null = Assert-SafePath $original
    # Existing AGENTS approval is confined to generated tests in this checked
    # unique pool. Only this closed, hash-verified file is removed.
    Remove-Item -LiteralPath $original
    $entries += $entry
}
$originalTotal = [long]0
$compressedTotal = [long]0
foreach ($entry in $entries) { $originalTotal += $entry.original_bytes; $compressedTotal += $entry.compressed_bytes }
$result = [ordered]@{ verified = $true; representation = 'gzip closed SQLite files, round-trip SHA256 verified'; original_bytes = $originalTotal; compressed_bytes = $compressedTotal; entries = $entries; retained_before_bytes = $before; retained_after_bytes = (Get-RetainedBytes); observed_archive_peak_bytes = $peak; limit_bytes = $LimitBytes; timestamp_utc = [DateTime]::UtcNow.ToString('o') }
$raw = $result | ConvertTo-Json -Depth 8
$manifest = Join-Path $targetDirectory ('archive-' + [Guid]::NewGuid().ToString('N') + '.json')
$null = Assert-SafePath $manifest
[IO.File]::WriteAllText($manifest, $raw + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
$raw
