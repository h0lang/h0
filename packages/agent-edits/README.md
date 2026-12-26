# H0 with atomic document edits

These two previews contain the same 507 files, including `h0/START.ko.md`, prebuilt Windows and Linux x64 compilers, the optional document adapter, [the group editing guide](https://github.com/h0lang/h0/blob/5e05628630ab04f26907b0308373c3ea70ed8071/MCP-COMPILER.md#edit-a-group-atomically), measurements and inputs for replay. The native compiler runs independently of Python. The optional stdio server uses Python 3.11+ and MCP SDK 2.3.0.

- Download the [Windows ZIP](h0-agent-batch-x64.zip) or the [Linux tar.gz](h0-agent-batch-x64.tar.gz). Use the tarball on Linux for executable permissions. These are build previews without release tags.
- Verify the [archive hashes](SHA256SUMS) and the extracted files in `h0/SHA256SUMS`. Both archives include the [source revision](https://github.com/h0lang/h0/tree/5e05628630ab04f26907b0308373c3ea70ed8071) without CI metadata, editor integrations or distribution recipes. Unmodified replay inputs in `capture/` come from [the original measurements](https://github.com/h0lang/h0/tree/23aef370c72cce3b3015cd1382906cf7eb45ff07/measurements).
- The [Korean analysis](https://github.com/h0lang/h0/blob/5e05628630ab04f26907b0308373c3ea70ed8071/AGENT-LOOP.md) and [benchmark records](https://github.com/h0lang/h0/blob/5e05628630ab04f26907b0308373c3ea70ed8071/bench/README.md#compare-individual-and-grouped-edits) separate packet counts, latency and output accuracy.

## Rebuild the previews

From this evidence branch, use a checkout with both revisions available. The following commands assume Linux x64 and Python 3.11+. Use a fresh output path.

```sh
git worktree add --detach ../h0-batch-source 5e05628630ab04f26907b0308373c3ea70ed8071
(cd ../h0-batch-source && ./h0 self-host)
python3 -B packages/agent-edits/assemble.py --checkout ../h0-batch-source --output ../h0-agent-preview
(cd ../h0-agent-preview/h0 && sha256sum -c SHA256SUMS)
```

The builder reads source files from the pinned Git tree, checks both executables and the bundled compiler against the prior build, verifies the benchmark tool digests and compares every archived entry with its original. Compression tool versions can affect the archive digests. Use the inner manifests to compare payloads across systems.
