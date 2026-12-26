# Measurement files

Read [AGENT-LOOP.md](../AGENT-LOOP.md) for the analysis, starting commands and reproducibility instructions. All times are local wall-clock observations. The Windows and Linux runs used the same physical PC, with Linux inside WSL2.

| File | What it contains |
|---|---|
| [build.json](build.json) | Base revision, local revisions, sizes, file digests, and the compiler self-edit outputs. |
| [mcp.json](mcp.json) | Actual MCP SDK responses measured with two encoders. Five rounds per program and interface, one 20-pair warm session per compiler mode, and a compiler-source edit. |
| [accepted](accepted/) | Four edited programs, a patch against `../build/stage1.h0` and its full reconstruction. Originals are in `../examples/`. |
| [windows-runtime.json](windows-runtime.json), [linux-runtime.json](linux-runtime.json) | Main 11-round results, including alternative stdin delivery methods. Name chains have one extra entry. The two memory workloads scan a 64 KiB buffer 2,048 times. |
| [linux-stream.json](linux-stream.json) | Separate child CPU and context-switch measurements on the same stream binaries. |
| [windows-first-run.json](windows-first-run.json), [linux-first-run.json](linux-first-run.json) | Earlier measurements before adding input-method comparisons and the Python name index. The main runtime files are the basis for the final speed table. |
| [native-compatibility.json](native-compatibility.json) | 108 existing programs, modes 0/1/2 for Windows PE, Linux ELF and raw RV64. Each tuple records status, stdout length, stdout digest and stderr digest. Unmodified sources were supplied directly to the compiler, without extra CLI overlays. |
| [python-compatibility.json](python-compatibility.json) | Linked IR digests for 25 existing examples in the separate Python workspace. |
| [decode.json](decode.json), [usage.json](usage.json) | All 28 local completions, prompts, arithmetic agreement counts, and re-tokenized model input and output. Twenty-one completions from the first three configurations were the same as in the initial three-way run. |
| [replay.json](replay.json), [replay](replay/) | The actual four MCP sessions that applied the 28 recorded model completions to one seven-column program per variant. Includes cumulative patches, unedited stubs, generated drafts and CSV outputs. The authored source is [agent-traffic.h0](../examples/agent-traffic.h0). Use the authored program for arithmetic. Model-generated versions contain known semantic errors. |
| [grammar](grammar/) | Actual GBNF files used locally. The helper and brief variants share the same grammar. |

The optional `bench/agent_replay.py` uses the same packages as `agent_roundtrip.py`. It reconstructs each final draft without running it by default. `--run-local` is only for trusted local input, as it executes the program on the host. The generator never installed generated edits into source originals. No model or third-party runtime is shipped. Measurements use the compiler under `build/`, with the preserved seed as the native timing baseline. The repository snapshot containing the optional Python workspace changes is separate. Running only the native benchmark requires no additional packages beyond Python's standard library.
