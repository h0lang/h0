# Automated PR review and merge

The local controller uses an existing Codex ChatGPT login and saved GitHub credentials. It reads immutable PR patches and Git file modes through the API and runs Codex with shell tools, agent delegation and web search disabled. Review output is validated against a JSON schema. GitHub writes stay in the controller process.

Run this from a trusted checkout with requests available in Python. The runtime directory stores logs, temporary files and a process lock.

```powershell
python -B .github/scripts/review_local.py --runtime D:/Codex/h0-review-runtime --watch
```

The worker enumerates PRs every 30 seconds after the previous pass. Pending CI is checked once per pass so it does not block later PRs. AI inference and API latency can extend the interval. It reviews open, non-draft PRs targeting main. An AI rejection leaves the PR open with actionable findings. An approval waits for the existing Windows and Linux self-hosting CI jobs. Use --review-only to publish verdicts without integrating changes. Use --pr NUMBER without --watch to process one PR.

## Snapshot integration

The destination is the configured main branch, never a mutable PR target selected at write time. An accepted integration job consists of the reviewed head SHA, main base SHA and tested two-parent merge commit. The controller dispatches ai-snapshot-ci.yml from main with the immutable merge commit as its checkout input. It accepts only workflow_dispatch runs whose GitHub head_sha identifies the reviewed main revision, whose run name identifies that merge commit and whose path identifies the trusted snapshot workflow. The checked-out full SHA must also match inside the first checkout step of both successful job logs. This binds the workflow source separately from the PR code under test. The controller also validates merge parents, unchanged snapshot CI definition, and strict GitHub Actions branch protection, including administrator enforcement and disabled force pushes and deletions.

It rechecks the PR head, target, open state and main tip immediately before submission. It then advances the fixed main reference to the tested merge commit with force=false. If main has advanced along a competing history, GitHub rejects the non-fast-forward update and the next poll reviews the new snapshot. No branch protection is removed or bypassed. Behind PR branches advance to a commit with fixed head/base parents and the corresponding GitHub merge tree, then are reviewed and tested again. Git transport uses an explicit expected-old SHA lease, so a concurrent reset or update cancels the refresh. The constructed commit retains the old head as a parent and never rewrites its history. Git objects live in a separate bare runtime repository with hooks disabled. After fetching and constructing the commit, a final API preflight rechecks the PR state, target, head repository and ref, and main tip immediately before the lease-protected push. This requires write access to the head repository; it never resolves a mutable PR target at write time. CI lookup filters by the workflow revision and paginates all matching dispatch runs so run volume does not hide a snapshot.

The accepted job is a commit snapshot. Closing, editing or retargeting the PR after its final preflight does not redirect or revoke a write already submitted. The fixed destination and tested commit remain unchanged. GitHub normally marks the original PR merged when its head enters its base history; the worker also posts the integrated commit identifier. Changing a PR before final preflight cancels that attempt.

## Review evidence and operation

Verdicts visibly identify their head, target and base and apply only to that snapshot. Cache reuse also binds the trusted reviewer, policy version, PR title/body digest and evidence digest. Preflights compare the reviewed title and body before publication and integration. Each model invocation has a unique result path; missing or invalid output stops integration. Optional --evidence FILE.json includes independent verification only when pr_number, full head_sha and full base_sha match the current review.

A model failure, incomplete patch, CI failure, changed revision or invalid response prevents integration. Watch mode retries on later polls. A review failure for one PR does not stop processing the others. Changes to the trusted snapshot CI definition need independent validation. Ordinary native CI updates are reviewed and tested by the unchanged trusted snapshot workflow. The latest completed run with verified checkout evidence is authoritative: a newer verified failure blocks integration even if an older run passed. Missing evidence triggers a replacement dispatch, limited to three attempts in a rolling 30-minute window with a 60-second minimum interval within one worker process. The same trusted snapshot workflow tests fork code without relying on mutable fork CI definitions or PR-association metadata.

The computer must stay connected and signed in to Codex. Review consumes the existing account quota. The worker does not copy ChatGPT credentials to GitHub. Automatic integration can be disabled by launching with --review-only. Run controller regressions with python -B .github/scripts/test_ai_review.py.
