from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / ".github/scheduler.py"
spec = importlib.util.spec_from_file_location("scheduler", path)
scheduler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scheduler)
NOW = datetime(2026, 12, 16, 16, 3, tzinfo=timezone.utc)


def primary(minutes=3, status="completed", conclusion="success", title="APM Notifier"):
    return {"display_title": title, "created_at": (NOW - timedelta(minutes=minutes)).isoformat(),
            "status": status, "conclusion": conclusion}


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.report = Path(folder.name) / "report.md"
        self.output = Path(folder.name) / "output"
        self.enterContext(redirect_stdout(StringIO()))
        for mocked in (
            patch.object(scheduler, "REPORT", self.report),
            patch.dict(os.environ, GITHUB_OUTPUT=str(self.output), GITHUB_EVENT_NAME="schedule",
                       GITHUB_REPOSITORY="owner/notifier"),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_failover_without_success_or_active_scan(self):
        for runs in ([], [primary(8)], [primary(6)], [primary(conclusion="failure")],
                     [primary(conclusion="cancelled")], [primary(status="queued", conclusion=None)],
                     [primary(title="APM notification history"), primary(10)]):
            self.assertTrue(scheduler.scan_due(runs, NOW), runs)

    def test_skip_recent_primary_even_if_an_audit_is_newer(self):
        for run in (primary(), primary(status="in_progress", conclusion=None)):
            self.assertFalse(scheduler.scan_due([primary(1, title="APM notification history"), run], NOW))

    def test_api_outage_still_requests_backup(self):
        with patch.object(scheduler, "runs_api", side_effect=subprocess.TimeoutExpired("gh", 15)):
            scheduler.decide(NOW)
        self.assertEqual(self.output.read_text(), "scan=true\nreport=true\n")

    def test_manual_scan_can_verify_backup_and_report_is_once_a_month(self):
        page = {"total_count": 2, "workflow_runs": [
            {"id": 10, "conclusion": "success"}, {"id": 11, "conclusion": "failure"},
        ]}
        with patch.object(scheduler, "runs_api", return_value=page) as api:
            scheduler.write_report(NOW)
            self.assertEqual(api.call_count, 2)
            self.assertIn("| Primary | 2 | 1 | 1 |", self.report.read_text())
            self.assertIn("| Backup |", self.report.read_text())
            self.assertFalse(scheduler.report_due(NOW + timedelta(days=12)))
            self.assertTrue(scheduler.report_due(NOW + timedelta(days=16)))
            self.assertEqual(api.call_args.kwargs["created"], "2026-12-15T00:00:00Z..2026-12-15T23:59:59Z")
            scheduler.write_report(NOW)
            with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"):
                scheduler.decide(NOW)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(self.output.read_text(), "scan=true\nreport=false\n")

    def test_report_failure_does_not_publish_or_mark_month_complete(self):
        with patch.object(scheduler, "runs_api", side_effect=[
            {"total_count": 0, "workflow_runs": []}, {"total_count": 2, "workflow_runs": []}
        ]):
            with self.assertRaises(ValueError):
                scheduler.write_report(NOW)
        self.assertFalse(self.report.exists())
        self.assertTrue(scheduler.report_due(NOW))

    def test_daily_counts_include_all_pages_without_counting_repeated_ids_twice(self):
        runs = [{"id": i, "conclusion": "success"} for i in range(101)]
        with patch.object(scheduler, "runs_api", side_effect=[
            {"total_count": 101, "workflow_runs": runs[:100]},
            {"total_count": 101, "workflow_runs": runs[-2:]},
        ]):
            self.assertEqual(scheduler.daily_counts("monitor", "2026-12-15"), (101, 101, 0))

    def test_scheduled_healthy_primary_does_not_block_monthly_report(self):
        with patch.object(scheduler, "runs_api", return_value={"workflow_runs": [primary()]}):
            scheduler.decide(NOW)
        self.assertEqual(self.output.read_text(), "scan=false\nreport=true\n")
