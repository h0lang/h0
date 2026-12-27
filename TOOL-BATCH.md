# Run one H0 tool on many inputs

Put `#tool[]` directly above a public function. Its argument list still
describes **one** input object. The compiler wraps that schema in an
`items` array, invokes the same function for each object in order and
returns the answers in `value`. Use this for independent, side-effect-free
work such as checking budgets, reading fields or labelling records.

```h0
>+S
#tool[] | Count scheduling rounds per queue. Zero workers yields zero.
2rounds {|tasks,workers|ceil_div(tasks,workers)}
```

Build from a current compiler. The [example](examples/tools/batch.h0)
also includes context budgeting, byte lookup, JSON Pointer and text output.

```sh
./h0 tools examples/tools/batch.h0 --schema
./h0 tools examples/tools/batch.h0 -o batch-tools
```

```powershell
.\h0.cmd tools examples\tools\batch.h0 --schema
.\h0.cmd tools examples\tools\batch.h0 -o batch-tools.exe
```

Run the new program as an [MCP stdio server](MCP-STDIO.md). Use the
[initialization sequence](TOOL-EXPORT.md) once. A client calls `rounds`
with the following arguments.

```json
{"items":[{"tasks":17,"workers":4},{"tasks":81,"workers":9},{"tasks":4,"workers":0}]}
```

The result is `{"value":[5,9,0]}` in both structured and text content.
This is **one** `tools/call` request with one ID. Each JSON-RPC message
remains a single object.

| Tool | Example `items` | Returned `value` |
| --- | --- | --- |
| `context` | `[{"limit":3000,"used":123,"reserve":3,"chunk":100}]` | `[28]` |
| `byte_at` | `[{"text":"x","offset":0},{"text":"가","offset":3}]` | `[120,null]` |
| `select` | `[{"document":{"a/b":[7,null]},"path":"/a~1b/1"},{"document":[{"x":true}],"path":"/0"}]` | `[null,{"x":true}]` |
| `label` | `[{"prefix":"#1 ","text":"첫 작업"},{"prefix":"","text":"next"}]` | `["#1 첫 작업","next"]` |

## Contract

- Replace `#tool` with `#tool[]` to expose the mapped interface. A library
  can include both kinds under distinct names. All [tool parameter and
  return types](TOOL-EXPORT.md#authoring-rules) work, including named
  formulas, raw JSON, text, Option and Result. To generate one function
  from a model expression, use `--tool --batch` with the [formula
  grammar](NAMED-FORMULAS.md). The expression still processes one row.
- Supply 0–1,024 objects. An empty array produces an empty answer. A
  function with no parameters takes one `{}` per invocation. An object
  must provide every required key exactly once. Unknown keys are ignored
  as for ordinary tools. Null as a raw JSON argument is a supplied value.
- The existing 1 MiB message and 65,536-node index limits include the
  entire envelope. Split large documents across requests. Each string
  input and each writable return buffer has the usual 65,536-byte limit.
  The encoded result array, including brackets and commas, can occupy
  262,144 bytes before MCP framing and the escaped text copy.
- The server checks the array length and object shape up front. It then
  decodes the inputs and checks each returned value in order. The first
  failure ends the call. No partial array is sent. Earlier handlers may
  already have run. The server cannot undo their effects. Keep ordinary
  `#tool` for operations that require individual confirmation, cancellation
  between calls or separate results on failure.
- A missing or malformed array gives a tool error. For a failing row
  inspect the text content with `isError` set. For example, the second
  `context` row with `chunk=0` gives `{"index":1,"code":1}`. The index
  is zero-based and the code comes from the handler. An invalid argument,
  invalid handler output or full array gives an `error` field containing
  `argument`, `output` or `capacity` instead. The next request can use
  the same session. Option `None` contributes a null entry and continues.
  A process trap or I/O failure can still end the session.

## When grouping helps

The [benchmark](bench/agent_tool_batch.py) generates two native servers
from the same example, changing only the annotation. Each receives the
same 2,048 ordered objects per tool. One makes 2,048 individual calls,
the other receives two groups of 1,024. These are connected stdio times
in milliseconds, with the median of seven measured passes per case.
Wire ratio counts complete request plus reply bytes over both directions.

| Tool | Windows x64, ms | Speedup | Linux x64 on WSL2, ms | Speedup | Wire ratio |
| --- | ---: | ---: | ---: | ---: | ---: |
| `rounds` | 42.412 → 1.071 | 39.61× | 103.917 → 1.345 | 77.29× | 5.31× |
| `context` | 47.522 → 1.950 | 24.37× | 114.915 → 2.608 | 44.06× | 4.32× |
| `byte_at` | 53.931 → 1.301 | 41.46× | 105.406 → 1.854 | 56.85× | 4.78× |
| `select` | 61.473 → 5.232 | 11.75× | 111.655 → 8.742 | 12.77× | 2.52× |
| `label` | 71.070 → 5.737 | 12.39× | 93.100 → 5.409 | 17.21× | 2.74× |

The improvement comes from fewer round trips and less repeated framing.
A group of one was usually slower than a single ordinary call. At 16
items the ratios ranged from 5.24× to 10.16× across these inputs and
hosts. Time spent computing the answers or waiting for external services
can reduce the gain. The benchmark uses a direct Python pipe client.
There is no model inference, parallel request execution or SDK in the timer.

Use a clean checkout with the compiler rebuilt from its seed. Choose
a new directory on a volume where you can run the resulting programs.

```sh
python -B -S bench/agent_tool_batch.py --out batch-runs
python -B -S bench/agent_tools.py --out recorded-runs --batch
```

The first program sends prebuilt UTF-8 messages one at a time and reads
a full reply before sending the next. It warms all five cases, then
reverses the measurement order on alternate passes. Compilation, server
initialization, discovery, input generation and reply verification are
outside the timer. Every pass checks IDs, the text copy, the structured
answer and the complete result order. The [Windows](bench/results/tool-batch-windows.json)
and [Linux](bench/results/tool-batch-linux.json) captures include all
durations for groups of 1, 16, 256 and 1,024, byte counts and hashes.

The second program replays [previously recorded model outputs](NAMED-FORMULAS.md)
and then groups the 256 inputs for each of the 14 combined tools. With
the same bodies, 14 calls returned all 3,584 expected answers on both
hosts. Including initialization and discovery, response bytes fell from
469,158 to 51,036. The two mapped response streams had the same SHA-256
`183b639c436f3ff168a0ec2aa014063d9b7a0e34360bb37e021fb51a70bab9ae`.
