param([string]$Output = "build/verify")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (![IO.Path]::IsPathRooted($Output)) { $Output = Join-Path $root $Output }
[IO.Directory]::CreateDirectory($Output) | Out-Null

Write-Host "=== [1/4] 4-Stage Fixed-Point Self-Hosting Bootstrap ==="
& (Join-Path $PSScriptRoot "rebuild.ps1") -Output $Output -FixedPoint
$compiler = Join-Path $Output "h0-windows-x64.exe"

function Build-Exe($SrcRel, $OutName) {
    $src = Join-Path $root $SrcRel
    $dst = Join-Path $Output $OutName
    $p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardInput $src -RedirectStandardOutput $dst -Wait -PassThru
    if ($p.ExitCode -ne 0) { throw "Failed to build $SrcRel (exit $($p.ExitCode))" }
    return $dst
}

Write-Host "`n=== [2/4] Auditing All Examples Across Native Targets (Standalone + Multi-Module Bundles) ==="
$bundles = @{
    "number.h0"          = @("std/num.h0")
    "scalar-library.h0"  = @("std/scalar.h0")
    "gzip.h0"            = @("std/gzip.h0", "std/gzip-encode.h0")
    "text-editor.h0"     = @("std/editor-pieces.h0", "std/editor-stream.h0")
    "redis-subset.h0"    = @("std/resp2.h0", "std/redis-store.h0", "std/redis-commands.h0", "std/redis-loop.h0")
    "sql-subset.h0"      = @("std/sql-lexer.h0", "std/sql-storage.h0", "std/sql-insert.h0", "std/sql-select.h0", "std/sql-expr.h0", "std/sql-eval.h0", "std/sql-query.h0")
    "lox.h0"             = @("std/lox-lexer.h0", "std/lox-expression.h0", "std/lox-syntax.h0", "std/lox-context.h0", "std/lox-locals.h0", "std/lox-heap.h0", "std/lox-value.h0", "std/lox-object.h0", "std/lox-bytecode.h0", "std/lox-vm.h0")
    "markdown.h0"        = @("std/markdown.h0", "std/markdown-inline.h0", "std/markdown-html.h0", "std/markdown-list.h0", "std/markdown-emphasis.h0", "std/markdown-uri.h0", "std/markdown-link.h0", "std/markdown-entities.h0", "std/markdown-entities-data.h0", "std/markdown-references.h0", "std/markdown-unicode.h0", "std/markdown-unicode-data.h0")
    "git-repository.h0"  = @("std/git-index.h0", "std/git-glob.h0", "std/git-paths.h0", "std/git-object.h0", "std/git-pack.h0", "std/git-ref.h0", "std/git-history.h0", "std/git-diff.h0", "std/git-patch.h0")
    "grep-repository.h0" = @("std/git-index.h0", "std/git-glob.h0", "std/git-paths.h0", "std/git-object.h0", "std/git-pack.h0", "std/regex-search.h0")
    "test-suite.h0"      = @("std/test.h0", "std/c-abi.h0")
}
$examples = Get-ChildItem (Join-Path $root "examples/*.h0") | Sort-Object Name
$passed = 0; $winCount = 0; $linCount = 0; $rvCount = 0; $bundleCount = 0; $otherCount = 0; $failed = @()
$tmpIn = Join-Path $Output "check.in.h0"
$tmpOut = Join-Path $Output "check.out"
$tmpErr = Join-Path $Output "check.err"
foreach ($ex in $examples) {
    $okAny = $false
    $checkFile = $ex.FullName
    $isBundle = $bundles.ContainsKey($ex.Name)
    if ($isBundle) {
        $parts = @([IO.File]::ReadAllText($ex.FullName, [Text.Encoding]::UTF8))
        foreach ($mod in $bundles[$ex.Name]) {
            $parts += [IO.File]::ReadAllText((Join-Path $root $mod), [Text.Encoding]::UTF8)
        }
        [IO.File]::WriteAllText($tmpIn, ($parts -join "`n"), [Text.UTF8Encoding]::new($false))
        $checkFile = $tmpIn
    }
    foreach ($mode in @(5, 6, 7, 9, 26)) {
        $p = Start-Process -FilePath $compiler -ArgumentList $mode -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardInput $checkFile -RedirectStandardOutput $tmpOut -RedirectStandardError $tmpErr -Wait -PassThru
        if ($p.ExitCode -eq 0) {
            $okAny = $true
            if ($isBundle) { $bundleCount++ }
            elseif ($mode -eq 5) { $winCount++ }
            elseif ($mode -eq 6) { $linCount++ }
            elseif ($mode -eq 7) { $rvCount++ }
            else { $otherCount++ }
            break
        }
    }
    if ($okAny) { $passed++ } else { $failed += $ex.Name }
}
Remove-Item -LiteralPath $tmpIn, $tmpOut, $tmpErr -Force -ErrorAction SilentlyContinue
Write-Host "Checked $($examples.Count) examples: $passed/$($examples.Count) valid (Win=$winCount, Linux-only=$linCount, RV64-only=$rvCount, Bundles=$bundleCount, GUI/Boot=$otherCount)"
if ($failed.Count -gt 0) { throw "Examples failed all targets: $($failed -join ', ')" }

