# Install the H0 command-line tools with mise

Use [mise](https://mise.jdx.dev/installing-mise.html) 2026.12.1 or later on Linux x64 or Windows x64. This configuration installs five released H0 tools from GitHub and pins each download by version and SHA-256.

In a fresh directory, save [mise.toml](https://raw.githubusercontent.com/h0lang/h0/main/packaging/mise/mise.toml) as `mise.toml`. Review the file, then run these commands on Linux or Windows.

```sh
mise trust mise.toml
mise install
mise exec -- h0-grep --version
```

Use `mise exec --` before an H0 command to run it with this project's tools. To add the tools to an existing mise project, copy the tool tables into its existing configuration.

| Command | Version | Project |
| --- | --- | --- |
| `h0-grep` | 0.2.3 | [Text search](https://github.com/h0lang/h0-grep) |
| `h0-jq` | 0.2.5 | [JSON queries](https://github.com/h0lang/h0-jq) |
| `h0-mcp` | 0.1.11 | [Local stdio MCP server](https://github.com/h0lang/h0-mcp) |
| `h0-md` | 0.1.3 | [Markdown rendering](https://github.com/h0lang/h0-md) |
| `h0-redis` | 0.2.0 | [Local RESP2 server](https://github.com/h0lang/h0-redis) |

When updating a pin, update its version, asset URLs, and both SHA-256 values together. The values in this file match the checksum manifests from the respective releases.

The pinned h0-jq 0.2.5 release reports `h0-jq 0.2.5`. It rejects trailing JSON in `--argjson` values and malformed JSON in `--slurpfile` inputs; see the [release notes](https://github.com/h0lang/h0-jq/releases/tag/v0.2.5).

The h0-grep 0.2.3 pin includes the whole-word empty-match and leading literal closing-bracket fixes. `mise exec -- h0-grep --version` prints `h0-grep 0.2.3`.

The MCP 0.1.11 pin includes five tools, including canonical Base64-to-UTF-8 decoding. The Markdown 0.1.3 pin accepts exactly 64 MiB from stdin while rejecting larger input; package managers remain separate dependencies.

The jq 0.2.5 pin includes last decoded duplicate-key lookup and length/integer-formatting fixes. Other tool pins, registry and policy are unchanged.
