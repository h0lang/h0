"""Review immutable PR changes using a configured model adapter."""
import json
import hashlib
import base64
import re
import os
import time
import urllib.request
from urllib.parse import quote

REPO = os.environ["GITHUB_REPOSITORY"]
NUMBER = int(os.environ["PR_NUMBER"])
TOKEN = os.environ["GITHUB_TOKEN"]
REVIEWER_LOGIN = os.environ.get("REVIEWER_LOGIN", "github-actions[bot]")
MERGE_ENABLED = True
TARGET_BRANCH = "main"
WAIT_FOR_CI = True
DISPATCHES = {}
POLL_CYCLE = 0
HISTORY_CYCLE = -1
HISTORY_UPDATED = 0
HISTORY_RUNS = []
REQUIRED_CHECKS = {
    "Linux x64 (Fixed-Point Self-Host + Examples + Native Protocols)",
    "Windows x64 (Fixed-Point Self-Host + Examples + Native Protocols)",
}
# GitHub does not evaluate workflow_dispatch job checks as PR required checks.
# Keep this distinct from the independently verified manual snapshot workflow.
REQUIRED_CHECK_EVENTS = frozenset({
    "push", "pull_request", "pull_request_review", "pull_request_target",
    "deployment", "deployment_status",
})
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
SNAPSHOT_VALIDATION_LOG = r"##[group]Run if ($env:H0_SNAPSHOT_SHA -cnotmatch '\A[0-9a-fA-F]{40}\z') {"


def review_context_id(pr):
    return "none"


def description_id(pr):
    return hashlib.sha256(json.dumps([pr["title"], pr["body"]]).encode()).hexdigest()


def same_description(pr, current):
    return (pr["title"], pr["body"]) == (current["title"], current["body"])


def snapshot_runs(base_sha, force=False):
    global HISTORY_CYCLE, HISTORY_UPDATED, HISTORY_RUNS
    if force or HISTORY_CYCLE != POLL_CYCLE or time.monotonic() - HISTORY_UPDATED >= 30:
        page, history = 1, []
        while True:
            # Unfiltered listing avoids GitHub's 1,000-result search cap. The
            # adapter conditionally revalidates every page, including old reruns.
            batch = github("/actions/workflows/ai-snapshot-ci.yml/runs?per_page=100&page="
                           + str(page))["workflow_runs"]
            history.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        HISTORY_RUNS = history
        HISTORY_CYCLE, HISTORY_UPDATED = POLL_CYCLE, time.monotonic()
    yield from (run for run in HISTORY_RUNS if run["head_sha"] == base_sha
                and run.get("event") == "workflow_dispatch")


def matching_snapshot_runs(base_sha, merge_sha, force=False):
    return [run for run in snapshot_runs(base_sha, force)
            if run.get("display_title") == "H0 snapshot " + str(merge_sha)
            and run.get("path", "").split("@")[0] == ".github/workflows/ai-snapshot-ci.yml"]


def ci_signature(runs):
    return sorted((run["id"], run.get("run_attempt", 1), run["status"],
                   run["conclusion"], run.get("updated_at", "")) for run in runs)


def verified_snapshot_run(runs, merge_sha):
    selected, selected_time = None, None
    if any(run["status"] != "completed" for run in runs):
        return None
    for run in sorted({item["id"]: item for item in runs}.values(),
                      key=lambda item: (item.get("updated_at", ""), item["id"]), reverse=True):
        if selected and run.get("updated_at", "") < selected_time:
            break
        if run["status"] != "completed":
            continue
        latest_jobs = {}
        for attempt in range(run.get("run_attempt", 1), 0, -1):
            jobs = github("/actions/runs/" + str(run["id"]) + "/attempts/"
                          + str(attempt) + "/jobs?per_page=100")["jobs"]
            for job in jobs:
                if job["name"] in REQUIRED_CHECKS:
                    latest_jobs.setdefault(job["name"], job)
            if REQUIRED_CHECKS.issubset(latest_jobs):
                break
        if not REQUIRED_CHECKS.issubset(latest_jobs):
            return None
        checked_out, passed = set(), set()
        for name, job in latest_jobs.items():
            try:
                log = github("/actions/jobs/" + str(job["id"]) + "/logs")["text"]
            except (OSError, KeyError, ValueError):
                # Missing logs cannot invalidate a failure that was verified on
                # an earlier poll. Hold integration and request fresh evidence.
                return None
            checkout = checked_out_commit(log)
            if checkout is None:
                return None
            if checkout != merge_sha:
                continue
            checked_out.add(name)
            if job["conclusion"] != "success":
                raise RuntimeError("Latest verified required snapshot job did not pass")
            passed.add(name)
        if not REQUIRED_CHECKS.issubset(checked_out):
            continue
        if run["conclusion"] != "success" or not REQUIRED_CHECKS.issubset(passed):
            raise RuntimeError("Required CI did not pass")
        # Examine every equally recent result before accepting a pass.
        selected, selected_time = run, run.get("updated_at", "")
    return selected

