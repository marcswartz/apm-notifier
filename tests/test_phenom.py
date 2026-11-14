import json
from dataclasses import replace
import unittest
from unittest.mock import Mock

from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.phenom import search_jobs


class CareersDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.source = Source("mastercard", "Mastercard", ("https://jobs.example.com",), "https://careers.mastercard.com", include_adjacent_marketing=True)
        self.filter = RoleFilter(2027, (2026,))

    def page(self, rows, total):
        payload = {"refineSearch": {"data": {"jobs": rows}, "status": 200, "totalHits": total, "hits": len(rows)}}
        return FetchResult("https://careers.mastercard.com/widgets", "https://careers.mastercard.com/widgets", "application/json", json.dumps(payload))

    def test_later_page_includes_matching_second_location_and_uses_public_employer_job_id(self):
        row = {"jobId": "R-10", "title": "Associate Product Manager", "multi_location": ["Tokyo, Japan"]}
        def fetch(url, headers, *, method, body):
            self.assertEqual(method, "POST")
            offset = json.loads(body)["from"]
            if offset == 0:
                return self.page([row, dict(row, jobId="R-11", title="Senior Product Manager")], 3)
            self.assertEqual(offset, 2)
            return self.page([dict(row, jobId="R-12", multi_location=["Tokyo, Japan", "Toronto, Canada"])], 3)
        client = Mock()
        client.fetch.side_effect = fetch
        jobs = search_jobs(client, self.source, self.filter)
        self.assertEqual([(j.requisition_id, j.location, j.url) for j in jobs], [
            ("R-12", "Tokyo, Japan; Toronto, Canada", "https://careers.mastercard.com/us/en/job/R-12")
        ])

    def test_incomplete_and_repeated_results_do_not_restore_coverage(self):
        row = {"jobId": "R-42", "title": "Senior Product Manager", "location": "New York"}
        for final_page in (self.page([], 2), self.page([row], 2), self.page([{}], 2)):
            with self.subTest(page=final_page.text):
                client = Mock()
                client.fetch.side_effect = [self.page([row], 2), final_page]
                with self.assertRaises(ValueError):
                    search_jobs(client, self.source, self.filter)

    def test_degree_checks_use_the_specific_job_even_when_the_title_does_not_mention_a_degree(self):
        row = {"jobId": "R-42", "title": "Product Manager Intern", "location": "Toronto, Canada"}
        source = replace(self.source, verify_graduate_education=True)
        for job_id, description, expect_error, matches in [
            ("R-42", "Minimum Qualifications: Master's degree required.", False, 0),
            ("R-42", "Minimum Qualifications: Bachelor's degree required.", False, 1),
            ("R-99", "Bachelor's degree required.", True, 0),
            ("R-42", "<p> </p>", True, 0),
        ]:
            with self.subTest(job_id=job_id, description=description):
                page = {"jobDetail": {"status": 200, "data": {"job": {"jobId": job_id, "description": description}}}}
                html = "<script>phApp.ddo = " + json.dumps(page) + ";</script>"
                client = Mock()
                client.fetch.side_effect = [self.page([row], 1), FetchResult("url", "url", "text/html", html)]
                if expect_error:
                    with self.assertRaisesRegex(ValueError, "job description"):
                        search_jobs(client, source, self.filter)
                else:
                    self.assertEqual(len(search_jobs(client, source, self.filter)), matches)
