# Automated PR review and merge

The local controller uses an existing Codex ChatGPT login and saved GitHub credentials. It reads immutable PR patches and Git file modes through the API and runs Codex with shell tools, agent delegation and web search disabled. Review output is validated against a JSON schema. GitHub writes stay in the controller process. Symlink changes include bounded immutable target bytes and their readable UTF-8 view, including metadata-only transitions.

When GitHub omits a text patch, provides a truncated tree or patch, or the change exceeds the controller's review limit, the controller records `coverage-blocked` on the exact revision. The AI reviewer receives no incomplete input and automatic integration stays paused for that revision. The controller re-evaluates when the review snapshot changes. Split large changes or ask a maintainer to review necessary binary files.

Run this from a trusted checkout with requests available in Python. The runtime directory stores logs, temporary files and a process lock.

```powershell
python -B .github/scripts/review_local.py --runtime D:/Codex/h0-review-runtime --watch
```

The worker enumerates PRs every 30 seconds after the previous pass. Pending CI is checked once per pass so it does not block later PRs. AI inference and API latency can extend the interval. The open PR list is collected before processing so integrations do not shift later pagination. It reviews open, non-draft PRs targeting main. An AI rejection leaves the PR open with actionable findings. An approval waits for the existing Windows and Linux self-hosting CI jobs. Use --review-only to publish verdicts without integrating changes. Use --pr NUMBER without --watch to process one PR.

## Repository check profiles

The trusted local CLI selects a fixed required-check policy with `--profile h0`, `--profile h0-mcp`, `--profile h0-jq`, `--profile h0-grep`, `--profile h0-md` or `--profile h0-redis`. The default remains `h0`, independently of `--repo`. PR text, patches and evidence cannot select a profile, and arbitrary required-check names are not accepted as CLI options. Use a separate runtime directory for each repository worker.

For the H0 MCP repository:

```powershell
python -B .github/scripts/review_local.py --repo h0lang/h0-mcp --profile h0-mcp --runtime D:/Codex/h0-mcp-review-runtime --watch
```

The `h0` profile uses the fixed-point self-hosting checks. The `h0-mcp` profile requires `Linux x64 (Build + Protocol Tests + Benchmark)`, `Windows x64 (Build + Protocol Tests)` and `Released container compatibility`. The `h0-jq` profile requires `Linux x64 (Build + 73 Equivalence Tests vs jq + Benchmark)` and `Windows x64 (Build + Full jq Functional Tests)`. The `h0-grep` profile requires `Linux x64 (Build + Equivalence vs GNU grep + Benchmark)` and `Windows x64 (Build + Functional Tests)`.

The `h0-md` profile requires `Linux x64 (Build + CommonMark Tests + Benchmark)` and `Windows x64 (Build + CommonMark Tests)`. The `h0-redis` profile requires `Linux x64 (Build + RESP2 Protocol Tests + Live TCP Benchmark)` and `Windows x64 (Build + Live RESP2 & Explicit Port Test)`.

Every model review receives the selected profile's controller-defined integration contract. It describes native check attribution, the independent trusted workflow that tests the exact two-parent merge, and the final protection and revision checks. This distinguishes a job's check-run SHA from its actual checkout and preserves the separate merge-validation context when reviewing native CI changes. It describes requirements, not evidence that any checks have passed; the controller still verifies all gates independently.

All profiles bind the same integration contract and matching verification evidence into the verdict context hash. Earlier verdicts omitted this model input, so legacy `context=none` and previous profile/evidence-only contexts are intentionally not reused. PR text and optional evidence cannot select or override the integration contract. Workers must run the updated trusted adapter to use this context; changing a source file does not reload an already running Python process.

Use the same explicit profile with `--review-only` to publish verdicts without merging or refreshing branches. For example, append `--review-only --pr NUMBER` instead of `--watch` for a single review. This does not install missing repository automation or relax integration checks.

Before enabling integration for a side repository, provision its trusted main branch with these requirements:

