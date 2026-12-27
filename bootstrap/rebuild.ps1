param(
    [string]$Output = "build",
    [switch]$FixedPoint
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$helper = Join-Path $PSScriptRoot 'native-process.ps1'
if ($PSVersionTable.PSVersion.Major -lt 6) { $helper = [Management.Automation.WildcardPattern]::Escape($helper) }
. $helper
if (![IO.Path]::IsPathRooted($Output)) { $Output = Join-Path $root $Output }
[IO.Directory]::CreateDirectory($Output) | Out-Null

$seed = Join-Path $PSScriptRoot "seed/h0-windows-x64.exe"
$bridgeSrc = Join-Path $PSScriptRoot "bridge.h0"
$manifest = Join-Path $PSScriptRoot "modules.txt"
$bundle = Join-Path $Output "stage1.h0"

function Invoke-H0($Exe, $Mode, $InputPath, $OutputPath) {
    $rc = Invoke-H0NativeFile $Exe $Mode $root $InputPath $OutputPath -PublishFor $InputPath
    if ($rc -ne 0) {
        throw "H0 compiler ($Exe mode $Mode) failed on $InputPath with exit status $rc"
    }
}

# Stage 0 -> Bridge (bundled seed compiles bridge.h0 which supports the full compiler source size)
$bridgeExe = Join-Path $Output "h0-bridge.exe"
Invoke-H0 $seed 0 $bridgeSrc $bridgeExe

# Bundle all modular H0 compiler sources via Mode 48
Invoke-H0 $bridgeExe 48 $manifest $bundle

# Bridge -> Stage 1 -> Stage 2 -> Stage 3 (converges to fixed point)
$s1Win = Join-Path $Output "h0-stage1.exe"
$s2Win = Join-Path $Output "h0-stage2.exe"
$outWin = Join-Path $Output "h0-windows-x64.exe"
$outLin = Join-Path $Output "h0-linux-x64"

Invoke-H0 $bridgeExe 0 $bundle $s1Win
Invoke-H0 $s1Win 0 $bundle $s2Win
Invoke-H0 $s2Win 0 $bundle $outWin
Invoke-H0 $s2Win 1 $bundle $outLin

if ($FixedPoint) {
    $s4Win = Join-Path $Output "h0-stage4-win.exe"
    $s4Lin = Join-Path $Output "h0-stage4-linux"
    Invoke-H0 $outWin 0 $bundle $s4Win
    Invoke-H0 $outWin 1 $bundle $s4Lin
    $h3w = (Get-FileHash -LiteralPath $outWin -Algorithm SHA256).Hash
    $h4w = (Get-FileHash -LiteralPath $s4Win -Algorithm SHA256).Hash
    $h3l = (Get-FileHash -LiteralPath $outLin -Algorithm SHA256).Hash
    $h4l = (Get-FileHash -LiteralPath $s4Lin -Algorithm SHA256).Hash
    Remove-Item -LiteralPath $s4Win, $s4Lin -Force
    if ($h3w -ne $h4w) { throw "Windows fixed-point mismatch: $h3w != $h4w" }
    if ($h3l -ne $h4l) { throw "Linux fixed-point mismatch: $h3l != $h4l" }
    Write-Host "Fixed-point SHA-256 verified:"
    Write-Host "  h0-windows-x64.exe : $h3w"
    Write-Host "  h0-linux-x64       : $h3l"
}

Remove-Item -LiteralPath $bridgeExe, $s1Win, $s2Win -Force -ErrorAction SilentlyContinue
