"""Decide when the independent GitHub schedule needs to run a scan."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlencode


REPORT = Path(".github/scheduler-status.md")
SCAN_NAME = "APM Notifier"


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def scan_due(runs, now):
    # Ignore successful history reads and failed or cancelled scans. A queued
    # dispatch may never start. An actual scan has its own seven-minute limit.
    for run in runs:
        if run["display_title"] != SCAN_NAME:
            continue
        age = now - timestamp(run["created_at"])
        if not timedelta(0) <= age < timedelta(minutes=6):
            continue
        if run["status"] == "in_progress" or run["conclusion"] == "success":
            return False
    return True


def report_due(now):
    marker = f"Report month: {now:%Y-%m}"
    return not REPORT.exists() or marker not in REPORT.read_text().splitlines()


def runs_api(workflow, **filters):
    query = urlencode({"branch": "main", **filters})
    url = f'repos/{os.environ["GITHUB_REPOSITORY"]}/actions/workflows/{workflow}.yml/runs?{query}'
    result = subprocess.run(["gh", "api", url], check=True, capture_output=True, timeout=15)
    return json.loads(result.stdout)


def decide(now):
    due = True
    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
        try:
            runs = runs_api("monitor", event="workflow_dispatch", per_page=20)["workflow_runs"]
            due = scan_due(runs, now)
        except (subprocess.SubprocessError, ValueError, KeyError, TypeError, OSError):
            print("::warning::Primary status unavailable. Running the backup.")
    print("Starting a backup scan." if due else "Recent primary scan found. Skipping duplicate work.")
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"scan={str(due).lower()}", file=output)
        print(f"report={str(report_due(now)).lower()}", file=output)


def daily_counts(workflow, window):
    # Count outcomes from the same pages. Separately filtered GitHub totals
    # can disagree even for a completed day.
    counts = {}
    for page in range(1, 11):
        data = runs_api(workflow, created=window, per_page=100, page=page)
        for run in data["workflow_runs"]:
            counts[run["id"]] = run["conclusion"]
        if len(counts) == data["total_count"]:
            return len(counts), list(counts.values()).count("success"), list(counts.values()).count("failure")
        if not data["workflow_runs"]:
            break
    raise ValueError("Incomplete daily scheduler history")


def write_report(now):
    if not report_due(now):
        return
    day = now.date() - timedelta(days=1)
    window = f"{day}T00:00:00Z..{day}T23:59:59Z"
    lines = [
        "# APM Notifier scheduler status", "", f"Report month: {now:%Y-%m}", "",
        f"Workflow activity for {day} UTC on the main branch.", "",
        "| Workflow | Runs created | Successful | Failed |",
        "| --- | ---: | ---: | ---: |",
    ]
    for workflow, label in (("monitor", "Primary"), ("backup", "Backup")):
        total, success, failed = daily_counts(workflow, window)
        lines.append(f"| {label} | {total} | {success} | {failed} |")
    lines.extend([
        "", "Counts include manual runs, history checks and skipped duplicate scans. "
        "They measure workflow activity. See each run summary for source coverage.",
        "", f"[View recent runs](https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions)", "",
    ])
    REPORT.write_text("\n".join(lines))


if __name__ == "__main__":
    now = datetime.now(timezone.utc)
    {"decide": decide, "report": write_report}[sys.argv[1]](now)
