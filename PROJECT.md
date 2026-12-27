# Change an H0 project in one checked draft

A host selects a manifest. An agent can find code, walk dependencies, read
sections, change several files and add helpers in one transaction. The
server keeps the draft in memory. Export a small packet to a separate local
command to create a new tree.

## Start here

Build from source with `./h0 self-host` or `.\h0.cmd self-host`. Use
Python 3.11 or newer. Install `mcp==2.3.0` for the default server or
[skip the dependency](#start-without-a-server-sdk). Start in the repository root.

```sh
python -B mcp-compiler.py --compiler build/h0-linux-x64 --toolchain-root . \
  --project examples/agent-plan/project.txt --project-root . \
  --project-target windows --project-target linux --worker
```

In PowerShell use this command.

```powershell
python -B mcp-compiler.py --compiler build/h0-windows-x64.exe --toolchain-root . --project examples/agent-plan/project.txt --project-root . --project-target windows --project-target linux --worker
```

For a local process that speaks newline-delimited JSON, add `--jsonl` to
either command. This skips the MCP SDK and uses only the Python standard
library. Send one UTF-8 object per line and read one object with a
`result` or `error` field before sending the next. The 1 MiB line limit
includes LF. This mode uses the same seven tool names and arguments. The
MCP and JSONL transports are separate.

Pin the host binary with `--compiler-sha256` when distributing an environment.
A single check target defaults to the host. Repeat `--project-target` for
each required target. RV64 can be selected for supported programs. Keep the
toolchain and standard modules fixed during the session.

## Start without a server SDK

For a local client that speaks [MCP over stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports),
run the same project with `--no-sdk`. Use Python 3.11+ with the files
`mcp-compiler.py`, `h0_patch.py`, `h0_project.py` and `h0_project_stdio.py`
from the same checkout. The commands below skip site packages. The
client may use its own SDK.

```sh
python3 -S -B mcp-compiler.py --compiler build/h0-linux-x64 --toolchain-root . \
  --project examples/agent-plan/project.txt --project-root . \
  --project-target windows --project-target linux --worker --no-sdk
```

```powershell
python -S -B mcp-compiler.py --compiler build/h0-windows-x64.exe --toolchain-root . --project examples/agent-plan/project.txt --project-root . --project-target windows --project-target linux --worker --no-sdk
```

| Client | Server option | Protocol |
| --- | --- | --- |
| Standard SDK session | Default | Python MCP SDK 2.3.0 |
| Synchronous local tool client | `--no-sdk` | MCP stdio, Python standard library |
| Local script that knows the tool names | `--jsonl` | One request and reply per line, Python standard library |

The two MCP transports register the same seven functions. The project
state, compiler checks, undo history and packet format are shared.
The standard-library server derives the input schema from the same
signatures. It checks literal values and lengths, rejects extra fields
and requires matching JSON types. For example, `"3"` cannot stand in
for the integer `3`. It does not use Pydantic coercion.

The `--no-sdk` option supports one connection per process, the
[2025-11-25 handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle),
ping, [tool discovery and calls](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).
Use a single UTF-8 JSON object per line, at most 1 MiB including LF or
CRLF. The server processes requests in order. It returns structured
output and a matching JSON text block. It drains an oversized line
before reading the next. Notifications cannot run a tool. There is no
streaming, background task, cancellation, progress, pagination of the
tool list, network listener or session resumption. Results of `h0_find`
and `h0_impact` can still be paged. Keep the default SDK for clients
that require its other features.

Use these lines with the synchronous server to discover the tools and
look up callers. For the JSONL transport use the examples below.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","clientInfo":{"name":"project-demo","version":"1"},"capabilities":{}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"h0_impact","arguments":{"sections":["capacity"],"depth":3}}}
```

## Work an example

To run the full [queue client](examples/agent-plan/demo.py) with the
rebuilt compiler and no extra Python packages, choose a new folder.

```sh
python -S -B examples/agent-plan/demo.py --out build/queue-demo --run
```

The client starts a local MCP session and calls `h0_impact`, `h0_open`
and `h0_edit`. It carries each revision forward, saves `change.json` and
builds and verifies `original/` and `revised/` for Windows and Linux.
Omit `--run` to skip running the resulting programs. Only use it with
trusted code. The example is scripted and makes no model requests.

The [example](examples/agent-plan) splits the CLI, queue and budget across
three files. It prints how many jobs fit the current token budget and how
many remain queued. With arguments `1000 200 100 12` the original returns
`8,4`. Reserve one retry slot per ten queued jobs, rounding up, to get
`6,6`.

The examples are complete JSONL requests. For MCP, use the same tool names
and pass the contents of `arguments`. Copy the current 16-character
`ref` into each write. A successful edit or undo rotates the ref.

```json
{"name":"h0_status"}
{"name":"h0_find","arguments":{"literal":"capacity("}}
{"name":"h0_impact","arguments":{"sections":["capacity"],"depth":3}}
{"name":"h0_open","arguments":{"sections":["capacity","admit"]}}
```

`capacity` has a direct caller `admit` and the entry is two hops away.
Changing only its signature would leave the caller invalid. Change both
and add a helper together. This request uses one complete section and one
unique substring within another section.

```json
{"name":"h0_edit","arguments":{"ref":"0123456789abcdef","edits":[{"section":"capacity","text":"4capacity {sub_sat(div_zero(sub_sat(a,b),c),d)}"},{"section":"admit","old":"capacity(a,b,c)","text":"capacity(a,b,c,reserve(d))"}],"append":["1reserve {ceil_div(a,10)}"],"export":true}}
```

Every configured target must accept the candidate. A native rejection
returns `accepted=false`, the original ref and the native diagnostic.
When the compiler supplies a section number, `diagnostic_section` can
identify its source file and starting line. The raw line and column in
the native text still describe the compiler input. A tool error, for
example an ambiguous fragment, also leaves the draft untouched.

Copy just `result.packet` from the JSONL response or `packet` from the MCP
structured result into `change.json`. To recheck the current draft and
regenerate the cumulative packet use `h0_snapshot` with the new ref. The
snapshot result itself is the packet. To undo instead, use `h0_undo`
with the new ref. The session retains up to eight earlier drafts.

## Materialize and run

To build all selected targets with a single command, use
[`h0_project.py --build --packet change.json`](PROJECT-BUILD.md).
The `h0-project/2` packet includes a digest of each target's complete
resolved source, including implicit standard modules. Reopen a session
if those inputs change.

Use a fresh output directory. This command reads the original manifest
again, verifies every input and the compiler identity, applies the
UTF-8 changes to the indexed sections and reruns the native checks. It
compares the resulting packet, writes all manifest files including
unchanged ones and verifies the written files. It never executes the
submitted program.

```sh
python -B h0_project.py --compiler build/h0-linux-x64 --toolchain-root . \
  --project examples/agent-plan/project.txt --project-root . \
  --project-target windows --project-target linux --out build/planned < change.json
```

Use the same host compiler and the same target order as the server.
Use `cmd.exe` for byte-preserving native redirection on older Windows
PowerShell. After reviewing the files, bundle them from the output
directory and build against the trusted toolchain.

```sh
(cd build/planned && ../h0-linux-x64 48 < project.txt) > build/plan.h0
./h0 build build/plan.h0 -o build/plan
./build/plan 1000 200 100 12
```

The packet is a reproducible diff. Anyone can construct one. Digest checks
bind the files and compiler, and successful checks establish that the
compiler accepted the program. Review the changes before running it.
A filesystem failure after creation can leave an incomplete new tree.

## Tool reference

| Tool | Arguments and result |
| --- | --- |
| `h0_status` | Current ref, targets, project digest, diagnostics, files changed since startup, append destination and undo count. |
| `h0_find` | Any combination of `literal`, `name_prefix` and exact manifest `path`. Defaults to all indexed sections. A literal includes the first match in context and its non-overlapping occurrence count. |
| `h0_impact` | Up to 128 `sections`, `direction` of `callers`, `callees` or `both`, `depth` from 1 to 8192 and an optional configured `target`. Reports each reachable neighbor once, excluding seeds. `hops` is the shortest distance and `via` one predecessor. |
| `h0_open` | Up to 128 `sections`, no more than 64 KiB of complete source. |
| `h0_edit` | `ref`, array of `edits`, optional `append` array and `export` flag. At most 128 changes and 64 KiB of old and new text per request. |
| `h0_snapshot` | `ref`. Rechecks the draft and exports cumulative changes from the startup version. |
| `h0_undo` | `ref`. Restores the most recent saved draft. |

A selector is a unique name or a zero-based decimal ordinal string.
Use `offset` and `limit` (default 32) for find and impact.
Use the returned `next` as the next offset with the returned `ref`.
Pass a ref on any read that depends on a previous revision.
Implicit imports are read-only. Their graph ordinals are target-specific.
See [direct graph semantics](GRAPH.md) for calls eliminated by lowering.

### Select columns

Omit `fields` for the original named objects. Supply one or more distinct
field names to receive `fields` once and an array per row in exactly that
order. This works over both MCP transports and JSON Lines.

| Tool | Fields in addition to `id`, `name`, `path`, `line` |
| --- | --- |
| `h0_find` | `matches`, `excerpt` (both null without a literal) |
| `h0_open` | `text` |
| `h0_impact` | `hops`, `via`, `imported` |

For the queue example these JSONL requests keep just the caller distances
and the source to edit. The first returns `"fields":["id","hops"]` and
`"rows":[[1,1],[0,2]]` alongside the revision, roots, target and page
information. Add its `ref` to the second request to pin the read.

```jsonl
{"name":"h0_impact","arguments":{"sections":["capacity"],"depth":3,"fields":["id","hops"]}}
{"name":"h0_open","arguments":{"sections":["capacity","admit"],"fields":["name","text"]}}
```

The maximum page size is 128, or 8192 when every selected field is
numeric or boolean (`id`, `line`, `matches`, `hops`, `via`, `imported`).
For instance `h0_find` with `{"fields":["id","line"],"limit":8192}`
can fetch every section number and its start line in one request.
Imported graph nodes have null names, paths and lines. When selected,
`imported` is false for local nodes. Selecting fewer fields does not
change the 128-selector and 64 KiB input source limits for open.

## Scope

- Each manifest line names a nonempty UTF-8 `.h0` file relative to
  `--project-root` (default working directory). Use forward slashes and
  distinct paths. No blank lines, absolute paths, traversal, symlinks or
  junctions. Use a trusted, stable directory. Select only files the
  client should be able to read and edit.
- The 512 KiB input limit includes native size prefixes. The compiler
  accepts up to 8192 files and 8192 sections within other compiler limits.
  The built-in bundler merges import headers and normalizes missing final
  line breaks in memory. It preserves original file bytes in the draft.
- Existing names, ordinals, file boundaries and import headers stay fixed.
  Each edit addresses a full section or one exact, unique old fragment
  within it. Multiple fragments use the same original offsets and cannot
  overlap. New named functions go at the end of the final manifest file
  to preserve existing root ordinals. Appending can shift imported
  ordinals. Prefer named calls to those modules.
- An initial source with an indexable structure can be repaired despite
  check diagnostics. Impact queries require a checked graph for the
  selected target. Source edits and imports are compiler input. Use an
  isolated environment for untrusted input.
- For the compiler itself use `--project bootstrap/modules.txt`.
  The checked-in seed alone does not implement these protocols.
