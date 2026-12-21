from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from apm_notifier.config import load_sources, PROJECT_ROOT
from apm_notifier.eightfold import search_jobs
from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Job
from apm_notifier.monitor import Monitor
from apm_notifier.notify import NotificationOutcome
from apm_notifier.state import StateStore


SOURCE = next(s for s in load_sources(PROJECT_ROOT / "config/sources.json") if s.id == "nvidia")
TITLE = "Product Marketing Intern - Summer 2027"
DEGREE = "A bachelor's degree is welcome. " + "Work with the product team to plan new launches. " * 7


def card(number):
    return {"title": TITLE, "locationsText": "Toronto, Canada", "bulletFields": [f"JR{number}"],
            "externalPath": f"/job/Toronto/PM_JR{number}"}


def result(url, data):
    return FetchResult(url, url, "application/json", json.dumps(data))


def position(number):
    return {"id": number, "name": TITLE, "atsJobId": f"JR{number}", "standardizedLocations": ["Toronto, ON, CA"]}


class NvidiaTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.client = Mock(timeout_seconds=5, cache_dir=self.folder)
        self.store = StateStore(self.folder / "state.db")
        self.addCleanup(self.store.close)
        self.notifier = Mock(configured_channels=("Telegram",))
        self.notifier.send_job.return_value = NotificationOutcome(True)
        self.monitor = Monitor((SOURCE,), self.client, RoleFilter(2027, (2026,)),
                               self.store, self.notifier, 1, True)

    def workday(self, url, rows, total=None):
        return result(url, {"total": len(rows) if total is None else total, "jobPostings": rows})

    def test_history_skips_only_delivered_requisitions_and_sends_new_once(self):
        prev = Job("nvidia", "NVIDIA", TITLE, "https://jobs.nvidia.com/careers/job/91", requisition_id="JR1")
        self.store.record_jobs((prev,))
        self.store.mark_notified(prev)
        paths = []
        def fetch(url, *args, **kwargs):
            if url.endswith("/jobs"):
                return self.workday(url, [card(1), card(2)])
            paths.append(url)
            return result(url, {"jobPostingInfo": {"jobReqId": "JR2", "jobDescription": DEGREE}})
        self.client.fetch.side_effect = fetch
        self.assertEqual(self.monitor.run_once().alerts_delivered, 1)
        self.assertEqual(self.monitor.run_once().alerts_delivered, 0)
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].endswith("_JR2"))
        self.notifier.send_job.assert_called_once()
        self.assertEqual(self.store.job_counts(), (2, 0))

    def test_exact_official_backup_must_verify_id_and_qualifications(self):
        def fetch(url, *args, **kwargs):
            if url.endswith("/jobs"):
                return self.workday(url, [card(1)])
            if "myworkdayjobs.com" in url:
                raise FetchError("HTTP Error 429")
            params = parse_qs(urlsplit(url).query)
            if "position_details" in url:
                data = {"atsJobId": detail_id, "jobDescription": description}
            else:
                self.assertEqual(params["query"], ["JR1"])
                data = {"count": 1, "positions": [position(1)]}
            return result(url, {"status": 200, "data": data})

        self.client.fetch.side_effect = fetch
        for detail_id, description, success, count in (
            ("JR2", DEGREE, False, 0), ("JR1", "snippet", False, 0),
            ("JR1", "MBA required. " + DEGREE, True, 0),
            ("JR1", "Active security clearance required. " + DEGREE, True, 0), ("JR1", DEGREE, True, 1),
        ):
            with self.subTest(detail_id=detail_id, description=description[:20]):
                checked = self.monitor._check_source(SOURCE)
                self.assertEqual(checked.succeeded, success, checked.errors)
                self.assertEqual(len(checked.jobs), count)
                self.assertEqual(self.client.fetch.call_count, 4)
                self.client.fetch.reset_mock()

    def test_deferred_posting_survives_rotation_and_newer_roles_are_not_blocked(self):
        source = replace(SOURCE, request_bodies=(json.dumps({"offset": 0, "limit": 1,
                                      "appliedFacets": {"workerSubType": ["campus"]}, "searchText": ""}),))
        rows = [dict(card(i), title="Software Engineer Intern") for i in range(7)]
        blocked = True
        searches = []
        def fetch(url, *args, **kwargs):
            if url.endswith("/jobs"):
                query = json.loads(kwargs["body"])
                searches.append(query["searchText"] or query["offset"])
                if query["searchText"]:
                    return self.workday(url, [rows[2]])
                return self.workday(url, [rows[query["offset"]]], len(rows))
            if "jobs.nvidia.com" in url or (url.endswith("_JR2") and blocked):
                raise FetchError("429")
            return result(url, {"jobPostingInfo": {"jobDescription": DEGREE}})
        self.client.fetch.side_effect = fetch
        self.assertTrue(self.monitor._check_source(source).succeeded)
        searches.clear()
        rows[2] = card(2)
        rows[0] = card(0)
        checked = self.monitor._check_source(source)
        self.assertFalse(checked.succeeded)
        self.assertEqual([j.role_key[1] for j in checked.jobs], ["req:JR0"])
        self.assertEqual(searches, [0, 1, 2])
        path = self.folder / "workday-nvidia.json"
        self.assertEqual(json.loads(path.read_text())["pending"], {"JR2": 2})
        blocked = False
        searches.clear()
        checked = self.monitor._check_source(source)
        self.assertTrue(checked.succeeded, checked.errors)
        self.assertEqual(searches, [0, 1, 3, "JR2"])
        self.assertIn("req:JR2", [j.role_key[1] for j in checked.jobs])
        self.assertEqual(json.loads(path.read_text())["pending"], {})

    def test_interrupted_workday_keeps_unverified_id_across_another_outage(self):
        path = self.folder / "workday-nvidia.json"
        # Start with a completed baseline. Neither outage should advance it.
        self.client.fetch.side_effect = lambda url, *a, **kw: self.workday(
            url, [dict(card(1), title="Software Engineer Intern")])
        self.assertTrue(self.monitor._check_source(SOURCE).succeeded)
        baseline = json.loads(path.read_text())
        def fetch(url, *args, **kwargs):
            if url.endswith("/jobs") and first_scan and json.loads(kwargs["body"])["offset"] == 0:
                return self.workday(url, [card(2)], 2)
            if "jobs.nvidia.com" in url and "query=&" in url:
                row = dict(position(3), name="Software Engineer")
                return result(url, {"status": 200, "data": {"count": 1, "positions": [row]}})
            raise FetchError("429")
        self.client.fetch.side_effect = fetch
        for first_scan in (True, False):
            checked = self.monitor._check_source(SOURCE)
            self.assertFalse(checked.succeeded)
            self.assertIn("NVIDIA backup did not verify all failed descriptions", checked.errors)
            data = json.loads(path.read_text())
            self.assertEqual(data["pending"], {"JR2": 0})
            self.assertEqual(data["first"], baseline["first"])
            self.assertEqual(data["next"], baseline["next"])

    def test_community_does_not_spend_requests_on_delivered_nvidia_roles(self):
        source = replace(SOURCE, id="summer-2027-community-backcheck", verify_job_links=True)
        job = Job(source.id, "NVIDIA", TITLE, "https://nvidia.wd5.myworkdayjobs.com/site/job/PM_JR2")
        self.monitor._notified = frozenset({("nvidia", "req:JR2")})
        self.monitor._source_jobs = Mock(return_value=[job])
        checked = self.monitor._check_source(source)
        self.assertTrue(checked.succeeded, checked.errors)
        self.client.url_exists.assert_not_called()
        self.client.fetch.assert_not_called()

    def test_directory_backup_skips_delivered_and_keeps_later_eligible_match(self):
        self.monitor._notified = frozenset({("nvidia", "req:JR1")})
        details = []
        def fetch(url, *args, **kwargs):
            if url.endswith("/jobs"):
                raise FetchError("429")
            if "position_details" in url:
                n = parse_qs(urlsplit(url).query)["position_id"][0]
                details.append(n)
                if n == "2":
                    raise FetchError("429")
                data = {"atsJobId": "JR" + n, "jobDescription": DEGREE}
            else:
                data = {"count": 3, "positions": [position(n) for n in (1, 2, 3)]}
            return result(url, {"status": 200, "data": data})
        self.client.fetch.side_effect = fetch
        checked = self.monitor._check_source(SOURCE)
        self.assertFalse(checked.succeeded)
        self.assertEqual(details, ["2", "3"])
        self.assertEqual([j.role_key[1] for j in checked.jobs], ["req:JR3"])
        self.assertIn("JR2", checked.errors[-1])

    def test_interrupted_directory_visits_unread_pages_first_but_rechecks_every_id(self):
        offsets = []
        def fetch(url):
            offset = int(parse_qs(urlsplit(url).query)["start"][0])
            offsets.append(offset)
            if offsets == [0, 2, 4] and fail:
                raise FetchError("429")
            rows = [dict(position(n), name="Software Engineer") for n in range(offset, min(7, offset + 2))]
            return result(url, {"status": 200, "data": {"count": 7, "positions": rows}})
        self.client.fetch.side_effect = fetch
        fail = True
        with self.assertRaisesRegex(FetchError, "429"):
            list(search_jobs(self.client, SOURCE, self.monitor.role_filter))
        fail = False
        offsets.clear()
        list(search_jobs(self.client, SOURCE, self.monitor.role_filter))
        self.assertEqual(offsets, [0, 4, 6, 2])
        offsets.clear()
        list(search_jobs(self.client, SOURCE, self.monitor.role_filter))
        self.assertEqual(offsets, [0, 2, 4, 6])

    def test_empty_nvidia_fallback_cannot_clear_an_outage(self):
        def fetch(url, *args, **kwargs):
            if url.endswith("/jobs"):
                raise FetchError("429")
            return result(url, {"status": 200, "data": {"count": 0, "positions": []}})
        self.client.fetch.side_effect = fetch
        self.assertFalse(self.monitor._check_source(SOURCE).succeeded)
