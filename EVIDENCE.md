# H0 agent edit measurements and preview

For the later [preview with atomic group edits and cached section indexes](packages/agent-edits/README.md), use the archives under `packages/agent-edits/`. The original measurements and packages below are unchanged.

This branch preserves the data for the [H0 edit study](AGENT-LOOP.md), recorded with the compiler source at `49267002037d76e5a2dc03f5b013c4b8222bbd3b`. The source that built the compilers is unchanged from `3eab31f`. [Build digests](measurements/build.json) identify the exact binaries, scripts and outputs. The two released seed binaries under `bootstrap/seed/` are unchanged.

- [Measured data](measurements/README.md) includes packet counts, generated expressions, complete drafts, CSV results and runtime measurements including the WSL2 pipe slowdown.
- [Reproduction scripts](bench/) use actual compiler and MCP processes. The language model and decoder are external to this branch. Replay of the existing predictions requires no model.
- [Windows ZIP](packages/h0-agent-x64.zip) and [Linux tar.gz](packages/h0-agent-x64.tar.gz) contain the same preview source, documentation and prebuilt x64 binaries. Check the [archive hashes](packages/SHA256SUMS). Both archives contain the original local build notes. These files are previews, with no release tag.
- [Python compatibility patch](compat/python/agent-loop.patch) carries the 21 changed files for the independent legacy tree at `37e3b4344436fb3c87fd920a1ffa7631c8df10c5`. It was applied to a clean base and matched the file contents of `ba4ded217ae20562428cb0f610458d2fa081c512`. That historical base is separate from the native repository. The compatibility patch is only for holders of that tree.

To apply the Python port to a separate copy of that base, run `git -c core.autocrlf=false apply --check PATH_TO_PATCH` first. When it succeeds, run `git -c core.autocrlf=false apply PATH_TO_PATCH`.

For the native source checkout use `./h0 self-host` or `.\h0.cmd self-host` first. With Python 3.11+, MCP SDK 2.3.0 and tiktoken 0.12.0, the following replays the saved proposals and reconstructs the patches without executing the generated programs.

```sh
python -B bench/agent_replay.py --native-root . --traffic measurements/mcp.json --decoded measurements/decode.json --output replay
```

Only use the optional `--run-local` with trusted inputs. Some saved model expressions give incorrect arithmetic results. The [authored CSV program](examples/agent-traffic.h0) is the reference application.
