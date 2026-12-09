#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
OUT=${1:-"$ROOT/build/verify"}
mkdir -p "$OUT"

echo "=== [1/4] 4-Stage Fixed-Point Self-Hosting Bootstrap ==="
sh "$ROOT/bootstrap/rebuild.sh" --fixed-point "$OUT"
COMPILER="$OUT/h0-linux-x64"

build_bin() {
    src="$ROOT/$1"
    dst="$OUT/$2"
    (cd "$ROOT" && "$COMPILER" 1) < "$src" > "$dst"
    chmod +x "$dst"
    printf '%s\n' "$dst"
}

echo ""
echo "=== [2/4] Auditing All Examples Across Native Targets (Standalone + Multi-Module Bundles) ==="
bundle_mods() {
    case "$1" in
        number.h0) echo "std/num.h0" ;;
        scalar-library.h0) echo "std/scalar.h0" ;;
        gzip.h0) echo "std/gzip.h0 std/gzip-encode.h0" ;;
        text-editor.h0) echo "std/editor-pieces.h0 std/editor-stream.h0" ;;
        redis-subset.h0) echo "std/resp2.h0 std/redis-store.h0 std/redis-commands.h0 std/redis-loop.h0" ;;
        sql-subset.h0) echo "std/sql-lexer.h0 std/sql-storage.h0 std/sql-insert.h0 std/sql-select.h0 std/sql-expr.h0 std/sql-eval.h0 std/sql-query.h0" ;;
        lox.h0) echo "std/lox-lexer.h0 std/lox-expression.h0 std/lox-syntax.h0 std/lox-context.h0 std/lox-locals.h0 std/lox-heap.h0 std/lox-value.h0 std/lox-object.h0 std/lox-bytecode.h0 std/lox-vm.h0" ;;
        markdown.h0) echo "std/markdown.h0 std/markdown-inline.h0 std/markdown-html.h0 std/markdown-list.h0 std/markdown-emphasis.h0 std/markdown-uri.h0 std/markdown-link.h0 std/markdown-entities.h0 std/markdown-entities-data.h0 std/markdown-references.h0 std/markdown-unicode.h0 std/markdown-unicode-data.h0" ;;
        git-repository.h0) echo "std/git-index.h0 std/git-glob.h0 std/git-paths.h0 std/git-object.h0 std/git-pack.h0 std/git-ref.h0 std/git-history.h0 std/git-diff.h0 std/git-patch.h0" ;;
        grep-repository.h0) echo "std/git-index.h0 std/git-glob.h0 std/git-paths.h0 std/git-object.h0 std/git-pack.h0 std/regex-search.h0" ;;
        test-suite.h0) echo "std/test.h0 std/c-abi.h0" ;;
        *) echo "" ;;
    esac
}

