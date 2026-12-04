# Prepared H0 native-tools Dagger fixture

This candidate has not been installed or executed. It is a model-free Python SDK test for a public, digest-pinned Linux amd64 H0 tools image supplied by the reviewer. There is no default image tag or assumed r8 digest.

The fixed public CI JSON has one failed job, `tests`. One actual image command selects failed job names using `h0-jq`; Python independently computes the expected result. A second image command renders the resulting Markdown using `h0-md`. The proposed exact HTML is checked against the static fixture. Both successful commands must have empty stderr. A separate invalid jq filter must surface as a nonzero `dagger.ExecError`, with the original command and error outputs recorded. An unexpected successful invalid filter fails the trial. The script uses explicit checks that remain active under optimized Python.

The required image must provide `h0-jq` and `h0-md` on PATH and permit writing `/fixture`. The source assumes the documented H0 command syntax; these assumptions remain unverified through Dagger until the actual run. Only static fixture strings are added through `with_new_file`; no host directory, credentials, Docker socket or whole checkout is mounted into the H0 tool container. Dagger itself still requires host access to its container runtime.

## Dependencies and startup

The exact top-level client package is `dagger-io==0.21.12`, observed on official PyPI. The CLI archive is the matching official v0.21.12 Linux amd64 release, SHA256 `1c8a2949b461c488506e5e668d6e3a0ff3b90ad588fb151f9a8fe77845bc9d7f`. The source pin is `6ccf00943c1b4f065dea791b6d6ee956573fdabe`. Transitive Python dependencies are not a complete hash lock; the disposable workflow saves the actual resolved packages. Python 3.10 or newer is required by the package.

Python, SDK dependencies, CLI, Dagger engine and container runtime are separate from the H0 native executables and image. First connection may pull the engine image and tool image over the network and create engine storage. The official Docker driver starts a privileged engine container; the fixture's H0 commands do not request privileged nesting or insecure capabilities. An engine container/cache can outlive the SDK connection. Prefer the disposable GitHub runner rather than altering an existing local runtime. No local execution or engine cleanup has been attempted in this preparation.

Official source confirms `DO_NOT_TRACK=1` makes Dagger's anonymous analytics tracker a no-op. `OTEL_SDK_DISABLED=true` disables Python SDK OpenTelemetry setup. These flags do not constitute an observed zero-network guarantee or disable all internal engine tracing. The script rejects inherited Cloud/session/provider credentials and exporter endpoints. The workflow clears its trial environment and does not sign in to Dagger Cloud. Cloud setup is optional in the official CI quickstart.

The SDK's `_EXPERIMENTAL_DAGGER_CLI_BIN` override points at the verified matching CLI rather than allowing an unrecorded automatic CLI download. That variable is confirmed in the pinned provisioning source but is explicitly experimental. The script creates an empty temporary Dagger workdir and keeps workspace-module loading disabled. It uses API request timeout 120 seconds, connection timeout 30 seconds and an outer requested trial timeout 600 seconds; context cleanup can add time. The CI job has a 20-minute hard limit. No service stop or broad process cleanup is included.

## Proposed execution

Copy the candidate `examples/dagger-native-tools` directory and `.github/workflows/dagger-native-tools.yml` to a disposable reviewer-owned GitHub branch. Review the exact code first, then dispatch the workflow with a verified `ghcr.io/h0lang/...@sha256:<64 lowercase hex>` image. The workflow is manual-only, read-only to repository contents, and persists no checkout credentials. It uploads only bounded trial outputs and dependency/version records, with seven-day retention. It does not publish images or a repository change.

For an already prepared isolated Linux environment, the final invocation is:

```sh
export DO_NOT_TRACK=1 OTEL_SDK_DISABLED=true
export _EXPERIMENTAL_DAGGER_CLI_BIN="$PWD/bin/dagger"
export H0_TOOLS_IMAGE='ghcr.io/h0lang/REVIEWED_IMAGE@sha256:REVIEWED_DIGEST'
.venv/bin/python -B examples/dagger-native-tools/trial.py --output "$PWD/new-trial-output"
```

Replace both placeholders with the actual verified public image. This fragment assumes the exact SDK and checksum-verified CLI are already installed, isolated TEMP/HOME/cache paths are configured, and provider/Cloud/session credentials are absent. Do not run it against an existing user configuration. All preparation files and local caches for this task are on D. A future local trial must remain on D or its verified D-backed Linux storage. The supplied workflow uses a disposable GitHub runner's own temporary storage.

Expected artifacts are `failed-jobs.txt`, `report.md`, `report.html` and `result.json`. `passed: true` is written only after all positive checks, expected failure propagation and successful connection-context exit. A failed attempt preserves a failure record and raises a nonzero process exit; no automatic retry or output adaptation is performed. Dagger can cache exec results. This fixture does not measure cold-start behavior or prove every repeated query executed a new OS process.

This is not a model/agent task, automatic language-selection test, complete jq/CommonMark compatibility test, security guarantee, performance benchmark, Dagger endorsement or evidence of external adoption. H0 is the language used to build these native tools. No upstream post, issue, email or submission is part of this candidate.