Write-Host "`n=== [3/4] Live Native Runtime & Pure-H0 Architecture Tests ==="
# 3a. hello.h0
$helloExe = Build-Exe "examples/hello.h0" "hello.exe"
$helloOut = (& $helloExe | Out-String).Trim()
if ($helloOut -ne "Hello from H0.") { throw "hello.h0 unexpected output: $helloOut" }
Write-Host "  [PASS] examples/hello.h0 -> '$helloOut'"

# 3b. calendar.h0
$calExe = Build-Exe "examples/calendar.h0" "calendar.exe"
$calOut = (& $calExe 2026 | Out-String)
if ($calOut -notmatch "2026-01" -or $calOut -notmatch "Su Mo Tu We Th Fr Sa") { throw "calendar.h0 unexpected output" }
Write-Host "  [PASS] examples/calendar.h0 2026"

# 3c. base64.h0
$b64Exe = Build-Exe "examples/base64.h0" "base64.exe"
& $b64Exe
if ($LASTEXITCODE -ne 0) { throw "base64.h0 exited $LASTEXITCODE" }
Write-Host "  [PASS] examples/base64.h0"

# 3d. merkle-tape.h0 (Section-CAS / Merkle-Tape)
$mtExe = Build-Exe "examples/merkle-tape.h0" "merkle-tape.exe"
$mtOutFile = Join-Path $Output "mt.out"
$p = Start-Process -FilePath $mtExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput (Join-Path $root "examples/sha256.h0") -RedirectStandardOutput $mtOutFile -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "merkle-tape.exe failed with $($p.ExitCode)" }
$mtLines = Get-Content $mtOutFile
if ($mtLines.Count -ne 5 -or $mtLines[0] -notmatch "^root [0-9a-f]{64} 4$") {
    throw "merkle-tape unexpected output: $($mtLines -join ' | ')"
}
Write-Host "  [PASS] examples/merkle-tape.h0 -> $($mtLines[0])"

# 3e. self-carrier.h0 (Self-Carrying Executable Binary + Recompilation Proof)
$scExe = Build-Exe "examples/self-carrier.h0" "self-carrier.exe"
$fib20 = (& $scExe 20 | Out-String).Trim()
if ($fib20 -ne "6765") { throw "self-carrier 20 expected 6765, got $fib20" }
$scInfo = (& $scExe --h0-info | Out-String).Trim()
if ($scInfo -notmatch "^bytes=\d+ sha256=[0-9a-f]{64}$") { throw "self-carrier --h0-info bad: $scInfo" }
$extSrc = Join-Path $Output "extracted.h0"
$p = Start-Process -FilePath $scExe -ArgumentList "--h0-source" -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $extSrc -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "self-carrier --h0-source failed" }
$reborn = Join-Path $Output "reborn.exe"
$p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $extSrc -RedirectStandardOutput $reborn -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "self-carrier recompilation failed" }
$rebornFib = (& $reborn 20 | Out-String).Trim()
if ($rebornFib -ne "6765") { throw "reborn 20 expected 6765, got $rebornFib" }
Write-Host "  [PASS] examples/self-carrier.h0 -> fib(20)=$fib20, $scInfo, self-recompiled reborn(20)=$rebornFib"

