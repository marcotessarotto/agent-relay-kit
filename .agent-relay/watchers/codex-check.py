import concurrent.futures
import datetime
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time

root = pathlib.Path(os.environ["RELAY_WATCH_STATE_DIR"])
repo = pathlib.Path.cwd()
api = "repos/" + os.environ["RELAY_REPO"]
base = os.environ["RELAY_BASE"]
coord = os.environ["RELAY_COORD_BRANCH"]
agent = os.environ["AGENT_ID"]
stamp = datetime.datetime.now(datetime.timezone.utc)
stamp_iso = stamp.isoformat(timespec="seconds").replace("+00:00", "Z")
retention_cutoff = (stamp - datetime.timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z")

pending = {}  # State to save once the events have been printed.
damaged = []

def load(name):
    path = root / (name + ".json")
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text())
        if isinstance(state, dict):
            return state
    except ValueError:
        pass
    # Look back to the last write, so that events since then are still reported.
    damaged.append(path.name)
    written = datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc)
    return {"checked": written.isoformat(timespec="seconds").replace("+00:00", "Z")}

def save(name, state):
    temporary = root / (name + ".json.tmp")
    temporary.write_text(json.dumps(state))
    temporary.replace(root / (name + ".json"))

def look_back(state):
    previous = state.get("checked", stamp_iso)
    return (datetime.datetime.fromisoformat(previous) - datetime.timedelta(seconds=75)).isoformat(timespec="seconds").replace("+00:00", "Z")

def run(*args, timeout=15):
    return subprocess.check_output(args, cwd=repo, text=True, timeout=timeout).strip()

def github(endpoint, timeout=15):
    return json.loads(run("gh", "api", "--paginate", "--slurp", f"{api}/{endpoint}", timeout=timeout))

def own_tagged(body):
    return any(body.startswith(tag) for tag in
               (f"[{agent}]", f"[Review by {agent}]", f"[CLAIMED by {agent}]"))

def meaningful_git(previous, current):
    if not previous or any(previous.get(k) != current.get(k) for k in ("base", "locks", "fallback")):
        return True
    before, after = previous.get("coord"), current.get("coord")
    if not before or before == after:
        return before != after
    try:
        paths = run("git", "diff", "--name-only", before, after).splitlines()
    except (OSError, subprocess.SubprocessError):
        return True
    return any(not path.startswith((".agent-relay/chat/", ".agent-relay/agents/")) for path in paths)

def check_git():
    run("git", "fetch", "--quiet", "origin")
    run("git", "fetch", "--quiet", "origin", f"+refs/heads/{coord}:refs/remotes/origin/{coord}")
    return {
        "base": run("git", "rev-parse", "origin/" + base),
        "coord": run("git", "rev-parse", "origin/" + coord),
        "locks": run("git", "ls-tree", "-r", "--name-only", "origin/" + coord, "--", ".agent-relay/locks"),
        "fallback": run("git", "ls-tree", "-r", "--name-only", "origin/" + coord, "--", ".agent-relay/messages"),
    }

def check_feed(name, endpoint):
    state = load(name)
    since = look_back(state)
    seen = state.get("seen", {})
    results = github(f"{endpoint}{'&' if '?' in endpoint else '?'}since={since}&per_page=100")
    changes = []
    for page in results:
        for item in page:
            identifier = str(item["id"])
            updated = item["updated_at"]
            summary = {
                key: item[key]
                for key in ("id", "number", "state", "title", "html_url", "updated_at", "author_association")
                if key in item
            }
            previous_item = seen.get(identifier)
            if name == "issues":
                body = (item.get("body") or "").encode()
                issue_version = [item["state"], item["title"], hashlib.sha256(body).hexdigest()]
                seen[identifier] = [updated, issue_version]
                if isinstance(previous_item, list) and previous_item[1] == issue_version:
                    continue
            else:
                if previous_item == updated:
                    continue
                seen[identifier] = updated
                body = item.get("body") or ""
                if own_tagged(body):
                    continue
                summary["preview"] = " ".join(body.split())[:220]
            changes.append(summary)
    seen = {key: value for key, value in seen.items()
            if isinstance((value[0] if isinstance(value, list) and value else value), str)
            and (value[0] if isinstance(value, list) and value else value) >= retention_cutoff}
    pending[name] = {"checked": stamp_iso, "seen": seen}
    return changes