def request(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=90) as response:
        return json.load(response)


def github(path, method="GET", body=None):
    return request("https://api.github.com/repos/" + REPO + path, method, body)


def refresh_branch(pr, merge_sha, base_sha):
    raise RuntimeError("Configure the local Git snapshot refresh adapter")


def refresh_is_current(pr, base_sha):
    current = github("/pulls/" + str(NUMBER))
    return (current["state"] == "open" and not current["draft"]
            and same_description(pr, current)
            and current["base"]["ref"] == TARGET_BRANCH
            and current["head"]["sha"] == pr["head"]["sha"]
            and current["head"]["ref"] == pr["head"]["ref"]
            and current["head"]["repo"]["full_name"] == pr["head"]["repo"]["full_name"]
            and github("/git/ref/heads/" + quote(TARGET_BRANCH, safe=""))["object"]["sha"] == base_sha)


def review_changes(pr, files, prior_rejections):
    raise RuntimeError("Run review_local.py to configure the Codex reviewer")


def preserve_publication_hold(pr, decision, body):
    """The configured local adapter may retain the complete unpublished result."""


def retain_pending_rejection(pr, decision, complete_body, publication_body):
    """The local adapter durably retains completed rejections before preflight."""


def pending_rejections(pr):
    """The local adapter supplies private records for this exact account/snapshot."""
    return []


def claim_rejection_delivery(pr, body):
    """The adapter claims one delivery attempt; unknown outcomes stay held."""
    return True


def check_review_attempts(pr):
    """The local adapter rejects unresolved private model attempts."""


def begin_review_attempt(pr, prior_rejections):
    """Persist a bounded private intent immediately before invoking the model."""
    return None


def record_review_attempt_result(pr, attempt, decision):
    """Bind the completed decision to its pre-model nonce before retention."""


def finish_review_attempt(pr, attempt, decision, complete_body=None, publication_body=None):
    """Record validated approval or a completed, durably retained rejection."""


def symlink_target(entry):
    if entry.get("mode") != "120000":
        return None
    size = entry.get("size")
    if not isinstance(size, int) or not 0 <= size <= 4096:
        raise ValueError("Unreviewable symlink target size")
    blob = github("/git/blobs/" + entry["sha"])
    if blob.get("encoding") != "base64" or blob.get("sha") != entry["sha"]:
        raise ValueError("Invalid immutable symlink blob")
    raw = base64.b64decode("".join(blob["content"].split()), validate=True)
    if len(raw) != size:
        raise ValueError("Incomplete symlink target")
    return {"utf8": raw.decode("utf-8", errors="backslashreplace"),
            "base64": base64.b64encode(raw).decode("ascii")}


def dispatch_snapshot(base_sha, merge_sha):
    key = (REPO, base_sha, merge_sha)
    now = time.monotonic()
    attempts = [moment for moment in DISPATCHES.get(key, []) if now - moment < 1800]
    if len(attempts) >= 3 or (attempts and now - attempts[-1] < 60):
        return
    DISPATCHES[key] = attempts + [now]
    github("/actions/workflows/ai-snapshot-ci.yml/dispatches", "POST", {
        "ref": TARGET_BRANCH, "inputs": {"merge_sha": merge_sha},
    })


def workflow_identity(revision):
    tree = github("/git/trees/" + revision + "?recursive=1")
    if tree.get("truncated"):
        raise ValueError("Incomplete workflow tree inventory")
    entry = next((item for item in tree["tree"]
                  if item["path"] == ".github/workflows/ai-snapshot-ci.yml"), None)
    if not entry or entry["mode"] != "100644" or entry["type"] != "blob":
        raise RuntimeError("Snapshot workflow must be a regular file")
    return entry["sha"], entry["mode"], entry["type"]


