#!/bin/sh
set -eu

output=${1:?usage: build.sh OUTPUT_DIRECTORY}
mkdir -p "$output"
output=$(cd "$output" && pwd)
cd "$(dirname "$0")"

# generated-crc.c is included so the archive can rebuild without the legacy compiler.
clang --target=wasm32-unknown-unknown -O2 -ffreestanding -nostdlib \
  -Wl,--no-entry -Wl,--strip-all -Wl,--export=input_buffer -Wl,--export=crc32_chunk \
  -Wl,--initial-memory=196608 -Wl,--max-memory=196608 \
  generated-crc.c browser.c -o "$output/integrity.wasm"
python3 -B render.py "$output"
sha256sum "$output/integrity.wasm" "$output/index.html" "$output/release-gate-source.zip"
