$ErrorActionPreference = 'Stop'

$releases = @{
    'v0.1.1' = @{
        Linux = @{
            Archive = 'h0-native-linux-x64-2026-12-09-r4.tar.gz'
            Sha256 = '59f6e62617e349f43fd4ad2180dda558619ce801a52b2c530ffcc0c8c14adab6'
            Command = 'h0'
        }
        Windows = @{
            Archive = 'h0-native-windows-x64-2026-12-09-r4.zip'
            Sha256 = 'b940cefc3a56946b8475e01b256193d8a3e8b15164c7a052a35553d9d7b80b81'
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
