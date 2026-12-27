# Build a manifest for several targets and verify it offline

Use Python 3.11+ and the native compiler rebuilt from source or included in
a matching preview. Run these commands from the toolchain root. The
standalone host uses the Python standard library. No MCP server is required.

## Check a project

```sh
python -B h0_project.py --check --project examples/agent-plan/project.txt --project-target windows --project-target linux
```

Read the JSON result and the exit status. A successful check includes the
number of root sections, calls and resolved sections per target and input
hashes. Graph counts include imported sections. A target rejection returns
status 2 with the compiler's text. No output directory is created.

The manifest orders the editable files, one project-relative path per line.
Choose `--project-root DIR` to resolve those paths outside your working
directory. The [ten application manifests](examples/projects) include
explicit dependencies in build order. Use `bootstrap/modules.txt` for the
H0 compiler itself. See the [project path and size limits](PROJECT.md#scope).

## Save checked products

Use a new output directory with an existing parent.

```sh
python -B h0_project.py --build --project examples/agent-plan/project.txt --project-target windows --project-target linux --out build/queue
python -B h0_project.py --verify build/queue
```

On Linux run `./build/queue/program 1000 200 100 12` after reviewing the
program. On Windows run `.\build\queue\program.exe 1000 200 100 12`.
The example prints `8,4`.

To apply the [agent's checked edits](PROJECT.md#work-an-example) in the
same operation, give the exact packet file, compiler and target order
used by its server. Pass `--packet -` to read UTF-8 bytes from stdin.

```sh
python -B h0_project.py --build --packet change.json --project examples/agent-plan/project.txt --project-target windows --project-target linux --out build/revised
```

The edited example prints `6,6`. You can use `--check --packet change.json`
to validate the edit without writing files. For source restoration alone,
omit `--build` and use a new `--out` directory. That mode retains the
original packet-on-stdin interface.

Both commands use the host compiler in the `build` directory next to
`h0_project.py` by default. Override it with `--compiler PATH`, select the
trusted standard library with `--toolchain-root DIR` and optionally pin
the compiler using `--compiler-sha256 HASH`. If unspecified, the target is
the current host. Repeat `--project-target` for windows, linux and rv64
as appropriate. RV64 is raw code. Programs depending on x64 host APIs
cannot generally be built for RV64.

| Output | Contents |
| --- | --- |
| `source/` | All selected project files and a new `project.txt` |
| `windows.h0`, `linux.h0`, `rv64.h0` | [Resolved inputs](RESOLVE.md) for the requested targets |
| `program.exe`, `program`, `program.rv64` | Corresponding binaries |
| `h0-build.json` | Producer compiler hash, project and bundle digests, target sizes and hashes |

Each requested target must compile both normally and from the exact resolved
source. The binaries must agree byte for byte before the output directory
is created. The host writes the receipt last after reading back the other
files. An I/O failure can leave an incomplete directory. Keep the source
and included library code private if they contain sensitive data.

## Verify on another machine

Copy the entire output directory. Use the same H0 compiler revision for
the verifying host. A Windows compiler can reproduce the Linux output
and vice versa. No original project tree, Python packages or standard
library files from H0 are needed. The verifier runs only the configured
compiler. It never executes the products or reads a command from a receipt.

```sh
python -B h0_project.py --verify build/queue --receipt-sha256 "$SAVED_RECEIPT_HASH"
```

Use the `receipt_sha256` returned at build time, obtained separately from
a trusted source. The verifier checks the project file fingerprint, native
bundle and artifact hashes and compares every regenerated binary against
the stored one. It uses the included resolved sources for reproduction.
It cannot establish which library the original host used without a trusted
receipt. A successful verification reports `verified: true`. The
`same_compiler` field compares host compiler bytes and can be false when
the producer and verifier run on different systems.

## Compatibility and limits

`h0-project/2` binds each resolved source to its target through
`resolved_sha256`. A change in a standard function can invalidate the packet
even if its call graph is unchanged. Earlier `h0-project/1` packets do not
contain those digests. Restore them with the matching original compiler,
then check and build the new tree with the current compiler.

The agent server keeps its edits in memory and cannot invoke build or
replay modes. The separate local host performs these operations. Work in
a stable, trusted toolchain directory and review inputs before compiling.
Digest checks establish reproducibility against their inputs. They do not
authenticate authors or demonstrate program correctness.
