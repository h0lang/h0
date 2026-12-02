#!/bin/sh
set -eu

output=${1:?usage: build.sh OUTPUT_DIRECTORY}
mkdir -p "$output"
output=$(cd "$output" && pwd)
cd "$(dirname "$0")"

clang --target=wasm32-unknown-unknown -O2 -ffreestanding -nostdlib \
  -Wl,--no-entry -Wl,--strip-all -Wl,--initial-memory=131072 -Wl,--max-memory=131072 \
  -Wl,--export=demo_capacity -Wl,--export=demo_buffer \
  -Wl,--export=demo_sum -Wl,--export=demo_sad \
  generated-kernels.c browser-abi.c -o "$output/kernels.wasm"
python3 render.py "$output"
sha256sum "$output/kernels.wasm" "$output/index.html" "$output/source.zip"
