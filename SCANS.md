# Byte scans and JSON streams in H0

[agent-events.h0](examples/agent-events.h0) reads newline-delimited
JSON objects. It reports the record count and how many records have a
non-null `error` member. It uses the standard H0 parser and field lookup.
No external JSON library is required.

```sh
./h0 self-host
./h0 build examples/agent-events.h0 -o build/agent-events
printf '%s\n' '{"id":1}' '{"id":2,"error":"busy"}' '{"id":3,"error":null}' | ./build/agent-events
# 3,1
```

On Windows use `.\h0.cmd self-host` and
`.\h0.cmd build examples/agent-events.h0 -o build\agent-events.exe`.

The example accepts LF and CRLF, skips empty lines and accepts the last
record without a final LF. It permits up to 1,048,575 bytes before LF
and 4,096 JSON nodes per record. Exit 1 indicates an input or capacity
failure. Exit 2 indicates an I/O failure.

## Write a scan

These functions return the first byte offset that stops the loop. If the
start is at or past the end, they return the start unchanged. Otherwise,
a missing delimiter gives the length. The counted form uses a TAB before
the number. Parentheses work too.

```h0
2lineEnd'a W<bZa	2 ?EBab10' +b1 b
2digits'a W<bZa( cBab ?O<c48>c57' +b1 ) b
2ordinary'a W<bZa	3 cBab ?OOO<c32Gc128Ec34Ec92' +b1 b
```

`ordinary` stops before an ASCII control, a non-ASCII byte, a quote or a
backslash. It is only a byte scan. JSON consumers need the full checks in
`std/json.h0`, including UTF-8 and escape validation.

## Lowering

For a shared byte argument `a` and scalar start `b`, the x64 compiler
recognizes a narrow family of these loops. The condition uses comparisons
`E D < > L G` of `c` (or direct `Bab`) with decimal bytes, and optionally
`A O !`. The body must break on the condition, increment once otherwise
and return `b` after the loop. The normal type and syntax checks still run.

The compiler evaluates the predicate for all 256 byte values. If it or its
complement fits one circular interval plus at most two extra values, SSE2
can check 16 bytes at once. A bit mask handles the tail. Other shapes and
RV64 use ordinary lowering. Changing the spelling can affect speed without
changing results. A specialized function includes its constants, so a
short loop can increase the executable size.

The x64 UTF-8 validator compares required and actual continuation masks.
It checks lead ranges and the four constrained second bytes, reconsidering
any scalar split by a vector boundary. The existing scalar validator
handles the tail and any block the fast path cannot accept. The algorithm
does not need input padding.

## Inspect the templates

The source of the machine-code literals is included. With GNU binutils,
assemble the two templates in a scratch directory and inspect relocations.

```sh
as --64 bootstrap/scan-x64.S -o build/scan.o
as --64 bootstrap/utf8-prefix-x64.S -o build/utf8-prefix.o
readelf -r build/scan.o build/utf8-prefix.o
objcopy -O binary -j .text build/scan.o build/scan.bin
objcopy -O binary -j .text build/utf8-prefix.o build/utf8-prefix.bin
```

[scan.h0](bootstrap/compiler/scan.h0) embeds the first template without
its final 100 bytes of per-predicate constants, and the complete second
template. Both use only volatile registers. The compiler embeds validated
blocks without invoking an assembler during a build.

See [the benchmark instructions](bench/README.md) and
[the measured results](AGENT-SCALE.md).