def native_checks_passed(sha):
    suites, runs = {}, {}
    page = 1
    while True:
        checks = github("/commits/" + sha + "/check-runs?filter=latest&per_page=100&page=" + str(page))["check_runs"]
        for check in checks:
            suite = (check.get("check_suite") or {}).get("id")
            if (check["name"] in REQUIRED_CHECKS and check["head_sha"] == sha
                    and check.get("app", {}).get("id") == 15368 and suite is not None):
                suites.setdefault(suite, []).append(check)
        if len(checks) < 100:
            break
        page += 1
    # A queued run may not have created any jobs yet. Inventory runs independently
    # of check records, without search filters that impose a 1,000-result limit.
    page = 1
    while True:
        candidates = github("/actions/workflows/ci.yml/runs?per_page=100&page="
                            + str(page))["workflow_runs"]
        for run in candidates:
            if (run["head_sha"] == sha
                    and run.get("event") in REQUIRED_CHECK_EVENTS
                    and run.get("path", "").split("@")[0] == ".github/workflows/ci.yml"):
                runs[run["id"]] = run
        if len(candidates) < 100:
            break
        page += 1
    if not runs:
        return False
    # Any active run can still supersede a pass, even before rerun jobs exist.
    if any(run["status"] != "completed" for run in runs.values()):
        return False
    def attempt_started(run):
        return run.get("run_started_at") or (run.get("created_at")
                if run.get("run_attempt", 1) == 1 else None)
    if any(not attempt_started(run) for run in runs.values()):
        return False
    latest = max(attempt_started(run) for run in runs.values())
    for run in runs.values():
        if attempt_started(run) != latest:
            continue
        if run["status"] != "completed" or run["conclusion"] != "success":
            return False
        checks = suites.get(run.get("check_suite_id"), [])
        if (not REQUIRED_CHECKS.issubset({check["name"] for check in checks})
                or any(check["conclusion"] != "success" for check in checks)):
            return False
        jobs_by_name = {}
        for attempt in range(run.get("run_attempt", 1), 0, -1):
            page = 1
            while True:
                jobs = github("/actions/runs/" + str(run["id"]) + "/attempts/"
                              + str(attempt) + "/jobs?per_page=100&page=" + str(page))["jobs"]
                for job in jobs:
                    if job["name"] in REQUIRED_CHECKS:
                        jobs_by_name.setdefault(job["name"], job)
                if len(jobs) < 100:
                    break
                page += 1
            if REQUIRED_CHECKS.issubset(jobs_by_name):
                break
        if (not REQUIRED_CHECKS.issubset(jobs_by_name)
                or any(job["conclusion"] != "success" for job in jobs_by_name.values())):
            return False
    return True


def checked_out_commit(log):
    lines = [line.removesuffix("\r") for line in log.split("\n")]
    groups = [(i, line.partition(" ")[2]) for i, line in enumerate(lines)
              if line.partition(" ")[2].startswith("##[group]Run ")]
    # The pinned workflow runs trusted input validation, then checkout, before
    # any contributor code. Never search later build output for that boundary.
    if (len(groups) < 2 or groups[0][1] != SNAPSHOT_VALIDATION_LOG
            or groups[1][1] != "##[group]Run actions/checkout@v4"):
        return None
    start = groups[1][0]
    end = groups[2][0] if len(groups) > 2 else len(lines)
    lines = lines[start:end]
    for index, line in enumerate(lines[:-1]):
        if "[command]" in line and line.rstrip().endswith(" log -1 --format=%H"):
            sha = lines[index + 1].partition(" ")[2].strip()
            return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None
    return None


class ReviewCoverageError(ValueError):
    """The immutable change exceeds the controller's available review evidence."""


