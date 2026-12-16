import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from apm_notifier.config import load_sources
from apm_notifier.eligibility import eligible, read_description
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult
from apm_notifier.search_pages import search_jobs


SOURCES = {s.id: s for s in load_sources(Path(__file__).resolve().parents[1] / "config/sources.json")}
ROLES = RoleFilter(2027, (2026,))
US = RoleFilter(2027, (2026,), ("US",))


class Client:
    def __init__(self, callback):
        self.callback, self.calls = callback, []

    def fetch(self, url):
        self.calls.append(url)
        response = self.callback(url)
        if not isinstance(response, str):
            response = json.dumps(response)
        return FetchResult(url, url, "text/html", response)


def amazon_row(req, title="Marketing Associate", country="USA"):
    return {"id_icims": str(req), "job_path": f"/en/jobs/{req}/marketing", "title": title,
            "basic_qualifications": "Bachelor's degree required", "country_code": country,
            "location": "US, WA, Seattle" if country == "USA" else "IN, TN, Chennai"}


def google_page(rows, total, size):
    data = json.dumps([rows, None, total, size])
    return f"AF_initDataCallback({{key: 'ds:1', data: {data}}});"


class SearchTests(unittest.TestCase):
    def test_active_sources_use_directory_and_degree_check(self):
        for key in ("google", "oracle", "amazon"):
            source = SOURCES[key]
            self.assertEqual(source.job_board, "search-pages")
            self.assertTrue(source.verify_all_education and source.require_early_career)
            self.assertEqual(len(source.urls), 1)

    def test_google_reads_every_page_and_structured_qualifications(self):
        titles = ["Summer 2027 Marketing Intern", "Growth Associate",
                  "Go-to-Market Analyst", "Associate Product Manager"]
        rows = [[str(n), title, None, None, [None, "MBA required" if n == 1 else "Bachelor's degree"],
                 None, None, None, None, [["Toronto, Canada", [], None, None, None, "CA"]]]
                for n, title in enumerate(titles)]
        rows.append(["11", "Open Marketing Career Opportunities, CapitalG Portfolio Companies",
                     None, None, [None, ""]])

        def fetch(url):
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params["target_level"], ["EARLY", "INTERN_AND_APPRENTICE"])
            self.assertCountEqual(params["location"], ["United States", "Canada", "United Kingdom"])
            self.assertNotIn("q", params)
            offset = (int(params["page"][0]) - 1) * 2
            return google_page(rows[offset:offset + 2], len(rows), 2)

        client = Client(fetch)
        jobs = list(search_jobs(client, SOURCES["google"], ROLES))
        self.assertEqual([j.title for j in jobs], titles)
        self.assertTrue(jobs[-1].url.endswith("/results/3"))
        self.assertFalse(eligible(ROLES, jobs[1].title, jobs[1].requirements))
        self.assertEqual(len(client.calls), 3)

    def test_google_rejects_incomplete_results_and_missing_data(self):
        for text in ("application shell", google_page([], 1, 20)):
            with self.assertRaisesRegex(ValueError, "Google"):
                list(search_jobs(Client(lambda _: text), SOURCES["google"], US))

    def test_amazon_rejects_indian_tn_and_preserves_secondary_offices(self):
        secondary = amazon_row(2, "Growth Associate", "IND")
        secondary["locations"] = [json.dumps({"normalizedCountryCode": "CAN",
                                              "normalizedLocation": "Toronto, Ontario, Canada"})]
        advanced = amazon_row(3, "GTM Associate")
        advanced["basic_qualifications"] = "Master's degree required"
        data = [amazon_row(1, country="IND"), secondary, advanced, amazon_row("SF240111711")]
        client = Client(lambda url: {"jobs": data, "hits": len(data)})
        jobs = list(search_jobs(client, SOURCES["amazon"], ROLES))
        self.assertEqual([j.requisition_id for j in jobs], ["2", "3", "SF240111711"])
        self.assertEqual(jobs[0].location, "Toronto, Ontario, Canada")
        self.assertFalse(eligible(ROLES, jobs[1].title, jobs[1].requirements))
        params = parse_qs(urlsplit(client.calls[0]).query)
        self.assertCountEqual(params["normalized_country_code[]"], ["USA", "CAN", "GBR"])
        self.assertEqual(params["sort"], ["recent"])

    def test_amazon_splits_capped_search_and_paginates(self):
        def fetch(url):
            params = parse_qs(urlsplit(url).query)
            offset = int(params["offset"][0])
            if "facets[]" in params:
                return {"jobs": [amazon_row(i) for i in range(100)], "hits": 10000,
                        "facets": {"business_category_facet": [{"a": 5900}, {"b": 4500}]}}
            category = params["business_category[]"][0]
            total = 5900 if category == "a" else 4500
            rows = [amazon_row(i + (10000 if category == "b" else 0),
                               "Product Manager Graduate" if i == total - 1 else "Retail")
                    for i in range(offset, offset + 100)]
            return {"jobs": rows, "hits": total}

        jobs = list(search_jobs(Client(fetch), SOURCES["amazon"], ROLES))
        self.assertEqual([j.requisition_id for j in jobs], ["5899", "14499"])

    def test_amazon_cached_scan_checks_new_and_rotating_older_pages(self):
        rows = [amazon_row(i, "Retail") for i in range(1000)]

        def fetch(url):
            offset = int(parse_qs(urlsplit(url).query)["offset"][0])
            return {"jobs": rows[offset:offset + 100], "hits": len(rows)}

        client = Client(fetch)
        with tempfile.TemporaryDirectory() as directory:
            client.cache_dir = directory
            self.assertEqual(list(search_jobs(client, SOURCES["amazon"], ROLES)), [])
            rows[0] = amazon_row(1001, "Marketing Associate")
            rows[900] = amazon_row(1002, "Growth Analyst")
            client.calls.clear()
            jobs = list(search_jobs(client, SOURCES["amazon"], ROLES))
            self.assertEqual([j.requisition_id for j in jobs], ["1001"])
            self.assertLess(len(client.calls), 10)
            jobs = list(search_jobs(client, SOURCES["amazon"], ROLES))
            self.assertEqual([j.requisition_id for j in jobs], ["1001", "1002"])

    def test_amazon_unknown_total_or_repeated_page_is_unhealthy(self):
        for response in ({"error": "query failed"}, {"hits": 10000, "jobs": []},
                         {"hits": 200, "jobs": [amazon_row(i) for i in range(100)]}):
            with self.assertRaises(ValueError):
                list(search_jobs(Client(lambda _: response), SOURCES["amazon"], ROLES))

    def test_amazon_rechecks_shifted_pages_when_a_new_job_appears(self):
        rows = [amazon_row(i, "Retail") for i in range(199)]

        def fetch(url):
            offset = int(parse_qs(urlsplit(url).query)["offset"][0])
            if offset and len(rows) == 199:
                rows.insert(0, amazon_row(500, "Marketing Associate"))
            return {"jobs": rows[offset:offset + 100], "hits": len(rows)}

        jobs = list(search_jobs(Client(fetch), SOURCES["amazon"], ROLES))
        self.assertEqual([job.requisition_id for job in jobs], ["500"])

    def test_oracle_paginates_multiple_countries_and_deduplicates(self):
        def fetch(url):
            if "RequisitionDetails?" in url:
                self.assertTrue(url.endswith("Id=201"))
                return {"items": [{"Id": "201", "ExternalDescriptionStr": (
                    "Bachelor's degree required. This full-time position is open to recent graduates. "
                    "As a marketing associate you will prepare campaigns and report customer feedback. "
                    "You will collaborate with the product team to test and measure the launch of new services."
                )}]}
            offset = 200 if "offset=200" in url else 0
            count = 201 if "location=United%20States," in url else 1
            rows = [{"Id": 201, "Title": "Marketing Associate", "PrimaryLocationCountry": "IN",
                     "PrimaryLocation": "Chennai, TN", "secondaryLocations": [
                         {"Name": "Seattle, United States", "CountryCode": "US"},
                         {"Name": "Ontario, Canada", "CountryCode": "CA"}]}]
            if count == 201 and offset == 0:
                rows = [{"Id": i, "Title": "Data Scientist"} for i in range(1, 201)]
            return {"items": [{"TotalJobsCount": count, "Offset": offset, "requisitionList": rows}]}

        client = Client(fetch)
        source = SOURCES["oracle"]
        job, = search_jobs(client, source, ROLES)
        self.assertEqual(job.location, "Seattle, United States; Ontario, Canada")
        self.assertTrue(job.url.endswith("/job/201"))
        self.assertEqual(len(client.calls), 4)
        self.assertIn("Bachelor", read_description(client, job, source.urls[0]))

    def test_oracle_rechecks_new_listing_after_count_changes_mid_scan(self):
        old = [{"Id": i, "Title": "Operations"} for i in range(1, 202)]
        new = [{"Id": 202, "Title": "Growth Graduate", "PrimaryLocationCountry": "US",
                "PrimaryLocation": "Seattle", "secondaryLocations": []}] + old
        pages = iter([(old, 0), (new, 200), (new, 0), (new, 200)])

        def fetch(url):
            rows, offset = next(pages)
            self.assertTrue(url.endswith(f"offset={offset}"))
            return {"items": [{"TotalJobsCount": len(rows), "Offset": offset,
                               "requisitionList": rows[offset:offset + 200]}]}

        matches = list(search_jobs(Client(fetch), SOURCES["oracle"], US))
        self.assertEqual([j.requisition_id for j in matches], ["202"])

    def test_oracle_reports_repeated_pages(self):
        rows = [{"Id": i, "Title": "Retail"} for i in range(200)]
        client = Client(lambda _: {"items": [{"TotalJobsCount": 400, "Offset": 0, "requisitionList": rows}]})
        with self.assertRaisesRegex(ValueError, "offset 200"):
            list(search_jobs(client, SOURCES["oracle"], US))


if __name__ == "__main__":
    unittest.main()
