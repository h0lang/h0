# Try the standalone H0 tools

In this example, `h0-jq` extracts a failed job from a CI summary, `h0-grep` finds its error line, and `h0-md` renders a short report as HTML. The inputs are sample data. Run the commands in a fresh working directory on Linux x64 or Windows x64.

The [live CI incident demo](https://hae.so/project-h0/ci-demo/) shows each step on three sample failures. Follow the [demo source and Linux setup](examples/ci-report-demo/) to reproduce the browser demo with the same pinned executables.

## Get all nine current tools together

The **r11 portable snapshot (2026-12-06)** packages grep 0.2.3, jq 0.2.5, MCP 0.1.11, Markdown 0.1.3, Redis 0.2.0, HTTP 0.1.0, SQL 0.1.0, WebAssembly 0.1.0 and ZIP 0.1.0. Download the archive for your platform and compare its SHA-256 with the [published checksum file](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-bundle-r11-SHA256SUMS.txt) before extracting it:

| Platform | Download | SHA-256 |
| --- | --- | --- |
| Windows x64 | [r11 ZIP](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-windows-x64-2026-12-06-r11.zip) | `bda7416cad3f6adefabdc9b698082453dea9f5b47caf40d9045a3ec645efa329` |
| Linux x64 | [r11 tar.gz](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-linux-x64-2026-12-06-r11.tar.gz) | `3bdfb310cc8344bc9263e3bb6681805effb03e35401570d2480b72a52b0c9217` |

Extract r11 into a fresh directory and run the executables under `bin`. The archive includes `README.txt`, `manifest.json`, per-file checksums and nine tagged tool licenses. No administrator installation or PATH change is needed. The native H0 compiler and any client SDK are separate downloads.

The r11 archive uses `bin` at its root. The historical r10 walkthrough below uses `h0-tools/bin` and its own pinned versions; keep its paths and archives together when reproducing that walkthrough.

[Validation report](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-r11-verification.json): all 18 native payloads match their original tool-release digests, and two archive builds produced identical bytes. The extracted Windows archive passed 237 upstream suite assertions, five additional CLI checks and 35 MCP tool-call outcomes through PHP SDK 0.10.0, plus two five-tool discovery checks. Linux archive integrity and payload identity were checked; it was not executed locally on Windows. These selected checks do not establish full compatibility or performance.

## Choose the version you need

The walkthrough below reproduces the **r10 snapshot**. Its portable archives, Debian package and container keep the versions shown in the right-hand column. The project-owned Scoop and Homebrew commands in [Optional package managers](#optional-package-managers) install the individual releases in the middle column, as checked on 2026-12-06.

| Tool | Individual release checked on 2026-12-06 | Pinned r10 snapshot |
| --- | --- | --- |
| h0-grep | [v0.2.3](https://github.com/h0lang/h0-grep/releases/tag/v0.2.3) | v0.2.2 |
| h0-jq | [v0.2.5](https://github.com/h0lang/h0-jq/releases/tag/v0.2.5) | v0.2.4 |
| h0-md | [v0.1.3](https://github.com/h0lang/h0-md/releases/tag/v0.1.3) | v0.1.2 |
| h0-mcp | [v0.1.11](https://github.com/h0lang/h0-mcp/releases/tag/v0.1.11) | v0.1.5 |
| h0-redis | [v0.2.0](https://github.com/h0lang/h0-redis/releases/tag/v0.2.0) | v0.2.0 |

For direct executable downloads, open the individual release and verify its `SHA256SUMS.txt` before running it. Each project README documents its implemented behavior and limits. The [dated nine-tool download table](https://github.com/h0lang/h0/releases/tag/v0.1.1) also lists the HTTP, SQL, WebAssembly and ZIP utilities; those four are separate from the five-tool r10 bundle and the package-manager commands below.

When following the CI report walkthrough with package-manager commands on PATH, use `h0-jq`, `h0-grep` and `h0-md` in place of the paths under `h0-tools/bin`. Its sample inputs and expected HTML are shown below. The native compiler/source archive is a separate download.

## Reproduce the r10 bundle walkthrough

The r10 bundle includes prebuilt executables for all five tools, h0-grep v0.2.2, h0-jq v0.2.4, h0-md v0.1.2, h0-mcp v0.1.5 and h0-redis v0.2.0. Get a [Linux x64 archive](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-linux-x64-2026-12-04-r10.tar.gz) or a [Windows x64 archive](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-windows-x64-2026-12-04-r10.zip). The commands below check the archive against the [published SHA-256 digests](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-bundle-r10-SHA256SUMS.txt) before extraction.

The bundled h0-jq executable reports `h0-jq 0.2.4`. Use the manifest and published SHA-256 digests to identify each executable.

## Linux x64

```sh
base=https://github.com/h0lang/h0/releases/download/v0.1.1
archive=h0-tools-linux-x64-2026-12-04-r10.tar.gz
curl -fL "$base/$archive" -o "$archive" &&
  curl -fL "$base/h0-tools-bundle-r10-SHA256SUMS.txt" -o h0-tools-bundle-r10-SHA256SUMS.txt &&
  sha256sum --check --ignore-missing h0-tools-bundle-r10-SHA256SUMS.txt &&
  tar -xzf "$archive"
```

```sh
printf '%s\n' 'INFO build passed' 'ERROR tests failed' > ci.log
failed_job=$(printf '%s\n' '{"jobs":[{"name":"build","exit_code":0},{"name":"tests","exit_code":1}]}' |
  ./h0-tools/bin/h0-jq -r '.jobs[] | select(.exit_code != 0) | .name')
error_line=$(./h0-tools/bin/h0-grep -Fn ERROR ci.log)
printf '# CI report\n\nFailed job: `%s`\n\nLog: `%s`\n' "$failed_job" "$error_line" > ci-report.md
./h0-tools/bin/h0-md ci-report.md
```

## Windows x64 PowerShell

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $base = 'https://github.com/h0lang/h0/releases/download/v0.1.1'
    $archive = 'h0-tools-windows-x64-2026-12-04-r10.zip'
    curl.exe -fL "$base/$archive" -o $archive
    if ($LASTEXITCODE -ne 0) { throw 'Archive download failed' }
    curl.exe -fL "$base/h0-tools-bundle-r10-SHA256SUMS.txt" -o h0-tools-bundle-r10-SHA256SUMS.txt
    if ($LASTEXITCODE -ne 0) { throw 'Checksum download failed' }
    $records = @(Get-Content -LiteralPath .\h0-tools-bundle-r10-SHA256SUMS.txt | Where-Object { ($_ -split '\s+')[-1] -ceq $archive })
    if ($records.Count -ne 1) { throw 'Expected exactly one archive checksum record' }
    $record = $records[0]
    $expected = ($record -split '\s+')[0]
    if ($expected -ne (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash) { throw 'Archive checksum mismatch' }
    Expand-Archive -LiteralPath $archive -DestinationPath .
}
```

```powershell
'INFO build passed', 'ERROR tests failed' | Set-Content -Encoding ascii ci.log
$failedJob = '{"jobs":[{"name":"build","exit_code":0},{"name":"tests","exit_code":1}]}' |
    .\h0-tools\bin\h0-jq.exe -r '.jobs[] | select(.exit_code != 0) | .name'
$errorLine = .\h0-tools\bin\h0-grep.exe -Fn ERROR .\ci.log
@('# CI report', '', ('Failed job: `{0}`' -f $failedJob), '', ('Log: `{0}`' -f $errorLine)) |
    Set-Content -Encoding ascii ci-report.md
.\h0-tools\bin\h0-md.exe .\ci-report.md
```

The example prints the same HTML on both systems. To save it, append `> ci-report.html` on Linux or `| Set-Content -Encoding utf8 ci-report.html` in PowerShell.

```html
<h1>CI report</h1>
<p>Failed job: <code>tests</code></p>
<p>Log: <code>2:ERROR tests failed</code></p>
```

## Container and Debian packages

The r10 image contains h0-grep 0.2.2, h0-jq 0.2.4, h0-md 0.1.2, h0-mcp 0.1.5 and h0-redis 0.2.0. Docker itself is a separate prerequisite. Pin the published digest to use the verified image:

```sh
docker run --rm --network none ghcr.io/h0lang/h0-tools@sha256:febeb51cbeb68e598a0333789c1026276af5b2cb65868e048daef362be6d47f0 h0-jq --version
```

This prints `h0-jq 0.2.4`. The image runs as UID/GID 65532. [Image payload and publication verification](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-oci-r10-verification.json) records the five versions and hashes. An [offline Docker image archive](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-docker-linux-amd64-2026-12-04-r10.tar.gz) is available with [SHA-256 digests](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-docker-r10-SHA256SUMS.txt).

For Debian and Ubuntu amd64, download the [r10 Debian package](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-linux-amd64-2026-12-04-r10.deb) and compare its SHA-256 with the [published checksum](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-deb-r10-SHA256SUMS.txt) before installing the local file with `sudo apt install ./h0-tools-linux-amd64-2026-12-04-r10.deb`. The package version is `0.1.1+20261204.10`; this is the bundle version, and the individual tool versions above remain distinct. [Installed-package verification](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-tools-r10-verification.json) covers Debian and Ubuntu as well as both portable bundles.

## Optional package managers

If you already use Homebrew on Linux x86_64 or Scoop on Windows x64, the project-owned [Homebrew tap](https://github.com/h0lang/homebrew-h0) and [Scoop bucket](https://github.com/h0lang/scoop-h0) install the five individual releases listed in the version table above. Their versions are maintained separately from the pinned r10 bundle. Each package pins its official release executable by SHA-256. Homebrew and Scoop are separate prerequisites; these are third-party package repositories maintained by Project H0.

### Homebrew on Linux x86_64

```sh
brew install h0lang/h0/h0-jq h0lang/h0/h0-grep h0lang/h0/h0-md \
  h0lang/h0/h0-mcp h0lang/h0/h0-redis
```

### Scoop on Windows x64

For a first installation from this bucket:

```powershell
scoop bucket add h0 https://github.com/h0lang/scoop-h0
scoop install h0/h0-jq h0/h0-grep h0/h0-md h0/h0-mcp h0/h0-redis
```

These routes place `h0-jq`, `h0-grep`, `h0-md`, `h0-mcp` and `h0-redis` on PATH. In the example above, use these command names instead of the archive paths under `h0-tools/bin`. The Homebrew formulas support Linux x86_64; the Scoop manifests provide Windows x64 executables. See each package repository for versions, checks and update instructions.

## Try the bundled local servers

The two instructions below describe the pinned **r10** snapshot. For the r11 archive, use the executables under `bin` instead: `./bin/h0-mcp` and `./bin/h0-redis` on Linux, or `.\bin\h0-mcp.exe` and `.\bin\h0-redis.exe` on Windows. Use an absolute executable path when configuring an MCP client. The r11 MCP server also includes Base64 decoding; the r10 server described below has four tools.

- **h0-mcp** runs over local stdio. Use the absolute path to the executable in `h0-tools/bin` when you [connect an MCP client](https://github.com/h0lang/h0-mcp#connect-an-mcp-client). The server exposes SHA-256, Base64, H0 source Merkle roots, and C ABI layout.
- **h0-redis** starts a loopback RESP2 server and prints its assigned port when you run `./h0-tools/bin/h0-redis` on Linux or `.\h0-tools\bin\h0-redis.exe` on Windows. Send `PING` to `127.0.0.1` on that port with a RESP2 client. The server replies `PONG`. Stop it with Ctrl+C. [Supported commands](https://github.com/h0lang/h0-redis#supported-resp2-commands)

## Pin tool versions in a project

[Install all five tools with mise](packaging/mise/) on Linux x64 or Windows x64. The configuration pins each released binary by version and SHA-256.

The [aqua configuration](packaging/aqua/) pins all five tools and verifies release checksums on Linux and Windows x64.