# 3f. proof-patch.h0 (Proof-Carrying Atomic Section Patcher + OCC Conflict Test)
$ppExe = Build-Exe "examples/proof-patch.h0" "proof-patch.exe"
$helloSrc = [IO.File]::ReadAllText((Join-Path $root "examples/hello.h0"), [Text.Encoding]::UTF8)
$p = Start-Process -FilePath $mtExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput (Join-Path $root "examples/hello.h0") -RedirectStandardOutput $mtOutFile -Wait -PassThru
$preRoot = ((Get-Content $mtOutFile)[0] -split ' ')[1]
$sec0 = ($helloSrc -split "`n")[1].Trim()
$sha = [Security.Cryptography.SHA256]::Create()
$secHash = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes("H0SEC`0$sec0"))).Replace("-", "").ToLower()
$repl = "0 a\b`"Atomic Proof-Patch OK\n`" ?D:!`taZa.1 :fl"
$replLen = [Text.Encoding]::UTF8.GetByteCount($repl)
$goodFrame = Join-Path $Output "good.frame"
[IO.File]::WriteAllText($goodFrame, "$preRoot`n0`n$secHash`n$replLen`n$repl`n$helloSrc", [Text.UTF8Encoding]::new($false))
$patchedSrc = Join-Path $Output "patched.h0"
$ppErr = Join-Path $Output "pp.err"
$p = Start-Process -FilePath $ppExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $goodFrame -RedirectStandardOutput $patchedSrc -RedirectStandardError $ppErr -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "proof-patch valid frame failed: $(Get-Content $ppErr)" }
$patchedExe = Join-Path $Output "patched.exe"
$p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $patchedSrc -RedirectStandardOutput $patchedExe -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "patched.h0 compile failed" }
$patchedOut = (& $patchedExe | Out-String).Trim()
if ($patchedOut -ne "Atomic Proof-Patch OK") { throw "patched.exe output mismatch: $patchedOut" }
$badFrame = Join-Path $Output "bad.frame"
[IO.File]::WriteAllText($badFrame, ("0" * 64) + "`n0`n$secHash`n$replLen`n$repl`n$helloSrc", [Text.UTF8Encoding]::new($false))
$badOut = Join-Path $Output "bad.out"
$p = Start-Process -FilePath $ppExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $badFrame -RedirectStandardOutput $badOut -RedirectStandardError $ppErr -Wait -PassThru
if ($p.ExitCode -ne 3 -or (Get-Item $badOut).Length -ne 0) { throw "proof-patch OCC conflict check failed (exit=$($p.ExitCode))" }
Write-Host "  [PASS] examples/proof-patch.h0 -> atomic splice verified + OCC conflict rejected (exit 3)"

# 3g. ffi-cabi.h0 (Win64 C ABI FFI: msvcrt strlen/abs/pow/sqrt/qsort+callback + kernel32 GetCurrentProcessId)
$ffiExe = Build-Exe "examples/ffi-cabi.h0" "ffi-cabi.exe"
$ffiOut = (& $ffiExe | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $ffiOut -notmatch "strlen=20 abs=42 pow2_10_bits=4652218415073722368 pid=[1-9]") {
    throw "ffi-cabi.h0 unexpected output (exit=$LASTEXITCODE): $ffiOut"
}
Write-Host "  [PASS] examples/ffi-cabi.h0 -> $ffiOut"

# 3h. ffi-struct.h0 (Cross-Platform C ABI Struct Layout & Marshaling)
$stExe = Build-Exe "examples/ffi-struct.h0" "ffi-struct.exe"
$stOut = (& $stExe | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $stOut -ne "cabi layout=24 offsets=[0,4,8,16] cstr=7 ok") {
    throw "ffi-struct.h0 unexpected output: $stOut"
}
Write-Host "  [PASS] examples/ffi-struct.h0 -> $stOut"

