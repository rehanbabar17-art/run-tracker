#!/usr/bin/env python3
"""Poll GitHub Actions runs of other repos and maintain a daily run log.

The tracker repo never records its own runs. It queries the GitHub API for
the repos listed in repos.json, appends any new workflow runs to run-log.json
(unique by run id), and rewrites TODAY.md with today's summary.

Environment variables
---------------------
NTFY_TOPIC       ntfy topic for notifications (required; set it in the environment)
"""

import base64
import json
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPOS_FILE = ROOT / "repos.json"
# Detailed run data is intentionally kept out of the public repository.
PRIVATE_DATA_DIR = Path(os.environ.get("RUN_TRACKER_PRIVATE_DIR", ROOT / "private-data"))
LOG_FILE = PRIVATE_DATA_DIR / "run-log.json"
TODAY_FILE = PRIVATE_DATA_DIR / "TODAY.md"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
PER_PAGE = 100
NTFY_TIMEOUT = 10
GITHUB_API_TIMEOUT = 20
B2_FETCH_WORKERS = 8

FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled"}

PKT = ZoneInfo("Asia/Karachi")  # Pakistan Standard Time (UTC+5)


def now_pkt() -> datetime:
    """Current time in Pakistan Standard Time."""
    return datetime.now(PKT)


def tracker_repo() -> str:
    """Return the full name of this tracker repo (owner/repo), or empty string."""
    val = os.environ.get("GITHUB_REPOSITORY")
    if val:
        return val
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
        m = re.search(r"[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
        return m.group(1) if m else ""
    except Exception:
        return ""


# ── ntfy ──────────────────────────────────────────────────────────────────────

def send_ntfy(title: str, message: str) -> bool:
    if not NTFY_TOPIC:
        return False
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    try:
        req = urllib.request.Request(
            url,
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": "default", "Tags": "robot,github"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=NTFY_TIMEOUT) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"ntfy error: {e}", file=sys.stderr)
        return False


def pkt_time(iso: str) -> str:
    """Format an ISO timestamp (UTC) as HH:MM in Pakistan Standard Time."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(PKT)
        return dt.strftime("%H:%M")
    except (ValueError, TypeError):
        return (iso or "")[11:16]


def pkt_date(iso: str) -> str:
    """Return the Pakistan Standard Time date (YYYY-MM-DD) of a UTC timestamp."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(PKT)
        return dt.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return (iso or "")[:10]


# ── gh api ────────────────────────────────────────────────────────────────────

_CACHED_TOKEN: str | None = None


def resolve_github_token() -> str:
    """Return the GitHub API token from env or gh CLI."""
    global _CACHED_TOKEN
    if _CACHED_TOKEN is not None:
        return _CACHED_TOKEN
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        try:
            res = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                token = res.stdout.strip()
        except Exception:
            pass
    _CACHED_TOKEN = token
    return token


def gh_api(path: str):
    token = resolve_github_token()
    if token:
        url = f"https://api.github.com/{path.lstrip('/')}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "run-tracker",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=GITHUB_API_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="ignore")[:200]
            except Exception:
                pass
            print(f"  error querying {path}: HTTP {e.code} {body}", file=sys.stderr)
            return None
        except Exception as e:
            print(f"  error querying {path}: {e}", file=sys.stderr)
            return None

    env = dict(os.environ)
    result = subprocess.run(
        ["gh", "api", path],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        print(f"  error querying {path}: {result.stderr.strip()}", file=sys.stderr)
        return None
    return json.loads(result.stdout)


# ── file helpers ──────────────────────────────────────────────────────────────

def load_log() -> list:
    PRIVATE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists():
        return json.loads(LOG_FILE.read_text())
    return []


def save_log(runs: list) -> None:
    PRIVATE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text(json.dumps(runs, indent=2) + "\n")


def load_repos() -> list:
    if REPOS_FILE.exists():
        return json.loads(REPOS_FILE.read_text())
    return []


def save_repos(repos: list) -> None:
    REPOS_FILE.write_text(json.dumps(sorted(repos), indent=2) + "\n")


def is_failed(run: dict) -> bool:
    """Return True if a run concluded with failure/timed_out/cancelled."""
    return (run.get("conclusion") or run.get("status") or "") in FAILED_CONCLUSIONS


# ── Backblaze B2 attempt tracking ─────────────────────────────────────────────

def parse_workflow_b2_steps(yaml_text: str) -> tuple[bool, dict[str, set[str]]]:
    """Inspect a workflow YAML and classify which steps perform B2 downloads/uploads."""
    if not re.search(r"B2_KEY_ID|B2_BUCKET|B2_APPLICATION_KEY|backblazeb2|\bb2:", yaml_text, re.I):
        return False, {}

    step_ops: dict[str, set[str]] = {}
    lines = yaml_text.splitlines()
    in_steps = False
    steps_indent = 0
    current_step = None
    steps_list = []

    for line in lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)

        if re.match(r"^steps\s*:", stripped):
            in_steps = True
            steps_indent = indent
            current_step = None
            continue

        if in_steps:
            if indent <= steps_indent and not stripped.startswith("-"):
                in_steps = False
                current_step = None
                continue
            if stripped.startswith("- ") and indent >= steps_indent:
                if current_step is None or indent <= current_step["indent"]:
                    current_step = {"indent": indent, "name": "", "body": [stripped[2:]]}
                    steps_list.append(current_step)
                    m = re.match(r"^name\s*:\s*(.+)$", stripped[2:].strip())
                    if m:
                        current_step["name"] = m.group(1).strip().strip("'\"")
                    continue
            if current_step is not None:
                current_step["body"].append(stripped)
                if not current_step["name"]:
                    m = re.match(r"^name\s*:\s*(.+)$", stripped)
                    if m:
                        current_step["name"] = m.group(1).strip().strip("'\"")

    for step in steps_list:
        name = step["name"]
        body = "\n".join(step["body"])
        ops: set[str] = set()

        # Skip local-only cleanup, cache restore, or local history clear steps
        if re.search(r"B2_COMMAND\s*:\s*clear-history|\bb2:clear-history\b", body, re.I):
            continue
        if re.search(r"cleanup|remove temporary|restore legacy cache", name, re.I):
            continue

        # Explicit download commands
        if re.search(
            r"B2_COMMAND\s*:\s*download|\bb2:(download|verify)\b|b2_sync\.\w+\s+download|b2_client\.py\s+download",
            body,
            re.I,
        ):
            ops.add("download")

        # Explicit upload commands
        if re.search(
            r"B2_COMMAND\s*:\s*upload|\bb2:(upload|reset-state|migrate-from-mega)\b|b2_sync\.\w+\s+upload|b2_client\.py\s+upload",
            body,
            re.I,
        ):
            ops.add("upload")

        if re.search(r"\bb2:move-root-to-folder\b", body, re.I):
            ops.update({"download", "upload"})

        # Combined app step: step explicitly injects B2 credentials into its own env
        if not ops and re.search(r"B2_KEY_ID|B2_BUCKET|B2_APPLICATION_KEY", body, re.I):
            ops.update({"download", "upload"})

        # Fallback: step name explicitly mentions B2 / Backblaze
        if not ops and re.search(r"\bB2\b|Backblaze", name, re.I):
            if re.search(r"download|restore|verify|fetch|pull", name, re.I):
                ops.add("download")
            if re.search(r"upload|persist|push|save|clear|reset|sync", name, re.I):
                ops.add("upload")

        if ops and name:
            step_ops[name] = ops

    return True, step_ops


def classify_step_fallback(step_name: str) -> set[str]:
    """Fallback classifier by step name alone if workflow YAML could not be fetched."""
    if not re.search(r"\bB2\b|Backblaze", step_name, re.I):
        return set()
    if re.search(r"cleanup|remove temporary|restore legacy cache|install b2", step_name, re.I):
        return set()
    ops: set[str] = set()
    if re.search(r"download|restore|verify|fetch|pull", step_name, re.I):
        ops.add("download")
    if re.search(r"upload|persist|push|save|clear|reset", step_name, re.I):
        ops.add("upload")
    return ops


def fetch_workflow_b2_map(runs_today: list[dict]) -> dict[tuple[str, str], tuple[bool, dict[str, set[str]]]]:
    """Fetch and classify each unique (repo, workflow_path) seen in today's runs."""
    unique_workflows = sorted({
        (r["repo"], r.get("workflow_path", ""))
        for r in runs_today
        if r.get("workflow_path")
    })
    results: dict[tuple[str, str], tuple[bool, dict[str, set[str]]]] = {}

    def _load(item: tuple[str, str]):
        repo, wf_path = item
        data = gh_api(f"repos/{repo}/contents/{wf_path}")
        if not data or not data.get("content"):
            return item, (False, {})
        try:
            yaml_text = base64.b64decode(data["content"]).decode("utf-8", errors="ignore")
        except Exception:
            return item, (False, {})
        return item, parse_workflow_b2_steps(yaml_text)

    if not unique_workflows:
        return results

    with ThreadPoolExecutor(max_workers=B2_FETCH_WORKERS) as pool:
        for item, parsed in pool.map(_load, unique_workflows):
            results[item] = parsed
    return results


def count_b2_attempts_today(runs_today: list[dict]) -> dict[str, int]:
    """Count Backblaze B2 upload and download attempts made across today's runs."""
    summary = {
        "downloads": 0,
        "uploads": 0,
        "download_failed": 0,
        "upload_failed": 0,
    }
    if not runs_today:
        return summary

    wf_map = fetch_workflow_b2_map(runs_today)
    b2_runs = [
        r for r in runs_today
        if wf_map.get((r["repo"], r.get("workflow_path", "")), (False, {}))[0]
    ]
    if not b2_runs:
        return summary

    def _inspect_run(run: dict) -> dict[str, int]:
        counts = {"downloads": 0, "uploads": 0, "download_failed": 0, "upload_failed": 0}
        repo = run["repo"]
        run_id = run["run_id"]
        _, step_ops_map = wf_map.get((repo, run.get("workflow_path", "")), (False, {}))
        data = gh_api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
        if not data:
            return counts

        for job in data.get("jobs", []):
            for step in job.get("steps", []):
                status = step.get("status") or ""
                conclusion = step.get("conclusion") or ""
                # Only count steps that actually ran / started (never skipped or queued)
                if conclusion == "skipped" or status == "queued":
                    continue
                if not step.get("started_at") and status != "in_progress":
                    continue

                step_name = step.get("name") or ""
                ops = step_ops_map.get(step_name)
                if ops is None:
                    ops = classify_step_fallback(step_name)
                if not ops:
                    continue

                step_failed = conclusion in FAILED_CONCLUSIONS
                if "download" in ops:
                    counts["downloads"] += 1
                    if step_failed:
                        counts["download_failed"] += 1
                if "upload" in ops:
                    counts["uploads"] += 1
                    if step_failed:
                        counts["upload_failed"] += 1
        return counts

    with ThreadPoolExecutor(max_workers=B2_FETCH_WORKERS) as pool:
        futures = [pool.submit(_inspect_run, run) for run in b2_runs]
        for fut in as_completed(futures):
            try:
                c = fut.result()
                for k in summary:
                    summary[k] += c[k]
            except Exception as e:
                print(f"  error counting B2 attempts: {e}", file=sys.stderr)

    return summary


def format_b2_summary(b2_counts: dict[str, int]) -> str:
    """Format the Backblaze B2 upload/download summary line."""
    dl = b2_counts.get("downloads", 0)
    ul = b2_counts.get("uploads", 0)
    dl_fail = b2_counts.get("download_failed", 0)
    ul_fail = b2_counts.get("upload_failed", 0)

    ul_part = f"{ul} upload(s)" + (f" ({ul_fail} failed)" if ul_fail else "")
    dl_part = f"{dl} download(s)" + (f" ({dl_fail} failed)" if dl_fail else "")
    return f"B2 attempts today: {ul_part}, {dl_part}"


# ── fetch workflow runs ───────────────────────────────────────────────────────

def fetch_recent_runs(repo: str) -> tuple[list, int]:
    today = now_pkt().strftime("%Y-%m-%d")
    runs: list[dict] = []
    total_count = 0

    for page in range(1, 4):
        data = gh_api(f"repos/{repo}/actions/runs?per_page={PER_PAGE}&page={page}")
        if not data:
            break
        if page == 1:
            total_count = int(data.get("total_count", 0))
        batch = data.get("workflow_runs", [])
        if not batch:
            break
        for run in batch:
            runs.append({
                "repo": repo,
                "run_id": run["id"],
                "run_number": run["run_number"],
                "workflow": run.get("name") or run.get("display_title") or "unknown",
                "workflow_path": run.get("path") or "",
                "event": run.get("event", ""),
                "status": run.get("status", ""),
                "conclusion": run.get("conclusion", ""),
                "created_at": run.get("created_at", ""),
                "actor": (run.get("actor") or {}).get("login", ""),
            })
        # Only paginate further if the entire page is still from today (PKT)
        if len(batch) < PER_PAGE or pkt_date(batch[-1].get("created_at", "")) < today:
            break

    return runs, total_count or len(runs)


def previous_poll_time() -> str | None:
    """Return the start time of the previous tracker workflow run."""
    repository = tracker_repo()
    current_run_id = os.environ.get("GITHUB_RUN_ID")
    if not repository or not current_run_id:
        return None
    data = gh_api(
        f"repos/{repository}/actions/workflows/poll-runs.yml/runs?per_page=100"
    )
    if not data:
        return None
    for workflow_run in data.get("workflow_runs", []):
        if str(workflow_run.get("id")) == current_run_id:
            continue
        if workflow_run.get("status") == "completed":
            return workflow_run.get("run_started_at") or workflow_run.get("created_at")
    return None


def created_after(iso: str, cutoff: str | None) -> bool:
    """Return whether an ISO timestamp is after the optional poll cutoff."""
    if not cutoff:
        return True
    try:
        created = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        boundary = datetime.fromisoformat(cutoff.replace("Z", "+00:00"))
        return created > boundary
    except (ValueError, TypeError):
        return iso > cutoff


# ── update TODAY.md ──────────────────────────────────────────────────────────

def update_today(runs: list, tracked_repos: list, b2_counts: dict[str, int] | None = None) -> None:
    today = now_pkt().strftime("%Y-%m-%d")
    todays = sorted(
        [r for r in runs if pkt_date(r.get("created_at", "")) == today],
        key=lambda r: r.get("created_at", ""),
    )
    failed_todays = [r for r in todays if is_failed(r)]
    failed_by_repo: dict[str, list] = {}
    for r in failed_todays:
        failed_by_repo.setdefault(r["repo"], []).append(r)

    by_repo: dict[str, list] = {}
    for run in todays:
        by_repo.setdefault(run["repo"], []).append(run)

    total_failed = len(failed_todays)
    lines = [
        "# Today's Runs",
        "",
        f"Updated at: {now_pkt().strftime('%Y-%m-%d %H:%M:%S')} PKT",
        f"Date: {today}",
        "",
        f"**Total runs today: {len(todays)}**" + (f" ({total_failed} failed)" if total_failed else ""),
    ]
    if b2_counts is not None:
        lines.append(f"**{format_b2_summary(b2_counts)}**")
    lines += [
        "",
        "## By repo",
        "",
    ]
    for repo in sorted(tracked_repos):
        runs_in_repo = by_repo.get(repo, [])
        if runs_in_repo:
            fails = sum(1 for r in runs_in_repo if is_failed(r))
            tag = f" ({fails} failed)" if fails else ""
            lines.append(f"- `{repo}`: {len(runs_in_repo)} run(s){tag}")
        else:
            lines.append(f"- `{repo}`: 0 run(s) · not run today")

    # ── failed runs detail ────────────────────────────────────────────────
    if failed_todays:
        lines += ["", "## Failures", ""]
        for repo in sorted(failed_by_repo):
            short = repo.split("/")[-1]
            for r in failed_by_repo[repo]:
                label = r.get("workflow") or "unknown workflow"
                run_url = f"https://github.com/{repo}/actions/runs/{r['run_id']}"
                lines.append(
                    f"- ❌ {pkt_time(r['created_at'])} PKT · `{short}` · {label} · "
                    f"{r.get('event') or '?'} · {r.get('conclusion') or r.get('status') or '?'} · "
                    f"[view run]({run_url})"
                )

    # ── all run times ─────────────────────────────────────────────────────
    lines += ["", "## Run times (PKT)", ""]
    if todays:
        for run in todays:
            label = run.get("workflow") or "unknown workflow"
            tag = " ❌" if is_failed(run) else ""
            lines.append(
                f"- {pkt_time(run['created_at'])} · `{run['repo']}` · {label} · "
                f"{run.get('event') or '?'} · {run.get('conclusion') or run.get('status') or '?'}{tag}"
            )
    else:
        lines.append("- No runs recorded yet today.")

    PRIVATE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    TODAY_FILE.write_text("\n".join(lines) + "\n")


# ── repo discovery ───────────────────────────────────────────────────────────

def discover_repos() -> tuple[list, list]:
    """Reconcile repos.json with all repos currently owned and visible to the token."""
    current = set(load_repos())
    self_repo = tracker_repo()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
    result = subprocess.run(
        [
            "gh", "api", "--paginate", "--jq", ".[].full_name",
            "user/repos?per_page=100&affiliation=owner&sort=updated&direction=desc",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        print(f"  error listing owned repos: {result.stderr.strip()}", file=sys.stderr)
        return [], []
    all_owned = {name.strip() for name in result.stdout.splitlines() if name.strip()}
    if self_repo:
        all_owned.discard(self_repo)
    added = sorted(all_owned - current)
    removed = sorted(current - all_owned)
    if added or removed:
        save_repos(sorted(all_owned))
    return added, removed


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    # Always discover new repos before polling so they are included immediately.
    added, removed = discover_repos()
    if added:
        print(f"Discovered {len(added)} new repo(s): {', '.join(added)}")
    if removed:
        print(f"Removed {len(removed)} repo(s) absent from GitHub: {', '.join(removed)}")
    if not added and not removed:
        print("No new repos found this poll.")

    repos = load_repos()
    all_existing = load_log()
    # Preserve historical data privately, but exclude removed repos from outputs.
    active_repos = set(repos)
    by_id = {r["run_id"]: r for r in all_existing}
    new_runs = []
    total_runs_since_inception = 0
    updated = 0
    poll_cutoff = previous_poll_time()

    print(f"Polling {len(repos)} repos...")
    for repo in repos:
        fetched_runs, repo_total = fetch_recent_runs(repo)
        total_runs_since_inception += repo_total
        for run in fetched_runs:
            rid = run["run_id"]
            if rid in by_id:
                stored = by_id[rid]
                if (
                    stored.get("conclusion") != run["conclusion"]
                    or stored.get("status") != run["status"]
                    or (run.get("workflow_path") and not stored.get("workflow_path"))
                ):
                    stored["conclusion"] = run["conclusion"]
                    stored["status"] = run["status"]
                    if run.get("workflow_path"):
                        stored["workflow_path"] = run["workflow_path"]
                    updated += 1
            else:
                by_id[rid] = run
                if created_after(run.get("created_at", ""), poll_cutoff):
                    new_runs.append(run)

    print(f"Found {len(new_runs)} new run(s), refreshed {updated} existing.")
    all_existing = sorted(by_id.values(), key=lambda r: (r.get("created_at") or "", r["repo"]))
    save_log(all_existing)
    existing = [r for r in all_existing if r.get("repo") in active_repos]

    # ── today summary & Backblaze B2 counts ───────────────────────────────
    today = now_pkt().strftime("%Y-%m-%d")
    todays = sorted(
        [r for r in existing if pkt_date(r.get("created_at", "")) == today],
        key=lambda r: r.get("created_at", ""),
    )
    b2_counts = count_b2_attempts_today(todays)
    print(format_b2_summary(b2_counts))

    update_today(existing, repos, b2_counts=b2_counts)

    total_failed = sum(1 for r in todays if is_failed(r))

    lines = [
        f"Repos tracked: {len(repos)}",
        f"New runs this poll: {len(new_runs)}",
        f"Total runs today: {len(todays)}" + (f" ({total_failed} failed)" if total_failed else ""),
        f"Total runs since inception: {total_runs_since_inception}",
        format_b2_summary(b2_counts),
        "",
        "Per repo:",
    ]
    by_repo: dict[str, list] = {}
    for run in todays:
        by_repo.setdefault(run["repo"], []).append(run)

    for repo in sorted(repos):
        short = repo.split("/")[-1]
        runs_in_repo = by_repo.get(repo, [])
        if not runs_in_repo:
            lines.append(f"- ⚪ {short}: not run today")
            continue
        fails = [r for r in runs_in_repo if is_failed(r)]
        last = runs_in_repo[-1]
        marker = "❌" if fails else "✅"
        line = (
            f"- {marker} {short}: {len(runs_in_repo)} run(s)"
            f" · last {pkt_time(last['created_at'])} PKT"
        )
        if fails:
            line += f" · {len(fails)} failed @ {', '.join(pkt_time(f['created_at']) for f in fails)}"
        lines.append(line)

    # ── failed runs detail (capped: ntfy turns oversized bodies into a
    # file attachment, so only the newest few failures get full links) ────
    failed_todays = sorted(
        (r for r in todays if is_failed(r)),
        key=lambda r: r.get("created_at", ""),
        reverse=True,
    )
    fail_detail_prefix = ["", "Failed:", ""]
    fail_detail_lines = []
    max_fail_details = 8
    for r in failed_todays[:max_fail_details]:
        short = r["repo"].split("/")[-1]
        label = r.get("workflow") or "unknown workflow"
        run_url = f"https://github.com/{r['repo']}/actions/runs/{r['run_id']}"
        fail_detail_lines.append(
            f"- ❌ {pkt_time(r['created_at'])} PKT · {short} · {label} · "
            f"{r.get('conclusion') or r.get('status') or '?'} · {run_url}"
        )
    hidden = len(failed_todays) - len(fail_detail_lines)
    if hidden > 0:
        fail_detail_lines.append(f"- … and {hidden} more failed run(s) — full list in TODAY.md")
    if fail_detail_lines:
        lines += fail_detail_prefix + fail_detail_lines

    # ── send ntfy ─────────────────────────────────────────────────────────
    title = f"Run Tracker · {today} · {len(todays)} run(s)" + (f" · {total_failed} failed" if total_failed else "")
    message = "\n".join(lines)
    if send_ntfy(title, message):
        print(f"ntfy sent to {NTFY_TOPIC}")
    else:
        print("ntfy send failed")


if __name__ == "__main__":
    main()
