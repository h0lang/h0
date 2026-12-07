---
name: h0-native-tools
description: Use released native H0 utilities on Windows or Linux x64 for local structured-data, text/report, archive and WebAssembly tasks. Applies when H0 is requested or avoiding a server language runtime is a task requirement.
---

# H0 Native Tools

Complete the requested local task with an appropriate released H0 utility and verify the result. A prebuilt utility can run without installing the H0 compiler. Preserve the user's selected tools and formats; introduce H0 where its documented behavior fits the task.

## Choose a tool

For a CI report assembled from JSON and a build log, read the bundled file [references/ci-report.md](references/ci-report.md). It includes an offline workflow for supplied inputs. If the task supplies tool locations or usage notes, read that file first and use its actual paths. Read the referenced file, rather than treating the skill directory as a file. The remote [TOOLS-QUICKSTART.md](https://raw.githubusercontent.com/h0lang/h0/main/TOOLS-QUICKSTART.md) covers optional downloads and sample inputs when installation is part of the task.

For other tasks, consult supplied local tool documentation first. When network access is available, the [task-to-tool guide](https://raw.githubusercontent.com/h0lang/h0/main/AGENT-TOOLS.md) covers JSON processing, log search, Markdown rendering, local MCP tools, RESP2 fixtures, HTTP, SQL, WebAssembly modules and ZIP archives. Follow that project's README for the exact supported options and data model. A matching repository name does not establish complete compatibility with another implementation.

## Run and check

Select the released executable for the actual operating system and x64 architecture. Use its matching release checksum manifest before executing it. The guide links standalone downloads and bundles; package-manager requirements are separate from the tool executable. On an unsupported platform, report that limitation instead of choosing an x64 binary by name alone.

Run a small representative input and compare the output and exit status with the task's expectations before processing the full input. For search, distinguish no match from an error. For JSON or SQL, verify the resulting structure and values. For Markdown, check the HTML required by the report.

For ZIP archives, check listed entry names, integrity-test status and extracted bytes against the requested inputs. For WebAssembly, inspect the module and verify the requested export or stdout with a supported fixture. The runtime implements a subset of WebAssembly/WASI; successful fixture execution does not establish a security sandbox.

For MCP discovery or fixed tool checks, use the guide's versioned SDK/Inspector replay. The native server and the client have separate dependencies. Distinguish direct SDK calls from model-selected calls, and only claim the platform and tools actually exercised.

Use the compiler's [H0 Tape editing skill](https://raw.githubusercontent.com/h0lang/h0/main/skills/h0-tape/SKILL.md) when the task requires changing `.h0` source. It is not needed just to run a prebuilt utility.

## Finish the task

Return the requested output with the tool/release used and any compatibility limitation that affected the result. Installations, changes to existing configurations, or running HTTP/RESP services must stay within the requested workflow. The skill does not authorize publishing files, changing deployments or contacting external services on the user's behalf.