# 3i. opt-bench.h0 (Native x64 Backend Optimization Equivalence)
$optExe = Build-Exe "examples/opt-bench.h0" "opt-bench.exe"
$optOut = (& $optExe | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $optOut -ne "909737201800352797") {
    throw "opt-bench.h0 unexpected output (exit=$LASTEXITCODE): $optOut"
}
Write-Host "  [PASS] examples/opt-bench.h0 -> checksum=$optOut"

# 3j. corpus-gen.h0 (Pure-H0 Self-Distilling SFT/LoRA JSONL Corpus Generator)
$cgExe = Build-Exe "examples/corpus-gen.h0" "corpus-gen.exe"
$cgOut = Join-Path $Output "corpus.jsonl"
$p = Start-Process -FilePath $cgExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput (Join-Path $root "std/c-abi.h0") -RedirectStandardOutput $cgOut -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "corpus-gen.exe failed with $($p.ExitCode)" }
$cgLines = Get-Content -Encoding UTF8 $cgOut
if ($cgLines.Count -ne 5) { throw "corpus-gen expected 5 JSONL records, got $($cgLines.Count)" }
foreach ($ln in $cgLines) { $null = $ln | ConvertFrom-Json }
Write-Host "  [PASS] examples/corpus-gen.h0 -> 5/5 valid UTF-8 JSONL records"

# Compare exact UTF-8 JSON bytes against independent golden fixtures.
$cgFixture = Join-Path $root "bootstrap/fixtures/corpus-escape.h0"
$p = Start-Process -FilePath $cgExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $cgFixture -RedirectStandardOutput $cgOut -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "corpus escaping fixture failed" }
$expected = [IO.File]::ReadAllBytes((Join-Path $root "bootstrap/fixtures/corpus-escape.jsonl"))
if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($cgOut)) -cne [Convert]::ToBase64String($expected)) {
    throw "corpus escaping changed source, metadata, or hash"
}
$cgJstrSrc = Join-Path $Output "corpus-jstr.bundle.h0"
$cgJstrParts = @(
    [IO.File]::ReadAllText((Join-Path $root "bootstrap/fixtures/corpus-jstr.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/corpus-gen.h0"), [Text.Encoding]::UTF8)
)
[IO.File]::WriteAllText($cgJstrSrc, ($cgJstrParts -join "`n"), [Text.UTF8Encoding]::new($false))
$cgJstrExe = Join-Path $Output "corpus-jstr.exe"
$p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $cgJstrSrc -RedirectStandardOutput $cgJstrExe -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "corpus JSON string harness build failed" }
$p = Start-Process -FilePath $cgJstrExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $cgOut -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "corpus JSON string harness failed" }
$expected = [IO.File]::ReadAllBytes((Join-Path $root "bootstrap/fixtures/corpus-jstr.json"))
if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($cgOut)) -cne [Convert]::ToBase64String($expected)) {
    throw "corpus JSON string escaping mismatch"
}
Write-Host "  [PASS] corpus escaping preserves controls, quotes, backslashes, UTF-8, source metadata and hashes"

# 3k. test-suite.h0 (Pure-H0 Unit Testing Framework: std/test.h0)
$tsSrc = Join-Path $Output "test-suite.bundle.h0"
$tsParts = @(
    [IO.File]::ReadAllText((Join-Path $root "examples/test-suite.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/test.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/c-abi.h0"), [Text.Encoding]::UTF8)
)
[IO.File]::WriteAllText($tsSrc, ($tsParts -join "`n"), [Text.UTF8Encoding]::new($false))
$tsExe = Join-Path $Output "test-suite.exe"
$p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $tsSrc -RedirectStandardOutput $tsExe -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "test-suite.h0 compile failed ($($p.ExitCode))" }
$tsOut = (& $tsExe | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $tsOut -notmatch "summary: 6/6 passed \(0 failed\)") {
    throw "test-suite.h0 failed (exit=$LASTEXITCODE): $tsOut"
}
Write-Host "  [PASS] examples/test-suite.h0 -> summary: 6/6 passed (0 failed)"

