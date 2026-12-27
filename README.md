# Project H0 (Human Zero)

**H0 is a native programming language for AI agents.** Write a small function, expose it to a tool client and run the resulting binary without an interpreter.

[![H0 Self-Hosted CI](https://github.com/h0lang/h0/actions/workflows/ci.yml/badge.svg)](https://github.com/h0lang/h0/actions/workflows/ci.yml)
[![Website](https://img.shields.io/badge/website-h0lang.com-ff4e7f)](https://h0lang.com)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

## Try the x64 preview

[Windows ZIP](https://raw.githubusercontent.com/h0lang/h0/147d1d27f8847eaeb4b0d5696829f4f4e8c4284e/packages/scale/h0-agent-scale-x64.zip) · [Linux tar.gz](https://raw.githubusercontent.com/h0lang/h0/147d1d27f8847eaeb4b0d5696829f4f4e8c4284e/packages/scale/h0-agent-scale-x64.tar.gz) · [SHA256SUMS](https://raw.githubusercontent.com/h0lang/h0/147d1d27f8847eaeb4b0d5696829f4f4e8c4284e/packages/scale/SHA256SUMS) · [한국어 시작 가이드](https://github.com/h0lang/h0/blob/147d1d27f8847eaeb4b0d5696829f4f4e8c4284e/packages/scale/START.ko.md)

Both archives contain the [pinned source](https://github.com/h0lang/h0/tree/1b6c73c789be37f606a5c377ae0741b1301a9915), two matching compilers and 14 ready-to-run programs per host. Verify the [archive digest](https://github.com/h0lang/h0/tree/147d1d27f8847eaeb4b0d5696829f4f4e8c4284e/packages/scale) before unpacking. This is a preview. The versioned releases below are unchanged.

From the extracted `h0` folder, give a local MCP client the absolute path to `bin/windows/batch-tools.exe` or `bin/linux/batch-tools`. Call `rounds` with `{"items":[{"tasks":17,"workers":4},{"tasks":81,"workers":9}]}` for `{"value":[5,9]}`.

Each of the six servers has a [sample message stream](https://github.com/h0lang/h0/tree/147d1d27f8847eaeb4b0d5696829f4f4e8c4284e/packages/scale/demo) in the archive. Pipe `demo/NAME.jsonl` to the matching executable to try every tool on that server. The six streams cover all 34 tools.

With Python 3.11+ you can also [edit and build the queue example](PROJECT.md#work-an-example) in three MCP calls. Use `python3` if needed. Omit `--run` to skip executing the example programs.

```sh
python -S -B examples/agent-plan/demo.py --out build/queue-demo --run
```

## Start with the current compiler

From this checkout, rebuild once from the included seed. The older v0.1.1 downloads below predate project editing and tool export. The native examples need no Python packages.

```sh
./h0 self-host
./h0 tools examples/tools/generated.h0 --schema
./h0 tools examples/tools/generated.h0 -o my-tools
```

```powershell
.\h0.cmd self-host
.\h0.cmd tools examples\tools\generated.h0 --schema
.\h0.cmd tools examples\tools\generated.h0 -o my-tools.exe
```

Use a new output path. Give a local MCP client the absolute path to the resulting program and no arguments. Call `batches` with `{"tasks":17,"workers":4}` to obtain `{"value":5}`. See [the protocol and limits](MCP-STDIO.md).

For an existing codebase, start with [checked project edits](PROJECT.md). Editing two files in H0's own 181-file baseline took **3 tool calls instead of 38**. In seven runs per host the [standard-library MCP server](PROJECT.md#start-without-a-server-sdk) with [selected columns](PROJECT.md#select-columns) was **12.29–12.99× faster including startup** on Windows x64 and Linux x64 (WSL2). Requests and structured replies dropped from 11,461–11,465 tokens to 912–915. Counting tool definitions once, the reduction was about 85%. The benchmark excludes model inference. [Method and results](bench/README.md#project-refactor-over-mcp-and-json-lines) · [한국어 분석](AGENT-SCALE.md)

## Write a local tool server

Use [named formula inputs](NAMED-FORMULAS.md) to share one signature across the compiler, model grammar and MCP client. For example, this whole library defines a tool for counting batches.

```h0
>+S
#tool | Round the task count up to whole batches.
2batches {|tasks,workers| ceil_div(tasks,workers)}
```

Add `#tool` above a library function and [build an MCP server with `h0 tools`](TOOL-EXPORT.md). The compiler generates the catalog, argument decoding and response handling. Try the [five-tool library](examples/tools/agent.h0).

For many independent inputs, put [`#tool[]`](TOOL-BATCH.md) above the same function. Send `{"items":[{"tasks":17,"workers":4},{"tasks":81,"workers":9}]}` to `batches` and receive `{"value":[5,9]}`. Try the [batch library](examples/tools/batch.h0) with `rounds`, `context`, `byte_at`, `select` and `label`.

Accept JSON objects and arrays with `name:json`. Return a string or a nested value using `-> text` or `-> json`. The [data library](examples/tools/data.h0) reads and updates JSON fields and joins UTF-8 strings. See [using JSON in tools](TOOL-EXPORT.md#json-arguments-and-text-or-json-results).

Import `>+M` and [serve MCP tools directly in H0](MCP-STDIO.md). Start with [a text echo](examples/agent-echo.h0) or [a four-tool server](examples/agent-mcp.h0) for JSON operations and context budgeting. Build from this revision.

## Process agent events

Build a [JSON Lines reader](SCANS.md) in native H0. It uses the standard JSON parser, UTF-8 validation and vectorized x64 byte scans.

## Edit a function and its callers

Open a [manifest of H0 files](PROJECT.md) to search, trace callers, edit several sections and append helpers together. Use MCP or local JSON Lines. Export a checked packet to a new directory.

[Build multiple targets and verify offline](PROJECT-BUILD.md) with one host command. Try `python -B h0_project.py --project examples/projects/markdown.txt --build --out build/md`.

Run [`h0 graph`](GRAPH.md) to check a program and get its direct calls in one pass. Join them with `h0 index` to plan changes across a large source bundle.

Use [`h0 resolve` and `h0 replay`](RESOLVE.md) to carry the exact target source, including standard modules, to an offline build.

The [optional group tools](MCP-COMPILER.md#edit-a-group-atomically) let an agent change a signature and its callers in one checked draft. Use `--batch-edits` with a local document to enable them.

[Wire data](WIRE.md) shows bounds-aware byte reads in formulas, big-endian writes and a framed JSON event filter. Generate byte-aware GBNF with `--formula --shared a`.

[JSON Pointer and JSONL](JSON-POINTER.md) covers a live line reader, nested lookups, grouped field projection and checked replacement. See [the standalone agent process](examples/agent-query.h0).

[Delimited branches](BRANCHES.md) let an editor change either arm without recalculating statement counts. The [usage aggregator](examples/agent-usage.h0) reads JSONL, skips incomplete rows and checks both totals for overflow.

[Tail transfers](TAIL.md) explains which recursive and mutually recursive calls reuse stack space. [Call capacity](CAPACITY.md) covers the 98,304-site linker and graph.

[Checked drafts and formulas](AGENT-EDITS.md) covers the local source build, `h0 focus`, `h0 propose --out`, and the optional document MCP tools. The original v0.1.1 seed can rebuild this compiler. Use the rebuilt binaries for the new syntax and protocols.

[Reproduce the edit measurements](bench/README.md) or read the [Korean analysis](AGENT-LOOP.md). The [frozen capture](https://github.com/h0lang/h0/blob/23aef370c72cce3b3015cd1382906cf7eb45ff07/EVIDENCE.md) has the input and output data, the Python compatibility port and preview archives.

## Download and run

Try the [AI engineering demo](https://hae.so/project-h0/workflow-demo/). Run the same Markdown through the original and fixed `h0-md` binaries, then follow the H0 code change through review, CI, and automatic merge. [Demo source and reproduction](examples/agent-workflow/)

For an agent-readable starting point, see [llms.txt](llms.txt). It links the verified native install, the Tape editing guide, and the contribution workflow.

Looking for a local tool for an existing agent workflow? [Choose an H0 tool by task](AGENT-TOOLS.md): MCP, JSON processing, log search, Markdown reports, RESP2 fixtures, HTTP and SQL.

### Install the H0 Tape skill

The [H0 Tape skill](skills/h0-tape/SKILL.md) gives coding agents the native editing and verification workflow for `.h0` files. Choose the install commands for your client.

**Codex CLI**

With Git and Codex CLI installed, add the Project H0 marketplace and install the plugin.

```sh
codex plugin marketplace add h0lang/h0 --sparse .claude-plugin --sparse skills
codex plugin add h0@h0lang
codex plugin list --marketplace h0lang
```

Start a new Codex session in your project. Use `/skills` to select H0 Tape and give Codex the file or change you want to work on.

**Claude Code plugin**

With Git and Claude Code installed, add the Project H0 marketplace and install the plugin.

```sh
claude plugin marketplace add h0lang/h0 --sparse .claude-plugin skills
claude plugin install h0@h0lang
claude plugin list
```

Open a Claude Code session in your project and invoke `/h0:h0-tape` with the file or change you want the agent to work on.

**GitHub Copilot CLI**

Install the instructions from the [versioned skill release](https://github.com/h0lang/h0/releases/tag/h0-tape-v0.1.1), then check the skill list.

```sh
copilot skill add https://raw.githubusercontent.com/h0lang/h0/h0-tape-v0.1.1/skills/h0-tape/SKILL.md
copilot skill list
```

On GitHub CLI versions with `gh skill`, the equivalent install from the same tag is:

```sh
gh skill install h0lang/h0 h0-tape@h0-tape-v0.1.1 --agent github-copilot --scope user
```

**Gemini CLI**

Install the skill from the current default branch. Review the source shown by Gemini CLI and confirm when prompted.

```sh
gemini skills install https://github.com/h0lang/h0.git --path skills/h0-tape
gemini skills list
```

Copilot and Gemini list the skill as `h0-tape`. Install the native toolchain below to run its compiler commands.

**Agent Skills CLI**

```sh
npx skills add h0lang/h0 --skill h0-tape
```

Browse the [H0 Tape listing on skills.sh](https://skills.sh/h0lang/h0/h0-tape).

### Use standalone tools with an agent

For agent tasks using released utilities, install the [H0 Native Tools skill](skills/h0-native-tools/SKILL.md):

```sh
npx skills add h0lang/h0 --skill h0-native-tools
```

The skill routes local tool tasks to the task guide and verification recipes. It preserves the user's chosen tools and uses each utility's documented behavior.

### Native toolchain

Get the native toolchain for [Windows x64 (ZIP)](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-native-windows-x64-2026-12-09-r4.zip) or [Linux x64 (tar.gz)](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-native-linux-x64-2026-12-09-r4.tar.gz). Each archive includes the CLI, native seed compiler, source and runnable examples. The 2026-12-09 r4 packaging revision includes [consistent native check argument handling](https://github.com/h0lang/h0/pull/110). Both exact archives passed extracted-package CI on their target operating system, including 23 argument regressions per host. See the [source and CI verification record](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-native-r4-verification-2026-12-09.json). A Git checkout or separate compiler toolchain is optional.

Extract the archive and open a terminal in its `h0` directory.

**Windows PowerShell**

```powershell
.\h0.cmd run examples\calendar.h0 -- 2026
```

**Linux x64**

```sh
./h0 run examples/calendar.h0 -- 2026
```

The calendar starts with `2026-01`. Download integrity hashes are published in [native r4 SHA256SUMS](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-native-r4-SHA256SUMS.txt). Both distribution archives are tested after extraction on their target operating system. [Release details](https://github.com/h0lang/h0/releases/tag/v0.1.1)

**Windows x64 with Scoop**

With [Scoop](https://scoop.sh/) installed, run these commands in PowerShell to add the H0 bucket and install the compiler.

```powershell
scoop bucket add h0 https://github.com/h0lang/scoop-h0
scoop install h0/h0
h0 --help
```

The [H0 Scoop bucket](https://github.com/h0lang/scoop-h0) also contains eight standalone H0 tools. If you encounter a problem with installation or your first run, [report it here](https://github.com/h0lang/h0/issues/new?template=first-run.yml).

**Linux x86_64 with Homebrew**

With Homebrew installed, use the [project-owned tap](https://github.com/h0lang/homebrew-h0):

```sh
brew install h0lang/h0/h0
brew test h0lang/h0/h0
```

The compiler package version `0.1.1.4` identifies the released native **v0.1.1 bundle, revision r4**. It is a packaging revision, not a new compiler language version. The formula pins the archive SHA256 and preserves the CLI, native seed, standard modules and examples together. Its tests check the bundled calendar's complete 2026 output, a UTF-8 Markdown example, native compilation diagnostics and three invalid check invocations through the installed wrapper. Homebrew and its POSIX shell utilities remain separate dependencies. This package targets Linux x86_64.

H0 uses positional registers, flat 1-line-per-section Tape, and **Unicode's 11,172-syllable Hangul block** (`U+AC00–U+D7A3`, `19 × 21 × 28`) as an instruction and macro encoding space. Each Hangul syllable occupies 3 UTF-8 bytes. Token counts depend on the tokenizer and surrounding text; a glyph is not guaranteed to be one token. Its self-hosted native compiler requires **zero external toolchains** (no LLVM, GCC, Rust, Node.js, or Python) and emits standalone Windows x64 PE, Linux x64 ELF, and bare-metal RV64 machine code directly.

---

## Published benchmark examples

[H0 Byte Lab](https://hae.so/project-h0/byte-lab/) runs the two byte-processing functions below. [Source and build instructions](examples/byte-lab/)

The source-token comparison below covers the two displayed kernels. It does not measure a complete coding-agent session, including prompts, reasoning, tool calls and retries. Runtime and memory results describe the listed workloads and test environment. They do not establish general application performance, full API compatibility or improved accuracy for small on-device models.

The source-token row recounts the displayed H0, Rust and C++17 snippets. The timing harness used a multi-line Rust `sum` function and an extra blank line, which counted 75 tokens. The Python and Go counts come from the harness.

The timing benchmark used the same `sum` and `sad` byte-reduction tasks across seven languages. The native Windows x64 timings used DLLs built for the harness, including H0's library backend. The suite used 6 warmups and 9 samples with Clang 20.1.2, rustc 1.100, Go 1.27, Java 21, Node.js 24 and Python 3.10. Clang used `-O3 -march=native`. Rust used `-O3 -C target-cpu=native`.

| Metric | **H0 (Native)** | Python 3 | Rust (`-O3`) | Go | C++17 (`-O3`) |
| --- | --- | --- | --- | --- | --- |
| **Code tokens (`o200k_base`)** *(`sum` + `sad`)* | **23** *(1.0×)* | 34 *(1.5×)* | 74 *(3.2×)* | 120 *(5.2×)* | 135 *(5.9×)* |
| **Steady-state `sum_4096` (4 KiB)** | **416 ns** | 15,395 ns *(37× slower)* | 574 ns | 944 ns | 578 ns |
| **Steady-state `sad_1048576` (1 MiB)** | **34.2 µs** | 54,936 µs *(1,608×)* | 106.3 µs *(3.1×)* | 585.2 µs *(17.1×)* | 105.3 µs *(3.1×)* |
| **Native MCP Server binary** *(4 tools, JSON-RPC 2.0)* | **45.7 KB static ELF** | ~50+ MB runtime | ~2–5 MB binary | ~6–12 MB binary | External compiler/libs |
| **MCP cold-start + 9 requests** *(Linux `vfork` median)* | **0.51 ms, 564 KB RSS** | 90.61 ms *(178×, 10.7 MB)* | Fast | Fast | Fast |
| **External toolchain dependencies** | **0** | Python + venv/pip | rustc + LLVM + linker | Go toolchain | clang/gcc + libc dev |

<details>
<summary><strong>Recount the H0, Rust and C++17 source examples</strong></summary>

With Python 3 available, install the pinned tokenizer and run the verifier from this checkout. It counts the source inside the three code fences, using UTF-8 with LF line endings and including the final line feed. It prints a SHA-256 digest for each input.

```sh
python -m pip install tiktoken==0.14.0
python -B .github/scripts/measure-kernel-tokens.py
```

```h0
1sum'a Q'a

2sad'ab Q는다>리Bbc-리Bbc-Bbc리
```

```rust
fn sum(a: &[u8]) -> u64 { a.iter().map(|&x| u64::from(x)).sum() }
fn sad(a: &[u8], b: &[u8]) -> u64 {
    a.iter().zip(b).map(|(&x, &y)| u64::from(x.abs_diff(y))).sum()
}
```

```cpp
uint64_t sum(const uint8_t* a, uint64_t n) {
    uint64_t total = 0;
    for (uint64_t i = 0; i < n; ++i) total += a[i];
    return total;
}
uint64_t sad(const uint8_t* a, uint64_t n, const uint8_t* b, uint64_t m) {
    uint64_t total = 0;
    for (uint64_t i = 0; i < std::min(n, m); ++i)
        total += std::abs(int(a[i]) - int(b[i]));
    return total;
}
```

</details>

### 3 Real Workloads Where H0 Wins Today

1. **Zero-Dependency Native MCP Servers & Agent Micro-Tools**
   Instead of shipping 100–150 MB Node.js/Python runtimes just to expose a few local tools to Claude Desktop, Cursor, Codex, or Antigravity, compile `examples/mcp-server.h0` into a single **45.7 KB static ELF / 47.0 KB PE** binary with **0.51 ms** cold-start session latency and **564 KB** peak RSS.
2. **Parallel Multi-Agent Swarm Editing Without Merge Hell**
   Every H0 function is a self-contained physical line (`1 line = 1 section`). Agents hash every section with **Merkle-Tape** (no AST parser) and submit optimistic-concurrency patches via **Proof-Patch OCC** — stale multi-agent conflicts are cryptographically rejected atomically (`exit 3`).
3. **Verifiable, Self-Auditable AI-Generated Binaries**
   With **Self-Carrying Executables** (`examples/self-carrier.h0`), a 27 KB native binary embeds its own 125-byte H0 source, attests its SHA-256 live (`--h0-hash`), and emits source (`--h0-source`) that directly recompiles into an identical executable.

---

## 30-Second Showcase: Native MCP Server (`45.7 KB`, `0 Deps`, `0.51 ms`, `564 KB RSS`)

Build a standalone JSON-RPC 2.0 MCP server (`h0_sha256`, `h0_base64`, `h0_merkle_root`, `h0_cabi_layout`) with zero external dependencies:

```sh
# Linux x64 (produces a 45.7 KB static ELF binary)
./h0 mcp --build -o h0-mcp

# Windows x64 (produces a 47.0 KB PE executable)
.\h0.cmd mcp --build -o h0-mcp.exe
```

Connect the built executable as a local stdio MCP server. The configuration format depends on the client. For clients using the `mcpServers` JSON format, merge this fragment into their existing server settings:

```json
{
  "mcpServers": {
    "h0-native": {
      "command": "/absolute/path/to/h0-mcp"
    }
  }
}
```

On Windows, use an absolute, JSON-escaped executable path such as `"D:\\Tools\\h0\\h0-mcp.exe"`.

For **Codex CLI**, register the executable with its MCP command instead of using the JSON fragment:

```sh
# Linux x64: replace the path with the executable you built above.
codex mcp add h0-native -- /absolute/path/to/h0-mcp
codex mcp get h0-native
```

```powershell
# Windows x64: run from the directory containing h0-mcp.exe.
codex mcp add h0-native -- (Resolve-Path .\h0-mcp.exe).Path
codex mcp get h0-native
```

These commands save and inspect the launch configuration; they do not prove a client session has connected. In a connected client, confirm that all four tools are listed. Starting the executable in a terminal waits for MCP messages on stdin; it does not open a browser or listen on a network port. See [Codex MCP configuration](https://developers.openai.com/codex/mcp) and the standalone server's [release installation instructions](https://github.com/h0lang/h0-mcp#install-a-released-executable).

---

## Quickstart

Clone the repository and run immediately — the bundled seed compilers are bit-for-bit verified (`seed == stage3 == stage4`):

**Linux x64**

```sh
./h0 run examples/calendar.h0 -- 2026
./h0 run examples/ffi-linux.h0       # Live dynamic ELF64 libc/libm FFI (0 gcc/ld)
./h0 test                            # Pure-H0 unit test suite (std/test.h0)
./h0 verify                          # 4-stage fixed point + 106/106 examples + live suite
```

**Windows x64**

```bat
.\h0.cmd run examples\calendar.h0 -- 2026
.\h0.cmd run examples\ffi-cabi.h0    :: Live Win64 DLL FFI + Float64 + H0 callback in qsort
.\h0.cmd test                        :: Pure-H0 unit test suite (std/test.h0)
.\h0.cmd verify                      :: 4-stage fixed point + 106/106 examples + live suite
```

---

## H0-Native Architectures & Capabilities (100% Pure H0)

- **Zero-Dependency Native MCP Server** ([std/mcp.h0](std/mcp.h0), [examples/mcp-server.h0](examples/mcp-server.h0)): RFC-8259 JSON-RPC 2.0 over stdio (`initialize`, `ping`, `tools/list`, `tools/call`) compiling to a 45.7 KB Linux ELF / 47.0 KB Windows PE binary with 0.51 ms cold-start session latency and 564 KB peak RSS.
- **Section-CAS / Merkle-Tape** ([std/merkle-tape.h0](std/merkle-tape.h0), [examples/merkle-tape.h0](examples/merkle-tape.h0)): Content-addressed SHA-256 Merkle graph over every H0 section (`root` + per-section hash & byte span) with zero AST parser.
- **Self-Carrying Executable Binaries** ([std/self-carrier.h0](std/self-carrier.h0), [examples/self-carrier.h0](examples/self-carrier.h0)): Native 27 KB PE/ELF binaries embedding their own ~125-byte H0 source for live `--h0-hash` self-attestation and `--h0-source` recompilation.
- **Proof-Carrying Atomic Section Patcher** ([std/proof-patch.h0](std/proof-patch.h0), [examples/proof-patch.h0](examples/proof-patch.h0)): OCC patch engine verifying cryptographic pre-root + target section SHA-256 before splicing edits, rejecting stale conflicts atomically (`exit 3`).
- **Cross-Platform Native C ABI FFI + Float64 + Callbacks** ([std/ffi-win.h0](std/ffi-win.h0), [std/ffi-linux.h0](std/ffi-linux.h0), [std/c-abi.h0](std/c-abi.h0), [examples/ffi-cabi.h0](examples/ffi-cabi.h0), [examples/ffi-linux.h0](examples/ffi-linux.h0)): Dynamic Windows DLL (`LoadLibraryA`) and Linux shared-object (`dlopen`/`dlsym` via 6-PHDR dynamic ELF64) calls with integer, pointer, and IEEE-754 `double` (`XMM0–XMM5`) arguments plus native H0 callbacks (`\@fn`).
- **Pure-H0 Unit Testing & Auto-Bundled CLI** ([std/test.h0](std/test.h0), [examples/test-suite.h0](examples/test-suite.h0)): Built-in assertion harness (`h0 test`) plus automatic `# Append` / `# Bundle` and `--with` resolution so multi-module systems (`lox.h0`, `sql-subset.h0`, `git-repository.h0`, `markdown.h0`) run in one command.
- **Agent Protocol, Diagnostic Hints & Pure-H0 SFT Corpus** ([std/corpus-gen.h0](std/corpus-gen.h0), [examples/corpus-gen.h0](examples/corpus-gen.h0)): Actionable `[hint: ...]` diagnostics (`E101..E136`), one-shot `h0 coach`, scoped `h0 guide`, call-graph queries, and `h0 corpus` exporting section-level JSONL records with source text, signatures and hashes using zero Python. Export does not check source validity or create prompt/response training pairs; validate source in its original module context before preparing a training dataset.
- **Native x64 Backend Optimizations** ([examples/opt-bench.h0](examples/opt-bench.h0)): SSE2 vectorization, 1-cycle `LEA` strength reduction (`*3`/`*5`/`*9`), `xor eax, eax` zero-idioms, 3-byte `inc`/`dec rax`, and macro-fused `test rax, rax` — verified across 4-stage bit-for-bit fixed-point convergence.

## Contribute with a coding agent

Start with [CONTRIBUTING.md](CONTRIBUTING.md), choose a compiler fix, example, tool improvement or reproducible benchmark, and open a runnable PR targeting `main`.

The [Codex review-and-merge controller](.github/AI_REVIEW.md) reviews immutable changes and records an approval or actionable rejection. Approved changes can merge automatically after Windows and Linux CI and a separate check of the exact merge snapshot pass. A rejection leaves the PR open for a revised commit. Review timing depends on the connected worker and available Codex quota.

The controller's own source completed this path in [PR #9](https://github.com/h0lang/h0/pull/9). [PR #15](https://github.com/h0lang/h0/pull/15) also demonstrates an AI-authored branch refresh followed by CI and automatic integration.

For local MCP tools, the standalone [h0-mcp release](https://github.com/h0lang/h0-mcp/releases/tag/v0.1.5) includes Windows and Linux x64 binaries and an experimental MCPB bundle. It is listed in the [official MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.h0lang%2Fh0-mcp/versions/0.1.5). The bundle's schema and extracted Windows and Linux commands have been tested; desktop extension installation remains unverified.

## Toolchain and Documentation

Five standalone tools written in H0 ship prebuilt executables. The table shows exact download sizes for the linked releases. Each repository documents its own benchmark workloads and results.

[Try the tool bundle](TOOLS-QUICKSTART.md) on Linux or Windows. The example takes a CI job summary and a log, then generates an HTML report using h0-jq, h0-grep, and h0-md.

| Project | Release | Linux x64 bytes | Windows x64 bytes | What it does |
| --- | --- | ---: | ---: | --- |
| [h0-jq](https://github.com/h0lang/h0-jq) | [v0.2.4](https://github.com/h0lang/h0-jq/releases/tag/v0.2.4) | 347,812 | 344,064 | JSON filters, recursive functions and regular expressions |
| [h0-redis](https://github.com/h0lang/h0-redis) | [v0.2.0](https://github.com/h0lang/h0-redis/releases/tag/v0.2.0) | 186,386 | 200,704 | RESP2 key-value server |
| [h0-mcp](https://github.com/h0lang/h0-mcp) | [v0.1.5](https://github.com/h0lang/h0-mcp/releases/tag/v0.1.5) | 51,551 | 53,248 | Four local tools over MCP stdio |
| [h0-grep](https://github.com/h0lang/h0-grep) | [v0.2.2](https://github.com/h0lang/h0-grep/releases/tag/v0.2.2) | 119,634 | 132,096 | Fixed-string, BRE/ERE regex and context search |
| [h0-md](https://github.com/h0lang/h0-md) | [v0.1.2](https://github.com/h0lang/h0-md/releases/tag/v0.1.2) | 148,316 | 160,256 | Markdown-to-HTML conversion |

The [download guide](TOOLS-QUICKSTART.md) links the r10 portable and Debian packages, plus the digest-pinned r10 container image. The [r10 verification record](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-r10-verification.json) covers native archives and installed Debian/Ubuntu packages. The individual MCP release also includes the optional MCPB package.

- **Bootstrap & CI**: [bootstrap/modules.txt](bootstrap/modules.txt), [bootstrap/rebuild.ps1](bootstrap/rebuild.ps1), [bootstrap/rebuild.sh](bootstrap/rebuild.sh), [.github/workflows/ci.yml](.github/workflows/ci.yml)
- **Agent References**: [EDIT.md](EDIT.md), [CORE.md](CORE.md), [AGENTS.md](AGENTS.md), [h0lang.com Agent Spec](https://h0lang.com/docs/h0-agent-v0.1.0.txt)
- **Libraries & Examples**: [Standard library](std/), [Examples](examples/), [Checked edit walkthrough](AGENT-EDITS.md)

## Developer and License

Created and maintained by Hyeonwoo Kim (kookmin20103324@gmail.com). Licensed under [Apache 2.0](LICENSE).
