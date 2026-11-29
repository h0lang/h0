$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$Command = if ($args.Count -gt 0) { [string]$args[0] } else { "help" }
$Rest = @(if ($args.Count -gt 1) { $args[1..($args.Count - 1)] })

function Get-Compiler {
    foreach ($rel in @("build\h0-windows-x64.exe", "build\verify\h0-windows-x64.exe", "bootstrap\seed\h0-windows-x64.exe")) {
        $cand = Join-Path $root $rel
        if (Test-Path $cand) { return $cand }
    }
    throw "No native H0 compiler found under $root"
}

function Show-Help {
    @"
H0 Native Self-Hosted CLI (zero external dependencies)

Usage:
  h0 build <file.h0> [-o <out>] [--target win|linux|rv64|win-gui|rv64-boot]
  h0 run <file.h0> [-- <args...>]
  h0 check <file.h0> [--target win|linux|rv64|win-gui|rv64-boot]
  h0 repair <file.h0> [--target win|linux|rv64] [--patch]
  h0 coach <file.h0> [--target win|linux|rv64]
  h0 corpus [dir] [-o <out.jsonl>]
  h0 guide <file.h0> [--target win|linux|rv64]
  h0 index <file.h0> [--named]
  h0 extract <file.h0> <selector>
  h0 callees <file.h0> <ordinal> [--target win|linux|rv64]
  h0 callers <file.h0> <ordinal> [--target win|linux|rv64]
  h0 expand <file.h0>
  h0 bundle <manifest> [-o <out.h0>]
  h0 self-host
  h0 verify
"@ | Write-Host
}

function Invoke-Mode($Compiler, $Mode, $InFile, $OutFile = $null) {
    $tmpOut = if ($OutFile) { $OutFile } else { [IO.Path]::GetTempFileName() }
    $tmpErr = [IO.Path]::GetTempFileName()
    try {
        $p = Start-Process -FilePath $Compiler -ArgumentList $Mode -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardInput $InFile -RedirectStandardOutput $tmpOut -RedirectStandardError $tmpErr -Wait -PassThru
        if ((Get-Item $tmpErr).Length -gt 0) {
            [Console]::Error.Write([IO.File]::ReadAllText($tmpErr, [Text.Encoding]::UTF8))
        }
        if (-not $OutFile -and (Get-Item $tmpOut).Length -gt 0) {
            [Console]::Out.Write([IO.File]::ReadAllText($tmpOut, [Text.Encoding]::UTF8))
        }
        return $p.ExitCode
    } finally {
        Remove-Item -LiteralPath $tmpErr -Force -ErrorAction SilentlyContinue
        if (-not $OutFile) { Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue }
    }
}

$compiler = Get-Compiler