# 3l. mcp-server.h0 (Pure-H0 Zero-Dependency Native MCP JSON-RPC 2.0 Server)
$mcpExe = Build-Exe "examples/mcp-server.h0" "h0-mcp.exe"
$mcpReq = Join-Path $Output "mcp.req.jsonl"
$mcpRes = Join-Path $Output "mcp.res.jsonl"
$mcpPayload = @(
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"ci","version":"1.0"}}}',
    '{"jsonrpc":"2.0","method":"notifications/initialized"}',
    '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
    '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"h0_sha256","arguments":{"input":"H0"}}}',
    '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"h0_cabi_layout","arguments":{"fields":"1,4,8,8"}}}'
) -join "`n"
[IO.File]::WriteAllText($mcpReq, $mcpPayload + "`n", [Text.UTF8Encoding]::new($false))
$p = Start-Process -FilePath $mcpExe -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $mcpReq -RedirectStandardOutput $mcpRes -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "mcp-server.exe failed ($($p.ExitCode))" }
$mcpLines = Get-Content -Encoding UTF8 $mcpRes
if ($mcpLines.Count -ne 4) { throw "mcp-server expected 4 responses, got $($mcpLines.Count)" }
foreach ($ln in $mcpLines) { $null = $ln | ConvertFrom-Json }
if ($mcpLines[2] -notmatch "ed6acec445a90ea20ab22cba018e3b88a56d437ff574f0158ac1d18fa6385033" -or $mcpLines[3] -notmatch "size=24 offsets=\[0,4,8,16\]") {
    throw "mcp-server tool result mismatch: $($mcpLines -join ' | ')"
}
$mcpKb = [Math]::Round((Get-Item $mcpExe).Length / 1024.0, 1)
Write-Host "  [PASS] examples/mcp-server.h0 -> $mcpKb KB native MCP JSON-RPC 2.0 server (4/4 responses verified)"

# 3m. redis-subset.h0 (Live Windows TCP RESP2 regression check)
$rdSrc = Join-Path $Output "redis.bundle.h0"
$rdParts = @(
    [IO.File]::ReadAllText((Join-Path $root "examples/redis-subset.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/resp2.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/redis-store.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/redis-commands.h0"), [Text.Encoding]::UTF8),
    [IO.File]::ReadAllText((Join-Path $root "std/redis-loop.h0"), [Text.Encoding]::UTF8)
)
[IO.File]::WriteAllText($rdSrc, ($rdParts -join "`n"), [Text.UTF8Encoding]::new($false))
$rdExe = Join-Path $Output "redis-subset.exe"
$p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $rdSrc -RedirectStandardOutput $rdExe -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "redis-subset.h0 compile failed ($($p.ExitCode))" }
$psi = [Diagnostics.ProcessStartInfo]::new($rdExe)
$psi.UseShellExecute = $false; $psi.RedirectStandardOutput = $true; $psi.CreateNoWindow = $true
$rp = [Diagnostics.Process]::Start($psi)
try {
    $portStr = $rp.StandardOutput.ReadLine()
    if (-not $portStr -or $portStr -notmatch '^\d+$') { throw "redis-subset.exe did not emit TCP port: '$portStr'" }
    $cli = [Net.Sockets.TcpClient]::new("127.0.0.1", [int]$portStr)
    try {
        $ns = $cli.GetStream(); $ns.ReadTimeout = 3000
        $ping = [Text.Encoding]::ASCII.GetBytes("*1`r`n`$4`r`nPING`r`n")
        $ns.Write($ping, 0, $ping.Length)
        $rbuf = New-Object byte[] 64
        $rn = $ns.Read($rbuf, 0, 64)
        $resp = [Text.Encoding]::ASCII.GetString($rbuf, 0, $rn)
        if ($resp -ne "+PONG`r`n") { throw "redis-subset.exe PING unexpected: $resp" }
    } finally { $cli.Close() }
} finally { if (-not $rp.HasExited) { $rp.Kill() } }
Write-Host "  [PASS] examples/redis-subset.h0 -> live Windows TCP RESP2 +PONG verified"

