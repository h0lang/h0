# Project H0 (Human Zero)

**The zero-dependency native programming language built for AI agents — not humans.**

[![H0 Self-Hosted CI](https://github.com/h0lang/h0/actions/workflows/ci.yml/badge.svg)](https://github.com/h0lang/h0/actions/workflows/ci.yml)
[![Website](https://img.shields.io/badge/website-h0lang.com-ff4e7f)](https://h0lang.com)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

H0 replaces human-oriented syntax boilerplate with positional registers, flat 1-line-per-section Tape, and **11,172 precomposed Unicode Hangul syllable patterns** (`U+AC00–U+D7A3`, `19 × 21 × 28`, 3 bytes / ~1 token per glyph). Its self-hosted native compiler requires **zero external toolchains** (no LLVM, GCC, Rust, Node.js, or Python) and emits standalone Windows x64 PE, Linux x64 ELF, and bare-metal RV64 machine code directly.

---

## Why Choose H0 Today? (Measured Proof)

| Metric | **H0 (Native)** | Python 3 | Rust (`-O3`) | Go | C++ (`-O3`) |
| --- | --- | --- | --- | --- | --- |
| **Code tokens (`o200k_base`)** *(same kernel)* | **23** *(1.0×)* | 34 *(1.5×)* | 75 *(3.3×)* | 120 *(5.2×)* | 135 *(5.9×)* |
| **Steady-state runtime (`sum_4096` median)** | **416 ns** | 15,395 ns *(37× slower)* | 574 ns | 944 ns | 578 ns |
| **Native MCP Server footprint** *(4 tools, JSON-RPC 2.0)* | **45.7 KB static ELF** | ~100+ MB runtime/venv | ~2–5 MB binary | ~6–12 MB binary | External compiler/libs |
| **MCP cold-start + 9 requests** *(Linux median)* | **1.23 ms** | 30.97 ms *(bare import only)* | Fast | Fast | Fast |
| **External toolchain dependencies** | **0** | Python + venv/pip | rustc + LLVM + linker | Go toolchain | clang/gcc + libc dev |

### 3 Real Workloads Where H0 Wins Today

1. **Zero-Dependency Native MCP Servers & Agent Micro-Tools**
   Instead of shipping 150 MB Node.js/Python runtimes just to expose a few local tools to Claude Desktop, Cursor, Codex, or Antigravity, compile `examples/mcp-server.h0` into a single **45.7 KB static ELF / 47.0 KB PE** binary with **1.23 ms** end-to-end startup.
2. **Parallel Multi-Agent Swarm Editing Without Merge Hell**
   Every H0 function is a self-contained physical line (`1 line = 1 section`). Agents hash every section with **Merkle-Tape** (no AST parser) and submit optimistic-concurrency patches via **Proof-Patch OCC** — stale multi-agent conflicts are cryptographically rejected atomically (`exit 3`).
3. **Verifiable, Self-Auditable AI-Generated Binaries**
   With **Self-Carrying Executables** (`examples/self-carrier.h0`), a 27 KB native binary embeds its own 125-byte H0 source, attests its SHA-256 live (`--h0-hash`), and emits source (`--h0-source`) that directly recompiles into an identical executable.

---

## 30-Second Showcase: Native MCP Server (`45.7 KB`, `0 Deps`, `1.23 ms`)

Build a standalone JSON-RPC 2.0 MCP server (`h0_sha256`, `h0_base64`, `h0_merkle_root`, `h0_cabi_layout`) with zero external dependencies:

```sh
# Linux x64 (produces a 45.7 KB static ELF binary)
./h0 mcp --build -o h0-mcp

# Windows x64 (produces a 47.0 KB PE executable)
.\h0.cmd mcp --build -o h0-mcp.exe
```

Drop it straight into Claude Desktop, Cursor, Codex, or Antigravity (`mcp_config.json`):

```json
{
  "mcpServers": {
    "h0-native": {
      "command": "/absolute/path/to/h0-mcp"
    }
  }
}
```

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

- **Zero-Dependency Native MCP Server** ([std/mcp.h0](std/mcp.h0) · [examples/mcp-server.h0](examples/mcp-server.h0)): RFC-8259 JSON-RPC 2.0 over stdio (`initialize`, `ping`, `tools/list`, `tools/call`) compiling to a 45.7 KB Linux ELF / 47.0 KB Windows PE binary with 1.23 ms cold-start session latency.
- **Section-CAS / Merkle-Tape** ([std/merkle-tape.h0](std/merkle-tape.h0) · [examples/merkle-tape.h0](examples/merkle-tape.h0)): Content-addressed SHA-256 Merkle graph over every H0 section (`root` + per-section hash & byte span) with zero AST parser.
- **Self-Carrying Executable Binaries** ([std/self-carrier.h0](std/self-carrier.h0) · [examples/self-carrier.h0](examples/self-carrier.h0)): Native 27 KB PE/ELF binaries embedding their own ~125-byte H0 source for live `--h0-hash` self-attestation and `--h0-source` recompilation.
- **Proof-Carrying Atomic Section Patcher** ([std/proof-patch.h0](std/proof-patch.h0) · [examples/proof-patch.h0](examples/proof-patch.h0)): OCC patch engine verifying cryptographic pre-root + target section SHA-256 before splicing edits, rejecting stale conflicts atomically (`exit 3`).
- **Cross-Platform Native C ABI FFI + Float64 + Callbacks** ([std/ffi-win.h0](std/ffi-win.h0) · [std/ffi-linux.h0](std/ffi-linux.h0) · [std/c-abi.h0](std/c-abi.h0) · [examples/ffi-cabi.h0](examples/ffi-cabi.h0) · [examples/ffi-linux.h0](examples/ffi-linux.h0)): Dynamic Windows DLL (`LoadLibraryA`) and Linux shared-object (`dlopen`/`dlsym` via 6-PHDR dynamic ELF64) calls with integer, pointer, and IEEE-754 `double` (`XMM0–XMM5`) arguments plus native H0 callbacks (`\@fn`).
- **Pure-H0 Unit Testing & Auto-Bundled CLI** ([std/test.h0](std/test.h0) · [examples/test-suite.h0](examples/test-suite.h0)): Built-in assertion harness (`h0 test`) plus automatic `# Append` / `# Bundle` and `--with` resolution so multi-module systems (`lox.h0`, `sql-subset.h0`, `git-repository.h0`, `markdown.h0`) run in one command.
- **Agent Protocol, Diagnostic Hints & Pure-H0 SFT Corpus** ([std/corpus-gen.h0](std/corpus-gen.h0) · [examples/corpus-gen.h0](examples/corpus-gen.h0)): Actionable `[hint: ...]` diagnostics (`E101..E136`), one-shot `h0 coach`, scoped `h0 guide`, call-graph queries, and `h0 corpus` generating 2,056+ verified SFT/LoRA JSONL pairs with zero Python.
- **Native x64 Backend Optimizations** ([examples/opt-bench.h0](examples/opt-bench.h0)): SSE2 vectorization, 1-cycle `LEA` strength reduction (`*3`/`*5`/`*9`), `xor eax, eax` zero-idioms, 3-byte `inc`/`dec rax`, and macro-fused `test rax, rax` — verified across 4-stage bit-for-bit fixed-point convergence.

## Toolchain and Documentation

- **Benchmarked Standalone Ecosystem Repositories (Pure H0)**:
  | Repository | Binary (Linux ELF) | Headline Measured Result (Debian x86-64) |
  | --- | ---: | --- |
  | [h0lang/h0-jq](https://github.com/h0lang/h0-jq) | **43.8 KB** | Zero-DOM 64-bit SWAR JSON engine — **up to 6.3× faster than `jq 1.7.1`** (`0.90 ms` cold start, `51.8×` smaller) |
  | [h0lang/h0-redis](https://github.com/h0lang/h0-redis) | **37.6 KB** | RESP2 in-memory KV server — **`399,264 GET req/s`**, **`25.4 µs` p50**, **`88 KB` live RAM** |
  | [h0lang/h0-mcp](https://github.com/h0lang/h0-mcp) | **45.7 KB** | Native JSON-RPC 2.0 MCP server — **`1.58 ms`** cold start (**35× faster than Node**), **`36,283 req/s`** |
  | [h0lang/h0-grep](https://github.com/h0lang/h0-grep) | **18.8 KB** | 12-line literal search CLI — **`313.8 MiB/s`**, **`0.86 ms`** cold start (`10.5×` smaller than GNU `grep`) |
  | [h0lang/h0-md](https://github.com/h0lang/h0-md) | **138.2 KB** | Full CommonMark → HTML (12 modules, HTML5 entities & Unicode) — **`0.99 ms`** start, **`8.7 MB` RSS** |
- **Bootstrap & CI**: [bootstrap/modules.txt](bootstrap/modules.txt) · [bootstrap/rebuild.ps1](bootstrap/rebuild.ps1) · [bootstrap/rebuild.sh](bootstrap/rebuild.sh) · [.github/workflows/ci.yml](.github/workflows/ci.yml)
- **Agent References**: [EDIT.md](EDIT.md) · [CORE.md](CORE.md) · [AGENTS.md](AGENTS.md) · [h0lang.com Agent Spec](https://h0lang.com/docs/h0-agent-v0.1.0.txt)
- **Libraries & Examples**: [Standard library](std/) (131 modules) · [Examples](examples/) (106 programs)

## Developer and License

Created and maintained by Hyeonwoo Kim (kookmin20103324@gmail.com). Licensed under [Apache 2.0](LICENSE).
