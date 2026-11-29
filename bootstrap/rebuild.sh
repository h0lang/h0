#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
fixed_point=0
if [ "${1:-}" = "--fixed-point" ]; then
    fixed_point=1
    shift
fi
out=${1:-build}
mkdir -p "$out"

seed=bootstrap/seed/h0-linux-x64
bridge_src=bootstrap/bridge.h0
manifest=bootstrap/modules.txt
bundle="$out/stage1.h0"

run_h0() {
    exe=$1; mode=$2; inp=$3; dst=$4
    "$exe" "$mode" < "$inp" > "$dst.new"
    mv -f "$dst.new" "$dst"
}

# Stage 0 -> Bridge
bridge="$out/h0-bridge"
run_h0 "$seed" 1 "$bridge_src" "$bridge"
chmod +x "$bridge"

# Bundle all modular H0 compiler sources via Mode 48
run_h0 "$bridge" 48 "$manifest" "$bundle"

# Bridge -> Stage 1 -> Stage 2 -> Stage 3
s1="$out/h0-stage1"
s2="$out/h0-stage2"
out_lin="$out/h0-linux-x64"
out_win="$out/h0-windows-x64.exe"

run_h0 "$bridge" 1 "$bundle" "$s1"
chmod +x "$s1"
run_h0 "$s1" 1 "$bundle" "$s2"
chmod +x "$s2"
run_h0 "$s2" 1 "$bundle" "$out_lin"
chmod +x "$out_lin"
run_h0 "$s2" 0 "$bundle" "$out_win"

if [ "$fixed_point" -eq 1 ]; then
    s4_lin="$out/h0-stage4-linux"
    s4_win="$out/h0-stage4-win.exe"
    run_h0 "$out_lin" 1 "$bundle" "$s4_lin"
    run_h0 "$out_lin" 0 "$bundle" "$s4_win"
    cmp -s "$out_lin" "$s4_lin" || { echo "Linux fixed-point mismatch" >&2; exit 1; }
    cmp -s "$out_win" "$s4_win" || { echo "Windows fixed-point mismatch" >&2; exit 1; }
    rm -f "$s4_lin" "$s4_win"
    echo "Fixed-point SHA-256 verified:"
    sha256sum "$out_lin" "$out_win" 2>/dev/null || shasum -a 256 "$out_lin" "$out_win"
fi

rm -f "$bridge" "$s1" "$s2"