Write-Host "`n=== [4/4] Native Compiler Agent Protocol Verification (Modes 3/23/27/60 + Diagnostic Hints) ==="
$idxOut = Join-Path $Output "idx.out"
$p = Start-Process -FilePath $compiler -ArgumentList 23 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput (Join-Path $root "examples/sha256.h0") -RedirectStandardOutput $idxOut -Wait -PassThru
if ($p.ExitCode -ne 0 -or (Get-Content $idxOut).Count -ne 4) { throw "Mode 23 section index failed" }
$p = Start-Process -FilePath $compiler -ArgumentList 27 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput (Join-Path $root "examples/sha256.h0") -RedirectStandardOutput $idxOut -Wait -PassThru
if ($p.ExitCode -ne 0 -or (Get-Content $idxOut).Count -ne 3) { throw "Mode 27 named index failed" }
$guideIn = Join-Path $Output "guide.in"
[IO.File]::WriteAllText($guideIn, "0`n" + $helloSrc, [Text.UTF8Encoding]::new($false))
$p = Start-Process -FilePath $compiler -ArgumentList 60 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $guideIn -RedirectStandardOutput $idxOut -Wait -PassThru
if ($p.ExitCode -ne 0 -or (Get-Item $idxOut).Length -lt 500) { throw "Mode 60 scoped guide failed" }
$badIn = Join-Path $Output "bad-hint.h0"
[IO.File]::WriteAllText($badIn, "0 :no_such_fn`n", [Text.UTF8Encoding]::new($false))
$p = Start-Process -FilePath $compiler -ArgumentList 5 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $badIn -RedirectStandardOutput $idxOut -Wait -PassThru
$hintTxt = Get-Content $idxOut -Raw
if ($p.ExitCode -ne 2 -or $hintTxt -notmatch "error E103:" -or $hintTxt -notmatch "\[hint:") {
    throw "Diagnostic hint verification failed: $hintTxt"
}
Write-Host "  [PASS] Compiler agent modes 23, 27, 60 + actionable E103 hint verified"

