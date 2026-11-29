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
- **Full Verification Suite** (fixed-point bootstrap + all 99 examples checked across Win/Linux/RV64 + live native runtime & agent protocol checks):
  - Windows: `.\h0.cmd verify`
  - Linux: `./h0 verify`

## H0-Native Architectures (Pure H0)

Because H0 combines flat 1-line-per-section Tape, millisecond zero-dependency compilation, and extreme source compactness, it natively enables patterns impractical in conventional languages:

- **Section-CAS / Merkle-Tape** ([std/merkle-tape.h0](std/merkle-tape.h0) · [examples/merkle-tape.h0](examples/merkle-tape.h0)): Content-addressed SHA-256 Merkle graph over every H0 section (`root` + per-section hash & byte span) for millisecond semantic diffing, incremental verification, and tiny OTA section deltas.
- **Self-Carrying Executable Binaries** ([std/self-carrier.h0](std/self-carrier.h0) · [examples/self-carrier.h0](examples/self-carrier.h0)): Native PE/ELF binaries that embed their own ~125-byte H0 Tape source, expose live SHA-256 self-attestation (`--h0-hash`, `--h0-info`), and emit valid source (`--h0-source`) that directly recompiles into an identical working executable.
- **Proof-Carrying Atomic Section Patcher** ([std/proof-patch.h0](std/proof-patch.h0) · [examples/proof-patch.h0](examples/proof-patch.h0)): Optimistic concurrency control (OCC) patch engine verifying cryptographic pre-root + target section SHA-256 before splicing edits, rejecting stale multi-agent conflicts atomically (exit 3) and emitting post-image Merkle roots.

## Toolchain and Documentation

- **Bootstrap & CI**: [bootstrap/modules.txt](bootstrap/modules.txt) · [bootstrap/rebuild.ps1](bootstrap/rebuild.ps1) · [bootstrap/rebuild.sh](bootstrap/rebuild.sh) · [.github/workflows/ci.yml](.github/workflows/ci.yml)
- **Agent References**: [EDIT.md](EDIT.md) · [CORE.md](CORE.md) · [AGENTS.md](AGENTS.md)
- **Libraries & Examples**: [Standard library](std/) (125 modules) · [Examples](examples/) (99 programs)

## Developer and License

Created and maintained by Hyeonwoo Kim (kookmin20103324@gmail.com). Licensed under [Apache 2.0](LICENSE).
