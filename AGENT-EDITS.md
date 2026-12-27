# Editing H0 from an agent

A tool host can keep the file locally, show one function and accept a checked change to its body. The source author still decides when to use the resulting draft. The checker does not execute the submitted program.

## Try it locally

For edits across files see [project mode](PROJECT.md). For a function
whose argument order matters, [name all the inputs](NAMED-FORMULAS.md)
in its formula. On the current source build the `capacity` body below
can also be written as `{|available,reserved,unit|unit && available > reserved ? (available-reserved)/unit : 0}`.

This source build extends the v0.1.1 seed. The portable preview already has the two compilers under `build/`. In a source-only checkout run `./h0 self-host` on Linux x64 or `.\h0.cmd self-host` on Windows x64. Run commands at the repository root.

```sh
./h0 focus examples/agent-budget.h0 capacity
printf '%s\n' '{c && a > b ? (a - b) / c : 0}' |
  ./h0 propose examples/agent-budget.h0 capacity --out revised.h0
./h0 check revised.h0
./h0 build revised.h0 -o admit
./admit 8192 1024 512 100
echo "$?"
```

```powershell
.\h0.cmd focus examples\agent-budget.h0 capacity
'{c && a > b ? (a - b) / c : 0}' | .\h0.cmd propose examples\agent-budget.h0 capacity --out revised.h0
.\h0.cmd check revised.h0
.\h0.cmd build revised.h0 -o admit.exe
.\admit.exe 8192 1024 512 100
$LASTEXITCODE
```

The native entry returns **14** as a process exit status. A zero per-job cost returns 0. For non-ASCII input use a UTF-8 pipe. A fresh output path is required. Never redirect stdout over the input file, since a shell can truncate the file before launching the compiler.

* `focus` takes a name or zero-based ordinal. Its packet starts with direct edges, a blank line, two glyph rows, the ordinal and the exact section. The markers `>`, `<` and `=` denote a callee, a caller and both. Imported functions can appear as neighbors. Only sections in this document's index are editable.
* `propose` reads one replacement body from stdin. Keep the declaration in the document. Use the canonical header, one space and a single-line body. A single terminal LF or CRLF is accepted. Rejection leaves no output file. A successful check emits the draft to stdout or to a new `--out` file. The host can select `--target win`, `linux` or `rv64` on either command.
* Use `>+IDs` imports for this interface. CLI module discovery through comments and separate project overlays use different protocols. Syntax and target validation alone do not establish intended behavior. Check observable output with representative inputs.

## Write an expression

```h0
4 :admit	abcd
4admit e:capacity	abc {e < d ? e : d}
3capacity {a > b && c != 0 ? (a - b) / c : 0}
```

The brace pair delimits one scalar operand. Spaces and parentheses inside it belong to the expression. Use live registers `a` through `z`, u64 literals (up to 20 decimal digits or 1–16 hex digits after 0x), and parentheses. The expression uses the existing Tape operations, including wrapping arithmetic, shift counts modulo 64 and traps on division or remainder by zero. Conditional expressions, `&&` and `||` evaluate only the needed arms. Operators from highest precedence to lowest are

```text
! ~ -      unary
* / %
+ -
<< >>
< <= > >=
== !=
&
^
|
&&
||
? :
```

Binary operators associate left. A conditional associates right. The parser allows up to 512 ASCII bytes inside braces and a recursion budget of 48. Existing target and expression limits apply after lowering. E138 includes the failing position for a syntax error. A rejection during lowering can point to the opening brace. Calls returning a scalar take comma-separated arguments and must match the visible signature exactly. An untyped shared byte slot takes one bare register. See [wire data](WIRE.md) for lengths, byte indexing, endian reads and lazy defaults. Use ordinary Tape notation for writable views, typed parameters and assignments. The existing unbraced infix shorthand is unchanged.

Import the [20 standard scalar helpers](SCALAR-LIBRARY.md) with the uppercase module ID `S`. The [batching example](examples/agent-batches.h0) uses `>+S` and `3 {ceil_div(sub_sat(a,b), c)}`. This gives 7 batches for 112 queued, 44 served and a batch size of 10. It gives zero if the remaining work or batch size is zero. The subtraction saturates and the division rounds up without adding `c-1` to a potentially full-width count. Combine modules on the first line, e.g. `>+1S` for I/O and scalar helpers.

For constrained generation use `python -B scalar-expression-grammar.py --formula --body-only --arity 3 --output capacity.gbnf`. This bounded grammar emits a single operand for `h0_propose`. With `>+S`, add `--scalar-helpers` for named operations. Replace `--output capacity.gbnf` with `--brief` to print a matching one-line model guide. See [the grammar guide](SCALAR-GRAMMAR.md) for the subset and limits.

