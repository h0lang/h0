# Native compiler checking over MCP

The [project interface](PROJECT.md) (0.8.0) adds a host-supplied manifest,
indexed search, transitive impact, atomic edits across files, multiple
targets and undo. Use `--project` instead of `--document`. For a
[standard-library project server](PROJECT.md#start-without-a-server-sdk),
add `--no-sdk` for MCP stdio or `--jsonl` for plain JSON Lines.
Only one transport can be active in a process.
New project packets bind the compiler's target-specific resolved sources.
Use [the separate local command](PROJECT-BUILD.md) for builds and offline replay.
The MCP bridge never exposes compilation or execution.

Adapter 0.3.0 exposes `h0_check_source` and `h0_replace_and_check` over local stdio using MCP Python SDK 2.3.0. It calls an explicitly configured host-native H0 seed in source-check mode. It does not build or run submitted programs, write source/output files, create directories or download/install tools.

The default SDK adapter requires Python 3.11+ and `requirements-mcp-compiler.txt`. It is separate from the native five-tool [h0-mcp utility server](https://github.com/h0lang/h0-mcp) and from native compiler archives. Use an existing dependency environment and a checksum-verified native toolchain.

## Local document mode in this source build

The optional 0.4.0 document interface uses the rebuilt compiler in `build/`. Use the matching hash of that binary. The released seed supports the original stateless interface. A checkout can build the new binaries with `./h0 self-host` or `.\h0.cmd self-host`. Keep `h0_patch.py` alongside the adapter for patch replies.

```sh
python -B mcp-compiler.py --compiler "$PWD/build/h0-linux-x64" \
  --toolchain-root "$PWD" --document "$PWD/examples/agent-budget.h0" \
  --document-target linux --worker
```

On Windows set the compiler path to `build\h0-windows-x64.exe` and choose `--document-target windows`. The optional worker reuses one check-only child for either interface. The first request launches the child. The adapter checks the configured executable hash for each exchange. The child accepts no build, execute or project-file modes. Requests are serialized. An incomplete response or a timeout is a tool error, with no automatic retry.

Configure one adapter process per client and startup path. The adapter reads at most 432 KiB of UTF-8 document data, leaving room in the native frame for a 64 KiB body, an 8,191-byte selector and control fields. It keeps the original bytes and a draft in memory. It does not follow subsequent file edits. A host must compare the base hash before applying any change.

| Tool | Arguments | Behavior |
|---|---|---|
| `h0_index` | Optional `offset` | Up to 32 rows with ordinals, byte offsets and names |
| `h0_focus` | `selector` such as `"capacity"` or `"2"` | Exact section, up to 24 direct edges, glyphs, diagnostic and a short reference |
| `h0_propose` | `ref`, one-line `body`, optional `reply` | Check the whole candidate against the configured target. On success return a receipt, `patch` or `source` and invalidate older references. |
| `h0_snapshot` | Optional `patch_only` | Recheck and return the whole draft or cumulative edits against the startup bytes |

An ordinary rejection sets `accepted` to false and leaves the draft and reference intact. A stale or absent reference requires another focus request. Only the newest 32 references remain live. A private function uses its bare label. A successful proposal with `reply=patch` returns `edits` against the **immediately preceding draft**. A successful snapshot with `patch_only=true` returns `edits` against the **original startup document**. Each range is zero-based, UTF-8, end-exclusive and measured before any edit in that reply. Apply the ranges in reverse order or stream forward through the unmodified base. Verify both hashes. The [standalone helper](h0_patch.py) accepts either kind of structured reply. See [the walkthrough](AGENT-EDITS.md).

## Edit a group atomically

Add `--batch-edits` to the document command to opt into document interface 0.5.0. This enables two more tools and permits changes to complete sections, including declarations. Leave the option off to keep the original four document tools and body-only editing. Both configurations share a native section index across pages of the same draft.

For example, move the queue limit into `capacity` in [agent-budget.h0](examples/agent-budget.h0). Changing either function alone would leave an argument-count mismatch. Send these arguments to `h0_focus_many`.

```json
{"selectors":["admit","capacity"]}
```

Use its single `ref` with `h0_propose_many`. The keys must match the selected names or ordinals. The values include the headers. JSON `\t` stands for one literal TAB.

```json
{
  "ref": "<copy group ref>",
  "sections": {
    "admit": "4admit :capacity\tabcd",
    "capacity": "4capacity e{a > b && c != 0 ? (a-b)/c : 0} {e < d ? e : d}"
  },
  "reply": "patch"
}
```

Save the structured reply and follow [the patch workflow](AGENT-EDITS.md#exchange-only-the-edits). The resulting program accepts four inputs as before. The example returns exit code 14 for `8192 1024 512 100`, or 12 with a queue limit of 12.

- Use 1 to 32 distinct sections by unique name or zero-based decimal ordinal without leading zeros. An ordinal and its name select the same section. The selected lines and replacements each have a combined 64 KiB ceiling. The resulting draft must fit 432 KiB.
- The compiler supplies the spans. Each selection and replacement must occupy one line. A group can change signatures. It must preserve indexed names, order, boundaries and every unselected byte. Replacing a section with two sections is rejected even if the result compiles.
- The adapter checks the entire candidate once for the configured target, then compares the new section index to the requested ranges. Only then does it replace the draft and invalidate all single and group references. Validation errors and compiler rejections leave the prior draft and references available. Group and single references cannot be interchanged.
- A group returns the selected source with one shared reference. For call relationships, glyphs or diagnostics on the original function, use `h0_focus`. Accepted group replies support the same `receipt`, `patch` and `source` choices as a single edit. One physical line can contain multiple sections, so the number of patch ranges can be smaller than the group size.

## Configure a stateless client

Pass the seed executable itself and the existing toolchain root containing `std/`, using absolute host paths:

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

On Windows x64 use the matching Python executable and `h0-windows-x64.exe`. Its released seed SHA-256 is `815eb030864ded4e0b992aae9a566197f09cf50e181d16f77f38ab71f92696e2`. These are seed-file hashes, not archive hashes. `--compiler-sha256` is optional; a supplied mismatch stops startup. Each check also verifies that the configured compiler file has not changed.

## Stateless tool contract

Supply a `source` string and optional `target`: `windows`, `linux` or `rv64` (default: host). The native seed supports a subset of full Tape. The existing toolchain root is the native process's working directory. The input limit is 65,536 UTF-8 bytes. The bridge does not process the CLI's `# std/scalar.h0` module-loading comments: include module bodies in a direct input string, as explained in [the scalar library guide](SCALAR-LIBRARY.md).

```json
{"source":"0 :missing\n","target":"linux"}
```

Source rejection completes the check with `valid: false`, `native_exit: 2` and the native diagnostic text. Accepted source returns `valid: true`, `native_exit: 0` and an empty diagnostic. Every result retains the configured compiler hash, target and `check_only: true`. Adapter 0.3.0 also returns `source_sha256`, the SHA-256 of the exact UTF-8 input, including its TABs and line endings. Invalid arguments, unexpected process exits, timeouts and a rejection without diagnostic text are tool errors. Checks are serialized. Native subprocesses time out after 10 seconds by default; `--timeout-seconds` can select a value above zero and at most 60.

## Structured diagnostics in 0.2.0

The existing result fields and raw diagnostic text are retained. Two additional fields describe the text:

- `diagnostic_info`: an object when a complete recognized native message can be parsed; otherwise null.
- `diagnostic_truncated`: true when rejected-source diagnostic text exceeded the existing 8,192-character limit. In that case metadata is null and the returned text is its first 8,192 characters.

For the missing-label example above, the metadata object contains:

```json
{
  "code": "E103",
  "message": "unknown call label",
  "section": 1,
  "line": 1,
  "column": 3,
  "hint": "call as :name<TAB>args or append std/*.h0; run 'h0 index' to list labels"
}
```

`diagnostic_truncated` is false for that example. The metadata's code, message, optional section/line/column and hint are extracted from native text. The parser recognizes the current single-sentence format; unrecognized formats keep their raw text with null metadata. Valid source also has null metadata and a false truncation flag.

Missing positions stay null. An empty input currently produces E101 without a location, while an invalid function header can report a line/column without a section. No position is inferred from the submitted source. Coordinates remain native-reported: they are not converted to UTF-16 editor offsets, byte offsets, original-file locations or patch ranges. The bridge does not infer a repair or interpret a hint as a command.

Compiler acceptance does not establish intended behavior. Use independent [scalar fixtures](SCALAR-CHECK.md) or actual target tests after editing. Structured diagnostics do not establish improved model-task accuracy.

## Exact replacement and check (0.3.0)

`h0_replace_and_check` accepts the complete current `source`, its `expected_source_sha256`, a nonempty `old` substring, a `new` substring and optional `target`. Obtain the digest from `h0_check_source`; it binds the edit to those exact input bytes. A supplied source with a different digest is rejected before the compiler runs. This stateless tool cannot detect a newer buffer in another application: the client must compare the returned base hash to its current buffer before using the result.

For example, check `0 .42\n`, then request:

```json
{"source":"0 .42\n","expected_source_sha256":"1fde6fa895d83643e302187455182dd79286fc698c434476f404022ab3e2cd50","old":".42","new":".0"}
```

`old` must occur exactly once, including overlapping matches. Empty, absent or ambiguous matches, a no-op, malformed UTF-8 and oversized inputs/results are tool errors. Both the original and candidate are limited to 65,536 UTF-8 bytes; match and replacement strings have the same bound. Empty `new` is allowed. No Unicode normalization, newline conversion, TAB substitution, fuzzy matching or location-based patching occurs. Bytes outside the caller-selected replacement remain unchanged. The tool does not decide what to replace or prevent a caller from explicitly changing a TAB.

The result contains `source` (the complete candidate), `base_source_sha256`, `source_sha256` and nested `check` with the same native result contract as `h0_check_source`. The candidate hash equals `check.source_sha256`. The candidate is returned even when `check.valid` is false, so a rejected edit remains visible and must not be described as a successful repair. A tool error returns no candidate result. This is an in-memory operation: it writes no file or server buffer, builds no executable and executes no submitted program.

The client must preserve its current source until it deliberately accepts the returned candidate, require `check.valid` for compiler acceptance and run independent behavior tests for task correctness. These tools do not enforce an agent's final-answer policy. A [prior local feedback experiment](https://hae.so/project-h0/mcp-repair-feedback-20261209.md) failed all three guided tasks in both feedback conditions; this new edit operation has not been evaluated for model-task improvement.

## Verification

Run `python -B .github/scripts/test_mcp_compiler_core.py`. The 33 focused tests combine real native frontend checks with mocked timeout/protocol/truncation failures. Native cases cover all three targets, E101/E102/E103, missing locations, multi-section input, Unicode comments and a non-BMP character before an error. Other cases preserve unknown or malformed messages, check the exact 8,192-character boundary and reject partial metadata after truncation. Exact-edit cases cover all three formerly failing task shapes with authored replacements, TAB/CRLF/Unicode preservation, stale hashes, overlapping matches, no-ops, deletion, UTF-8 limits, rejected candidates and timeout recovery. Authored replacements are not model repair evidence.

With SDK 2.3.0 installed, run `python -B .github/scripts/test_mcp_compiler_sdk.py`. One replay launches actual stdio sessions in explicit legacy and automatic modes and performs 94 tool calls in total, including error recovery. It checks output schema fields, nullable coordinates, native code/location/hint values and successful checks after errors. CI repeats this script twice on each Windows/Linux host under Python 3.11. Reports use unique default names in an existing output directory. An explicit `H0_MCP_SDK_REPORT` must name a new file; existing files are preserved. No model or API key is used.

## Optional Docker route

The [compiler MCP image workflow and configuration](.github/container/compiler-mcp/README.md) bundle this adapter and the native seed for Linux amd64. Adapter 0.3.0 uses a new image tag; older immutable digests keep their previous adapter version. PR CI builds and tests the image. Publishing requires a successful main-branch workflow with its explicit publish input. The image replay performs four SDK sessions and 188 tool calls with networking disabled and a read-only filesystem. See the container guide for publication status and runtime flags.
