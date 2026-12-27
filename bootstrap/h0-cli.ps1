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

function Test-OrdinalCheckToken {
    param([string]$Value, [string[]]$Allowed)
    foreach ($token in $Allowed) {
        if ([string]::Equals($Value, $token, [StringComparison]::Ordinal)) { return $true }
    }
    return $false
}

function Show-Help {
    @"
H0 Native Self-Hosted CLI (zero external dependencies)

Usage:
  h0 build <file.h0> [-o <out>] [--target win|linux|rv64|win-gui|rv64-boot] [--sandbox] [--with <mod.h0>...]
  h0 run <file.h0> [--sandbox] [--with <mod.h0>...] [-- <args...>]
  h0 audit <file.h0> [--strict] [--with <mod.h0>...]
  h0 test [file.h0|dir] [--with <mod.h0>...]
  h0 mcp [--build [-o <out>]]
  h0 check <file.h0> [--target win|linux|rv64|win-gui|rv64-boot] [--sandbox] [--with <mod.h0>...]
  h0 repair <file.h0> [--target win|linux|rv64] [--patch]
  h0 coach <file.h0> [--target win|linux|rv64] [--with <mod.h0>...]
  h0 corpus [dir] [-o <out.jsonl>]
  h0 guide <file.h0> [--target win|linux|rv64]
  h0 index <file.h0> [--named]
  h0 graph <file.h0> [--target win|linux|rv64]
  h0 extract <file.h0> <selector>
  h0 focus <file.h0> <selector> [--target win|linux|rv64]
  h0 propose <file.h0> <selector> [--target win|linux|rv64] [--out new.h0] < body.txt
  h0 callees <file.h0> <ordinal> [--target win|linux|rv64]
  h0 callers <file.h0> <ordinal> [--target win|linux|rv64]
  h0 expand <file.h0>
  h0 bundle <manifest> [-o <out.h0>]
  h0 tools <library.h0> [--schema|--emit-source] [-o <new>] [--target win|linux]
  h0 resolve <file.h0> -o <new.h0> [--target win|linux|rv64] [--with <mod.h0>...]
  h0 replay <resolved.h0> -o <new> [--target win|linux|rv64]
  h0 self-host
  h0 verify
"@ | Write-Host
}

function Test-SafeStdModule($ModRel) {
    if ($ModRel -match '\.\.' -or $ModRel -match '\\' -or $ModRel -notmatch '^std/[A-Za-z0-9._-]+\.h0$') {
        return $false
    }
    $stdRoot = [IO.Path]::GetFullPath((Join-Path $root "std")) + [IO.Path]::DirectorySeparatorChar
    $full = [IO.Path]::GetFullPath((Join-Path $root $ModRel))
    return $full.StartsWith($stdRoot, [StringComparison]::OrdinalIgnoreCase)
}

function Get-DeclaredModules($SrcPath) {
    $mods = [Collections.Generic.List[string]]::new()
    $head = [Collections.Generic.List[string]]::new()
    $sr = [IO.StreamReader]::new($SrcPath, [Text.Encoding]::UTF8)
    try {
        for ($i = 0; $i -lt 8 -and -not $sr.EndOfStream; $i++) {
            $head.Add($sr.ReadLine())
        }
    } finally { $sr.Dispose() }
    $headerText = ($head | Where-Object { $_ -match '^\s*#' }) -join " "
    if ($headerText) {
        foreach ($m in [regex]::Matches($headerText, 'std/[A-Za-z0-9._-]+\{([A-Za-z0-9_, -]+)\}\.h0')) {
            $prefix = $m.Value.Substring(0, $m.Value.IndexOf('{'))
            foreach ($part in ($m.Groups[1].Value -split ',')) {
                $t = $part.Trim()
                if ($t -match '^[A-Za-z0-9_-]+$') {
                    $p = "$prefix$t.h0"
                    if ((Test-SafeStdModule $p) -and -not $mods.Contains($p)) { $mods.Add($p) }
                }
            }
        }
        foreach ($m in [regex]::Matches($headerText, 'std/[A-Za-z0-9._-]+\.h0')) {
            $p = $m.Value
            if ((Test-SafeStdModule $p) -and -not $mods.Contains($p)) { $mods.Add($p) }
        }
    }
    if ([IO.Path]::GetFileName($SrcPath) -eq "number.h0" -and $mods.Count -eq 0) {
        $mods.Add("std/num.h0")
    }
    return $mods
}

