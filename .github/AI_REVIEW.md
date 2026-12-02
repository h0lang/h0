# Automated PR review

The local controller uses an existing Codex ChatGPT login and saved GitHub credentials. It reads PR patches through the API and runs Codex with shell tools, agent delegation and web search disabled. Review output is validated against a JSON schema. GitHub writes stay in the controller process.

Run from the repository on the trusted branch. Install requests into your local Python environment, then use a dedicated runtime directory for temporary files and logs.

```powershell
python -B .github/scripts/review_local.py --runtime D:/Codex/h0-review-runtime --watch --review-only
```

The deployment currently runs in review-only mode while PR target-change concurrency is resolved. Both invocations with and without `--review-only` record AI decisions and leave merging to the repository. The flag is retained for existing launch commands; omitting it does not enable merging.

Use `--pr NUMBER` without `--watch` to review one PR. Optional `--evidence FILE.json` includes independently collected validation results. Evidence must include matching `pr_number`, full `head_sha` and full `base_sha` fields. It is omitted when those identifiers differ.

The controller records approve or reject as a PR review comment. Both outcomes leave the PR open for revision or integration. A head or base change, draft conversion, incomplete patch, model failure or invalid response stops that attempt. Polling retries after 30 seconds. Verdicts are reused only for the same revision, policy version, evidence digest and trusted reviewer identity. The reviewed patches come from an immutable commit comparison. The runtime lock prevents two workers using the same directory.

The controller contains an inactive merge path with checks for successful Windows and Linux CI, unchanged CI configuration and strict branch protection. It is not reachable from the shipped runner. Its expected-head guard cannot atomically bind a PR to its reviewed target branch, so it must remain disabled until that limitation is resolved.

The local process must remain running on a connected computer. It can use the signed-in account's Codex quota and GitHub authority. Its logs and schema live under the runtime directory. It does not copy the ChatGPT credential to GitHub.

Run controller regressions with `python -B .github/scripts/test_ai_review.py`.
