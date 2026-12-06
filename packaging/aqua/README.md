# Pin the standalone H0 tools with aqua

This project configuration pins five H0 executables for Linux x64 and Windows x64. `aqua.yaml` selects the releases, `registry.yaml` maps them to platform-specific assets, and `aqua-checksums.json` pins their SHA-256 digests. The policy covers the five H0 packages in this local registry.

Install [aqua](https://aquaproj.github.io/docs/install/) and run the commands from `packaging/aqua` in a checkout of this repository. The commands were verified with aqua 2.66.1. Review `aqua-policy.yaml` before allowing it for the current project.

## Linux x64

```sh
export AQUA_POLICY_CONFIG="$(pwd)/aqua-policy.yaml${AQUA_POLICY_CONFIG:+:$AQUA_POLICY_CONFIG}"
aqua policy allow ./aqua-policy.yaml
aqua install --all
printf '%s\n' '{"jobs":[{"name":"build","exit_code":0},{"name":"tests","exit_code":1}]}' |
  aqua exec -- h0-jq -r '.jobs[] | select(.exit_code != 0) | .name'
```

## Windows x64 PowerShell

```powershell
$h0Policy = (Resolve-Path .\aqua-policy.yaml).Path
$env:AQUA_POLICY_CONFIG = (@($h0Policy, $env:AQUA_POLICY_CONFIG) | Where-Object { $_ }) -join [IO.Path]::PathSeparator
aqua policy allow .\aqua-policy.yaml
aqua install --all
'{"jobs":[{"name":"build","exit_code":0},{"name":"tests","exit_code":1}]}' |
    aqua exec -- h0-jq -r '.jobs[] | select(.exit_code != 0) | .name'
```

The example prints `tests`. If an existing project already configures aqua, review and integrate the registry, package pins, policy, and lock entries into its configuration. Run `aqua update-checksum` when changing a version and review the checksum diff before deploying the updated configuration.

[Try the remaining tools and build a CI report](../../TOOLS-QUICKSTART.md).

The configuration pins h0-grep 0.2.3, h0-jq 0.2.5, h0-mcp 0.1.11, h0-md 0.1.3 and h0-redis 0.2.0. Run `aqua exec -- h0-grep --version` to confirm the search executable reports `h0-grep 0.2.3`.

The MCP 0.1.11 pin includes five tools, including canonical Base64-to-UTF-8 decoding. The Markdown 0.1.3 pin accepts exactly 64 MiB from stdin while rejecting larger input; package managers remain separate dependencies.

The jq 0.2.5 pin includes last decoded duplicate-key lookup and length/integer-formatting fixes. Other tool pins, registry and policy are unchanged.
