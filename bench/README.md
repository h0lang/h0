# Reproducing H0 agent measurements

## From a model expression to a native tool

Rebuild the host compiler from this checkout. Use a fresh directory
and Python 3.11+ to [replay 29 recorded completions](../NAMED-FORMULAS.md)
and the resulting 14-tool library. The workload runs the native servers
over stdio. No model weights, Python packages or network are needed.

```sh
python -B bench/agent_tools.py --out build/named-replay
```

The replay includes completions that compiled but returned incorrect
values. For transport measurements with a real SDK, use the
[stdio workload](../MCP-STDIO.md). The two experiments answer different
questions.

## Windows command startup

Run the [launcher benchmark](agent_launcher.py) with Python 3.11+ on
Windows x64. Check out [the preceding toolchain](https://github.com/h0lang/h0/tree/462218e07e27e000be14fc7aa472ae1e8ae79cf4)
in a separate directory. Choose a new work path with an existing parent.
The old launcher needs paths without brackets. Each round keeps both
build trees. Use only trusted checkouts.

```powershell
python -S -B bench\agent_launcher.py --before ..\h0-before-launch --work build\cli-times
```

Each sample starts a new `cmd.exe` and Windows PowerShell for each command.
One warm-up pair and five measured pairs alternate the order. Both sides
start with the same module search environment and fresh copies of the
compiler sources, seeds, examples and standard library. The copy and
file comparisons are outside the timings. The benchmark compares all
stdout bytes, the assembled compiler source, both native compilers and
the generated server to the first run and requires empty stderr.

| Command | Before | After | Ratio |
| --- | ---: | ---: | ---: |
| `self-host` | 8,809.719 ms | 3,647.715 ms | 2.42× |
| `check agent-events.h0` | 1,461.502 ms | 522.302 ms | 2.80× |
| `tools batch.h0 --schema` | 3,477.266 ms | 602.146 ms | 5.78× |
| `tools batch.h0 -o server.exe` | 2,454.354 ms | 582.827 ms | 4.21× |

The [raw samples](results/launcher-windows.json) include both sets of
script hashes. These timings include PowerShell startup. The native
compiler and the resulting server are byte-identical on the two sides.
For repeated editor requests use [a project session](../PROJECT.md).

## Native JSON processing

For grouped JSON Pointer requests, see the [projection comparison](../JSON-POINTER.md#cost-of-grouped-projection-with-the-same-input).
It uses the same request bytes on both versions, including the shorter workloads.

Build commit `8c4678d088e8511fad78701b027f31fc91bca4c9` as the baseline
and the candidate in separate checkouts. The benchmark uses only Python
3.11+ and the two host compilers. Give it an unused directory under an
existing parent. It keeps the input files and native binaries there.

```sh
python -B bench/agent_json.py --before ../h0-before-scans --work build/json-run
```

Both sides build the same [indexing loop](agent_json.h0) and
[stream reader](../examples/agent-events.h0) against their own native
libraries. The first reads once and indexes the document enough times
to process about 256 MiB, including one top-level lookup per pass.
The second reads about 64 MiB of distinct file positions once. Records
include absent, null and non-null error members. These are controlled
synthetic workloads. The four inputs cover plain English, Korean, escaped
source and short messages. Use `--mib`, `--stream-mib` and `--rounds` to
adjust sizes and repetitions. The default discards one warmup per version
and alternates the five measured runs. Wall time includes process startup,
input and output. Building and generating input files happen outside the
timer. Comparisons require identical answers. Stream counts must also agree
with the independently generated record counts.

## Whole-program queries

Build a second checkout of commit `0172720800bccfe99e495b6aced577f35b7f5039`
with its own `h0 self-host`. Build the current tree as well. From this
directory's parent run the following with Python 3.11 or newer.

```sh
python -B bench/agent_graph.py --before ../h0-before --rounds 5 --all
```

The input is the previous compiler's bundled source. Both sides use one
warm worker, excluding startup and a common name lookup. The first job
checks the tape. The second finds the shortest distance to each caller of
`fl` within three hops. The optional last job compares every neighborhood
once and can take several minutes. The baseline reads direct neighbors
with mode 49 once per visited section. Its transitive callers command
cannot select a depth or return adjacency and rejects this 403,261-byte
input. The new side gets all edges with one checked graph request per job.
The timer includes Python traversal, transport and canonicalization.
Self and host neighbors are omitted on both sides to match focus.
The benchmark refuses to report times for different results.

## Native tool batches

Run `python -B -S bench/agent_tool_batch.py --out NEW` after rebuilding
the compiler. The [tool report](../TOOL-BATCH.md#when-grouping-helps)
compares direct, synchronous stdio calls for identical H0 function bodies
with `#tool` and `#tool[]`. Use `--rows`, `--sizes` and `--rounds` to vary
the inputs. The [Windows](results/tool-batch-windows.json) and
[Linux](results/tool-batch-linux.json) captures include the cost of
sending one item in a batch.

## Project refactor over MCP and JSON Lines

Use the same two checkouts as above and the optional Python packages
`mcp==2.3.0` and `tiktoken==0.12.0`.

```sh
python -B bench/agent_project.py --before ../h0-before --rounds 7 --include-no-sdk --self-host-output build/refactor-generations
```

The job finds the shortest distance to each caller up to five hops from
the RV64 identifier and whitespace scanners, reads both sections, edits
three predicates and gets a checked patch. The previous adapter receives
the already bundled document and pre-resolved root ordinals. It uses
`--worker --batch-edits`. The project adapter receives the original
181-file manifest and the same compiler source. Both use a persistent
worker and check the host target. Each sample starts a fresh server.

The benchmark alternates the order. It sums measured RPC times, excluding
client token accounting. The cold figure also includes startup and tool
discovery. The JSONL variant uses the same project operations through a
different transport, with a status call at startup. The script compares
all distances and reconstructed tapes, then builds the refactored compiler
with both binaries. By default the first binaries must match. After code
generator changes, use the explicit `--self-host-output NEW` option above
only with trusted compiler sources. It runs each edited compiler on the
same source, requires the next pair of binaries to be identical, and
checks one more generation for stability. It records all six hashes.
Receipt verification and builds are outside the timers.
The o200k_base `rpc_tokens` count includes each compact tool name and
argument object and one structured reply. `with_schema_tokens` also counts
the tool names, descriptions and input schemas once. Neither counts
JSON-RPC framing, duplicated text replies, system messages or model
output. No model is called.

With `--include-no-sdk` the same SDK client also starts a [standard-library
MCP server](../PROJECT.md#start-without-a-server-sdk) twice, using
`python -S` on the server side. The `no_sdk` run reads full rows. The
`fields` run reads only `id,hops` for impact and `name,text` for the edit.
The default `after` run keeps the server SDK. All three perform identical
edits and return the same caller distances and reconstructed source.
For a client that knows the tool names in advance the separate `jsonl`
run has no discovery tokens.

See the seven-run [Windows](results/project-preview-windows.json) and
[Linux](results/project-preview-linux.json) captures from the compiler
with `#tool[]`. The [Windows](results/project-stdio-windows.json) and
[Linux](results/project-stdio-linux.json) runs from the
[preceding compiler](https://github.com/h0lang/h0/commit/6de6c9049c3542fd713361c3e559c29bcb511351)
use the same project adapter. They include every
sample, package versions and the hashes of the measured project modules.
The compiler inputs and SDK placement follow the setup below.

### Earlier SDK comparison

The [Windows](results/project-resolved-windows.json) and
[Linux](results/project-resolved-linux.json) captures compare the baseline
above with `15a103145650dfb6f4a80e2ad0f34926de352842`. They include
resolution of standard imports, per-target input hashes and three
generations of the edited compiler. On Linux the source and executables
were on a Windows volume under WSL2, with the SDK on the Linux filesystem.

| Five-run median | Windows x64 | Linux x64 (WSL2) |
| --- | ---: | ---: |
| Previous → project, connected calls | 8,394.258 → 135.080 ms | 8,703.555 → 143.257 ms |
| Previous → project, startup + calls | 10,806.183 → 2,866.854 ms | 10,548.889 → 2,629.284 ms |
| RPC tokens, excluding discovery | 11,462 → 2,151 | 11,459 → 2,158 |
| Tool schema tokens | 627 → 936 | 627 → 936 |

The previous adapter took 38 calls and the project adapter took three.
Both found 41 callers with equal distances and produced identical edited
source. The first emitted binaries differed after code generator changes.
The second and third generations were identical on each host. The
[first project measurements on Windows](results/project-windows.json)
and [Linux](results/project-linux.json) predate these compiler changes.

## Document edits

The [frozen capture](https://github.com/h0lang/h0/blob/23aef370c72cce3b3015cd1382906cf7eb45ff07/EVIDENCE.md) includes recorded edits, generated expressions, CSV results and the exact build digests. The [Korean report](../AGENT-LOOP.md) describes the observations and limits.

Build with `./h0 self-host` or `.\h0.cmd self-host` from the root first. Use Python 3.11+. For the SDK benchmarks and replay use `mcp==2.3.0` and `tiktoken==0.12.0`. The first tokenizer use may populate its cache. Decoding and token counts use local llama.cpp executables and the same GGUF file. Use fresh paths and trusted code. Runtime and decoding measurements execute generated programs.

## Replay without a model

```sh
git fetch origin refs/heads/codex/h0-agent-evidence-20261226
git worktree add --detach ../h0-agent-capture 23aef370c72cce3b3015cd1382906cf7eb45ff07
python -B bench/agent_replay.py --native-root . \
  --traffic ../h0-agent-capture/measurements/mcp.json \
  --decoded ../h0-agent-capture/measurements/decode.json --output replay > replay.json
```

Replay opens four MCP sessions with the traffic program's entry and seven zero-valued functions. The host applies the recorded bodies in order and compares the seven patches with a cumulative patch and the full snapshot. Adding `--run-local` with a fresh output directory also compiles and runs the programs. The checker itself never runs them. Some recorded expressions are wrong. Use [the authored application](../examples/agent-traffic.h0) for calculations.

## Compare individual and grouped edits

Use the captures fetched above and a rebuilt compiler. The following commands replay existing proposals through actual MCP stdio sessions. They do not launch a model or execute the submitted H0 programs. Use a trusted local checkout of the previous adapter for the page comparison.

```sh
python -B bench/agent_batch.py --native-root . --rounds 7 \
  --decoded ../h0-agent-capture/measurements/decode.json \
  --replay ../h0-agent-capture/measurements/replay.json \
  --output grouped-inputs > batch.json
git worktree add --detach ../h0-before-groups 10a33751ed90195691af2fa4597d1fa858d643ea
python -B bench/agent_pages.py --native-root . --before-root ../h0-before-groups \
  --rounds 5 > pages.json
```

Each of four local model variants supplied seven recorded expressions for the same CSV application. Every pair of sessions uses the same initial document, target, worker and desired final bytes. Individual changes request focus with context and return a patch for each body. Grouped changes request all seven sections without neighbor metadata and return one patch for seven complete sections. Both clients verify each patch, recheck the snapshot, compare the draft with the pinned replay hash and restore the initial document between rounds. The input file stays unchanged.

| System | Calls | o200k_base tokens | cl100k_base tokens | Warm call time, ms |
| --- | ---: | ---: | ---: | ---: |
| [Windows x64](results/batch-windows.json) | 56 → 8 | 9,441 → 2,545 | 9,336 → 2,521 | 635.489 → 59.639 |
| [WSL2 Linux x64](results/batch-linux.json) | 56 → 8 | 9,413 → 2,535 | 9,282 → 2,507 | 1,895.159 → 185.974 |

On an i5-12600KF, the two sessions run alternately for seven measured rounds after an initial edit. Each cell sums the four variant medians. Time is the sum of SDK call durations within an edit. Initial edits are recorded separately and include worker launch. Tokens count compact tool names, arguments and one structured reply. Server setup, final verification, restoration, tool registration, model work and behavior checks are outside the table. The optional tools increase the input schema cost from 390 to 627 o200k_base tokens per registration. The benefit depends on already knowing which sections to edit. Incorrect expressions from the capture remain incorrect.

The page comparison uses the same current compiler executable with both adapters. Walking all 38 pages of the bundled 403,261-byte compiler returned identical rows for 1,204 sections. After the initial walk, five alternating traversals had medians of [629.568 → 51.946 ms on Windows](results/pages-windows.json) and [717.122 → 73.242 ms on WSL2](results/pages-linux.json). The unchanged draft reuses its compiler index. These are complete local MCP page walks. The files record versions, hashes and the first traversal separately.

## Measure a new run

```sh
python -B bench/agent_runtime.py --native-root . --rounds 11 --output timing > timing.json
# Linux only
python -B bench/agent_stream.py --runtime-output timing > pipe.json
mkdir candidates
python -B bench/agent_roundtrip.py --native-root . --compiler-source build/stage1.h0 \
  --worker --repeat 20 --rounds 5 --candidates candidates > traffic.json
python -B bench/agent_decode.py --native-root . --traffic traffic.json --output decoded \
  --compare-brief --completion "$LLAMA_COMPLETION" --model "$MODEL_GGUF" > decoded.json
python -B bench/agent_usage.py --decoded decoded.json --model "$MODEL_GGUF" \
  --tokenizer "$LLAMA_TOKENIZE" > usage.json
```

Preserve the exact JSON bytes. Capture stdout as UTF-8, for example with a POSIX shell or Windows cmd. Older Windows PowerShell redirection can produce UTF-16. The replay checks the traffic digest against the file used to decode.

- Timings include process startup. Baseline and candidate alternate after one discarded warmup each. For the optional legacy comparison supply `--python-before` and `--python-after` with paths to the two independent compilers.
- Packet counts cover the compact tool name and arguments plus one structured reply. The document host owns the original. Tool schemas and text replies are reported separately. Reasoning, transport overhead, host display and behavior checks are outside the count.
- The decoder received seven tasks with 40 rows of actual traffic, including repeated inputs. Agreement on a column does not imply general correctness. The model generated expressions. The host controlled tool calls and edits.
- A WSL2 run showed a slower default Python pipe despite lower child CPU use. Compare the blocking writer and redirected file with the default path before drawing throughput conclusions.
