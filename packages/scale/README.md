# H0 agent tools for Windows and Linux x64

[한국어 시작 가이드](START.ko.md) · [Source](https://github.com/h0lang/h0/tree/5eb6b335eb1d2038987c60c78264d80a9b5245f1) · [SHA256SUMS](SHA256SUMS) · [Build record](VERSION.json)

This preview comes from the pinned source commit above. This branch holds
distribution files alongside an older working tree. Use the source inside
the package or the pinned commit for development. The existing versioned
releases are unchanged.

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| [Windows ZIP](h0-agent-scale-x64.zip) | 2,640,424 | `6de24adb234a521fc3d7efa0c08a234b17fef8bf397afa86fe887d957e7da99a` |
| [Linux tar.gz](h0-agent-scale-x64.tar.gz) | 2,454,176 | `b46b463e0d6406aa65f3e54f3b0b2f4b812ce48cff45bf1f92604080dc5e8297` |

Compare the file digest with the expected value before unpacking. Use
`Get-FileHash -Algorithm SHA256 .\h0-agent-scale-x64.zip` in PowerShell or
`sha256sum h0-agent-scale-x64.tar.gz` in a Linux shell. Both archives
contain the same 646 files. The tar archive preserves executable modes.
Extract to a fresh directory and change to the `h0` folder inside it.

The Windows CLI works with code pages 65001 and 949 and handles Korean
characters, spaces and brackets in installation paths. When a build fails, an existing output stays intact.
Check the exit status before running the result. See the
[Windows CLI measurement](https://github.com/h0lang/h0/blob/5eb6b335eb1d2038987c60c78264d80a9b5245f1/bench/README.md#windows-command-startup).

## Try it

```powershell
Get-Content -LiteralPath .\demo\query.jsonl | .\bin\windows\agent-query.exe
Get-Content -LiteralPath .\demo\batch-tools.jsonl | .\bin\windows\batch-tools.exe
```

```sh
./bin/linux/agent-query < demo/query.jsonl
./bin/linux/batch-tools < demo/batch-tools.jsonl
```

For MCP over stdio give the client an absolute executable path and no
arguments. Each host has 14 native programs, including six servers with
34 tools. Browse the generated catalogs for [data](catalog/data-tools.json),
[budgets](catalog/budget-tools.json), [mapped inputs](catalog/batch-tools.json)
and [14 model-written formulas](catalog/generated-tools.json). Compiled
programs do not require a Python installation. Read the source and use
only trusted tools.

Run a scripted three-call project edit with Python 3.11+ and no additional
packages. Use `python3` if needed. Omit `--run` to skip executing the two
queue programs after the builds are verified.

```sh
python -S -B examples/agent-plan/demo.py --out build/queue-demo --run
```

Expect `8,4` for the original and `6,6` after reserving retry slots. A
fresh directory holds both source trees, four executables, two receipts
and the checked edit packet. See the [measured project workflow](https://github.com/h0lang/h0/blob/5eb6b335eb1d2038987c60c78264d80a9b5245f1/AGENT-SCALE.md)
and [native call comparison](https://github.com/h0lang/h0/blob/5eb6b335eb1d2038987c60c78264d80a9b5245f1/TOOL-BATCH.md).

## Rebuild the archives

Obtain a separate Git checkout at `5eb6b335eb1d2038987c60c78264d80a9b5245f1` and build the
compilers from its seeds with `./h0 self-host` or `.\h0.cmd self-host`. The checkout's `build/` directory must contain
the assembled `stage1.h0` and both target compilers matching
[VERSION.json](VERSION.json). The [builder](assemble.py) uses Python's
standard library, Git and one matching native host compiler. Keep it
beside `START.ko.md` and `demo/` and choose a new directory for output.

```sh
python -S -B assemble.py --checkout PATH_TO_PINNED_CHECKOUT --output NEW_FOLDER
```

The builder reads source through Git, checks compiler fixed points, compares
ordinary and resolved builds of all 28 programs and matches measured
server modules, the batch server, the Windows launcher and compiler
digests. It checks each entry, mode and payload in both archives.
Rebuilding with Python 3.13.14
on Windows and 3.14.10 on Linux under WSL2 produced the same ZIP and
tar.gz bytes. Compression versions may change archive-level hashes.
The included `h0/SHA256SUMS` covers the individual files.

Both archives were extracted into fresh directories. Both hosts reproduced
the 28 programs from resolved source and ran their 14 local examples,
including discovery and tool calls on all six servers. The compiler
also rebuilt all four libraries through the command-line interface.