def reviewable_files(pr, base_sha, sha):
    # GitHub comparison patches are bound to immutable commit identifiers.
    comparison = github("/compare/" + base_sha + "..." + sha)
    files = comparison["files"]
    if len(files) != pr["changed_files"]:
        raise ValueError("Incomplete change inventory")
    trees = []
    for revision in (comparison["merge_base_commit"]["sha"], sha):
        tree = github("/git/trees/" + revision + "?recursive=1")
        if tree.get("truncated"):
            raise ReviewCoverageError("GitHub did not provide a complete Git tree.")
        trees.append({item["path"]: item for item in tree["tree"]})
    for file in files:
        old = trees[0].get(file.get("previous_filename", file["filename"]), {})
        new = trees[1].get(file["filename"], {})
        file["old_mode"], file["old_type"] = old.get("mode"), old.get("type")
        file["new_mode"], file["new_type"] = new.get("mode"), new.get("type")
        file["old_object"], file["new_object"] = old.get("sha"), new.get("sha")
        file["old_symlink_target"] = symlink_target(old)
        file["new_symlink_target"] = symlink_target(new)
        same_content = old.get("sha") and old.get("sha") == new.get("sha")
        empty_transition = ((not old and new.get("sha") == EMPTY_BLOB)
                            or (not new and old.get("sha") == EMPTY_BLOB))
        if ("patch" not in file and (same_content or empty_transition)
                and file["additions"] == file["deletions"] == 0):
            if same_content and new.get("sha") != EMPTY_BLOB:
                size = new.get("size")
                if new.get("type") != "blob" or not isinstance(size, int) or not 0 <= size <= 100000:
                    raise ValueError("Unreviewable metadata-only content")
                blob = github("/git/blobs/" + new["sha"])
                if blob.get("encoding") != "base64" or blob.get("sha") != new["sha"]:
                    raise ValueError("Invalid immutable metadata-only blob")
                raw = base64.b64decode("".join(blob["content"].split()), validate=True)
                if len(raw) != size:
                    raise ValueError("Incomplete metadata-only content")
                file["unchanged_content"] = (file["new_symlink_target"]
                        if new.get("mode") == "120000" else raw.decode("utf-8"))
            file["patch"] = ""
    if any("patch" not in file for file in files):
        raise ReviewCoverageError("At least one changed file has no text patch. "
                                  "This can happen with binary files or truncated diffs.")
    for file in files:
        lines = file["patch"].split("\n")
        additions = sum(line.startswith("+") for line in lines)
        deletions = sum(line.startswith("-") for line in lines)
        if (additions, deletions) != (file["additions"], file["deletions"]):
            raise ReviewCoverageError("At least one text patch is incomplete.")
    if len(json.dumps(files).encode()) > 150000:
        raise ReviewCoverageError("The text patch exceeds the automated review size limit.")
    return files



REVIEW_POLICY = 14
REVIEW_PROFILE = None
REVIEWER_ID = None
REVIEW_BODY_LIMIT = 65536
REVIEW_PREFIX = '\\A<!-- h0-ai-review head=(\\S+) base=(\\S+) policy=(\\d+) description=(\\S+) context=(\\S+)'
REVIEW_MARKER = re.compile(REVIEW_PREFIX + '(?: profile=(\\S+) rejections=([a-f0-9]{64}) resolutions=([a-f0-9]{64}))? -->\\n')
REVIEW_CONTEXT = re.compile(REVIEW_PREFIX + '(?: profile=([a-z0-9-]+))?')
REVIEW_SNAPSHOT = re.compile(r'\A<!-- h0-ai-review head=(\S+) base=(\S+)')


def canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def review_history(path):
    history = []
    for page in range(1, 33):
        batch = github(path + '/reviews?per_page=100&page=' + str(page))
        if not isinstance(batch, list) or len(batch) > 100:
            raise ValueError('Invalid review inventory')
        history.extend(batch)
        if len(json.dumps(history).encode()) > 150000:
            raise ReviewCoverageError("Complete review history exceeds review limit")
        if len(batch) < 100:
            return history
    raise ValueError('Incomplete review inventory')


def authenticated_review(item, pr, private=False, marker=REVIEW_MARKER):
    if not private and item.get('state') not in ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED'):
        return None
    user = item.get('user') or {}
    if (not isinstance(REVIEWER_ID, int) or isinstance(REVIEWER_ID, bool)
            or REVIEWER_ID <= 0
            or type(user.get('id')) is not int
            or user.get('id') != REVIEWER_ID
            or item.get('commit_id') != pr['head']['sha']):
        return None
    body = item.get('body') or ''
    matched = marker.match(body)
    if not matched or matched.group(1) != pr['head']['sha'] or matched.group(2) != pr['base']['sha']:
        return None
    return matched


