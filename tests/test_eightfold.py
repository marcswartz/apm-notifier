from dataclasses import replace
import json
import unittest
from urllib.parse import parse_qs, urlsplit

from apm_notifier.eightfold import search_jobs
from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source


class EightfoldSearchTests(unittest.TestCase):
    def setUp(self):
        self.source = Source("autodesk-canada", "Autodesk (Canada)", (), "", verify_graduate_education=True)
        self.role_filter = RoleFilter(2027, (2026,))
        self.calls = []

    def search(self, pages, descriptions=None):
        def fetch(url):
            parts = urlsplit(url)
            self.calls.append(parts)
            params = parse_qs(parts.query)
            if parts.path.endswith("position_details"):
                number = int(params["position_id"][0])
                data = {"atsJobId": f"26WD{number}", "jobDescription": descriptions[number]}
            else:
                data = pages[int(params["start"][0])]
            return FetchResult(url, url, "application/json", json.dumps({"status": 200, "data": data}))
        client = type("Client", (), {"fetch": staticmethod(fetch)})()
        return tuple(search_jobs(client, self.source, self.role_filter))

    def test_verified_posting_survives_a_later_directory_timeout(self):
        row = self.posting(1, ["Toronto, ON, CA"])
        def fetch(url):
            if "start=1" in url:
                raise FetchError("timed out")
            if "position_details" in url:
                data = {"atsJobId": "26WD1", "jobDescription": "Bachelor's degree."}
            else:
                data = {"count": 2, "positions": [row]}
            return FetchResult(url, url, "application/json", json.dumps({"status": 200, "data": data}))

        client = type("Client", (), {"fetch": staticmethod(fetch)})()
        jobs = search_jobs(client, self.source, self.role_filter)
        self.assertEqual(next(jobs).requisition_id, "26WD1")
        with self.assertRaisesRegex(FetchError, "timed out"):
            next(jobs)

    @staticmethod
    def posting(number, locations, title="Product Manager Intern – Summer 2027"):
        return {"id": number, "atsJobId": f"26WD{number}", "name": title, "standardizedLocations": locations}

    def test_later_canadian_bachelor_role_survives_us_and_mba_exclusions(self):
        pages = {
            0: {"count": 4, "positions": [self.posting(1, ["Santa Clara, CA, US"]),
                                           self.posting(2, ["Toronto, ON, CA"])]},
            2: {"count": 4, "positions": [self.posting(3, ["Seattle, WA, US", "Toronto, ON, CA"]),
                                           self.posting(4, ["Montreal, QC, CA"], "Product Management MBA Intern")]},
        }
        jobs = self.search(pages, {2: "Minimum Qualifications: Currently pursuing an MBA.",
                                   3: "Minimum Qualifications: Bachelor's degree."})
        self.assertEqual([(j.requisition_id, j.location, j.url) for j in jobs],
                         [("26WD3", "Toronto, ON, CA", "https://jobs.autodesk.com/careers/job/3")])
        self.assertTrue(all(parse_qs(c.query)["location"] == ["Canada"] for c in self.calls if c.path.endswith("search")))
        self.assertEqual(len(self.calls), 4)

    def test_incomplete_and_repeated_pages_report_failure(self):
        first = {"count": 2, "positions": [self.posting(1, ["CA"])]}
        self.source = replace(self.source, verify_graduate_education=False)
        for tail in ({"count": 2, "positions": []}, first, {"count": 0, "positions": []}):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                self.search({0: first, 1: tail})

    def test_nvidia_maps_product_scope_and_deduplicates_overlapping_queries(self):
        self.source = replace(self.source, id="nvidia", request_bodies=(
            json.dumps({"searchText": "product", "appliedFacets": {"workerSubType": ["campus"]}}),
            json.dumps({"searchText": "marketing intern", "appliedFacets": {}}),
        ), verify_graduate_education=False)
        jobs = self.search({0: {"count": 1, "positions": [self.posting(1, ["London, GB"])]}})
        self.assertEqual(len(jobs), 1)
        params = [parse_qs(c.query) for c in self.calls]
        self.assertEqual(params[0]["filter_job_category"], ["univ employment"])
        self.assertNotIn("filter_job_category", params[1])
