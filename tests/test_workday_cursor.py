import json
from unittest.mock import Mock, patch
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.monitor import Monitor
from apm_notifier.workday_cursor import WorkdayCursor


class WorkdayCursorTests(unittest.TestCase):
    def setUp(self):
        cache = TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.path = Path(cache.name) / "visa.json"

    def scan(self, ids, query="visa", success=True, rotation_pages=3):
        cursor = WorkdayCursor(self.path, query, rotation_pages=rotation_pages)
        offsets = []
        offset = 0
        while offset is not None:
            offsets.append(offset)
            posts = [{"externalPath": f"/job/{i}"} for i in ids[offset:offset + 2]]
            offset = cursor.advance(posts, offset, len(ids))
        if success:
            cursor.save()
        return offsets

    def test_reads_all_then_checks_latest_and_rotates_older_pages(self):
        ids = list(range(18))
        self.assertEqual(self.scan(ids), list(range(0, 18, 2)))
        self.assertEqual(self.scan(ids), [0, 2, 4, 6, 8])
        self.assertEqual(self.scan(ids), [0, 2, 10, 12, 14])
        self.assertEqual(self.scan(ids), [0, 2, 16])
        self.assertEqual(self.scan(ids), [0, 2, 4, 6, 8])

    def test_smaller_rotation_preserves_newest_overlap_and_visits_each_older_page(self):
        ids = list(range(10))
        self.assertEqual(self.scan(ids, rotation_pages=1), [0, 2, 4, 6, 8])
        for older in (4, 6, 8, 4):
            self.assertEqual(self.scan(ids, rotation_pages=1), [0, 2, older])
        burst = list(range(-6, 10))
        self.assertEqual(self.scan(burst, rotation_pages=1), [0, 2, 4, 6, 8])

    def test_burst_of_new_roles_and_failed_detail_retry(self):
        self.scan(list(range(12)))
        ids = list(range(-8, 12))
        expected = self.scan(ids, success=False)
        self.assertEqual(expected[:5], [0, 2, 4, 6, 8])
        self.assertEqual(self.scan(ids), expected)
        self.assertEqual(self.scan(ids, query="changed"), list(range(0, 20, 2)))

    def test_interrupted_baseline_resumes_with_overlap_and_checks_newest_first(self):
        cursor = WorkdayCursor(self.path, "visa")
        for offset in range(0, 10, 2):
            cursor.advance([{"externalPath": f"/job/{offset + i}"} for i in (0, 1)], offset, 18)
        cursor.checkpoint()
        self.assertEqual(self.scan(list(range(18))), [0, 2, 8, 10, 12, 14, 16])
        self.assertEqual(self.scan(list(range(18))), [0, 2, 4, 6, 8])

    def test_bad_cache_or_missing_overlap_forces_full_scan(self):
        self.path.write_text("broken")
        self.assertEqual(self.scan(list(range(14))), list(range(0, 14, 2)))
        self.assertEqual(self.scan(list(range(14, 28))), list(range(0, 14, 2)))
        with self.assertRaises(ValueError):
            self.scan([1, 2, 3, 2])

    def test_overlapping_page_must_account_for_missing_ids(self):
        def page(start, end):
            return [{"externalPath": f"/job/{i}"} for i in range(start, end)]

        cursor = WorkdayCursor(self.path, "visa")
        cursor.advance(page(0, 20), 0, 40)
        rows = page(19, 20) + page(21, 40)
        self.assertEqual(cursor.boundary(rows, 20), 10)
        with self.assertRaisesRegex(ValueError, "could not be reconciled"):
            cursor.advance(rows, 20, 40, page(10, 20))
        self.assertIsNone(cursor.advance(rows, 20, 40, page(10, 30)))
        self.assertEqual(len(cursor.seen), 40)