def rejection_manifest(pr, history):
    manifest = []
    ids = set()
    for item in history:
        match = authenticated_review(item, pr, marker=REVIEW_SNAPSHOT)
        if not match:
            continue
        verdict = item.get('body', '').rsplit('Decision: ', 1)[-1].strip()
        if (verdict == 'coverage-blocked'
                and '<!-- h0-unpublished-rejection -->' in item['body'].splitlines()):
            raise ReviewCoverageError('Trusted rejected findings are unavailable in public review history; '
                                      'this head and base remain held across review contexts.')
        if verdict != 'reject':
            continue
        match = REVIEW_MARKER.match(item['body'])
        if not match:
            raise ReviewCoverageError('Trusted rejection marker is malformed')
        profile = match.group(6)
        # Legacy markers retain unscoped findings, not profile/approval authority.
        review_id = item.get('id')
        if not isinstance(review_id, int) or isinstance(review_id, bool) or review_id in ids:
            raise ValueError('Invalid trusted rejection identity')
        ids.add(review_id)
        body = item['body']
        manifest.append({'review_id': review_id, 'reviewer_id': REVIEWER_ID,
                         'head': match.group(1), 'base': match.group(2),
                         'policy': int(match.group(3)), 'profile': profile,
                         'body_sha256': hashlib.sha256(body.encode()).hexdigest(), 'body': body})
    manifest.sort(key=lambda value: value['review_id'])
    if len(json.dumps(manifest).encode()) > 150000:
        raise ValueError('Trusted rejection context exceeds review limit')
    return manifest


