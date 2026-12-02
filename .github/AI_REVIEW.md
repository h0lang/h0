# Automated PR review

The local controller uses an existing Codex ChatGPT login and saved GitHub credentials. It reads PR patches through the API and runs Codex with shell tools, agent delegation and web search disabled. Review output is validated against a JSON schema. GitHub writes stay in the controller process.

Run from the repository on the trusted branch. Install requests into your local Python environment, then use a dedicated runtime directory for temporary files and logs.

```powershell
python -B .github/scripts/review_local.py --runtime D:/Codex/h0-review-runtime --watch --review-only
```

The deployment currently runs in review-only mode while PR target-change concurrency is resolved. It records AI decisions and leaves merging to the repository.

Use `--pr NUMBER` without `--watch` to review one PR. Optional `--evidence FILE.json` includes independently collected validation results. Evidence must include matching `pr_number`, full `head_sha` and full `base_sha` fields. It is omitted when those identifiers differ.

The controller records approve or reject as a PR review comment. Rejections leave the PR open for revision. Approved changes use the PR-aware merge API with an expected head SHA only after the matching revision has successful Windows and Linux CI. The target branch must enforce both GitHub Actions checks in strict mode, including for administrators, so GitHub checks branch freshness during merging. A head or base change, draft conversion, incomplete patch, model failure or invalid response stops that attempt. Polling retries after 30 seconds. Verdicts are reused only for the same revision, policy version, evidence digest and trusted reviewer identity. The reviewed patches come from an immutable commit comparison. Changes to the required CI definition need independent validation before this controller can authorize them. Fork CI is accepted when its run names the exact tested merge revision, or when its PR association identifies the exact head and base. Missing revision evidence stops automatic merging. The runtime lock prevents two workers using the same directory.

The local process must remain running on a connected computer. It can use the signed-in account's Codex quota and GitHub authority. Its logs and schema live under the runtime directory. It does not copy the ChatGPT credential to GitHub.

For a cloud worker, add the Actions secrets `ANTHROPIC_API_KEY` and `H0_REVIEW_GITHUB_TOKEN` (repository contents write, pull requests write, Actions read and administration read), set `H0_REVIEW_MODEL` to an available Anthropic model and set `H0_REVIEW_BACKEND=anthropic`. The cloud workflow stays disabled until that backend is explicitly selected. Run one backend for each repository. The local backend has been exercised on a real documentation PR. Cloud inference still needs live verification.

Run controller regressions with `python -B .github/scripts/test_ai_review.py`.
