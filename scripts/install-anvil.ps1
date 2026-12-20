# Install or upgrade the standalone Windows executables.
[CmdletBinding()]
param(
    [ValidatePattern('^(latest|v[0-9][A-Za-z0-9.-]*)$')]
    [string]$Version = 'latest',
    [string]$InstallDir = (Join-Path $HOME '.local\anvil\bin'),
    [string]$ReleaseDir
)
$ErrorActionPreference = 'Stop'
if (-not [Environment]::Is64BitOperatingSystem) { throw 'Anvil requires 64-bit Windows.' }
$base = 'https://github.com/JSChronicles/anvil/releases'
$url = if ($Version -eq 'latest') { "$base/latest/download" } else { "$base/download/$Version" }
$archive = 'anvil-win_amd64.tar.gz'
$temp = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString()))
try {
    foreach ($file in $archive, 'SHA256SUMS') {
        $destination = Join-Path $temp.FullName $file
        if ($ReleaseDir) {
            Copy-Item -LiteralPath (Join-Path $ReleaseDir $file) -Destination $destination
        } else {
            Invoke-WebRequest -UseBasicParsing -Uri "$url/$file" -OutFile $destination
        }
    }
    $package = Join-Path $temp.FullName $archive
    $expected = @(Get-Content -LiteralPath (Join-Path $temp.FullName 'SHA256SUMS') |
        Where-Object { $_ -match '^([a-fA-F0-9]{64})\s+anvil-win_amd64\.tar\.gz$' })
    if ($expected.Count -ne 1 -or (Get-FileHash -Algorithm SHA256 -LiteralPath $package).Hash -ne $expected[0].Substring(0,64)) {
        throw 'Archive checksum mismatch.'
    }
    $files = @('anvil-rust-engine.exe', 'anvil.exe')
    # Git Bash's tar interprets a Windows drive letter as a remote host.
    & "$env:SystemRoot\System32\tar.exe" -xzf $package -C $temp.FullName @files
    if ($LASTEXITCODE) { throw 'Archive extraction failed.' }
    foreach ($file in $files) {
        $item = Get-Item -LiteralPath (Join-Path $temp.FullName $file)
        if ($item.PSIsContainer -or $item.LinkType -or !$item.Length) { throw "Invalid executable $file" }
    }
    & (Join-Path $temp.FullName 'anvil.exe') --version
    if ($LASTEXITCODE) { throw 'Anvil startup check failed.' }
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    foreach ($file in $files) {
        Copy-Item -LiteralPath (Join-Path $temp.FullName $file) -Destination (Join-Path $InstallDir $file) -Force
    }
    Write-Output "Installed Anvil in $InstallDir. Add this directory to PATH."
} finally {
    foreach ($file in @($archive, 'SHA256SUMS', 'anvil.exe', 'anvil-rust-engine.exe')) {
        $path = Join-Path $temp.FullName $file
        if (Test-Path -LiteralPath $path -PathType Leaf) { Remove-Item -LiteralPath $path -Force }
    }
    [IO.Directory]::Delete($temp.FullName)
}
