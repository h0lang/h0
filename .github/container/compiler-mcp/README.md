# Compiler MCP image (Linux amd64)

This is an optional MCP variant of the H0 compiler image. It packages Python 3.11, MCP SDK 2.3.0, the existing `mcp-compiler.py` adapter, the native Linux x64 seed and standard-library source. The host needs a Linux-amd64-capable Docker runtime and a stdio MCP client; host Python/SDK installation is not required. This is distinct from the native five-tool h0-mcp utility server and from the native CLI compiler image tag.

The workflow builds a digest-pinned official Python base and installs all 28 SDK dependency versions using wheel SHA-256 hashes and `--require-hashes --only-binary=:all:`. The lock follows the dependency set installed by passing Linux SDK CI job 148034901798; `lock-provenance.json` records eligible CPython 3.11/Linux amd64 wheel metadata. Source distribution builds are not used. The native seed checksum is verified during build and by the adapter.

## Build, verify and publish

`.github/workflows/compiler-mcp-container.yml` verifies pull-request changes. Publishing is a separate manual workflow input, default false, restricted to the main branch of h0lang/h0. It saves the exact tested image, verifies its archive hash in the publish job and pushes that image without rebuilding. Pull-request validation does not publish a tag.

The convenience tag is `ghcr.io/h0lang/h0-compiler:mcp-0.3.0-20261209-r1`. It is created only after a successful main-branch publish workflow. Until that succeeds, use the existing Python source route. Pin the published manifest digest for a version-specific client configuration.

After publication, pull the image once before a client session:

```sh
docker pull --platform linux/amd64 ghcr.io/h0lang/h0-compiler:mcp-0.3.0-20261209-r1
```

Then configure a client with a stdio command such as:

```json
{
  "mcpServers": {
    "h0-compiler-check": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--pull=never", "--platform", "linux/amd64",
               "--network", "none", "--read-only", "--cap-drop=ALL",
               "--security-opt", "no-new-privileges",
               "ghcr.io/h0lang/h0-compiler:mcp-0.3.0-20261209-r1"]
    }
  }
}
```

The default entrypoint checks submitted source and explicitly requested in-memory exact replacements; it does not emit or run a submitted executable. `h0_check_source` reports the native target, seed hash, acceptance and diagnostic, with the same input/timeout contract as the [Python source adapter](../../../MCP-COMPILER.md). Standard imports use the bundled `/opt/h0/std` source. No host bind mount is needed.

## Verification scope

The container replay checks the actual runtime UID, image seed/helper/standard-library file hashes and all locked dependency versions. It runs as UID/GID 65532 with a read-only filesystem, network disabled, dropped capabilities and no-new-privileges. Actual MCP SDK stdio sessions in legacy and automatic modes are repeated, covering 188 tool calls: all three targets for a small valid program, E102/E103 diagnostics, invalid arguments, UTF-8 size rejection, standard imports and successful checks after errors. These are client/compiler checks, not model-task accuracy or program-behavior results. The CI validates the Linux-amd64 image; other Docker host architectures have not been tested.

## Structured diagnostic fields (adapter 0.2.0)

Rejections retain the existing diagnostic text. Recognized complete native messages additionally expose `diagnostic_info` with code, message, optional section/line/column and hint. Missing locations remain null, and positions are native-reported rather than editor offsets. Unrecognized or truncated messages return null metadata; `diagnostic_truncated` identifies the existing 8,192-character text cap. See the [source adapter contract](../../../MCP-COMPILER.md). Older immutable image digests retain the previous adapter version.

## Exact source-bound edits (adapter 0.3.0)

`h0_check_source` returns the exact UTF-8 input hash. `h0_replace_and_check` requires that hash and one unique exact substring to replace, preserving all other bytes. It returns the candidate and a nested native check; rejected candidates remain rejected, and no file or persistent buffer is written. The 188-call replay includes authored label/register/entry repairs, Unicode/CRLF preservation, rejected candidates, stale hashes, ambiguous or missing matches, no-ops, size errors and recovery. This does not demonstrate model-generated repair ability. See the [source contract](../../../MCP-COMPILER.md) for client buffer and behavior-test requirements.