switch ($Command) {
    "help" { Show-Help; exit 0 }
    "-h"   { Show-Help; exit 0 }
    "--help" { Show-Help; exit 0 }
    "self-host" {
        & (Join-Path $PSScriptRoot "rebuild.ps1") -FixedPoint
        exit $LASTEXITCODE
    }
    "verify" {
        & (Join-Path $PSScriptRoot "verify.ps1")
        exit $LASTEXITCODE
    }
    "build" {
        if ($Rest.Count -lt 1) { throw "usage: h0 build <file.h0> [-o out] [--target win|linux|rv64|win-gui|rv64-boot]" }
        $src = (Resolve-Path $Rest[0]).Path
        $out = $null; $target = "win"
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -in @("-o", "--output")) { $out = $Rest[++$i] }
            elseif ($Rest[$i] -eq "--target") { $target = $Rest[++$i] }
        }
        $modeMap = @{ "win" = 0; "linux" = 1; "rv64" = 2; "win-gui" = 8; "rv64-boot" = 25 }
        if (-not $modeMap.ContainsKey($target)) { throw "unknown target: $target" }
        if (-not $out) {
            $base = [IO.Path]::GetFileNameWithoutExtension($src)
            $ext = if ($target -in @("win", "win-gui")) { ".exe" } elseif ($target -eq "rv64") { ".bin" } else { "" }
            $out = Join-Path (Get-Location) "$base$ext"
        }
        $code = Invoke-Mode $compiler $modeMap[$target] $src $out
        if ($code -ne 0) { Remove-Item -LiteralPath $out -Force -ErrorAction SilentlyContinue }
        exit $code
    }
    "run" {
        if ($Rest.Count -lt 1) { throw "usage: h0 run <file.h0> [-- args...]" }
        $src = (Resolve-Path $Rest[0]).Path
        $runArgs = @()
        if ($Rest.Count -gt 1) {
            $start = if ($Rest[1] -eq "--") { 2 } else { 1 }
            if ($start -lt $Rest.Count) { $runArgs = $Rest[$start..($Rest.Count - 1)] }
        }
        $tmpExe = [IO.Path]::Combine([IO.Path]::GetTempPath(), "h0-run-" + [Guid]::NewGuid().ToString("N") + ".exe")
        try {
            $code = Invoke-Mode $compiler 0 $src $tmpExe
            if ($code -ne 0) { exit $code }
            & $tmpExe @runArgs
            exit $LASTEXITCODE
        } finally {
            Remove-Item -LiteralPath $tmpExe -Force -ErrorAction SilentlyContinue
        }
    }
    "check" {
        if ($Rest.Count -lt 1) { throw "usage: h0 check <file.h0> [--target win|linux|rv64|win-gui|rv64-boot]" }
        $src = (Resolve-Path $Rest[0]).Path
        $target = "win"
        for ($i = 1; $i -lt $Rest.Count; $i++) { if ($Rest[$i] -eq "--target") { $target = $Rest[++$i] } }
        $modeMap = @{ "win" = 5; "linux" = 6; "rv64" = 7; "win-gui" = 9; "rv64-boot" = 26 }
        if (-not $modeMap.ContainsKey($target)) { throw "unknown target: $target" }
        exit (Invoke-Mode $compiler $modeMap[$target] $src)
    }
    "repair" {
        if ($Rest.Count -lt 1) { throw "usage: h0 repair <file.h0> [--target win|linux|rv64] [--patch]" }
        $src = (Resolve-Path $Rest[0]).Path
        $target = "win"; $patch = $false
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -eq "--target") { $target = $Rest[++$i] }
            elseif ($Rest[$i] -eq "--patch") { $patch = $true }
        }
        $base = if ($patch) { 14 } else { 11 }
        $off = @{ "win" = 0; "linux" = 1; "rv64" = 2 }[$target]
        exit (Invoke-Mode $compiler ($base + $off) $src)
    }
    "coach" {
        if ($Rest.Count -lt 1) { throw "usage: h0 coach <file.h0> [--target win|linux|rv64]" }
        $src = (Resolve-Path $Rest[0]).Path
        $target = "win"
        for ($i = 1; $i -lt $Rest.Count; $i++) { if ($Rest[$i] -eq "--target") { $target = $Rest[++$i] } }
        $chkMode = @{ "win" = 5; "linux" = 6; "rv64" = 7 }[$target]
        $repMode = @{ "win" = 11; "linux" = 12; "rv64" = 13 }[$target]
        $tmpOut = [IO.Path]::GetTempFileName()
        try {
            $code = Invoke-Mode $compiler $chkMode $src $tmpOut
            $diag = [IO.File]::ReadAllText($tmpOut, [Text.Encoding]::UTF8)
            [Console]::Out.Write($diag)
            if ($code -eq 0) { exit 0 }
            if ($diag -match "Line (\d+), column (\d+)") {
                $lnNum = [int]$Matches[1]; $colNum = [int]$Matches[2]
                $srcLines = [IO.File]::ReadAllLines($src, [Text.Encoding]::UTF8)
                if ($lnNum -ge 1 -and $lnNum -le $srcLines.Count) {
                    $lineTxt = $srcLines[$lnNum - 1]
                    Write-Host ("  {0,4} | {1}" -f $lnNum, $lineTxt)
                    $pad = " " * [Math]::Max(0, $colNum - 1)
                    Write-Host ("       | {0}^" -f $pad)
                }
            }
            $repOut = [IO.Path]::GetTempFileName()
            try {
                $rcRep = Invoke-Mode $compiler $repMode $src $repOut
                if ($rcRep -eq 0) {
                    Write-Host "--- auto-repair candidate ---"
                    [Console]::Out.Write([IO.File]::ReadAllText($repOut, [Text.Encoding]::UTF8))
                }
            } finally { Remove-Item -LiteralPath $repOut -Force -ErrorAction SilentlyContinue }
            exit $code
        } finally { Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue }
    }
    "corpus" {
        $dirs = @(); $outFile = $null
        for ($i = 0; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -in @("-o", "--output")) { $outFile = $Rest[++$i] }
            else { $dirs += $Rest[$i] }
        }
        if ($dirs.Count -eq 0) { $dirs = @((Join-Path $root "std"), (Join-Path $root "examples")) }
        $tmpExe = [IO.Path]::Combine([IO.Path]::GetTempPath(), "h0-corpus-" + [Guid]::NewGuid().ToString("N") + ".exe")
        $tmpBatch = [IO.Path]::GetTempFileName()
        $tmpChunk = [IO.Path]::GetTempFileName()
        try {
            $code = Invoke-Mode $compiler 0 (Join-Path $root "examples\corpus-gen.h0") $tmpExe
            if ($code -ne 0) { exit $code }
            $sb = [Text.StringBuilder]::new()
            $batch = [Text.StringBuilder]::new()
            $flush = {
                if ($batch.Length -eq 0) { return }
                [IO.File]::WriteAllText($tmpBatch, $batch.ToString(), [Text.UTF8Encoding]::new($false))
                $p = Start-Process -FilePath $tmpExe -WorkingDirectory $root -WindowStyle Hidden `
                    -RedirectStandardInput $tmpBatch -RedirectStandardOutput $tmpChunk -Wait -PassThru
                if ($p.ExitCode -eq 0) { [void]$sb.Append([IO.File]::ReadAllText($tmpChunk, [Text.Encoding]::UTF8)) }
                [void]$batch.Clear()
            }
            foreach ($d in $dirs) {
                $files = if (Test-Path $d -PathType Leaf) { @(Get-Item $d) } else { Get-ChildItem $d -Filter "*.h0" | Sort-Object Name }
                foreach ($f in $files) {
                    $txt = [IO.File]::ReadAllText($f.FullName, [Text.Encoding]::UTF8)
                    if ($batch.Length -gt 0 -and ($batch.Length + $txt.Length + 4) -gt 200000) { & $flush }
                    [void]$batch.Append($txt).Append("`n`n")
                }
            }
            & $flush
            if ($outFile) { [IO.File]::WriteAllText($outFile, $sb.ToString(), [Text.UTF8Encoding]::new($false)) }
            else { [Console]::Out.Write($sb.ToString()) }
            exit 0
        } finally { Remove-Item -LiteralPath $tmpExe, $tmpBatch, $tmpChunk -Force -ErrorAction SilentlyContinue }
    }
    "expand" {
        if ($Rest.Count -lt 1) { throw "usage: h0 expand <file.h0>" }
        exit (Invoke-Mode $compiler 3 (Resolve-Path $Rest[0]).Path)
    }
    "index" {
        if ($Rest.Count -lt 1) { throw "usage: h0 index <file.h0> [--named]" }
        $mode = if ($Rest -contains "--named") { 27 } else { 23 }
        exit (Invoke-Mode $compiler $mode (Resolve-Path $Rest[0]).Path)
    }
    "guide" {
        if ($Rest.Count -lt 1) { throw "usage: h0 guide <file.h0> [--target win|linux|rv64]" }
        $src = (Resolve-Path $Rest[0]).Path
        $target = "win"
        for ($i = 1; $i -lt $Rest.Count; $i++) { if ($Rest[$i] -eq "--target") { $target = $Rest[++$i] } }
        $tid = @{ "win" = 0; "linux" = 1; "rv64" = 2 }[$target]
        $tmpIn = [IO.Path]::GetTempFileName()
        try {
            $body = "$tid`n" + [IO.File]::ReadAllText($src, [Text.Encoding]::UTF8)
            [IO.File]::WriteAllText($tmpIn, $body, [Text.UTF8Encoding]::new($false))
            exit (Invoke-Mode $compiler 60 $tmpIn)
        } finally { Remove-Item -LiteralPath $tmpIn -Force -ErrorAction SilentlyContinue }
    }
    "extract" {
        if ($Rest.Count -lt 2) { throw "usage: h0 extract <file.h0> <selector>" }
        $src = (Resolve-Path $Rest[0]).Path; $sel = $Rest[1]
        $tmpIn = [IO.Path]::GetTempFileName()
        try {
            [IO.File]::WriteAllText($tmpIn, "$sel`n" + [IO.File]::ReadAllText($src, [Text.Encoding]::UTF8), [Text.UTF8Encoding]::new($false))
            exit (Invoke-Mode $compiler 24 $tmpIn)
        } finally { Remove-Item -LiteralPath $tmpIn -Force -ErrorAction SilentlyContinue }
    }
    { $_ -in @("callees", "callers") } {
        if ($Rest.Count -lt 2) { throw "usage: h0 $_ <file.h0> <ordinal> [--target win|linux|rv64]" }
        $src = (Resolve-Path $Rest[0]).Path; $ord = $Rest[1]; $target = "win"
        for ($i = 2; $i -lt $Rest.Count; $i++) { if ($Rest[$i] -eq "--target") { $target = $Rest[++$i] } }
        $base = if ($Command -eq "callees") { 33 } else { 36 }
        $off = @{ "win" = 0; "linux" = 1; "rv64" = 2 }[$target]
        $tmpIn = [IO.Path]::GetTempFileName()
        try {
            [IO.File]::WriteAllText($tmpIn, "$ord`n" + [IO.File]::ReadAllText($src, [Text.Encoding]::UTF8), [Text.UTF8Encoding]::new($false))
            exit (Invoke-Mode $compiler ($base + $off) $tmpIn)
        } finally { Remove-Item -LiteralPath $tmpIn -Force -ErrorAction SilentlyContinue }
    }
    "bundle" {
        if ($Rest.Count -lt 1) { throw "usage: h0 bundle <manifest> [-o out.h0]" }
        $src = (Resolve-Path $Rest[0]).Path; $out = $null
        for ($i = 1; $i -lt $Rest.Count; $i++) { if ($Rest[$i] -in @("-o", "--output")) { $out = $Rest[++$i] } }
        exit (Invoke-Mode $compiler 48 $src $out)
    }
    default {
        Write-Error "Unknown command: $Command (run 'h0 help')"
        exit 2
    }
}
