# Turn functions into local MCP tools

A `#tool` line opts the next public function into a native stdio server.
The compiler uses the argument and return types for both the catalog and
the handler. The generated server only calls functions you mark. A tool
can still call other functions in its program.

```h0
>+S
#tool tasks concurrency | Batches required. Error code 1 for zero concurrency.
2batches; ?!b.F1 I{ceil_div(a,b)}
#tool text offset | Get a UTF-8 byte or null past the end.
2byte_at'a~ ?GbZa.J HBab
```

Try the [five-tool example](examples/tools/agent.h0) with a compiler
rebuilt from this revision. A library has no entry point until `tools`
adds one. Run these commands from the repository root.

```sh
./h0 tools examples/tools/agent.h0 --schema
./h0 tools examples/tools/agent.h0 --emit-source -o generated.h0
./h0 tools examples/tools/agent.h0 -o my-tools
```

```powershell
.\h0.cmd tools examples\tools\agent.h0 --schema
.\h0.cmd tools examples\tools\agent.h0 --emit-source -o generated.h0
.\h0.cmd tools examples\tools\agent.h0 -o my-tools.exe
```

Use a new output path. `--schema` and `--emit-source` each print UTF-8
to stdout unless you specify `-o`. These commands check the generated
implementation before publishing the selected output. Without a text
option the command builds a binary and requires `-o`. Use `--target
win` or `--target linux` to cross-compile. Each command reads one
snapshot. Rebuild after editing the library.

Give your MCP client the absolute path to the binary and no arguments.
The server speaks the [stdio tools subset](MCP-STDIO.md) and requires
initialization. For example, send the following messages one per line.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","clientInfo":{"name":"demo","version":"1"},"capabilities":{}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"batches","arguments":{"tasks":17,"concurrency":4}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"byte_at","arguments":{"text":"가","offset":3}}}
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"batches","arguments":{"tasks":2,"concurrency":0}}}
```

The catalog matches `--schema`. Requests 3 and 4 return `{"value":5}`
and `{"value":null}` in both structured and text content. Request 5
returns `isError` with the text `{"code":1}`. The process can handle
another request after this error.

## Authoring rules

- Write `#tool` at column one, then one distinct argument name per
  register in order. Optionally append `|` and a UTF-8 description
  of up to 1,024 bytes without control characters. Quotes, backslashes,
  Hangul and punctuation are escaped for both JSON and the H0 literal.
  Put the function on the very next line. For a nullary function use
  `#tool` or `#tool | description`.
- If the function body starts with a [named formula](NAMED-FORMULAS.md)
  such as `{|tasks,workers|ceil_div(tasks,workers)}`, the compiler can
  infer the names. Use `#tool` or `#tool | description` here as well.
  If names appear in both places, they must agree in spelling and order.
  See the [14-tool example](examples/tools/generated.h0).
- Tool names come from exports. Tool and parameter names use H0
  identifiers of at most 64 ASCII bytes. Use unique public names and
  leave the `__h0_` prefix available to the generator. A library may use
  an ordinary `>+` header, such as `>+S`. The compiler merges in `M`.
- Use 0–8 parameters and at most 12 calling convention slots. A u64 is
  one slot. A shared byte view is two. Group the shared registers after
  one quote, as in `3wrapped_size'abc`. Other parameters are unsigned.
  Each argument is required. Unused extra fields are ignored. Duplicate
  requested keys fail. Each text argument is decoded into a separate
  buffer holding at most 65,536 UTF-8 bytes.
- Return u64, Option with `~`, or Result with `;`. Some and Ok wrap
  the integer in `value`. None wraps null and Err reports the numeric
  error code. Numeric inputs must use decimal integer spelling without
  a sign, fraction or exponent. JavaScript clients should preserve
  exact digits for values above 2^53−1.
- Use at most 64 tools. The generated program must fit in 512 KiB,
  the catalog in 128 KiB and the compiled program within ordinary
  [compiler limits](CAPACITY.md). E140 points to a malformed declaration
  or missing tools. E141 reports output capacity. Compilation diagnostics
  refer to the generated program. Unmarked helper functions are retained
  in the library and omitted from discovery.

## Inspect before running

Build only trusted source. The generator checks the public interface.
It does not restrict what code inside a handler can do. Keep handlers
total on accepted inputs and free of stdin and stdout operations.
Division by zero, an out-of-range byte access or another trap can stop the
whole process. Use explicit guards or a Result. Use the [lower-level
module](MCP-STDIO.md) if a tool needs arbitrary JSON inputs, custom
structured responses or other control over dispatch.

Native text modes 74 and 75 emit source and a catalog respectively.
Both use the same declaration pass. The raw modes perform structural
validation only. The CLI checks the generated program for the selected
target. Mode 63 also accepts the two text operations. Neither expansion
nor compilation runs the handlers.

## Size and compatibility

For the five-tool file the author supplies 709 bytes, or 193 tokens with
`o200k_base` in tiktoken 0.12.0. Generated H0 including the embedded
catalog is 5,383 bytes, or 1,580 tokens. These are source sizes. A client
still has to discover the catalog. This comparison does not measure
model latency or claim a minimum size for hand-written handlers.

The Windows and Linux CLIs produced identical catalogs, H0 source,
Windows binaries and Linux binaries for the same input. The Python MCP
SDK 2.3.0 client discovered the five tools and exercised valid calls,
invalid types, the u64 limit, a missing byte and a returned error on both
hosts. A separate 64-tool workload with zero to eight arguments, up to
six shared strings and mixed signatures returned 45,505 identical bytes
including the initialized session and catalog.
