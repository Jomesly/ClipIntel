param([Parameter(Mandatory=$true)][string]$Directory)
$ErrorActionPreference = 'Stop'
$artifactRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\.local\test-artifacts'))
$targetPath = (Resolve-Path -LiteralPath $Directory).Path
if ([IO.Path]::GetDirectoryName($targetPath) -ne $artifactRoot -or [IO.Path]::GetFileName($targetPath) -notmatch '^pytest-[0-9a-f]{32}$') {
    throw 'Only a unique generated pytest directory can be compacted.'
}
foreach ($candidate in @((Get-Item -LiteralPath $targetPath), (Get-Item -LiteralPath $artifactRoot), (Get-Item -LiteralPath (Split-Path $artifactRoot)), (Get-Item -LiteralPath (Split-Path (Split-Path $artifactRoot)))) + @(Get-ChildItem -LiteralPath $targetPath -Recurse -Force)) {
    if ($candidate.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked artifact refused.' }
}
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archivePath = $targetPath + '.zip'
if (Test-Path -LiteralPath $archivePath) { throw 'An existing artifact archive cannot be overwritten.' }
$originalFiles = @(Get-ChildItem -LiteralPath $targetPath -Recurse -File -Force)
$originalHashes = @{}
foreach ($file in $originalFiles) {
    $relativeName = $file.FullName.Substring($targetPath.Length + 1).Replace('\','/')
    $originalHashes[$relativeName] = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash
}
[IO.Compression.ZipFile]::CreateFromDirectory($targetPath, $archivePath, [IO.Compression.CompressionLevel]::Optimal, $false)
$archive = [IO.Compression.ZipFile]::OpenRead($archivePath)
try {
    $verifiedFiles = 0
    foreach ($entry in $archive.Entries) {
        $entryName = $entry.FullName.Replace('\','/')
        if ($entryName.EndsWith('/')) { continue }
        $stream = $entry.Open()
        $algorithm = [Security.Cryptography.SHA256]::Create()
        try { $digest = [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-','') }
        finally { $algorithm.Dispose(); $stream.Dispose() }
        if ($originalHashes[$entryName] -ne $digest) { throw 'Artifact archive verification failed; original retained.' }
        $verifiedFiles++
    }
    if ($verifiedFiles -ne $originalFiles.Count) { throw 'Artifact file count mismatch; original retained.' }
} finally { $archive.Dispose() }
# Revalidate final absolute target immediately before approved generated cleanup.
if ((Resolve-Path -LiteralPath $targetPath).Path -ne $targetPath -or [IO.Path]::GetDirectoryName($targetPath) -ne $artifactRoot) { throw 'Artifact target changed.' }
Remove-Item -LiteralPath $targetPath -Recurse -Force
Write-Output $archivePath
