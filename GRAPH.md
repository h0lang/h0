# Inspect the whole H0 call graph

Rebuild from source with `./h0 self-host` or `.\h0.cmd self-host`. The
checked-in seed can build the compiler with the new commands.

The rebuilt compiler accepts up to **98,304 source call sites** across
8,192 sections. Each occurrence counts, including repeated calls to the
same destination. Imported code counts too. Input, code image, register,
stack and branch-range limits remain independent. See [capacity measurements](CAPACITY.md).

```sh
./h0 index examples/agent-budget.h0
./h0 graph examples/agent-budget.h0 --target linux
```

In PowerShell run `.\h0.cmd graph examples/agent-budget.h0 --target win`.
Both wrappers also accept `rv64`. The default target is the host.

```text
3
0 1
1 2
```

The first line is the section count. The remaining lines contain two
zero-based decimal ordinals separated by one space. Here the entry calls
`admit`, and `admit` calls `capacity`. Use `index` on the same bytes to map
root ordinals to names and UTF-8 byte ranges. The root sections come first.
Implicit standard modules can add target-specific sections beyond the
root index. Do not resolve those ordinals in another build.

This is a graph of the direct calls the compiler records while checking
the whole program. Repeated calls and self edges are retained. It includes
unreachable source sections and host declarations, and omits startup
fixups with no source caller. It gives neither runtime frequencies nor a
complete list of textual references. Inlined operations and calls folded
into jumps may have no fixup. Use literal source search as well when
renaming a symbol. A successful check does not prove behavior.

For a single selection, `callees` reports direct dependencies and `callers`
reports transitive callers. Both and `index --named` now support input
frames up to 512 KiB, including any selector prefix. The graph can answer
multiple queries, distance-limited traversals and cycle queries in memory.
Discard it when the source, target, compiler or standard modules change.

## Native protocol

Modes 64, 65 and 66 accept source on stdin and select Windows x64,
Linux x64 and RV64 respectively. They use the normal target validator and
write the graph on success. Treat nonzero status as failure and discard
any output as graph data. Like modes 5–7, successful x64 checks can skip
optional byte compaction. A failing fast pass reparses with compaction
before reporting a diagnostic. Builds still use full compaction. The x64
emitter can use the entire allocated 1472 KiB buffer.

Mode 67 bundles in-memory files using the same import merger as mode 48.
Send one or more records without separators, each a positive decimal byte
length, LF and that many UTF-8 bytes. Limit the entire frame to 512 KiB and
8192 files. The result contains a decimal count of removed import-header
bytes and LF per file, then one blank line, then the exact bundled source.
The bundler adds a missing final LF to each file before merging headers.
The bytes below are shown with escaped newlines.

```text
input   7\n0 :run\n6\n0run 1
output  0\n0\n\n0 :run\n0run 1\n
```

These four modes also work inside the optional mode 63 worker. A request
has one mode byte, a little-endian u32 byte length, then the frame. A
reply ends in FF, one binary status byte and LF. Mode 67 takes no paths.
Modes 64–66 use the trusted toolchain's standard library when imported.
For the worker, use valid UTF-8 and one outstanding request at a time.
Modes 68–70 [resolve standard imports](RESOLVE.md) through the same text
protocol. Binary compilation is available only outside the worker.

See [the reproduction guide](bench/README.md) for a comparison using
the previous native worker on the full self-host source.
