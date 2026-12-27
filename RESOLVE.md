# Rebuild from the exact source selected by H0

Resolve imports on a host that has the standard library. Save that input
alongside the compiler hash, chosen target and output hash. Replay it on
either x64 host without looking up a library again. The executable is never
run by either command.

Build the compiler from source first, or use a preview that includes these
commands. Each output path must be new.

```sh
./h0 resolve examples/markdown.h0 --target linux -o build/md-linux.h0
./h0 replay build/md-linux.h0 --target linux -o build/md-replayed
./h0 build examples/markdown.h0 --target linux -o build/md-normal
cmp build/md-replayed build/md-normal
```

```powershell
.\h0.cmd resolve examples\agent-usage.h0 --target win -o build\usage-win.h0
.\h0.cmd replay build\usage-win.h0 --target win -o build\usage-replayed.exe
.\h0.cmd build examples\agent-usage.h0 --target win -o build\usage-normal.exe
(Get-FileHash build\usage-normal.exe).Hash -eq (Get-FileHash build\usage-replayed.exe).Hash
```

Choose `win`, `linux` or `rv64` explicitly when moving between hosts. Both
commands default to the current host. The resolved source can differ per
target. Keep the same target for replay. H0 does not embed the target or
a signature in the source.

* The wrapper prepares comment-declared modules and any explicit
  `--with file.h0` arguments in the same order as a normal build.
  The compiler then selects the actual standard modules and platform
  declarations, including transitive dependencies. The standard header
  accepts digits, lowercase letters, uppercase `S` (scalar helpers) and
  uppercase `M` (MCP stdio tools). Other uppercase
  letters and punctuation that accidentally mapped to modules in older
  compilers now produce E105.
* `resolve` exports the prepared input. Resolution alone does not type
  check a program. `replay` invokes the compiler on those bytes without
  rescanning comments for module paths or adding implicitly selected
  code. A second `--with` step would duplicate definitions.
* Keep resolved files private if the program or any included module is
  private. They contain source code, including functions that may be
  unreachable. Verifying bytes against a trusted digest establishes
  identity. Review the program before running it.

## Native interface

| Target | Resolve from stdin | Compile resolved bytes | Result |
| --- | ---: | ---: | --- |
| Windows x64 | 68 | 71 | Console PE |
| Linux x64 | 69 | 72 | ELF |
| RV64 | 70 | 73 | Raw code |

The direct native interface takes the user's source or a [manifest
bundle](GRAPH.md) on stdin. It skips all wrapper preparation. Resolution
returns the original bytes when no imports or generated file declarations
are needed. Its input limit is 512 KiB. Import resolution uses a 1 MiB
workspace even for short programs with many dependencies. Replay accepts
up to 1 MiB to include the selected modules. Existing limits on expanded
instructions, sections, machine code and data still apply. Nonzero exit
status means discard the output.

Modes 68–70 are also available in the optional text worker (mode 63).
Use trusted UTF-8 libraries. The worker rejects the binary compilation
modes. On a machine with only a matching Linux compiler, a standalone
rebuild can use `./h0-linux-x64 72 < md-linux.h0 > md` with a fresh
destination. The raw pipe does not set file permissions.