class WorkdayRecoveryTests(unittest.TestCase):
    def setUp(self):
        cache = TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.path = Path(cache.name)
        self.client = Mock(timeout_seconds=5, cache_dir=self.path)
        url = "https://visa.wd5.myworkdayjobs.com/wday/cxs/visa/Visa/jobs"
        self.source = Source("visa", "Visa", (url,), "https://visa.com",
                             request_method="POST", paginate=True,
                             url_template="https://visa.wd5.myworkdayjobs.com/Visa/{path}",
                             request_bodies=(json.dumps({"offset": 0, "limit": 2, "searchText": "",
                                                       "appliedFacets": {"country": ["CA"]}}),),
                             verify_all_education=True, require_early_career=True)
        self.monitor = Monitor((self.source,), self.client, RoleFilter(2027, (2026,)), None, None, 1, False)

    def row(self, req, degree="Bachelor's degree welcome."):
        return {"title": "Product Manager Graduate", "externalPath": f"/job/Toronto/PM_{req}",
                "locationsText": "Toronto, Canada", "bulletFields": [req], "requirement": degree}

    def page(self, rows, total=None):
        payload = {"total": len(rows) if total is None else total, "jobPostings": rows}
        url = self.source.urls[0]
        return FetchResult(url, url, "application/json", json.dumps(payload))

    def test_only_confirmed_ineligible_visa_details_are_reused_briefly(self):
        rows = [self.row("REF1W", ""), self.row("REF2W", "")]
        self.client.fetch.side_effect = lambda *a, **kw: self.page(rows)
        with patch("apm_notifier.monitor.eligibility.read_description",
                   side_effect=["MBA required.", FetchError("429")]) as detail:
            result = self.monitor._check_source(self.source)
            self.assertFalse(result.succeeded)
            self.assertEqual(detail.call_count, 2)
        with patch("apm_notifier.monitor.eligibility.read_description",
                   return_value="Bachelor's degree welcome.") as detail:
            for _ in range(2):
                result = self.monitor._check_source(self.source)
                self.assertTrue(result.succeeded, result.errors)
                self.assertEqual(len(result.jobs), 1)
                self.assertTrue(result.jobs[0].url.endswith("REF2W"))
            self.assertEqual(detail.call_count, 2)
            rows[0]["locationsText"] = "Montreal, Canada"
            self.assertEqual(len(self.monitor._check_source(self.source).jobs), 2)
            rows[0]["locationsText"] = "Toronto, Canada"
            path = self.path / "visa-ineligible-2027.json"
            entries = json.loads(path.read_text())
            self.assertEqual(len(entries), 1)
            path.write_text(json.dumps({key: value - 3600 for key, value in entries.items()}))
            self.assertEqual(len(self.monitor._check_source(self.source).jobs), 1)
            path.write_text(json.dumps({key: value - 7201 for key, value in entries.items()}))
            self.assertEqual(len(self.monitor._check_source(self.source).jobs), 2)
            self.assertEqual(detail.call_count, 7)

    def test_failed_visa_detail_does_not_stall_rotation_and_retries_exact_id(self):
        rows = [self.row(f"REF{i}W") for i in range(16)]
        calls = []

        def fetch(url, headers, method, body):
            data = json.loads(body)
            calls.append(data["searchText"] or data["offset"])
            if data["searchText"]:
                return self.page([rows[6]])
            offset = data["offset"]
            return self.page(rows[offset:offset + 2], len(rows))

        self.client.fetch.side_effect = fetch
        self.assertTrue(self.monitor._check_source(self.source).succeeded)
        calls.clear()
        rows[6]["requirement"] = ""
        def read(client, job, search_url):
            if job.url.endswith("REF6W"):
                raise FetchError("HTTP Error 429")
            return job.requirements

        with patch("apm_notifier.monitor.eligibility.read_description", side_effect=read):
            result = self.monitor._check_source(self.source)
        self.assertFalse(result.succeeded)
        self.assertIn("429", result.errors[0])
        self.assertEqual(calls, [0, 2, 4, 6, 8])
        self.assertFalse(any(j.url.endswith("REF6W") for j in result.jobs))
        path = self.path / "workday-visa.json"
        self.assertEqual(json.loads(path.read_text())["pending"], {"REF6W": 6})

        # A second failed check must remain pending, even when the directory
        # has advanced and only an exact search returns the listing.
        calls.clear()
        with patch("apm_notifier.monitor.eligibility.read_description", side_effect=read):
            result = self.monitor._check_source(self.source)
        self.assertFalse(result.succeeded)
        self.assertEqual(calls, [0, 2, 10, 12, 14, "REF6W"])
        self.assertEqual(json.loads(path.read_text())["pending"], {"REF6W": 6})
        self.assertTrue(any(j.url.endswith("REF15W") for j in result.jobs))
        rows[6]["requirement"] = "MBA required."
        result = self.monitor._check_source(self.source)
        self.assertTrue(result.succeeded, result.errors)
        self.assertFalse(any(j.url.endswith("REF6W") for j in result.jobs))
        self.assertEqual(json.loads(path.read_text())["pending"], {})

    def test_exact_id_uses_same_region_and_full_eligibility_checks(self):
        self.client.fetch.side_effect = [
            self.page([{"bulletFields": ["REF090878W"]}, {"bulletFields": ["REF2W"]}]),
            self.page([self.row("REF090878W")]), self.page([self.row("REF2W", "MBA required.")]),
        ]
        result = self.monitor._check_source(self.source)
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual(len(result.jobs), 1)
        self.assertTrue(result.jobs[0].url.endswith("/PM_REF090878W"))
        self.assertEqual(result.jobs[0].title, "Product Manager Graduate")
        for call, req in zip(self.client.fetch.call_args_list[1:], ["REF090878W", "REF2W"]):
            body = json.loads(call.kwargs["body"])
            self.assertEqual(body["appliedFacets"], {"country": ["CA"]})
            self.assertEqual(body["searchText"], req)
            self.assertEqual(body["offset"], 0)

    def test_incomplete_and_unrelated_requisition_searches_stay_unhealthy(self):
        placeholder = {"bulletFields": ["REF1W"]}
        wrong = self.row("REF2W")
        for response in (self.page([]), self.page([placeholder]), self.page([wrong]),
                         self.page([{**wrong, "bulletFields": ["REF1W"]}]),
                         self.page([self.row("REF1W"), wrong]), FetchError("rate limited")):
            self.client.fetch.side_effect = [
                self.page([placeholder, self.row("REF3W")]), response,
            ]
            result = self.monitor._check_source(self.source)
            self.assertFalse(result.succeeded)
            self.assertIn("REF1W", result.errors[0])
            self.assertEqual(len(result.jobs), 1)
            self.assertTrue(result.jobs[0].url.endswith("/PM_REF3W"))

    def test_unreadable_card_without_an_id_stays_unhealthy(self):
        self.client.fetch.return_value = self.page([{}, self.row("REF3W")])
        result = self.monitor._check_source(self.source)
        self.assertFalse(result.succeeded)
        self.assertIn("position 0", result.errors[0])
        self.assertEqual(len(result.jobs), 1)

    def test_missing_card_without_id_remains_pending_across_rotations(self):
        rows = [self.row(f"REF{i}W") for i in range(16)]

        def fetch(url, headers, method, body):
            offset = json.loads(body)["offset"]
            return self.page(rows[offset:offset+2], len(rows))

        self.client.fetch.side_effect = fetch
        self.assertTrue(self.monitor._check_source(self.source).succeeded)
        rows[6] = None
        self.assertFalse(self.monitor._check_source(self.source).succeeded)
        rows[6] = self.row("REF6W")
        result = self.monitor._check_source(self.source)
        self.assertFalse(result.succeeded)
        self.assertIn("position 6", result.errors[0])
        self.assertTrue(any(j.url.endswith("REF15W") for j in result.jobs))
        result = self.monitor._check_source(self.source)
        self.assertTrue(result.succeeded, result.errors)
        self.assertTrue(any(j.url.endswith("REF6W") for j in result.jobs))

    def test_retry_does_not_block_rotating_older_pages(self):
        rows = [self.row(f"REF{i}W") for i in range(16)]
        offsets = []
        recovered = False

        def fetch(url, headers, method, body):
            data = json.loads(body)
            if data["searchText"]:
                self.assertEqual(data["searchText"], "REF6W")
                return self.page([self.row("REF6W")]) if recovered else self.page([])
            offset = data["offset"]
            offsets.append(offset)
            return self.page(rows[offset:offset+2], len(rows))

        self.client.fetch.side_effect = fetch
        self.assertTrue(self.monitor._check_source(self.source).succeeded)
        offsets.clear()
        rows[6] = {"bulletFields": ["REF6W"]}
        self.assertFalse(self.monitor._check_source(self.source).succeeded)
        self.assertEqual(offsets, [0, 2, 4, 6, 8])
        offsets.clear()
        result = self.monitor._check_source(self.source)
        self.assertFalse(result.succeeded)
        self.assertEqual(offsets, [0, 2, 10, 12, 14])
        self.assertTrue(any(j.url.endswith("REF15W") for j in result.jobs))
        recovered = True
        result = self.monitor._check_source(self.source)
        self.assertTrue(result.succeeded, result.errors)
        self.assertTrue(any(j.url.endswith("REF6W") for j in result.jobs))
        self.assertFalse(json.loads((self.path / "workday-visa.json").read_text())["pending"])

    def test_no_longer_listed_request_clears_only_after_page_recheck(self):
        self.client.fetch.side_effect = [
            self.page([{"bulletFields": ["REF1W"]}, self.row("REF2W")]), self.page([]),
            self.page([self.row("REF2W")]), self.page([]),
        ]
        self.assertFalse(self.monitor._check_source(self.source).succeeded)
        self.assertTrue(self.monitor._check_source(self.source).succeeded)