- A `.github/workflows/ci.yml` native workflow with all exact job names required by the selected profile. All selected checks must be successful on the actual PR head and owned by GitHub Actions.
- A `.github/workflows/ai-snapshot-ci.yml` workflow named `H0 Snapshot CI`, dispatched from main with the string input `merge_sha` and run name `H0 snapshot ${{ inputs.merge_sha }}`. All selected profile jobs must test that immutable merge commit.
- The same trusted snapshot input-validation and checkout log format as the compiler repository: validate a full hexadecimal SHA using the PowerShell prelude, check out that input, and verify the actual full checkout SHA. The controller binds the first checkout group's Git log evidence to that prelude, not to an arbitrary later log message.
- For H0 MCP, `Released container compatibility` must run as a separate fresh job in both native and snapshot workflows. Keep the same initial immutable SHA-validation and checkout log format. Run its fixed inline checker with `python -I` without first executing candidate host scripts in that job. Candidate scripts must not be able to poison its `GITHUB_ENV`, Python startup environment or interpreter search path. This isolation is a workflow-provisioning requirement, not something a check name alone proves.
- Strict main-branch protection requiring the selected native checks from the GitHub Actions app, administrator enforcement, and disabled force pushes and deletions. The tested merge must retain both reviewed parents, and PRs cannot change the trusted snapshot workflow through ordinary integration.

H0 MCP branch protection must require all three exact contexts. Adding the third check also changes the side-profile context digest, so verdicts from its earlier two-check policy are not reused.

The profile only chooses the required checks and review context. Snapshot provenance, workflow-change rejection, immutable revisions and branch-protection verification remain enforced by the same controller. Validate initial snapshot-workflow provisioning independently before starting integration.

## Snapshot integration

The destination is the configured main branch, never a mutable PR target selected at write time. An accepted integration job consists of the reviewed head SHA, main base SHA and tested two-parent merge commit. The controller dispatches ai-snapshot-ci.yml from main with the immutable merge commit as its checkout input. It accepts only workflow_dispatch runs whose GitHub head_sha identifies the reviewed main revision, whose run name identifies that merge commit and whose path identifies the trusted snapshot workflow. The checked-out full SHA must also match inside the first checkout step of every required successful job log. This binds the workflow source separately from the PR code under test. The controller also validates merge parents, unchanged snapshot CI definition, and strict GitHub Actions branch protection, including administrator enforcement and disabled force pushes and deletions.

It refreshes CI and strict native-check evidence, then rechecks the PR description, head, target, open state and main tip immediately before submission. These are sequential API observations. An event arriving after its corresponding check can affect a later attempt; the reference update itself atomically enforces GitHub branch protection and preserves target history. It then advances the fixed main reference to the tested merge commit with force=false. If main has advanced along a competing history, GitHub rejects the non-fast-forward update and the next poll reviews the new snapshot. GitHub branch protection must accept the final non-forced reference update. A rejection stops that attempt.

Behind PR branches advance to a commit with the reviewed head and current main as its parents. Git merge-tree computes the tree locally from those fixed commits, including when GitHub has a stale test-merge reference. The refreshed head receives a new review and CI. Git transport uses an explicit expected-old SHA lease, so a concurrent reset or update cancels the refresh. The constructed commit retains the old head as a parent and never rewrites its history. Git objects live in a separate bare runtime repository with hooks disabled. After fetching and constructing the commit, a final API preflight rechecks the PR state, target, head repository and ref, and main tip immediately before the lease-protected push. This requires write access to the head repository; it never resolves a mutable PR target at write time.

CI lookup paginates the unfiltered workflow history and filters by revision locally, avoiding the 1,000-result cap on GitHub filtered searches. One history index is shared within each polling cycle and revalidated at least every 30 seconds during a one-shot CI wait.

The local adapter revalidates cached GET responses with ETags, including old history pages that can change after a rerun. Authorized 304 responses preserve the primary GitHub API budget. Before the final reference update, the history is forcibly revalidated and its run/attempt signature is compared with the evidence just evaluated. A changed signature cancels that attempt. Equally recent verified failures block a pass instead of being resolved by run creation order. Cached responses are copied to isolate caller mutation and cleared when credentials change. HTTP errors never return stale cached data. Job logs are streamed with a 2 MiB cap and excluded from the response cache. Explicit bearer authentication and redirect handling prevent netrc credentials from replacing the selected Git credential, while cross-host redirects strip authorization; cache identity follows that bearer handler.