function Prepare-Source($SrcPath, [string[]]$ExtraMods = @()) {
    $auto = Get-DeclaredModules $SrcPath
    if ($auto.Count -eq 0 -and ($ExtraMods | Where-Object { $_ }).Count -eq 0) {
        return @{ Path = $SrcPath; Temp = $null }
    }
    $parts = @([IO.File]::ReadAllText($SrcPath, [Text.Encoding]::UTF8))
    $seen = [Collections.Generic.HashSet[string]]::new()
    foreach ($m in $auto) {
        if (-not (Test-SafeStdModule $m)) { throw "security error: rejected unsafe auto-declared module path: $m" }
        if (-not $seen.Add($m)) { continue }
        $mp = [IO.Path]::GetFullPath((Join-Path $root $m))
        $item = Get-Item -LiteralPath $mp -ErrorAction Stop
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "security error: symlinked std module rejected: $m"
        }
        $parts += [IO.File]::ReadAllText($mp, [Text.Encoding]::UTF8)
    }
    foreach ($m in $ExtraMods) {
        if (-not $m -or -not $seen.Add($m)) { continue }
        $mp = if ([IO.Path]::IsPathRooted($m)) { $m } else { Join-Path $root $m }
        if (-not (Test-Path $mp)) { throw "Module not found: $m" }
        $parts += [IO.File]::ReadAllText($mp, [Text.Encoding]::UTF8)
    }
    $tmp = [IO.Path]::Combine([IO.Path]::GetTempPath(), "h0-src-" + [Guid]::NewGuid().ToString("N") + ".h0")
    [IO.File]::WriteAllText($tmp, ($parts -join "`n"), [Text.UTF8Encoding]::new($false))
    return @{ Path = $tmp; Temp = $tmp }
}