total=0; passed=0; win_ok=0; lin_ok=0; rv_ok=0; bundle_ok=0; other_ok=0; failed=""
for ex in "$ROOT"/examples/*.h0; do
    total=$((total + 1))
    name=$(basename "$ex")
    mods=$(bundle_mods "$name")
    check_file="$ex"
    if [ -n "$mods" ]; then
        check_file="$OUT/check.in.h0"
        cat "$ex" > "$check_file"
        for m in $mods; do
            printf '\n' >> "$check_file"
            cat "$ROOT/$m" >> "$check_file"
        done
    fi
    ok_any=0
    for mode in 6 5 7 9 26; do
        if (cd "$ROOT" && "$COMPILER" "$mode") < "$check_file" >/dev/null 2>&1; then
            ok_any=1
            if [ -n "$mods" ]; then
                bundle_ok=$((bundle_ok + 1))
            else
                case "$mode" in
                    5) win_ok=$((win_ok + 1)) ;;
                    6) lin_ok=$((lin_ok + 1)) ;;
                    7) rv_ok=$((rv_ok + 1)) ;;
                    *) other_ok=$((other_ok + 1)) ;;
                esac
            fi
            break
        fi
    done
    if [ "$ok_any" -eq 1 ]; then
        passed=$((passed + 1))
    else
        failed="$failed $name"
    fi
done
rm -f "$OUT/check.in.h0"
echo "Checked $total examples: $passed/$total valid (Linux=$lin_ok, Win-only=$win_ok, RV64-only=$rv_ok, Bundles=$bundle_ok, GUI/Boot=$other_ok)"
if [ -n "$failed" ]; then
    echo "Examples failed all targets:$failed" >&2
    exit 1
fi

echo ""
echo "=== [3/4] Live Native Runtime & Pure-H0 Architecture Tests ==="
hello=$(build_bin examples/hello.h0 hello)
out=$("$hello")
[ "$out" = "Hello from H0." ] || { echo "hello mismatch: $out" >&2; exit 1; }
echo "  [PASS] examples/hello.h0 -> '$out'"

cal=$(build_bin examples/calendar.h0 calendar)
cal_out=$("$cal" 2026)
printf '%s\n' "$cal_out" | grep -q "2026-01" || { echo "calendar mismatch" >&2; exit 1; }
echo "  [PASS] examples/calendar.h0 2026"

b64=$(build_bin examples/base64.h0 base64)
"$b64"
echo "  [PASS] examples/base64.h0"

mt=$(build_bin examples/merkle-tape.h0 merkle-tape)
"$mt" < "$ROOT/examples/sha256.h0" > "$OUT/mt.out"
mt_head=$(head -n 1 "$OUT/mt.out")
[ "$(wc -l < "$OUT/mt.out" | tr -d ' ')" -eq 5 ] || { echo "merkle-tape line count mismatch" >&2; exit 1; }
echo "  [PASS] examples/merkle-tape.h0 -> $mt_head"

sc=$(build_bin examples/self-carrier.h0 self-carrier)
fib20=$("$sc" 20)
[ "$fib20" = "6765" ] || { echo "self-carrier 20 expected 6765, got $fib20" >&2; exit 1; }
sc_info=$("$sc" --h0-info)
"$sc" --h0-source > "$OUT/extracted.h0"
(cd "$ROOT" && "$COMPILER" 1) < "$OUT/extracted.h0" > "$OUT/reborn"
chmod +x "$OUT/reborn"
reborn20=$("$OUT/reborn" 20)
[ "$reborn20" = "6765" ] || { echo "reborn 20 expected 6765, got $reborn20" >&2; exit 1; }
echo "  [PASS] examples/self-carrier.h0 -> fib(20)=$fib20, $sc_info, self-recompiled reborn(20)=$reborn20"

pp=$(build_bin examples/proof-patch.h0 proof-patch)
pre_root=$("$mt" < "$ROOT/examples/hello.h0" | head -n 1 | awk '{print $2}')
sec0=$(sed -n '2p' "$ROOT/examples/hello.h0" | tr -d '\r')
sec_hash=$(printf 'H0SEC\0%s' "$sec0" | sha256sum | awk '{print $1}')
repl=$(printf '0 a\\b"Atomic Proof-Patch OK\\n" ?D:!\taZa.1 :fl')
repl_len=$(printf '%s' "$repl" | wc -c | tr -d ' ')
{
    printf '%s\n0\n%s\n%s\n%s\n' "$pre_root" "$sec_hash" "$repl_len" "$repl"
    cat "$ROOT/examples/hello.h0"
} > "$OUT/good.frame"
"$pp" < "$OUT/good.frame" > "$OUT/patched.h0" 2> "$OUT/pp.err"
(cd "$ROOT" && "$COMPILER" 1) < "$OUT/patched.h0" > "$OUT/patched"
chmod +x "$OUT/patched"
patched_out=$("$OUT/patched")
[ "$patched_out" = "Atomic Proof-Patch OK" ] || { echo "patched output mismatch: $patched_out" >&2; exit 1; }
{
    printf '0000000000000000000000000000000000000000000000000000000000000000\n0\n%s\n%s\n%s\n' "$sec_hash" "$repl_len" "$repl"
    cat "$ROOT/examples/hello.h0"
} > "$OUT/bad.frame"
set +e
"$pp" < "$OUT/bad.frame" > "$OUT/bad.out" 2> "$OUT/bad.err"
rc=$?
set -e
[ "$rc" -eq 3 ] && [ ! -s "$OUT/bad.out" ] || { echo "OCC conflict check failed (rc=$rc)" >&2; exit 1; }
echo "  [PASS] examples/proof-patch.h0 -> atomic splice verified + OCC conflict rejected (exit 3)"

st=$(build_bin examples/ffi-struct.h0 ffi-struct)
st_out=$("$st")
[ "$st_out" = "cabi layout=24 offsets=[0,4,8,16] cstr=7 ok" ] || { echo "ffi-struct mismatch: $st_out" >&2; exit 1; }
echo "  [PASS] examples/ffi-struct.h0 -> $st_out"

opt=$(build_bin examples/opt-bench.h0 opt-bench)
opt_out=$("$opt")
[ "$opt_out" = "909737201800352797" ] || { echo "opt-bench mismatch: $opt_out" >&2; exit 1; }
echo "  [PASS] examples/opt-bench.h0 -> checksum=$opt_out"

cg=$(build_bin examples/corpus-gen.h0 corpus-gen)
"$cg" < "$ROOT/std/c-abi.h0" > "$OUT/corpus.jsonl"
[ "$(wc -l < "$OUT/corpus.jsonl" | tr -d ' ')" -eq 5 ] || { echo "corpus-gen line count mismatch" >&2; exit 1; }
grep -q '"kind":"h0_section"' "$OUT/corpus.jsonl" || { echo "corpus-gen JSONL schema mismatch" >&2; exit 1; }
echo "  [PASS] examples/corpus-gen.h0 -> 5/5 JSONL records"

"$cg" < "$ROOT/bootstrap/fixtures/corpus-escape.h0" > "$OUT/corpus-escape.jsonl"
cmp "$ROOT/bootstrap/fixtures/corpus-escape.jsonl" "$OUT/corpus-escape.jsonl"
{ cat "$ROOT/bootstrap/fixtures/corpus-jstr.h0"; printf '\n'; cat "$ROOT/std/corpus-gen.h0"; } > "$OUT/corpus-jstr.bundle.h0"
(cd "$ROOT" && "$COMPILER" 1) < "$OUT/corpus-jstr.bundle.h0" > "$OUT/corpus-jstr"
chmod +x "$OUT/corpus-jstr"
"$OUT/corpus-jstr" > "$OUT/corpus-jstr.json"
cmp "$ROOT/bootstrap/fixtures/corpus-jstr.json" "$OUT/corpus-jstr.json"
echo "  [PASS] corpus escaping preserves controls, quotes, backslashes, UTF-8, source metadata and hashes"

# Exercise the CLI from a minimal distribution in a path containing spaces.
corpus_root="$OUT/corpus path fixture"
mkdir -p "$corpus_root/bootstrap/seed" "$corpus_root/std" "$corpus_root/examples"
cp "$ROOT/h0" "$corpus_root/h0"
cp "$COMPILER" "$corpus_root/bootstrap/seed/h0-linux-x64"
cp "$ROOT/examples/corpus-gen.h0" "$corpus_root/examples/corpus-gen.h0"
cp "$ROOT"/std/*.h0 "$corpus_root/std/"
printf '0 7\n' > "$corpus_root/std/a file.h0"
printf '0 9\n' > "$corpus_root/std/b [literal]*.h0"
chmod +x "$corpus_root/h0" "$corpus_root/bootstrap/seed/h0-linux-x64"
{
    for corpus_file in "$corpus_root/std"/*.h0 "$corpus_root/examples"/*.h0; do
        "$cg" < "$corpus_file"
    done
} > "$OUT/corpus-paths.expected.jsonl"
"$corpus_root/h0" corpus -o "$OUT/corpus default.jsonl"
cmp "$OUT/corpus-paths.expected.jsonl" "$OUT/corpus default.jsonl"
"$corpus_root/h0" corpus "$corpus_root/std" --output "$OUT/corpus dirs.jsonl" "$corpus_root/examples"
cmp "$OUT/corpus-paths.expected.jsonl" "$OUT/corpus dirs.jsonl"
{
    "$cg" < "$corpus_root/std/b [literal]*.h0"
    "$cg" < "$corpus_root/std/a file.h0"
} > "$OUT/corpus-files.expected.jsonl"
"$corpus_root/h0" corpus "$corpus_root/std/b [literal]*.h0" "$corpus_root/std/a file.h0" > "$OUT/corpus files.jsonl"
cmp "$OUT/corpus-files.expected.jsonl" "$OUT/corpus files.jsonl"
if "$corpus_root/h0" corpus "$corpus_root/std" -o > "$OUT/corpus-missing-option.out" 2> "$OUT/corpus-missing-option.err"; then
    echo "corpus accepted an output option without a value" >&2
    exit 1
else
    corpus_status=$?
    [ "$corpus_status" -eq 2 ] || { echo "unexpected corpus option status: $corpus_status" >&2; exit 1; }
fi
echo "  [PASS] corpus paths preserve spaces, literal glob characters, input order and output options"

ffil=$(build_bin examples/ffi-linux.h0 ffi-linux)
ffil_out=$("$ffil")
printf '%s\n' "$ffil_out" | grep -q "strlen=18 abs=42 pow2_10_bits=4652218415073722368 pid=" || { echo "ffi-linux mismatch: $ffil_out" >&2; exit 1; }
echo "  [PASS] examples/ffi-linux.h0 -> $ffil_out"

{ cat "$ROOT/examples/test-suite.h0"; printf '\n'; cat "$ROOT/std/test.h0"; printf '\n'; cat "$ROOT/std/c-abi.h0"; } > "$OUT/test-suite.bundle.h0"
(cd "$ROOT" && "$COMPILER" 1) < "$OUT/test-suite.bundle.h0" > "$OUT/test-suite"
chmod +x "$OUT/test-suite"
ts_out=$("$OUT/test-suite")
printf '%s\n' "$ts_out" | grep -q "summary: 6/6 passed (0 failed)" || { echo "test-suite mismatch: $ts_out" >&2; exit 1; }
echo "  [PASS] examples/test-suite.h0 -> summary: 6/6 passed (0 failed)"

mcp=$(build_bin examples/mcp-server.h0 h0-mcp)
cat <<'EOF' > "$OUT/mcp.req.jsonl"
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"ci","version":"1.0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"h0_sha256","arguments":{"input":"H0"}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"h0_cabi_layout","arguments":{"fields":"1,4,8,8"}}}
EOF
"$mcp" < "$OUT/mcp.req.jsonl" > "$OUT/mcp.res.jsonl"
[ "$(wc -l < "$OUT/mcp.res.jsonl" | tr -d ' ')" -eq 4 ] || { echo "mcp-server response count mismatch" >&2; exit 1; }
grep -q "ed6acec445a90ea20ab22cba018e3b88a56d437ff574f0158ac1d18fa6385033" "$OUT/mcp.res.jsonl" || { echo "mcp-server sha256 mismatch" >&2; exit 1; }
grep -q 'size=24 offsets=\[0,4,8,16\]' "$OUT/mcp.res.jsonl" || { echo "mcp-server cabi mismatch" >&2; exit 1; }
mcp_sz=$(wc -c < "$mcp" | tr -d ' ')
echo "  [PASS] examples/mcp-server.h0 -> ${mcp_sz}B native MCP JSON-RPC 2.0 server (4/4 responses verified)"

echo ""
echo "=== [4/4] Native Compiler Agent Protocol Verification (Modes 23/27/60 + Diagnostic Hints) ==="
[ "$( (cd "$ROOT" && "$COMPILER" 23) < "$ROOT/examples/sha256.h0" | wc -l | tr -d ' ' )" -eq 4 ]
[ "$( (cd "$ROOT" && "$COMPILER" 27) < "$ROOT/examples/sha256.h0" | wc -l | tr -d ' ' )" -eq 3 ]
{ printf '1\n'; cat "$ROOT/examples/hello.h0"; } | (cd "$ROOT" && "$COMPILER" 60) > "$OUT/guide.out"
[ "$(wc -c < "$OUT/guide.out" | tr -d ' ')" -ge 500 ]
printf '0 :no_such_fn\n' > "$OUT/bad-hint.h0"
set +e
hint_out=$( (cd "$ROOT" && "$COMPILER" 6) < "$OUT/bad-hint.h0" )
hrc=$?
set -e
[ "$hrc" -eq 2 ] && printf '%s\n' "$hint_out" | grep -q '\[hint:' || { echo "diagnostic hint failed: $hint_out" >&2; exit 1; }
echo "  [PASS] Compiler agent modes 23, 27, 60 + actionable E103 hint verified"

# Exercise launcher feedback, not only the native check-mode protocol.
cli_negative_dir=$(mktemp -d "$OUT/cli-negative.XXXXXX")
for cli_command in build run; do
    if [ "$cli_command" = build ]; then
        if "$ROOT/h0" build "$OUT/bad-hint.h0" -o "$cli_negative_dir/failed-app" > "$cli_negative_dir/build.out" 2> "$cli_negative_dir/build.err"; then
            cli_status=0
        else
            cli_status=$?
        fi
    else
        if "$ROOT/h0" run "$OUT/bad-hint.h0" > "$cli_negative_dir/run.out" 2> "$cli_negative_dir/run.err"; then
            cli_status=0
        else
            cli_status=$?
        fi
    fi
    [ "$cli_status" -eq 2 ] || { echo "h0 $cli_command lost compile exit2: $cli_status" >&2; exit 1; }
    [ ! -s "$cli_negative_dir/$cli_command.out" ] || { echo "h0 $cli_command leaked diagnostic stdout" >&2; exit 1; }
    grep -q 'error E103:' "$cli_negative_dir/$cli_command.err" || { echo "h0 $cli_command missing E103 stderr" >&2; exit 1; }
    grep -q '\[hint:' "$cli_negative_dir/$cli_command.err" || { echo "h0 $cli_command missing stderr hint" >&2; exit 1; }
    grep -Fq "$OUT/bad-hint.h0" "$cli_negative_dir/$cli_command.err" || { echo "h0 $cli_command missing source context" >&2; exit 1; }
done
[ ! -e "$cli_negative_dir/failed-app" ] || { echo "failed h0 build published an artifact" >&2; exit 1; }
echo "  [PASS] h0 build/run failures preserve exit2, report E103 hints on stderr and publish no artifact"

# 4b. Binary hardening (Static PIE + Dynamic PIE/Full RELRO), CLI audit/sandbox, Trojan Bidi, CWE-22, and Markdown depth cap
if command -v readelf >/dev/null 2>&1; then
    readelf -h "$hello" | grep -q 'Type:[[:space:]]*DYN' || { echo "static ELF is not PIE (ET_DYN)" >&2; exit 1; }
    readelf -l "$hello" | grep -q 'GNU_STACK' || { echo "static ELF missing PT_GNU_STACK" >&2; exit 1; }
    readelf -h "$ffil" | grep -q 'Type:[[:space:]]*DYN' || { echo "dynamic ELF is not PIE (ET_DYN)" >&2; exit 1; }
    readelf -l "$ffil" | grep -q 'GNU_RELRO' || { echo "dynamic ELF missing PT_GNU_RELRO" >&2; exit 1; }
    readelf -d "$ffil" | grep -q 'BIND_NOW' || { echo "dynamic ELF missing BIND_NOW (Full RELRO)" >&2; exit 1; }
fi
"$ROOT/h0" audit "$ROOT/examples/hello.h0" --strict | grep -q 'SANDBOX-SAFE' || { echo "h0 audit hello.h0 failed" >&2; exit 1; }
set +e
aud_ffi=$("$ROOT/h0" audit "$ROOT/examples/ffi-linux.h0" --strict)
frc=$?
set -e
[ "$frc" -eq 3 ] && printf '%s\n' "$aud_ffi" | grep -q 'DYNAMIC_FFI' || { echo "h0 audit ffi-linux.h0 failed (rc=$frc)" >&2; exit 1; }
printf '# test\n\342\200\2560 0\n' > "$OUT/bidi.h0"
set +e
aud_bidi=$("$ROOT/h0" audit "$OUT/bidi.h0" --strict)
brc=$?
set -e
[ "$brc" -eq 3 ] && printf '%s\n' "$aud_bidi" | grep -q 'TROJAN_BIDI' || { echo "h0 audit Trojan Bidi failed (rc=$brc)" >&2; exit 1; }
printf '# Append std/a{../../README.md}.h0\n0 0\n' > "$OUT/trav.h0"
"$ROOT/h0" check "$OUT/trav.h0" --sandbox >/dev/null || { echo "CWE-22 traversal comment not safely ignored" >&2; exit 1; }
{ cat "$ROOT/examples/markdown.h0"; for m in $(bundle_mods markdown.h0); do printf '\n'; cat "$ROOT/$m"; done; } > "$OUT/md.bundle.h0"
(cd "$ROOT" && "$COMPILER" 1) < "$OUT/md.bundle.h0" > "$OUT/markdown"
chmod +x "$OUT/markdown"
awk 'BEGIN{for(i=0;i<2500;i++)printf "> "; print "ok"}' | "$OUT/markdown" > "$OUT/deep.html"
echo "  [PASS] ELF64 PIE/Full-RELRO, CLI sandbox/audit/Bidi/CWE-22, and Markdown depth cap verified"

echo ""
echo "ALL H0 SELF-HOSTED VERIFICATION SUITES PASSED!"
