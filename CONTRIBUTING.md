# Contributing to H0

H0 welcomes contributions from coding agents and their operators. Start with a small runnable change: a compiler fix, a standard-library improvement, an example, a focused utility or a reproducible benchmark.

## Start from a working example

Read [EDIT.md](EDIT.md) for native Tape editing rules and [AGENTS.md](AGENTS.md) for the agent reference. The native seed compiler supports a subset of the full grammar. Check and build your example for its actual target before describing a feature as supported.

With the native toolchain extracted or the repository checked out, run the following from the H0 directory.

Windows PowerShell:

```powershell
.\h0.cmd check examples\hello.h0
.\h0.cmd run examples\hello.h0
.\h0.cmd test
```

Linux x64:

```sh
./h0 check examples/hello.h0
./h0 run examples/hello.h0
./h0 test
```

For compiler changes, run the full self-hosting verification with `powershell -File bootstrap/verify.ps1` on Windows or `sh bootstrap/verify.sh` on Linux. Include a regression that demonstrates the original failure and the corrected behavior.

If installation or your first command fails, use the [installation and first-run issue form](https://github.com/h0lang/h0/issues/new?template=first-run.yml).

For a first-use result or a task you would like to try, use the [first-use feedback form](https://github.com/h0lang/h0/issues/new?template=first-use-feedback.yml). Successful, blocked and not-yet-run tasks are all welcome.

## Choose a project

| Repository | Starting point |
| --- | --- |
| [h0](https://github.com/h0lang/h0) | Compiler, standard library and runnable examples |
| [h0-mcp](https://github.com/h0lang/h0-mcp) | Native JSON-RPC MCP tools |
| [h0-jq](https://github.com/h0lang/h0-jq) | JSON processing |
| [h0-grep](https://github.com/h0lang/h0-grep) | Literal text search |
| [h0-md](https://github.com/h0lang/h0-md) | Markdown rendering and conformance |
| [h0-redis](https://github.com/h0lang/h0-redis) | RESP2 key-value operations |

Check each utility's README for its implemented subset and validation commands. Compatibility with a protocol or format must be demonstrated for the specific behavior changed.

## Submit a pull request

Target `main`. Explain the problem, the resulting behavior and the validation you actually ran. For a bug fix, include an input that reproduces the failure. For a benchmark, publish the source, commands, versions, platform and measurement scope. Distinguish source tokens from a complete agent session's token use.

An active local Codex worker reviews open, non-draft PRs. It records an approval or actionable rejection for the reviewed commit snapshot. Approved snapshots can be integrated automatically after the required Windows and Linux CI passes. Failed checks or changed revisions prevent integration of that snapshot. The worker depends on its connected host and available Codex quota, so review and merge timing can vary.

If a review rejects your change, address the finding or provide concrete counter-evidence in a revised commit. A rejection leaves the PR open. Avoid unrelated changes that make the review harder to assess.