def validate_resolutions(manifest, resolutions):
    if not isinstance(resolutions, list) or len(resolutions) != len(manifest):
        raise ValueError('Approval must resolve every trusted prior rejection')
    expected = {item['review_id']: item['body_sha256'] for item in manifest}
    seen = set()
    for item in resolutions:
        if (not isinstance(item, dict)
                or set(item) != {'review_id', 'body_sha256', 'disposition', 'reason'}
                or not isinstance(item['review_id'], int) or isinstance(item['review_id'], bool)
                or item['review_id'] in seen
                or item['review_id'] not in expected
                or not isinstance(item['body_sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', item['body_sha256'])
                or expected[item['review_id']] != item['body_sha256']
                or item['disposition'] not in ('false_positive', 'not_applicable', 'resolved_by_evidence')
                or not isinstance(item['reason'], str) or not item['reason'].strip()):
            raise ValueError('Invalid trusted-rejection resolution')
        seen.add(item['review_id'])


def review_marker(pr, manifest, resolutions):
    if not isinstance(REVIEWER_ID, int) or isinstance(REVIEWER_ID, bool) or REVIEWER_ID <= 0:
        raise ValueError("Trusted reviewer account must be provisioned")
    if not isinstance(REVIEW_PROFILE, str) or not re.fullmatch(r'[a-z0-9-]+', REVIEW_PROFILE):
        raise ValueError('Trusted review profile must be provisioned')
    return ('<!-- h0-ai-review head=' + pr['head']['sha'] + ' base=' + pr['base']['sha']
            + ' policy=' + str(REVIEW_POLICY) + ' description=' + description_id(pr)
            + ' context=' + review_context_id(pr) + ' profile=' + REVIEW_PROFILE
            + ' rejections=' + canonical_digest(manifest)
            + ' resolutions=' + canonical_digest(resolutions) + ' -->')


def resolution_record(resolutions):
    payload = base64.b64encode(json.dumps(resolutions, sort_keys=True).encode()).decode('ascii')
    return '<!-- h0-rejection-resolutions ' + payload + ' -->'


def render_review_body(pr, manifest, decision, marker=None):
    resolutions = decision.get('resolutions', [])
    marker = review_marker(pr, manifest, resolutions) if marker is None else marker
    body = (marker + '\nAI review of ' + pr['head']['sha']
            + '\nTarget branch: ' + pr['base']['ref']
            + '\nReviewed base: ' + pr['base']['sha']
            + '\nThis verdict applies only to this head and target snapshot.'
            + '\n\n' + decision['summary'])
    if decision['findings']:
        body += '\n\n' + '\n'.join('- ' + item for item in decision['findings'])
    return body + '\n' + resolution_record(resolutions) + '\n\nDecision: ' + decision['decision']


def check_review_body(body):
    try:
        size = len(body.encode('utf-8'))
    except UnicodeError as error:
        raise ReviewCoverageError('The complete review body is not valid UTF-8.') from error
    if size > REVIEW_BODY_LIMIT:
        raise ReviewCoverageError('The complete review body needs ' + str(size)
                                  + ' UTF-8 bytes; the publication budget is '
                                  + str(REVIEW_BODY_LIMIT) + ' bytes.')
    return size


def publication_hold_body(marker, sha, notice, rejected=False):
    unavailable = '\n<!-- h0-unpublished-rejection -->' if rejected else ''
    return (marker + unavailable + '\nAutomated review publication held for ' + sha + '\n\n'
            + notice + ' No approval or integration was performed. The complete result '
            'was not truncated into an approval. Local diagnostic records retain the '
            'candidate when available. This context stays coverage-blocked.'
            '\n\nDecision: coverage-blocked')


def recover_pending_rejections(pr, history):
    """Publish a retained rejection before permitting cache reuse or new model work."""
    for record in pending_rejections(pr):
        if (record.get('repository') != REPO or record.get('reviewer_id') != REVIEWER_ID
                or isinstance(record.get('reviewer_id'), bool)
                or record.get('pr_number') != pr['number'] or record.get('pr_number') != NUMBER
                or isinstance(record.get('pr_number'), bool)
                or record.get('head') != pr['head']['sha'] or record.get('base') != pr['base']['sha']):
            raise ValueError('Pending rejection account or snapshot mismatch')
        body = record['publication_body']
        check_review_body(body)
        synthetic = {'user': {'id': REVIEWER_ID}, 'commit_id': record['head'], 'body': body}
        marker = authenticated_review(synthetic, pr, private=True)
        verdict = body.rsplit('Decision: ', 1)[-1].strip()
        if (not marker or marker.group(6) != record['profile']
                or verdict not in ('reject', 'coverage-blocked')
                or (verdict == 'coverage-blocked'
                    and '<!-- h0-unpublished-rejection -->' not in body.splitlines())):
            raise ValueError('Invalid pending rejected publication')
        if any(authenticated_review(item, pr) and item.get('body') == body for item in history):
            continue
        current = github('/pulls/' + str(NUMBER))
        if (current['head']['sha'] != pr['head']['sha'] or current['base']['ref'] != pr['base']['ref']
                or github('/git/ref/heads/' + quote(pr['base']['ref'], safe=''))['object']['sha'] != pr['base']['sha']
                or current['state'] != 'open' or current['draft']):
            return False
        # Keep the rejection's original marker across description drift.
        if not claim_rejection_delivery(pr, body):
            return False
        github('/pulls/' + str(NUMBER) + '/reviews', 'POST', {
            'commit_id': record['head'], 'event': 'COMMENT', 'body': body})
        return False
    return True


def cached_verdict(pr, history, manifest, receipt=False):
    for item in reversed(history):
        match = authenticated_review(item, pr, marker=REVIEW_CONTEXT)
        if (not match or int(match.group(3)) != REVIEW_POLICY
                or match.group(4) != description_id(pr) or match.group(5) != review_context_id(pr)):
            continue
        if match.group(6) not in (None, REVIEW_PROFILE):
            continue
        match = REVIEW_MARKER.match(item['body'])
        if not match or match.group(6) != REVIEW_PROFILE:
            return 'rejection-context-changed'
        verdict = item['body'].rsplit('Decision: ', 1)[-1].strip()
        # Reject/blocked stays terminal; only approval binds the current digest.
        if verdict in ('reject', 'coverage-blocked'):
            return verdict
        if verdict != 'approve' or match.group(7) != canonical_digest(manifest):
            return 'rejection-context-changed'
        records = re.findall(r'^<!-- h0-rejection-resolutions ([A-Za-z0-9+/=]+) -->$', item['body'], re.M)
        if len(records) != 1:
            return 'rejection-context-changed'
        try:
            resolutions = json.loads(base64.b64decode(records[0], validate=True))
            validate_resolutions(manifest, resolutions)
        except (ValueError, TypeError, KeyError):
            return 'rejection-context-changed'
        if canonical_digest(resolutions) != match.group(8):
            return 'rejection-context-changed'
        if type(item.get('id')) is not int or item['id'] <= 0:
            return 'rejection-context-changed'
        return (item['id'], canonical_digest(item['body'])) if receipt else verdict
    return None


def rejections_unchanged(pr, manifest, approval=None):
    history = review_history('/pulls/' + str(NUMBER))
    return (rejection_manifest(pr, history) == manifest
            and (approval is None or cached_verdict(pr, history, manifest, receipt=True) == approval))


def main():
    path = "/pulls/" + str(NUMBER)
    pr = github(path)
    if pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != TARGET_BRANCH:
        return
    sha = pr["head"]["sha"]
    branch = quote(pr["base"]["ref"], safe="")
    base_sha = github("/git/ref/heads/" + branch)["object"]["sha"]
    pr["base"]["sha"] = base_sha
    history = review_history(path)
    manifest = rejection_manifest(pr, history)
    check_review_attempts(pr)
    if not recover_pending_rejections(pr, history):
        return
    marker = review_marker(pr, manifest, [])
    cached = cached_verdict(pr, history, manifest, receipt=True)
    approval = cached if isinstance(cached, tuple) else None
    verdict = 'approve' if approval else cached
    if verdict in ("coverage-blocked", "rejection-context-changed"):
        return
    decision = None
    notice = None
    publication_hold = False
    unpublished_rejection = False
    review_body = None
    completed_rejection = False
    completed_decision = None
    review_attempt = None
    try:
        files = reviewable_files(pr, base_sha, sha)
    except ReviewCoverageError as error:
        notice = str(error)
        verdict = "coverage-blocked"
    if notice is None and verdict not in ("approve", "reject"):
        review_attempt = begin_review_attempt(pr, manifest)
        decision = review_changes(pr, files, manifest)
        if decision["decision"] == "approve":
            validate_resolutions(manifest, decision.get("resolutions", []))
        record_review_attempt_result(pr, review_attempt, decision)
        if decision["decision"] == "approve":
            finish_review_attempt(pr, review_attempt, decision)
        verdict = decision["decision"]
    if decision is not None:
        completed_rejection = decision['decision'] == 'reject'
        completed_decision = decision
        review_body = render_review_body(pr, manifest, decision)
        try:
            check_review_body(review_body)
        except ReviewCoverageError as error:
            publication_hold = True
            unpublished_rejection = verdict == 'reject'
            notice = str(error)
            verdict = "coverage-blocked"
            if not completed_rejection:
                try:
                    preserve_publication_hold(pr, decision, review_body)
                except OSError as diagnostic_error:
                    print('Publication hold diagnostics unavailable:', type(diagnostic_error).__name__, flush=True)
            decision = None
    held_message = publication_hold_body(marker, sha, notice, unpublished_rejection) if publication_hold else None
    if completed_rejection:
        retain_pending_rejection(pr, completed_decision, review_body, held_message or review_body)
        finish_review_attempt(pr, review_attempt, completed_decision, review_body, held_message or review_body)
        if publication_hold:
            try:
                preserve_publication_hold(pr, completed_decision, review_body)
            except OSError as diagnostic_error:
                print('Publication hold diagnostics unavailable:', type(diagnostic_error).__name__, flush=True)
    if decision is not None and verdict == "approve":
        if not rejections_unchanged(pr, manifest):
            return
        check_review_attempts(pr)
    current = github(path)
    if ((not completed_rejection and not same_description(pr, current))
            or current["head"]["sha"] != sha or current["base"]["ref"] != pr["base"]["ref"]
            or github("/git/ref/heads/" + branch)["object"]["sha"] != base_sha
            or current["state"] != "open" or current["draft"]):
        return
    if notice is not None:
        if publication_hold:
            message = held_message
        else:
            message = (marker + "\nAutomated review paused for " + sha + "\n\n"
                       + notice + " The controller did not send this change to the AI reviewer. "
                       "Split large text changes into smaller pull requests. "
                       "Ask a maintainer to review changes that require binary files."
                       "\n\nDecision: coverage-blocked")
        if completed_rejection and not claim_rejection_delivery(pr, message):
            return
        github(path + "/reviews", "POST", {
            "commit_id": sha, "event": "COMMENT",
            "body": message,
        })
        return
    if decision is not None:
        # A GITHUB_TOKEN cannot approve its own author's PR. COMMENT records the verdict.
        if completed_rejection and not claim_rejection_delivery(pr, review_body):
            return
        posted = github(path + "/reviews", "POST", {
            "commit_id": sha, "event": "COMMENT",
            "body": review_body,
        })
        if verdict == "approve":
            approval = cached_verdict(pr, [posted], manifest, receipt=True)
            if not isinstance(approval, tuple) or posted['body'] != review_body:
                return
    if verdict == "reject" or not MERGE_ENABLED:
        return
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        current = github(path)
        if (not same_description(pr, current) or current["head"]["sha"] != sha or current["base"]["ref"] != pr["base"]["ref"]
                or github("/git/ref/heads/" + branch)["object"]["sha"] != base_sha
                or current["state"] != "open" or current["draft"]):
            return
        # Match CI to the current PR merge commit, including its base revision.
        merge_sha = current["merge_commit_sha"]
        if current.get("mergeable_state") == "behind":
            refresh_branch(pr, merge_sha, base_sha)
            return
        if not native_checks_passed(sha):
            if not WAIT_FOR_CI:
                return
            time.sleep(20)
            continue
        merge_commit = github("/git/commits/" + merge_sha) if merge_sha else None
        if (not merge_commit or [parent["sha"] for parent in merge_commit["parents"]] != [base_sha, sha]):
            if not WAIT_FOR_CI:
                return
            time.sleep(20)
            continue
        matching = matching_snapshot_runs(base_sha, merge_sha)
        if not matching and merge_sha:
            dispatch_snapshot(base_sha, merge_sha)
        verified = verified_snapshot_run(matching, merge_sha)
        if matching and not verified and all(run["status"] == "completed" for run in matching):
            dispatch_snapshot(base_sha, merge_sha)
        if verified:
            if workflow_identity(base_sha) != workflow_identity(merge_sha):
                raise RuntimeError("Trusted snapshot CI changed and needs independent validation")
            protection = github("/branches/" + branch + "/protection")
            checks = protection.get("required_status_checks", {})
            trusted = {item["context"] for item in checks.get("checks", [])
                       if item.get("app_id") == 15368}
            if (not checks.get("strict") or not REQUIRED_CHECKS.issubset(trusted)
                    or not protection.get("enforce_admins", {}).get("enabled")
                    or protection.get("allow_force_pushes", {}).get("enabled")
                    or protection.get("allow_deletions", {}).get("enabled")):
                raise RuntimeError("Strict trusted CI protection must be enforced for admins")
            if ci_signature(matching_snapshot_runs(base_sha, merge_sha, force=True)) != ci_signature(matching):
                return
            if not native_checks_passed(sha):
                return
            if not rejections_unchanged(pr, manifest, approval):
                return
            check_review_attempts(pr)
            current = github(path)
            if (not same_description(pr, current) or current["state"] != "open" or current["draft"]
                    or current["head"]["sha"] != sha
                    or current["base"]["ref"] != TARGET_BRANCH
                    or current["merge_commit_sha"] != merge_sha
                    or github("/git/ref/heads/" + branch)["object"]["sha"] != base_sha):
                return
            # Integrate the immutable, tested snapshot into the configured target.
            # Concurrent PR retargeting cannot redirect this write. A competing
            # main update is not an ancestor of this merge and cannot be overwritten.
            result = github("/git/refs/heads/" + branch, "PATCH", {
                "sha": merge_sha, "force": False,
            })
            if result.get("object", {}).get("sha") != merge_sha:
                raise RuntimeError("GitHub did not confirm the tested snapshot")
            github("/issues/" + str(NUMBER) + "/comments", "POST", {
                "body": "Automatically integrated AI-approved snapshot " + merge_sha
                + " into " + TARGET_BRANCH + ". Reviewed head: " + sha
                + ". Reviewed base: " + base_sha + ". All required CI jobs passed.",
            })
            return
        if matching and not any(run["status"] != "completed" for run in matching):
            dispatch_snapshot(base_sha, merge_sha)
        if not WAIT_FOR_CI:
            return
        time.sleep(20)
    raise TimeoutError("CI did not finish within 30 minutes")


if __name__ == "__main__":
    main()
