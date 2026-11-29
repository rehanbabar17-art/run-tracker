# Run Tracker

Tracks how many times your other GitHub repositories' workflows run each day and at what times.

This tracker repo does **not** count its own runs. It polls the GitHub Actions API for the repos listed in `repos.json`, keeps detailed run history and the daily report in ignored local `private-data/`, and sends an **ntfy** notification after every poll. Keep this repository list limited to confirmed public repositories because the list itself is public.

All timestamps are in **Pakistan Standard Time (PKT, UTC+5)**.

## How it works

- The workflow is triggered by a **`repository_dispatch`** event of type `run-tracker-poll` (and can also be run manually).
- `poll_runs.py` queries each repo's `actions/runs` endpoint, appends new runs to `private-data/run-log.json`, rewrites `private-data/TODAY.md`, and sends an ntfy notification.

## ntfy notifications

After every poll, a notification is posted to your configured ntfy topic, showing:

- repos tracked
- new runs since the previous tracker poll
- total runs today
- total runs since inception across all tracked repositories
- Backblaze B2 upload and download attempts made today
- per-repo breakdown: run count + last run time (PKT)

The poll delta uses the previous `poll-runs.yml` workflow run as its time
boundary. This avoids counting the first 100 API results from every repository
as new when GitHub Actions starts on a fresh runner. The inception total comes
from GitHub's per-repository workflow-run totals, so it does not require
publishing the detailed private run log.

The topic is set via the **`NTFY_TOPIC`** repository secret (not stored in code).

## Repository-list reconciliation

On each poll, `poll_runs.py` reconciles `repos.json` against the complete, paginated list of owned repos visible to the configured GitHub token. Names absent from that list are removed and newly listed repos are added. If GitHub cannot return the inventory, the existing list is left unchanged.

## Setup

### Secrets

| Secret | Purpose |
|--------|---------|
| `REPO_ACCESS_TOKEN` | PAT with `repo` scope for cross-repo API access |
| `NTFY_TOPIC` | ntfy.sh topic name for notifications |

### cron-job.org

1. Create a PAT with `repo` scope and add it as `REPO_ACCESS_TOKEN`.
2. Create the job:
   - **URL**: `https://api.github.com/repos/<owner>/run-tracker/dispatches`
   - **Method**: `POST`
   - **Headers**: `Accept: application/vnd.github+json`, `Authorization: Bearer <PAT>`, `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
   - **Body**: `{"event_type":"run-tracker-poll"}`
   - **Schedule**: your preferred cron
3. For the **last run of the day**, use body:
   `{"event_type":"run-tracker-poll","client_payload":{"last_run_of_day":true}}`

## Files

- `repos.json` — list of owner/repo targets to track
- `poll_runs.py` — polling script (run locally with `gh` authenticated)
- `private-data/run-log.json` — local full run history (ignored by Git)
- `private-data/TODAY.md` — local daily report (ignored by Git)

The GitHub Actions workflow does not persist detailed run history or reports; its filesystem is temporary. For durable private history, set `RUN_TRACKER_PRIVATE_DIR` to a private directory on a trusted machine and run the tracker there. Public Actions logs may still show tracker job timing.

## Local usage

```bash
gh auth login
NTFY_TOPIC=<your-topic> python poll_runs.py
```