The accepted job is a commit snapshot. Closing, editing or retargeting the PR after its final preflight does not redirect or revoke a write already submitted. The fixed destination and tested commit remain unchanged. GitHub normally marks the original PR merged when its head enters its base history; the worker also posts the integrated commit identifier. Changing a PR before final preflight cancels that attempt.

## Review evidence and operation

Verdicts visibly identify their head, target and base and apply only to that snapshot. Cache reuse also binds the trusted reviewer, policy version, PR title/body digest and evidence digest. Preflights compare the reviewed title and body before publication and integration. Each model invocation has a unique result path; missing or invalid output stops integration. Optional --evidence FILE.json includes independent verification only when pr_number, full head_sha and full base_sha match the current review.

A model failure, incomplete patch, CI failure, changed revision or invalid response prevents integration. Watch mode retries on later polls. A review failure for one PR does not stop processing the others. Changes to the trusted snapshot CI definition need independent validation. Ordinary native CI updates are reviewed and tested by the unchanged trusted snapshot workflow. The latest completed run with verified checkout evidence for the pinned workflow and snapshot is authoritative: a newer verified failure blocks integration even if an older run passed. A run with readable logs proving a different checkout can be skipped. Unavailable logs hold integration and request a bounded replacement dispatch; a previously verified failure cannot become an older pass merely because its logs stop responding. Successful partial reruns carry forward the latest required job results from earlier attempts, while each selected job keeps its immutable checkout evidence. Native GitHub Actions protection checks must also pass on the exact PR head and their authoritative check suite must belong to the ci.yml workflow. Every active native run holds integration; completed native runs are ranked by current-attempt start time, with later rerun failures blocking earlier passes; the workflow-dispatch checks belong to the workflow source revision and do not replace that dependency. Missing evidence triggers a replacement dispatch, limited to three attempts in a rolling 30-minute window with a 60-second minimum interval within one worker process. The same trusted snapshot workflow tests fork code without relying on mutable fork CI definitions or PR-association metadata.

The computer must stay connected and signed in to Codex. Review consumes the existing account quota. The worker does not copy ChatGPT credentials to GitHub. Automatic integration can be disabled by launching with --review-only. Run controller regressions with python -B .github/scripts/test_ai_review.py.

## Prior rejection findings

Policy 14 binds each approval to a complete manifest of prior rejected reviews for the same immutable head and base. The local adapter provisions the review profile and the authenticated GitHub account's numeric ID and login. Only reviews returned by the repository review API with that account identity, commit ID and matching controller marker enter the manifest. PR text cannot select this identity or the profile. Review history is paginated; incomplete inventories stop the attempt.

The model receives prior findings as data alongside the diff, current description, integration policy and matching evidence. Approvals must explicitly resolve every prior review ID and exact body hash with a concrete reason. New evidence can establish a genuine false positive; an unresolved real defect still requires rejection. The controller validates the resolution inventory and records its digest together with the profile and rejection-manifest digest in the approval marker.

Historical approvals without this binding are not reusable. Historical rejected markers without a profile remain explicitly unscoped prior findings; the controller does not infer a profile for them. They require an explicit resolution before a new approval can integrate. Same-snapshot findings from other explicit profiles retain their actual profile as data and require resolution; their verdicts cannot authorize this profile. Different head/base snapshots do not enter this manifest.

Before publishing a new approval and immediately before integration, the controller re-fetches the complete trusted rejection manifest. A new, edited or removed rejection cancels that approval attempt. Reusing an approval after a manifest mismatch holds the unchanged context rather than silently falling back to an older approval or launching repeated model calls. A supported evidence-based re-evaluation changes the review context and can assess the current findings explicitly. These API observations remain sequential and do not make GitHub review state and the reference update one atomic operation.

Rejected contexts remain terminal even though recording their own rejection changes the manifest. Polling alone does not trigger another review of a rejected context. A genuine source, description, policy or matching evidence change can create a new review context; it carries relevant same-snapshot findings into the next evaluation. Existing native CI, strict protection and independent snapshot requirements remain in force. No worker deployment is part of this source change.