## Exchange only the edits

With the optional [MCP bridge](MCP-COMPILER.md), configure `--document` for one startup file and `--worker` to reuse its compiler process. Ask for `h0_focus` with `{"selector":"capacity"}`. Copy its short `ref` into `h0_propose`, pass the new `body`, and set `reply` to `patch`. The returned edit offsets are relative to the immediately preceding draft. For several accepted proposals use `h0_snapshot` with `{"patch_only":true}` to recheck and obtain all edits against the original file.

A host can save the structured JSON response as `change.json` and run

```sh
python -B h0_patch.py examples/agent-budget.h0 --out checked.h0 < change.json
./h0 check checked.h0
```

The standalone Python helper uses the standard library. It checks the base hash, ordered UTF-8 byte ranges, successful check status and reconstructed hash before opening a new path for exclusive creation. It cannot authenticate an untrusted sender or verify program intent. Get the packet from the configured local compiler. No MCP method writes the source or the patch to disk.

For a signature change that also affects callers, enable [group editing](MCP-COMPILER.md#edit-a-group-atomically). Select up to 32 complete sections with `h0_focus_many` and submit them together with `h0_propose_many`. A rejected transaction leaves the draft unchanged. A successful patch works with the same command above.

## Analyze an edit

[agent-traffic.h0](examples/agent-traffic.h0) prints a CSV row. Supply the previous packet cost `a`, the new packet cost `b` and the new tool definition cost `c`, all in tokens. The arguments must satisfy `0 <= b <= a`, `a > 0`, `c > 0` and each must be below 2^56. These bounds keep the intermediate sums and the percentage within u64.

```sh
./h0 build examples/agent-traffic.h0 -o traffic
./traffic 9118 376 390
# 9884,766,8352,4,22,1,25
```

The seven columns are `a+b+c`, `min(a,b+c)`, savings after accounting for tool definitions with a zero floor, the integer percentage of old packet cost retained, the number of full groups of size `c` paid for by the packet reduction, whether the savings exceed the tool definition cost and the number of groups of size `c` needed for `a+b` rounded up. These are arithmetic summaries of given counts, with no inference about provider billing.

## Native protocols

| Mode | Input | Result |
|---|---|---|
| 23 / 24 | Source / selector LF source | Index / selected section |
| 49 | Target LF selector LF source | Checked local context |
| 62 | Target LF selector LF source byte count LF source LF replacement body | Checked source on success. E137 rejects an invalid body edit. |
| 63 | Repeated mode byte, u32 little-endian payload length and exact payload | Text followed by byte FF, one status byte and LF for each request |

For 49 and 62 a target is the ASCII decimal 0 for Windows, 1 for Linux, 2 for RV64. The source length in 62 is an ASCII decimal count of UTF-8 bytes. Send the original bytes intact, including CRLF and any final newline. The whole frame, including the replacement, must fit 512 KiB. The rebuilt worker accepts modes 5–7, 23, 24, 49, 62, [64–67](GRAPH.md), [68–70](RESOLVE.md) and [74–75](TOOL-EXPORT.md). Binary output modes 71–73 run outside the worker. Status 0 is success, 2 is rejection. Send UTF-8 text. FF is reserved for framing. Close stdin after the final exchange. A broken or incomplete frame ends the pipe, so the caller must discard incomplete results.

## Compiler changes

Named calls in units of at least 16 sections use per-bucket chains in the spare bits of the existing formal-type table. Exact byte comparison and duplicate checks resolve collisions. The large-source workspace also handles tables that exceed the small frame during growth to 8,192 slots.

Windows and Linux x64 lower the eligible byte-count loop `2countByte'a c0 @Za +cEBadb c` using SSE2. The view must be live and untyped, the index must be the loop index, and the key must be an independent live scalar or byte literal. The accumulator may already have a value. Equality and inequality work for the full u64 key domain, including values above 255. Other loops keep the normal lowering path. See [count-lf](examples/count-lf.h0) for a streaming use.

The embedded block in `bootstrap/compiler/count-byte.h0` comes from [the assembly source](bootstrap/count-byte-x64.S). To reproduce its 209 bytes on a GNU toolchain, run

```sh
as --64 -o build/count.o bootstrap/count-byte-x64.S
objcopy -O binary -j .text build/count.o build/count.bin
sha256sum build/count.bin
```

The SHA-256 is `dda2a49bba1a2ecfd2ea564400237d417dc00c71ef204630b8c76e3372aed799`. The assembled code has no relocation entries. The generated loop processes full 64-byte blocks, then 16-byte blocks and bounded scalar tails. It leaves RV64 code generation unchanged.
