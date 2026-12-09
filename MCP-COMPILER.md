# Native compiler checking over MCP

`mcp-compiler.py` exposes `h0_check_source` over local stdio using MCP Python SDK 2.3.0. It calls an explicitly configured host-native H0 seed in source-check mode, returning source acceptance or the compiler's diagnostic. It does not build or run the submitted program, write source/output files or download/install tools.

This optional Python adapter requires Python 3.11+ and the SDK listed in `requirements-mcp-compiler.txt`. It is separate from the native five-tool [h0-mcp utility server](https://github.com/h0lang/h0-mcp), and from older native compiler archives. Use an existing environment containing those dependencies and a checksum-verified native toolchain.

## Configure a client

Pass the seed executable itself and the existing toolchain root containing `std/`. Use absolute host paths. For example, an MCP client's stdio configuration can contain:

```json
{
  "mcpServers": {
    "h0-compiler-check": {
      "command": "/absolute/path/to/python",
      "args": ["-B", "/absolute/path/to/mcp-compiler.py",
               "--compiler", "/absolute/path/to/h0/bootstrap/seed/h0-linux-x64",
               "--toolchain-root", "/absolute/path/to/h0",
               "--compiler-sha256", "569a72b7a4f0b21627e65046e581712e4b5a2cd2e6a4436dec6679be99d64cae"]
    }
  }
}
```

On Windows x64 use the matching Python executable and `h0-windows-x64.exe`. The current released seed hash is `815eb030864ded4e0b992aae9a566197f09cf50e181d16f77f38ab71f92696e2`; the Linux x64 seed hash is shown above. These are seed-file hashes, not native archive hashes. `--compiler-sha256` is optional; when supplied, a mismatch stops startup. Before each check, the bridge compares the compiler file hash with its configured hash.

## Tool contract

Call `h0_check_source` with a `source` string and optional `target`: `windows`, `linux` or `rv64` (default: host). The native seed supports a subset of full Tape. Standard-library imports are read relative to the configured toolchain root. Input is limited to 65,536 UTF-8 bytes.

```json
{"source":"0 :missing\n","target":"linux"}
```

Source rejection is a completed check, returned with `valid: false`, `native_exit: 2` and the actual diagnostic (for this example, E103). Valid source returns `valid: true`, `native_exit: 0` and an empty diagnostic. Results also identify the target, configured compiler SHA-256 and `check_only: true`. Diagnostic text is capped at 8,192 characters. Invalid arguments, native process failures and rejection responses without a diagnostic are tool errors. Each native subprocess has a timeout: 10 seconds by default, configurable with `--timeout-seconds` up to 60. Checks are serialized.

Compiler acceptance does not establish intended behavior. Use independent [scalar fixtures](SCALAR-CHECK.md) or the project's actual target tests after editing.

## Verification

The 15 focused core tests use real native checks for all three targets, standard imports, Unicode comments and E102/E103 rejection. They also exercise input limits, checksum configuration, timeout/failure handling and recovery. Run `python -B .github/scripts/test_mcp_compiler_core.py`.

The SDK replay launches actual stdio subprocesses in explicit legacy and automatic modes. It checks the tool schema, valid/invalid source, argument errors and successful checks after errors. With SDK 2.3.0 on Windows/Python 3.13, both 2025-11-25 and 2026-07-28 protocols completed 30 tool calls in total. Two consecutive replays in the same checkout completed 60 tool calls with distinct default report files. Native core tests passed on Windows and Linux under WSL. The normal Windows/Linux CI jobs additionally install the optional SDK under Python 3.11 and run `python -B .github/scripts/test_mcp_compiler_sdk.py` twice before integration, checking repeatability. Default SDK report names are unique per replay. An explicitly configured `H0_MCP_SDK_REPORT` must name a new file; existing files are preserved. These are client/protocol/compiler checks without a model or API key; no agent-task accuracy improvement is established.

## Optional Docker build route

The [compiler MCP image workflow and configuration](.github/container/compiler-mcp/README.md) package this same adapter and its native seed for Linux amd64. The host then needs Docker rather than a separate Python/SDK environment. Pull-request CI builds and exercises the image; publishing is a separate successful main-branch workflow with an explicit publish input. See that guide for publication status, the runtime flags and verification scope.