# Use a child of the current PowerShell host, without changing execution policy.
# This exercises the real CLI script while retaining separate stdout/stderr.
$cliNegativeDir = Join-Path $Output ("cli-negative-" + [Guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($cliNegativeDir) | Out-Null
$cliTempDir = Join-Path $cliNegativeDir 'tmp'
[IO.Directory]::CreateDirectory($cliTempDir) | Out-Null
$cliScript = Join-Path $PSScriptRoot 'h0-cli.ps1'
$cliHost = (Get-Process -Id $PID).Path
$failedArtifact = Join-Path $cliNegativeDir 'failed-app.exe'
foreach ($cliCommand in @('build', 'run')) {
    $cliStdout = Join-Path $cliNegativeDir "$cliCommand.out"
    $cliStderr = Join-Path $cliNegativeDir "$cliCommand.err"
    $cliArguments = @('-NoProfile', '-NonInteractive', '-File', ('"' + $cliScript + '"'), $cliCommand, ('"' + $badIn + '"'))
    if ($cliCommand -eq 'build') { $cliArguments += @('-o', ('"' + $failedArtifact + '"')) }
    $savedCliTemp = $env:TEMP
    $savedCliTmp = $env:TMP
    try {
        $env:TEMP = $cliTempDir
        $env:TMP = $cliTempDir
        $cliProcess = Start-Process -FilePath $cliHost -ArgumentList $cliArguments -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput $cliStdout -RedirectStandardError $cliStderr -Wait -PassThru
    } finally {
        $env:TEMP = $savedCliTemp
        $env:TMP = $savedCliTmp
    }
    $cliErrorText = [IO.File]::ReadAllText($cliStderr, [Text.Encoding]::UTF8)
    if ($cliProcess.ExitCode -ne 2 -or (Get-Item -LiteralPath $cliStdout).Length -ne 0 -or
        $cliErrorText -notmatch 'error E103:' -or $cliErrorText -notmatch '\[hint:' -or
        -not $cliErrorText.Contains($badIn)) {
        throw "h0 $cliCommand failure feedback mismatch (exit $($cliProcess.ExitCode)): $cliErrorText"
    }
}
if (Test-Path -LiteralPath $failedArtifact) { throw 'Failed h0 build published an artifact' }
Write-Host "  [PASS] h0 build/run failures preserve exit2, report E103 hints on stderr and publish no artifact"

# 4b. Binary hardening, CLI sandbox/audit, CWE-22, Trojan Bidi, and DoS regression checks
$peBytes = [IO.File]::ReadAllBytes($helloExe)
$peOff = [BitConverter]::ToInt32($peBytes, 0x3C)
$peChars = [BitConverter]::ToUInt16($peBytes, $peOff + 22)
$peDllChars = [BitConverter]::ToUInt16($peBytes, $peOff + 24 + 70)
if (($peChars -band 1) -ne 0 -or ($peDllChars -band 0x0560) -ne 0x0560) {
    throw ("PE64 hardening flags missing: Chars=0x{0:X4} DllChars=0x{1:X4}" -f $peChars, $peDllChars)
}
$cliPs1 = Join-Path $PSScriptRoot "h0-cli.ps1"
$audHello = & powershell -NoProfile -ExecutionPolicy Bypass -File $cliPs1 audit (Join-Path $root "examples/hello.h0") --strict 2>&1
if ($LASTEXITCODE -ne 0 -or "$audHello" -notmatch "SANDBOX-SAFE") { throw "audit hello.h0 failed: $audHello" }
$audFfi = & powershell -NoProfile -ExecutionPolicy Bypass -File $cliPs1 audit (Join-Path $root "examples/ffi-cabi.h0") --strict 2>&1
if ($LASTEXITCODE -ne 3 -or "$audFfi" -notmatch "DYNAMIC_FFI") { throw "audit ffi-cabi.h0 failed: $audFfi" }
$bidiFile = Join-Path $Output "bidi.h0"
[IO.File]::WriteAllText($bidiFile, ("# test`n" + [char]0x202E + "0 0`n"), [Text.UTF8Encoding]::new($false))
$audBidi = & powershell -NoProfile -ExecutionPolicy Bypass -File $cliPs1 audit $bidiFile --strict 2>&1
if ($LASTEXITCODE -ne 3 -or "$audBidi" -notmatch "TROJAN_BIDI") { throw "audit Trojan Bidi failed: $audBidi" }
$travFile = Join-Path $Output "trav.h0"
[IO.File]::WriteAllText($travFile, "# Append std/a{../../README.md}.h0`n0 0`n", [Text.UTF8Encoding]::new($false))
$null = & powershell -NoProfile -ExecutionPolicy Bypass -File $cliPs1 check $travFile --sandbox 2>&1
if ($LASTEXITCODE -ne 0) { throw "CWE-22 traversal comment was not safely ignored" }
$mdBundle = Join-Path $Output "md.bundle.h0"
$mdParts = @([IO.File]::ReadAllText((Join-Path $root "examples/markdown.h0"), [Text.Encoding]::UTF8))
foreach ($m in $bundles["markdown.h0"]) { $mdParts += [IO.File]::ReadAllText((Join-Path $root $m), [Text.Encoding]::UTF8) }
[IO.File]::WriteAllText($mdBundle, ($mdParts -join "`n"), [Text.UTF8Encoding]::new($false))
$mdExe = Join-Path $Output "markdown.exe"
$p = Start-Process -FilePath $compiler -ArgumentList 0 -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardInput $mdBundle -RedirectStandardOutput $mdExe -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "markdown.h0 compile failed" }
$deepMd = Join-Path $Output "deep.md"
$deepOut = Join-Path $Output "deep.html"
[IO.File]::WriteAllText($deepMd, (('> ' * 2500) + "ok`n"), [Text.UTF8Encoding]::new($false))
$p = Start-Process -FilePath $mdExe -RedirectStandardInput $deepMd -RedirectStandardOutput $deepOut -WindowStyle Hidden -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "markdown deep-quote regression (exit=$($p.ExitCode))" }
Write-Host "  [PASS] PE64 ASLR/DEP/NO_SEH, CLI sandbox/audit/Bidi/CWE-22, and Markdown depth cap verified"

Write-Host "`nALL H0 SELF-HOSTED VERIFICATION SUITES PASSED!"