function Invoke-Audit($Compiler, $SrcPath, [bool]$Strict = $false, [bool]$Quiet = $false) {
    $rawSrc = [IO.File]::ReadAllText($SrcPath, [Text.Encoding]::UTF8)
    $cap = @{}; $info = @{}
    if ($rawSrc -match '[\u202A-\u202E\u2066-\u2069\u200E\u200F\u061C\x00]') {
        $cap["TROJAN_BIDI"] = 1
    }
    $expFile = [IO.Path]::GetTempFileName()
    try {
        $rc = Invoke-Mode $Compiler 3 $SrcPath $expFile
        $text = if ($rc -eq 0 -and (Get-Item $expFile).Length -gt 0) {
            [IO.File]::ReadAllText($expFile, [Text.Encoding]::UTF8)
        } else {
            $rawSrc
        }
    } finally { Remove-Item -LiteralPath $expFile -Force -ErrorAction SilentlyContinue }

    foreach ($rawLine in ($text -split "`r?`n")) {
        if ($rawLine -match '^\s*#') { continue }
        if ($rawLine -match '^\s*>\+([^\s#]+)') {
            $hdr = $Matches[1]
            if ($hdr -match '[0bckop]') { $cap["NETWORK"] = 1 }
            if ($hdr -match '[4aw]') { $cap["FILESYSTEM"] = 1 }
            if ($hdr -match 'f') { $cap["DYNAMIC_FFI"] = 1 }
            if ($hdr -match 'g') { $cap["MANUAL_MMAP"] = 1 }
            if ($hdr -match '[sxy]') { $cap["THREADS"] = 1 }
            if ($hdr -match '[rt]') { $cap["BARE_METAL"] = 1 }
            if ($hdr -match '[17]') { $info["STDIO"] = 1 }
            if ($hdr -match '[nq]') { $info["ARGV"] = 1 }
            if ($hdr -match 'l') { $info["CLOCK"] = 1 }
            continue
        }
        if ($rawLine -match '^\s*>([0-9]+)') {
            $hdr = $Matches[1]
            if ($hdr -match '0') { $cap["NETWORK"] = 1 }
            if ($hdr -match '4') { $cap["FILESYSTEM"] = 1 }
            if ($hdr -match '1') { $info["STDIO"] = 1 }
            continue
        }
        if ($rawLine -match '^\s*>\S') {
            $cap["FILESYSTEM"] = 1
            continue
        }
        # Strip string literals & inline comments before scanning tokens
        $sb = [Text.StringBuilder]::new()
        $inQ = $false; $esc = $false
        for ($i = 0; $i -lt $rawLine.Length; $i++) {
            $ch = $rawLine[$i]
            if ($inQ) {
                if ($esc) { $esc = $false }
                elseif ($ch -eq '\') { $esc = $true }
                elseif ($ch -eq '"') { $inQ = $false }
            } else {
                if ($ch -eq '"') { $inQ = $true; [void]$sb.Append('"') }
                elseif ($ch -eq '#') { break }
                else { [void]$sb.Append($ch) }
            }
        }
        $code = $sb.ToString()
        if ($code.Contains('\!')) { $cap["UNSAFE_RAW_PTR"] = 1 }
        if ($code -match '_h0_host_dl0|_h0_host_win|\\@') { $cap["DYNAMIC_FFI"] = 1 }
        if ($code -match '_h0_host_map|:m0\b|:m1\b') { $cap["MANUAL_MMAP"] = 1 }
        if ($code -match '_h0_host_tcp_|_h0_host_nx|_h0_host_x11|_h0_host_unix') { $cap["NETWORK"] = 1 }
        if ($code -match '_h0_host_file_|_h0_host_ls0|_h0_host_dir') { $cap["FILESYSTEM"] = 1 }
        if ($code -match '_h0_host_pr0') { $cap["PROCESS"] = 1 }
        if ($code -match '_h0_host_th0|_h0_host_mu0|_h0_host_mt0') { $cap["THREADS"] = 1 }
        if ($code -match '_h0_host_std|_h0_host_get|_h0_host_put|_h0_host_flush') { $info["STDIO"] = 1 }
        if ($code -match '_h0_host_ar0') { $info["ARGV"] = 1 }
        if ($code -match '_h0_host_tm0|_h0_host_sl0') { $info["CLOCK"] = 1 }
    }
    $order = @("TROJAN_BIDI","UNSAFE_RAW_PTR","DYNAMIC_FFI","MANUAL_MMAP","NETWORK","FILESYSTEM","PROCESS","THREADS","BARE_METAL")
    $elev = @($order | Where-Object { $cap.ContainsKey($_) })
    $baseList = @(@("STDIO","ARGV","CLOCK") | Where-Object { $info.ContainsKey($_) })
    $baseStr = if ($baseList.Count -gt 0) { $baseList -join "," } else { "PURE_COMPUTE" }
    if (-not $Quiet) {
        if ($elev.Count -eq 0) { Write-Host "POLICY: SANDBOX-SAFE ($baseStr)" }
        else { Write-Host "POLICY: ELEVATED ($($elev -join ',')) [base=$baseStr]" }
    } elseif ($Strict -and $elev.Count -gt 0) {
        [Console]::Error.WriteLine("h0 sandbox: blocked elevated capabilities: $($elev -join ',')")
    }
    if ($Strict -and $elev.Count -gt 0) { return 3 }
    return 0
}

function Write-CompileFailureDiagnostic($Compiler, $Mode, $InFile, $SourcePath, $CompileExitCode) {
    $diagnosticFile = $null
    try {
        [Console]::Error.WriteLine("h0: compilation failed (exit ${CompileExitCode}): $SourcePath")
        $checkModes = @{ 0 = 5; 1 = 6; 2 = 7; 8 = 9; 25 = 26 }
        if (-not $checkModes.ContainsKey([int]$Mode)) { return }
        $diagnosticFile = [IO.Path]::GetTempFileName()
        $checkExit = Invoke-Mode $Compiler $checkModes[[int]$Mode] $InFile $diagnosticFile
        if ($checkExit -ne 0) {
            if ((Get-Item -LiteralPath $diagnosticFile).Length -gt 0) {
                [Console]::Error.Write([IO.File]::ReadAllText($diagnosticFile, [Text.Encoding]::UTF8))
            } else {
                [Console]::Error.WriteLine('h0: diagnostic check failed without diagnostic text.')
            }
        } else {
            [Console]::Error.WriteLine("h0: diagnostic check passed; compilation still failed with exit ${CompileExitCode}.")
        }
    } catch {
        try { [Console]::Error.WriteLine("h0: diagnostic check unavailable: $($_.Exception.Message)") } catch { }
    } finally {
        if ($diagnosticFile) { Remove-Item -LiteralPath $diagnosticFile -Force -ErrorAction SilentlyContinue }
    }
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
        if ($Rest.Count -lt 1) { throw "usage: h0 build <file.h0> [-o out] [--target win|linux|rv64|win-gui|rv64-boot] [--sandbox] [--with mod.h0...]" }
        $src = (Resolve-Path $Rest[0]).Path
        $out = $null; $target = "win"; $withMods = @(); $sandbox = $false
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -in @("-o", "--output")) { $out = $Rest[++$i] }
            elseif ($Rest[$i] -eq "--target") { $target = $Rest[++$i] }
            elseif ($Rest[$i] -eq "--with") { $withMods += $Rest[++$i] }
            elseif ($Rest[$i] -eq "--sandbox") { $sandbox = $true }
        }
        $modeMap = @{ "win" = 0; "linux" = 1; "rv64" = 2; "win-gui" = 8; "rv64-boot" = 25 }
        if (-not $modeMap.ContainsKey($target)) { throw "unknown target: $target" }
        if (-not $out) {
            $base = [IO.Path]::GetFileNameWithoutExtension($src)
            $ext = if ($target -in @("win", "win-gui")) { ".exe" } elseif ($target -eq "rv64") { ".bin" } else { "" }
            $out = Join-Path (Get-Location) "$base$ext"
        }
        $prep = Prepare-Source $src $withMods
        try {
            if ($sandbox) {
                $arc = Invoke-Audit $compiler $prep.Path $true $true
                if ($arc -ne 0) { exit $arc }
            }
            $code = Invoke-Mode $compiler $modeMap[$target] $prep.Path $out
            if ($code -ne 0) {
                try { Write-CompileFailureDiagnostic $compiler $modeMap[$target] $prep.Path $src $code | Out-Null } catch { }
                Remove-Item -LiteralPath $out -Force -ErrorAction SilentlyContinue
            }
            exit $code
        } finally { if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue } }
    }
    "run" {
        if ($Rest.Count -lt 1) { throw "usage: h0 run <file.h0> [--sandbox] [--with mod.h0...] [-- args...]" }
        $src = (Resolve-Path $Rest[0]).Path
        $withMods = @(); $runArgs = @(); $sandbox = $false
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -eq "--") {
                if ($i + 1 -lt $Rest.Count) { $runArgs = $Rest[($i + 1)..($Rest.Count - 1)] }
                break
            } elseif ($Rest[$i] -eq "--with") { $withMods += $Rest[++$i] }
            elseif ($Rest[$i] -eq "--sandbox") { $sandbox = $true }
            else { $runArgs += $Rest[$i] }
        }
        $prep = Prepare-Source $src $withMods
        $tmpExe = [IO.Path]::Combine([IO.Path]::GetTempPath(), "h0-run-" + [Guid]::NewGuid().ToString("N") + ".exe")
        try {
            if ($sandbox) {
                $arc = Invoke-Audit $compiler $prep.Path $true $true
                if ($arc -ne 0) { exit $arc }
            }
            $code = Invoke-Mode $compiler 0 $prep.Path $tmpExe
            if ($code -ne 0) {
                try { Write-CompileFailureDiagnostic $compiler 0 $prep.Path $src $code | Out-Null } catch { }
                exit $code
            }
            & $tmpExe @runArgs
            exit $LASTEXITCODE
        } finally {
            Remove-Item -LiteralPath $tmpExe -Force -ErrorAction SilentlyContinue
            if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue }
        }
    }
    "audit" {
        if ($Rest.Count -lt 1) { throw "usage: h0 audit <file.h0> [--strict] [--with mod.h0...]" }
        $src = (Resolve-Path $Rest[0]).Path
        $withMods = @(); $strict = $false
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -eq "--with") { $withMods += $Rest[++$i] }
            elseif ($Rest[$i] -eq "--strict") { $strict = $true }
        }
        $prep = Prepare-Source $src $withMods
        try { exit (Invoke-Audit $compiler $prep.Path $strict $false) }
        finally { if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue } }
    }
    "test" {
        $targetPath = if ($Rest.Count -ge 1 -and $Rest[0] -ne "--with") { $Rest[0] } else { Join-Path $root "examples\test-suite.h0" }
        $withMods = @()
        for ($i = 0; $i -lt $Rest.Count; $i++) { if ($Rest[$i] -eq "--with") { $withMods += $Rest[++$i] } }
        $resolved = (Resolve-Path $targetPath).Path
        $testFiles = if (Test-Path $resolved -PathType Leaf) { @(Get-Item $resolved) } else {
            Get-ChildItem $resolved -Filter "*.h0" | Where-Object { $_.Name -match '^test-|-test\.h0$' } | Sort-Object Name
        }
        if ($testFiles.Count -eq 0) { throw "No H0 test files found at $targetPath" }
        $failed = 0
        foreach ($tf in $testFiles) {
            Write-Host "=== h0 test: $($tf.Name) ==="
            $prep = Prepare-Source $tf.FullName $withMods
            $tmpExe = [IO.Path]::Combine([IO.Path]::GetTempPath(), "h0-test-" + [Guid]::NewGuid().ToString("N") + ".exe")
            try {
                $code = Invoke-Mode $compiler 0 $prep.Path $tmpExe
                if ($code -ne 0) { $failed++; continue }
                & $tmpExe
                if ($LASTEXITCODE -ne 0) { $failed++ }
            } finally {
                Remove-Item -LiteralPath $tmpExe -Force -ErrorAction SilentlyContinue
                if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue }
            }
        }
        exit $(if ($failed -eq 0) { 0 } else { 1 })
    }
    "mcp" {
        $src = Join-Path $root "examples\mcp-server.h0"
        $buildOnly = $false; $out = $null
        for ($i = 0; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -eq "--build") { $buildOnly = $true }
            elseif ($Rest[$i] -in @("-o", "--output")) { $out = $Rest[++$i]; $buildOnly = $true }
        }
        if ($buildOnly) {
            if (-not $out) { $out = Join-Path (Get-Location) "h0-mcp.exe" }
            $code = Invoke-Mode $compiler 0 $src $out
            if ($code -ne 0) { Remove-Item -LiteralPath $out -Force -ErrorAction SilentlyContinue }
            exit $code
        }
        $tmpExe = [IO.Path]::Combine([IO.Path]::GetTempPath(), "h0-mcp-" + [Guid]::NewGuid().ToString("N") + ".exe")
        try {
            $code = Invoke-Mode $compiler 0 $src $tmpExe
            if ($code -ne 0) { exit $code }
            & $tmpExe
            exit $LASTEXITCODE
        } finally { Remove-Item -LiteralPath $tmpExe -Force -ErrorAction SilentlyContinue }
    }
    "check" {
        if ($Rest.Count -lt 1) {
            [Console]::Error.WriteLine("usage: h0 check <file.h0> [--target win|linux|rv64|win-gui|rv64-boot] [--sandbox] [--with mod.h0...]")
            exit 2
        }
        $target = "win"; $withMods = @(); $sandbox = $false
        $modeMap = @{ "win" = 5; "linux" = 6; "rv64" = 7; "win-gui" = 9; "rv64-boot" = 26 }
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if (Test-OrdinalCheckToken $Rest[$i] @("--target", "--with")) {
                $option = [string]$Rest[$i]
                if ($i + 1 -ge $Rest.Count -or [string]::IsNullOrEmpty([string]$Rest[$i + 1]) -or (Test-OrdinalCheckToken $Rest[$i + 1] @("--target", "--with", "--sandbox"))) {
                    [Console]::Error.WriteLine("missing value for $option")
                    exit 2
                }
                if ([string]::Equals($option, "--target", [StringComparison]::Ordinal)) {
                    $value = [string]$Rest[++$i]
                    if (-not (Test-OrdinalCheckToken $value @("win", "linux", "rv64", "win-gui", "rv64-boot"))) {
                        [Console]::Error.WriteLine("unknown target: $value")
                        exit 2
                    }
                    $target = $value
                }
                else { $withMods += $Rest[++$i] }
            }
            elseif ([string]::Equals([string]$Rest[$i], "--sandbox", [StringComparison]::Ordinal)) { $sandbox = $true }
            else {
                [Console]::Error.WriteLine("unknown option: $($Rest[$i])")
                exit 2
            }
        }
        $src = (Resolve-Path $Rest[0]).Path
        $prep = Prepare-Source $src $withMods
        try {
            if ($sandbox) {
                $arc = Invoke-Audit $compiler $prep.Path $true $true
                if ($arc -ne 0) { exit $arc }
            }
            exit (Invoke-Mode $compiler $modeMap[$target] $prep.Path)
        } finally { if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue } }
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
        if ($Rest.Count -lt 1) { throw "usage: h0 coach <file.h0> [--target win|linux|rv64] [--with mod.h0...]" }
        $src = (Resolve-Path $Rest[0]).Path
        $target = "win"; $withMods = @()
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            if ($Rest[$i] -eq "--target") { $target = $Rest[++$i] }
            elseif ($Rest[$i] -eq "--with") { $withMods += $Rest[++$i] }
        }
        $chkMode = @{ "win" = 5; "linux" = 6; "rv64" = 7 }[$target]
        $repMode = @{ "win" = 11; "linux" = 12; "rv64" = 13 }[$target]
        $prep = Prepare-Source $src $withMods
        $tmpOut = [IO.Path]::GetTempFileName()
        try {
            $code = Invoke-Mode $compiler $chkMode $prep.Path $tmpOut
            $diag = [IO.File]::ReadAllText($tmpOut, [Text.Encoding]::UTF8)
            [Console]::Out.Write($diag)
            if ($code -eq 0) { exit 0 }
            if ($diag -match "Line (\d+), column (\d+)") {
                $lnNum = [int]$Matches[1]; $colNum = [int]$Matches[2]
                $srcLines = [IO.File]::ReadAllLines($prep.Path, [Text.Encoding]::UTF8)
                if ($lnNum -ge 1 -and $lnNum -le $srcLines.Count) {
                    $lineTxt = $srcLines[$lnNum - 1]
                    Write-Host ("  {0,4} | {1}" -f $lnNum, $lineTxt)
                    $pad = " " * [Math]::Max(0, $colNum - 1)
                    Write-Host ("       | {0}^" -f $pad)
                }
            }
            $repOut = [IO.Path]::GetTempFileName()
            try {
                $rcRep = Invoke-Mode $compiler $repMode $prep.Path $repOut
                if ($rcRep -eq 0) {
                    Write-Host "--- auto-repair candidate ---"
                    [Console]::Out.Write([IO.File]::ReadAllText($repOut, [Text.Encoding]::UTF8))
                }
            } finally { Remove-Item -LiteralPath $repOut -Force -ErrorAction SilentlyContinue }
            exit $code
        } finally {
            Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue
            if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue }
        }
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
    "graph" {
        if ($Rest.Count -ne 1 -and ($Rest.Count -ne 3 -or $Rest[1] -ne "--target")) {
            throw "usage: h0 graph FILE [--target win|linux|rv64]"
        }
        $target = if ($Rest.Count -eq 3) { $Rest[2] } else { "win" }
        $mode = @{win=64; linux=65; rv64=66}[$target]
        if ($null -eq $mode) { throw "Unknown graph target" }
        exit (Invoke-Mode $compiler $mode (Resolve-Path -LiteralPath $Rest[0]).Path)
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
    { $_ -in @("focus", "propose") } {
        if ($Rest.Count -lt 2 -or ($Rest.Count % 2) -ne 0) {
            throw "usage: h0 $Command <file.h0> <selector> [--target win|linux|rv64] [--out new.h0]"
        }
        $target = "win"
        $destination = $null
        $edit = $Command -eq "propose"
        for ($i = 2; $i -lt $Rest.Count; $i += 2) {
            $value = [string]$Rest[$i + 1]
            if (!$value) { throw "expected an option value" }
            if ($Rest[$i] -ceq "--target") { $target = $value }
            elseif ($edit -and !$destination -and $Rest[$i] -ceq "--out") {
                $destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($value)
            }
            else { throw "unexpected option for $Command" }
        }
        $tid = @{ "win" = 0; "linux" = 1; "rv64" = 2 }[$target]
        $sel = [string]$Rest[1]
        if ($null -eq $tid -or !$sel -or $sel.IndexOfAny([char[]]"`r`n") -ge 0) {
            throw "expected a name or ordinal and a supported target"
        }
        if ($edit -and $compiler -eq (Join-Path $root "bootstrap\seed\h0-windows-x64.exe")) {
            throw "Run h0 self-host to build the compiler with propose support."
        }
        # Pass the original bytes through without BOM or newline conversions.
        $src = [IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $Rest[0]).Path)
        $frame = "$tid`n$sel`n"
        if ($edit) { $frame += "$($src.Length)`n" }
        $header = [Text.Encoding]::UTF8.GetBytes($frame)
        $start = [Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $compiler
        $start.Arguments = if ($edit) { "62" } else { "49" }
        $start.WorkingDirectory = $root
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardInput = $true
        $start.RedirectStandardOutput = $true
        $reply = [IO.MemoryStream]::new()
        $process = [Diagnostics.Process]::Start($start)
        try {
            $copy = $process.StandardOutput.BaseStream.CopyToAsync($reply)
            $toCompiler = $process.StandardInput.BaseStream
            try {
                $toCompiler.Write($header, 0, $header.Length)
                $toCompiler.Write($src, 0, $src.Length)
                if ($edit) {
                    $toCompiler.WriteByte(10)
                    [Console]::OpenStandardInput().CopyTo($toCompiler)
                }
            } finally { $toCompiler.Close() }
            $process.WaitForExit()
            $copy.GetAwaiter().GetResult() | Out-Null
            if ($process.ExitCode -ne 0) {
                $reply.WriteTo([Console]::OpenStandardError())
            } elseif ($destination) {
                try {
                    $outputFile = [IO.File]::Open($destination, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
                } catch [IO.IOException] {
                    [Console]::Error.WriteLine("h0: --out needs a new file")
                    exit 2
                }
                try { $reply.WriteTo($outputFile) } finally { $outputFile.Dispose() }
            } else {
                $reply.WriteTo([Console]::OpenStandardOutput())
            }
            exit $process.ExitCode
        } finally { $process.Dispose(); $reply.Dispose() }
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
    "tools" {
        if (!$Rest.Count -or $compiler -eq (Join-Path $root "bootstrap\seed\h0-windows-x64.exe")) {
            throw "h0 tools requires a rebuilt compiler and a source library"
        }
        $src = (Resolve-Path -LiteralPath $Rest[0]).Path
        $destination = $null
        $format = 'binary'
        $target = $null
        for ($i = 1; $i -lt $Rest.Count; $i++) {
            $flag = $Rest[$i]
            if ($flag -cin @("--schema", "--emit-source")) {
                if ($format -ne "binary") { throw "h0 tools accepts only one of --schema and --emit-source" }
                $format = $flag
                continue
            }
            if ($flag -ceq "--target" -and ($target -or ($i + 1) -ge $Rest.Count -or $Rest[$i + 1] -cnotin @("win", "linux"))) {
                throw "h0 tools accepts --target win or --target linux once"
            }
            if (++$i -ge $Rest.Count -or !$Rest[$i]) { throw "expected an option value" }
            if ($flag -ceq "--target") {
                $target = $Rest[$i]
            }
            elseif (!$destination -and $flag -cin @("-o", "--out")) {
                $destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Rest[$i])
            }
            else { throw "unexpected option for h0 tools" }
        }
        if ($format -eq 'binary' -and !$destination) { throw "h0 tools requires -o NEW for a binary" }
        $mode = if ($target -eq 'linux') { 1 } else { 0 }
        $snapshot = $generated = $outputPath = $null
        try {
            $snapshot = [IO.Path]::GetTempFileName()
            $generated = [IO.Path]::GetTempFileName()
            $outputPath = [IO.Path]::GetTempFileName()
            [IO.File]::Copy($src, $snapshot, $true)
            $rc = Invoke-Mode $compiler 74 $snapshot $generated
            if ($rc -ne 0) {
                [Console]::Error.Write([IO.File]::ReadAllText($generated, [Text.Encoding]::UTF8))
                exit $rc
            }
            if ($format -eq 'binary') {
                $rc = Invoke-Mode $compiler $mode $generated $outputPath
                if ($rc -ne 0) {
                    Write-CompileFailureDiagnostic $compiler $mode $generated $src $rc | Out-Null
                    exit $rc
                }
            }
            else {
                $rc = Invoke-Mode $compiler ($mode + 5) $generated $outputPath
                if ($rc -ne 0) {
                    [Console]::Error.Write([IO.File]::ReadAllText($outputPath, [Text.Encoding]::UTF8))
                    exit $rc
                }
                if ($format -eq '--schema') {
                    $rc = Invoke-Mode $compiler 75 $snapshot $outputPath
                    if ($rc -ne 0) { exit $rc }
                }
                else { [IO.File]::Copy($generated, $outputPath, $true) }
            }
            if ((Get-Item -LiteralPath $outputPath).Length -eq 0) { exit 2 }
            if ($destination) {
                try {
                    [IO.File]::Copy($outputPath, $destination, $false)
                } catch [IO.IOException] {
                    [Console]::Error.WriteLine("h0 tools could not create the new output file")
                    exit 2
                }
            }
            else {
                $bytes = [IO.File]::ReadAllBytes($outputPath)
                [Console]::OpenStandardOutput().Write($bytes, 0, $bytes.Length)
            }
            exit 0
        }
        finally {
            foreach ($path in @($snapshot, $generated, $outputPath)) {
                if ($path) { Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue }
            }
        }
    }
    { $_ -in @("resolve", "replay") } {
        if ($Rest.Count -lt 3 -or ($Rest.Count % 2) -ne 1 -or
            $compiler -eq (Join-Path $root "bootstrap\seed\h0-windows-x64.exe")) {
            throw "h0 $Command requires a rebuilt compiler, FILE and -o NEW"
        }
        $src = (Resolve-Path -LiteralPath $Rest[0]).Path
        $target = "win"
        $destination = $null
        $mods = @()
        for ($i = 1; $i -lt $Rest.Count; $i += 2) {
            $value = [string]$Rest[$i + 1]
            if (!$value) { throw "expected an option value" }
            if ($Rest[$i] -ceq "--target") { $target = $value }
            elseif (!$destination -and $Rest[$i] -cin @("-o", "--out")) {
                $destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($value)
            }
            elseif ($Command -eq "resolve" -and $Rest[$i] -ceq "--with") { $mods += $value }
            else { throw "unexpected option for $Command" }
        }
        $mode = @{ "win" = 68; "linux" = 69; "rv64" = 70 }[$target]
        if (!$destination -or !$mode) { throw "expected -o NEW and a supported target" }
        $prep = @{ Path = $src; Temp = $null }
        $tmp = [IO.Path]::GetTempFileName()
        try {
            if ($Command -eq "resolve") { $prep = Prepare-Source $src $mods }
            else { $mode += 3 }
            $rc = Invoke-Mode $compiler $mode $prep.Path $tmp
            if ($rc -ne 0) {
                [Console]::Error.Write([IO.File]::ReadAllText($tmp, [Text.Encoding]::UTF8))
                exit $rc
            }
            if ((Get-Item -LiteralPath $tmp).Length -eq 0) { exit 2 }
            try {
                [IO.File]::Copy($tmp, $destination, $false)
            } catch [IO.IOException] {
                [Console]::Error.WriteLine("h0 $Command requires a new file after -o")
                exit 2
            }
            exit 0
        } finally {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
            if ($prep.Temp) { Remove-Item -LiteralPath $prep.Temp -Force -ErrorAction SilentlyContinue }
        }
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
