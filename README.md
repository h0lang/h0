# Project H0

H0 (Human Zero) is a self-hosted native programming language for AI agents. Tape uses positional registers and compact Hangul instructions. H0 aims to reduce the total tokens an agent spends reading, writing, testing, and repairing code.

## Quickstart

Clone the repository and run these commands from its root. The bundled native compiler has **zero external dependencies** (no LLVM, C compiler, or Python required).

**Windows x64**

```bat
.\h0.cmd run examples\calendar.h0 -- 2026
.\h0.cmd build examples\hello.h0 -o hello.exe
```

**Linux x64**

```sh
./h0 run examples/calendar.h0 -- 2026
./h0 build examples/hello.h0 -o hello
```

Direct compiler pipe invocation is also supported (`bootstrap\seed\h0-windows-x64.exe 0 < examples\calendar.h0 > calendar.exe`).

## Self-Hosting & One-Click Verification

- **4-Stage Fixed-Point Self-Hosting** (`seed → bridge → stage1 → stage2 → stage3 == stage4` SHA-256 bit-for-bit proof for both Windows PE and Linux ELF):
  - Windows: `.\h0.cmd self-host` (or `powershell -ExecutionPolicy Bypass -File .\bootstrap\rebuild.ps1 -FixedPoint`)
  - Linux: `./h0 self-host` (or `sh bootstrap/rebuild.sh --fixed-point`)
- **Full Verification Suite** (fixed-point bootstrap + all 105 examples checked across Win/Linux/RV64 + live native runtime, cross-platform Windows & Linux C ABI FFI, unit test suite, x64 optimization, corpus generation & agent protocol checks):
  - Windows: `.\h0.cmd verify`
  - Linux: `./h0 verify`
- **Unit Testing & Auto-Bundled Multi-Module CLI**:
  - Windows: `.\h0.cmd test` · `.\h0.cmd check examples\lox.h0` · `.\h0.cmd run examples\ffi-cabi.h0`
  - Linux: `./h0 test` · `./h0 check examples/lox.h0` · `./h0 run examples/ffi-linux.h0`

## H0-Native Architectures & Next-Gen Capabilities (Pure H0)

Because H0 combines flat 1-line-per-section Tape, millisecond zero-dependency compilation, and extreme source compactness, it natively enables patterns impractical in conventional languages:

- **Section-CAS / Merkle-Tape** ([std/merkle-tape.h0](std/merkle-tape.h0) · [examples/merkle-tape.h0](examples/merkle-tape.h0)): Content-addressed SHA-256 Merkle graph over every H0 section (`root` + per-section hash & byte span) for millisecond semantic diffing, incremental verification, and tiny OTA section deltas.
- **Self-Carrying Executable Binaries** ([std/self-carrier.h0](std/self-carrier.h0) · [examples/self-carrier.h0](examples/self-carrier.h0)): Native PE/ELF binaries that embed their own ~125-byte H0 Tape source, expose live SHA-256 self-attestation (`--h0-hash`, `--h0-info`), and emit valid source (`--h0-source`) that directly recompiles into an identical working executable.
- **Proof-Carrying Atomic Section Patcher** ([std/proof-patch.h0](std/proof-patch.h0) · [examples/proof-patch.h0](examples/proof-patch.h0)): Optimistic concurrency control (OCC) patch engine verifying cryptographic pre-root + target section SHA-256 before splicing edits, rejecting stale multi-agent conflicts atomically (exit 3) and emitting post-image Merkle roots.
- **Cross-Platform Native C ABI FFI + IEEE-754 Float64 + Bidirectional Callbacks** ([std/ffi-win.h0](std/ffi-win.h0) · [std/ffi-linux.h0](std/ffi-linux.h0) · [std/c-abi.h0](std/c-abi.h0) · [examples/ffi-cabi.h0](examples/ffi-cabi.h0) · [examples/ffi-linux.h0](examples/ffi-linux.h0) · [examples/ffi-struct.h0](examples/ffi-struct.h0)): Load Windows DLLs (`LoadLibraryA`/`GetProcAddress`) and Linux shared objects (`dlopen`/`dlsym`/`dlclose` via native dynamic ELF64 `PT_INTERP`/`PT_DYNAMIC`), invoke integer/pointer & `double` (`XMM0..XMM5`) C functions (`strlen`, `abs`, `pow`, `sqrt`, `getpid`/`GetCurrentProcessId`), pass native H0 callbacks (`\@fn`) into C (`qsort → H0 callback → memcmp`), and marshal C struct layouts across Windows/Linux/RV64 with zero external compilers or linkers.
- **Pure-H0 Unit Testing & Auto-Bundled CLI** ([std/test.h0](std/test.h0) · [examples/test-suite.h0](examples/test-suite.h0)): Zero-dependency assertion harness (`:t_init`, `:t_eq`, `:t_true`, `:t_bytes`, `:t_done`) integrated with `h0 test`, plus automatic `# Append` / `# Bundle` and `--with` module resolution in `h0` / `h0.cmd` so multi-module apps (`lox.h0`, `sql-subset.h0`, `git-repository.h0`, `markdown.h0`) run in one command.
- **LLM Cold-Start Acceleration & Self-Distilling SFT/LoRA Corpus** ([std/corpus-gen.h0](std/corpus-gen.h0) · [examples/corpus-gen.h0](examples/corpus-gen.h0)): Actionable fix hints built into native compiler diagnostics (`E101..E136`), one-shot error coaching (`h0 coach <file.h0>`), and a pure-H0 native JSONL dataset generator (`h0 corpus`) that distills H0's own `std/` and `examples/` into SHA-256-hashed training pairs with zero Python dependencies.
- **Native x64 Backend Optimizations** ([examples/opt-bench.h0](examples/opt-bench.h0)): 1-cycle `LEA` strength reduction for `*3`/`*5`/`*9`, zero-latency `xor eax, eax` for `*0`/`&0`, 3-byte `inc`/`dec rax` for `+1`/`-1`, and 3-byte macro-fused `test rax, rax` for zero comparisons — shaving 1,244 bytes off the self-hosted compiler ELF while preserving exact 4-stage fixed-point convergence.

## Toolchain and Documentation

- **Bootstrap & CI**: [bootstrap/modules.txt](bootstrap/modules.txt) · [bootstrap/rebuild.ps1](bootstrap/rebuild.ps1) · [bootstrap/rebuild.sh](bootstrap/rebuild.sh) · [.github/workflows/ci.yml](.github/workflows/ci.yml)
- **Agent References**: [EDIT.md](EDIT.md) · [CORE.md](CORE.md) · [AGENTS.md](AGENTS.md)
- **Libraries & Examples**: [Standard library](std/) (130 modules) · [Examples](examples/) (105 programs)

## Developer and License

Created and maintained by Hyeonwoo Kim (kookmin20103324@gmail.com). Licensed under [Apache 2.0](LICENSE).
