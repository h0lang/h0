# Serve local MCP tools in H0

For u64, Option, Result, text and JSON values, [generate the server](TOOL-EXPORT.md)
from a `#tool` annotation. For direct control over dispatch and replies, use the module below.

Start with [agent-echo.h0](examples/agent-echo.h0) for a single text tool.
[agent-mcp.h0](examples/agent-mcp.h0) adds JSON selection, projection,
replacement and context budget arithmetic. Both are standalone native
programs once built. They read stdin and write only protocol messages to
stdout. Neither example reads files, makes network connections or
interprets a tool argument as code.

Build from this revision using the [source instructions](AGENT-EDITS.md).
Run from the checkout root. Replace the output name with a fresh path.

```sh
./h0 build examples/agent-echo.h0 -o echo-h0
./h0 build examples/agent-mcp.h0 -o agent-mcp
```

```powershell
.\h0.cmd build examples\agent-echo.h0 -o echo-h0.exe
.\h0.cmd build examples\agent-mcp.h0 -o agent-mcp.exe
```

Point an MCP client at the absolute path of `agent-mcp` or `agent-mcp.exe`
using the stdio transport and no arguments. Start one process per session.
The server does not print a greeting. In a shell, send these lines in order.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","clientInfo":{"name":"demo","version":"1"},"capabilities":{}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"context_budget","arguments":{"limit":50000,"used":23456,"reserve":500,"chunk":4000}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"json_project","arguments":{"document":{"a/b":[null,7]},"paths":["/a~1b/1","/a~1b/0","/missing"]}}}
```

Request 3 returns `{"available":26044,"chunks":6}`. Request 4 returns
`{"value":[[0,7],[0,null],[2,null]]}`. Both values appear as
`structuredContent` and as serialized JSON in a single text block.
The projection distinguishes a present null from a missing field.

| Tool | Required arguments | Successful structured content |
| --- | --- | --- |
| `context_budget` | `limit`, `used`, `reserve`, `chunk` | Available tokens after both subtractions saturate at zero, and how many complete chunks fit. Inputs must be unsigned 64-bit decimal integers. Chunk size must be positive. |
| `json_select` | `document`, `path` | `{"value":selected}`. A missing path yields a tool error. |
| `json_project` | `document`, `paths` | `{"value":[[status,value],...]}` in request order. Up to 256 paths. See [pointer statuses](JSON-POINTER.md). |
| `json_replace` | `document`, `path`, `value` | `{"value":new_document}`. Only existing locations, including the root. The input is unchanged. |

`document` and `value` are JSON values. Use [plain JSON Pointer
syntax](https://www.rfc-editor.org/rfc/rfc6901.html#section-4) in UTF-8.
Paths may decode to at most 65,536 bytes. Preserve decimal digits in
clients when sending large integers.

## Author a tool

`>+M` imports [std/mcp-stdio.h0](std/mcp-stdio.h0), buffered I/O and
indexed JSON, including their dependencies. Combine imports as in `>+SM`.
The old, manually bundled [std/mcp.h0](std/mcp.h0) helpers and
[mcp-server.h0](examples/mcp-server.h0) remain independent.

1. Supply a constant one-line JSON object of the form `{"tools":[...]}`.
   Use unique names and matching input schemas. The library checks that
   `tools` is an array. It does not evaluate arbitrary JSON Schema. Keep
   the catalog trusted and validate each argument in your handler.
2. Keep three disjoint workspaces for the whole connection. Initialize
   state once to zero. Use at least 18 bytes for state, including the
   17-byte prefix. The line buffer limits request bytes before LF,
   including CR. The JSON index stores 16 bytes per node, including
   object keys. Size it to fit the catalog and the largest request.
3. Loop on `mNext(state,line,index,catalog)`. On EOF it returns 0, on
   transport or catalog failure Max. Otherwise subtract 1 and pass
   exactly that prefix of the line plus the unchanged index to the
   handler. The library processes control messages inside the loop.
4. Dispatch by exact name and reply once. Every reply below takes
   `(message,index,...)` and returns 0 after flushing, Max on I/O
   failure. Stop on failure. Use the original request buffers until
   the reply has been sent.

| Call after the first two arguments | Effect |
| --- | --- |
| `mTool(...,name)` | Compare the decoded tool name to a byte view. |
| `mArgs(...)`, `mArg(...,pointer)` | Get the arguments object or one of its descendants, or Max. The pointer is relative to the arguments. |
| `mRead(...,pointer,dst)` | Decode a string to a byte buffer. Return its length or Max. An empty buffer requests a length measurement. |
| `mRaw(...,pointer)` | Borrow the JSON span of a tool argument. High 32 bits hold the start, low 32 bits the exclusive end. Max indicates a failed lookup. |
| `mBuffer(...,bytes,length,format)` | Send up to 65,536 bytes as a string (format 1) or one JSON value (format 2), wrapped in `value`. Use `mBufferOption` or `mBufferOutcome` for a tagged length. |
| `mUint(...,pointer)` | Return an Option containing the exact unsigned integer. Zero and the maximum u64 are valid. |
| `mNumber(...,n)`, `mOption(...,opt)`, `mOutcome(...,result)` | Wrap an unsigned integer or None as `value`. An Err becomes a tool error containing its numeric code. |
| `mText(...,utf8)`, `mFail(...,utf8)` | Send text or an execution error with `isError` set. |
| `mResult(...,object)` | Send a JSON object as structured content and text. |
| `mValue(...,json)` | Wrap any JSON value under `value` and send it both ways. |
| `mUnknown(...)` | Send a protocol error for an unknown tool. |

The JSON helpers validate and compact the supplied JSON before writing.
The raw JSON limit is 1 MiB. The escaped text or JSON literal may occupy
at most 2 MiB before the envelope. Invalid handler output becomes an
internal error response. The larger example uses a 1 MiB line buffer,
65,536 index nodes and at most 1 MiB of projected output. Tool failures
do not terminate the session.

## Protocol boundary

This is a synchronous, single-session subset of MCP
[2025-11-25 initialization](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle),
[stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
and [tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).
The only supported revision is returned during negotiation. Clients
must accept it and send `notifications/initialized` before discovery
or a call. `ping` also works during setup. Request IDs are strings or
integers and are echoed using their original spelling. Use a fresh ID
for each request. Notifications do not dispatch handlers.

One catalog page, one request at a time. No HTTP, batches, server
requests, cancellation of a running handler, resources, progress,
tasks or list changes. EOF ends the process. Oversized lines are drained
through LF and the next request can continue. A line or index capacity
failure returns a server error with a null ID when the request cannot
be indexed. The fixed implementation name in this revision is `h0-stdio`.

## Reproduce the stdio measurement

Run [bench/agent_stdio.py](bench/agent_stdio.py) after building the echo
example and installing [the optional Python MCP SDK](requirements-mcp-compiler.txt).
The client sends the same 125,124 bytes to each server in a session. It
uses a direct pipe, negotiates the same revision, lists one tool, calls
it once, then makes 512 sequential calls over the open connection. It
checks every ID and text result. The reference uses the Python SDK's
`MCPServer` with structured output disabled. The native side implements
the smaller protocol surface above. Both handlers return the given text.

```sh
python -B bench/agent_stdio.py ./echo-h0 --rounds 5 --calls 512
```

Five paired process launches, alternating order. Median milliseconds.
First reply includes server creation, Python imports where applicable,
initialization, discovery and the first echo. The 512-call interval
includes the common client and pipe overhead, excluding startup.
The Linux run used WSL2 with both servers and the SDK on ext4.

| Host | SDK first | H0 first | SDK 512 | H0 512 | Ratio over 512 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Windows](bench/results/stdio-windows.json) | 2614.551 | 12.949 | 732.375 | 55.428 | 13.21× |
| [Linux](bench/results/stdio-linux.json) | 1840.821 | 0.783 | 531.249 | 43.145 | 12.31× |

Startup is particularly sensitive to installed dependencies, filesystem
and process creation costs. The tiny handler isolates the transport. An
actual agent may spend most of its time on model calls, I/O or its tool's
work. Measure that workload before using these ratios for planning.

The SDK client was exercised separately on each host against both
examples. The four-tool session included Unicode and escaped paths,
a missing path, null, replacement, invalid arguments and both u64
bounds. A 24-message stream with mixed line endings, malformed requests,
duplicate names, a large line and subsequent calls produced identical
4,445,089-byte responses on Windows and Linux.