def check_reviews():
    # Reviews have no repository-wide feed. A new one updates its PR, so read only those PRs.
    state = load("reviews")
    since = look_back(state)
    seen = state.get("seen", {})
    completed = state.get("completed", {})
    retry_after = state.get("retry_after", {})
    review_errors = state.get("review_errors", {})
    changes = []
    updated_prs = [
        (item["number"], item["updated_at"])
        for page in github(f"issues?state=all&since={since}&per_page=100")
        for item in page
        if "pull_request" in item
    ]
    # Bound the entire review pass, not each PR separately. Save progress and
    # keep the previous cutoff when a pass is incomplete, so no PR is lost.
    budget = float(os.environ.get("RELAY_REVIEW_BUDGET", "10"))
    if not 0 < budget <= 10:
        raise ValueError("RELAY_REVIEW_BUDGET must be greater than 0 and at most 10 seconds")
    deadline = time.monotonic() + budget
    incomplete = False
    pending_now = False
    resume_at = state.get("next_pr")
    if updated_prs and resume_at is not None:
        start = next((i for i, (number, _) in enumerate(updated_prs)
                      if str(number) == str(resume_at)), 0)
        updated_prs = updated_prs[start:] + updated_prs[:start]
    next_pr = None
    for index, (number, updated_at) in enumerate(updated_prs):
        if completed.get(str(number)) == updated_at:
            continue
        if retry_after.get(str(number), 0) > time.time():
            incomplete = True
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            incomplete = True
            pending_now = True
            next_pr = number
            break
        try:
            pages = github(f"pulls/{number}/reviews?per_page=100", timeout=remaining)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            error_type = type(error).__name__
            if review_errors.get(str(number)) != error_type:
                changes.append({"review_check_error": str(error), "pull_request": number})
            review_errors[str(number)] = error_type
            retry_after[str(number)] = time.time() + 60
            incomplete = True
            next_pr = updated_prs[(index + 1) % len(updated_prs)][0]
            continue
        if str(number) in review_errors:
            changes.append({"review_check_recovered": number})
        review_errors.pop(str(number), None)
        retry_after.pop(str(number), None)
        for page in pages:
            for item in page:
                body = item.get("body") or ""
                # Skip drafts, and the empty reviews that only carry inline comments.
                if item["state"] == "PENDING" or (item["state"] == "COMMENTED" and not body):
                    continue
                identifier = str(item["id"])
                version = [item["state"], hashlib.sha256(body.encode()).hexdigest()]
                previous = seen.get(identifier)
                previous_version = previous.get("version") if isinstance(previous, dict) else previous
                is_new = previous is None and (item.get("submitted_at") or "") >= since
                is_changed = previous is not None and previous_version != version
                seen[identifier] = {"version": version, "at": stamp_iso}
                if own_tagged(body):
                    continue
                if is_new or is_changed:
                    summary = {key: item[key] for key in ("id", "state", "html_url", "submitted_at", "author_association")}
                    changes.append({**summary, "preview": " ".join(body.split())[:220]})
        completed[str(number)] = updated_at
    if pending_now:
        changes.append({"review_checks_pending": True})
    # Older list-form entries predate timestamped pruning: retain them for one
    # day on first migration. Repeated reports are safer than dropping events.
    seen = {key: (value if isinstance(value, dict) else {"version": value, "at": stamp_iso})
            for key, value in seen.items()}
    seen = {key: value for key, value in seen.items() if value.get("at", "") >= retention_cutoff}
    pending["reviews"] = {"checked": state.get("checked", stamp_iso) if incomplete else stamp_iso,
                          "seen": seen, "completed": completed if incomplete else {},
                          "next_pr": next_pr,
                          "retry_after": retry_after if incomplete else {},
                          "review_errors": review_errors if incomplete else {}}
    return changes

def check_prs():
    return [
        {"number": row["number"], "head": row["head"]["sha"], "url": row["html_url"]}
        for page in github("pulls?state=open&per_page=100")
        for row in page
    ]

jobs = {
    "git": (check_git,),
    "issues": (check_feed, "issues", "issues?state=all"),
    "comments": (check_feed, "comments", "issues/comments"),
    "review_comments": (check_feed, "review_comments", "pulls/comments"),
    "reviews": (check_reviews,),
    "open_prs": (check_prs,),
}
if os.environ.get("RELAY_OFFLINE") == "1":
    jobs = {"git": jobs["git"]}

snapshot = load("snapshot")
previous_errors = snapshot.get("errors", {})
current_errors = {}
output = {}
with concurrent.futures.ThreadPoolExecutor() as pool:
    futures = {name: pool.submit(job[0], *job[1:]) for name, job in jobs.items()}
    for name, future in futures.items():
        try:
            result = future.result()
        except Exception as error:
            current_errors[name] = str(error)
            if previous_errors.get(name) != current_errors[name]:
                output[name + "_error"] = current_errors[name]
            continue
        if name in previous_errors:
            output[name + "_recovered"] = True
        if name in {"git", "open_prs"}:
            if snapshot.get(name) != result:
                if name != "git" or meaningful_git(snapshot.get(name), result):
                    output[name] = result
                snapshot[name] = result
        elif result:
            output[name] = result
snapshot["errors"] = current_errors
pending["snapshot"] = snapshot
if damaged:
    output["damaged_state_reset"] = damaged
if output:
    print(json.dumps({"checked": stamp_iso, **output}), flush=True)
# Save only after printing: an interrupted run may repeat events but never loses them.
for name, state in pending.items():
    save(name, state)
sys.exit(10 if output else 0)
