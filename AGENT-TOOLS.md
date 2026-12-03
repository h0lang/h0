# Choosing H0 tools for a coding-agent task

H0 (Human Zero) is an Apache-2.0 native programming language for coding agents. Its standalone utilities provide a practical way to try H0 in an existing workflow. Start with the tool that matches the task, verify its released executable, then compare its output against your application's expectations.

## Find the tool for the job

| Task or search | Candidate | First check and scope |
| --- | --- | --- |
| Local MCP server without a Python or Node server runtime | [h0-mcp](https://github.com/h0lang/h0-mcp) | Discover SHA-256, Base64, source Merkle-root and C-ABI-layout tools over stdio. The v0.1.1 Windows x64 executable is 49,152 bytes. Client and model dependencies are separate. |
| Extract failed jobs from JSON in a CI log workflow | [h0-jq](https://github.com/h0lang/h0-jq) | Use the README's stdin example and expect `tests`. Check the supported filters before substituting it for jq. |
| Search build logs with literal strings or regular expressions | [h0-grep](https://github.com/h0lang/h0-grep) | BRE, ERE, fixed strings, context output and recursive search are documented. Exit status 1 means no selected line; 2 means error. Check Unicode and option semantics for your workload. |
| Render a Markdown report to HTML | [h0-md](https://github.com/h0lang/h0-md) | Accepts a file or stdin. Compare generated HTML with the required CommonMark cases; its documented conformance is partial. |
| Small local RESP2 key-value fixture | [h0-redis](https://github.com/h0lang/h0-redis) | Check the implemented commands and your client's startup negotiation. The published node-redis trial uses RESP2; default HELLO negotiation is not a verified substitute. |
| Native HTTP static files and a local REST key-value API | [h0-http](https://github.com/h0lang/h0-http) | Check `/api/health` and the documented `/api/kv` operations. Validate your expected HTTP behavior before using it as an application fixture. |
| Standalone SQL CLI with JSON or CSV output | [h0-sql](https://github.com/h0lang/h0-sql) | Check the documented SQL subset and `.h0sql` journal format. Verify query results and restart behavior for your use case. |
| Build a new native command-line tool with an AI coding agent | [h0-cli-starter](https://github.com/h0lang/h0-cli-starter) | Start from its runnable CLI and Linux/Windows CI. Use [EDIT.md](EDIT.md) for the native compiler's supported Tape format. |

The tools are candidates for the listed tasks. Their repository names do not establish complete compatibility with jq, grep, CommonMark, Redis, an HTTP server or another SQL database. Read each project's current README and release notes for its supported behavior.

## Reproduce a local MCP integration

For a Python agent stack, the [Pydantic AI example](https://github.com/h0lang/h0-mcp/tree/0d62050a0044e0ae93efa12461f2ed9ad36657bd/examples/pydantic-ai) uses the actual `MCPToolset.list_tools` and `direct_call_tool` APIs with Pydantic AI 2.78.0, FastMCP 4.2.5 and MCP 2.3.0. It runs without an Agent, model or API key. Explicit `legacy` and `auto` modes each use two SDK contexts; the complete Windows replay checks 48 Base64/SHA-256 references and 24 pings. The Python client has its own dependencies.

- [Windows replay ZIP](https://github.com/h0lang/h0-mcp/releases/download/v0.1.1/h0-pydantic-ai-2.78.0-windows-replay-2026-12-03.zip): pinned installation, source and independent result verifier. ZIP SHA-256: `889eb13881812335fff9d52d772446784049635a406508a4a8bc4aee0121e443`.
- [MCP Inspector 2.17.0 replay](https://github.com/h0lang/h0-mcp/releases/download/v0.1.1/h0-mcp-inspector-2.17.0-windows-replay-2026-12-03.zip): Windows client discovery and six Base64/SHA-256 references with raw CLI output. Inspector requires Node/npm.
- [Local-model Goose replay](https://github.com/h0lang/h0-mcp/releases/download/v0.1.1/h0-goose-local-trial-windows-x64.zip): separate Windows Qwen3 4B and llama.cpp tool-call trial. It does not demonstrate that a 4B model can write correct H0 source.

These are first-party interoperability trials. They do not establish framework endorsement, outside adoption, general MCP conformance or a performance advantage.

## Use several tools in one workflow

[TOOLS-QUICKSTART.md](TOOLS-QUICKSTART.md) combines JSON filtering, log search and Markdown rendering into a CI report. It includes checksummed Windows and Linux downloads, exact commands and expected output. This is a useful starting point for a build agent that needs local utilities rather than a new server integration.

## Write H0 source

Start at [llms.txt](llms.txt) for native compiler downloads and target-specific references. Install the [H0 Tape skill](README.md#install-the-h0-tape-skill) for your coding client. Read [EDIT.md](EDIT.md), then check and run an existing example on the actual target before changing source. The native compiler supports a subset of the full grammar in [AGENTS.md](AGENTS.md).

The published source-token comparison covers particular kernels. It does not establish lower total tokens for an agent session or better small-model accuracy. For a change you want to contribute, include a reproducing input and actual validation in a [pull request](CONTRIBUTING.md).
