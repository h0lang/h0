$ErrorActionPreference = 'Stop'

$releases = @{
    'v0.1.1' = @{
        Linux = @{
            Archive = 'h0-native-linux-x64-2026-12-05-r3.tar.gz'
            Sha256 = 'b765189a2bcb00de568fc14412e799ac76736f257d3627b8ae805dbb3ab8b5f7'
            Command = 'h0'
        }
        Windows = @{
            Archive = 'h0-native-windows-x64-2026-12-05-r3.zip'
            Sha256 = '0b5f9f7cbef92b096448b1c5fbb8a2affc826a43415f720d112cbbd66e830d6f'
            Command = 'h0.cmd'
        }
    }
}

$version = $env:H0_SETUP_VERSION
if (!$version -or $version -cnotin $releases.Keys) {
    throw "Unsupported H0 release. This action supports: $($releases.Keys -join ', ')"
}
if ($env:RUNNER_ARCH -ne 'X64' -or $env:RUNNER_OS -notin @('Linux', 'Windows')) {
    throw 'H0 setup requires a Linux or Windows x64 runner.'
}

$asset = $releases[$version][$env:RUNNER_OS]
$stage = Join-Path $env:RUNNER_TEMP ('h0-' + [guid]::NewGuid())
$null = New-Item -ItemType Directory -Path $stage
$archive = Join-Path $stage $asset.Archive
$url = "https://github.com/h0lang/h0/releases/download/$version/$($asset.Archive)"
Invoke-WebRequest -Uri $url -OutFile $archive -TimeoutSec 60

if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ine $asset.Sha256) {
    throw "SHA-256 mismatch for $($asset.Archive)."
}
if ($env:RUNNER_OS -eq 'Windows') {
    Expand-Archive -LiteralPath $archive -DestinationPath $stage
} else {
    tar -xzf $archive -C $stage
    if ($LASTEXITCODE -ne 0) { throw 'Could not extract the H0 toolchain.' }
}
$installDir = Join-Path $stage 'h0'
if (!(Test-Path -LiteralPath (Join-Path $installDir $asset.Command) -PathType Leaf)) {
    throw "The archive did not contain $($asset.Command)."
}
Remove-Item -LiteralPath $archive
$installDir >> $env:GITHUB_PATH
"install-dir=$installDir" >> $env:GITHUB_OUTPUT
