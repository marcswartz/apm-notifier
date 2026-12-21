import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

from apm_notifier.config import load_sources
from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.hubspot import GREENHOUSE
from apm_notifier.models import FetchResult
from apm_notifier.monitor import Monitor


BOARD = "https://careers.hubspot.com/en/jobs/"
DESCRIPTION = "Help launch new products with our customer and growth teams. " * 5


def ad(job_id, **fields):
    description = "&lt;p&gt;Open to new graduates. Bachelor's degree welcome.&lt;/p&gt;" + DESCRIPTION
    return {"id": job_id, "company_name": "HubSpot", "title": "Associate Product Manager",
            "location": {"name": "Remote - USA"}, "absolute_url": f"{BOARD}{job_id}?gh_jid={job_id}",
            "content": description, **fields}


def feed(*rows, total=None):
    return json.dumps({"jobs": rows, "meta": {"total": len(rows) if total is None else total}})


def row(job_id, location="Remote - USA", title="Associate Product Manager"):
    return {"id": job_id, "title": title, "locations": location, "url": f"/en/jobs/{job_id}/apm/"}


def page(rows, number=1, pages=1, total=1):
    payload = json.dumps({"jobs": rows, "totalPages": pages, "totalJobs": total,
                          "currentPage": number}, separators=(",", ":"))
    return "".join(f"<script>self.__next_f.push({json.dumps([1, part])})</script>"
                   for part in (payload[:25], payload[25:]))


def detail(job_id, description):
    data = {"@type": "JobPosting", "description": DESCRIPTION + description, "url": f"{BOARD}{job_id}/apm/"}
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


class HubSpotTests(TestCase):
    def setUp(self):
        sources = load_sources(Path(__file__).resolve().parents[1] / "config/sources.json")
        self.source = next(s for s in sources if s.id == "hubspot")
        self.client = Mock(timeout_seconds=5)
        self.monitor = Monitor((self.source,), self.client, RoleFilter(2027, (2026,)),
                               None, None, 1, True)

    def check(self, *responses):
        self.client.fetch.side_effect = [
            s if isinstance(s, Exception) else FetchResult("", "", "text/html", s)
            for s in responses
        ]
        return self.monitor._check_source(self.source)

    def test_greenhouse_reads_qualifications_and_offices_without_careers_requests(self):
        description = ad(1)["content"]
        result = self.check(feed(
            ad(1, title="Growth Analyst", location={"name": "Remote"}, offices=[{"name": "Toronto, Canada"}]),
            ad(2, content=description + "&lt;p&gt;Minimum qualifications: MBA required.&lt;/p&gt;"),
            ad(3, content=description + "Active TS/SCI clearance required."),
            ad(4, title="Senior Product Manager"), ad(5, location={"name": "Spain"}),
            ad(6, title="Marketing Intern - Summer 2027"),
            ad(7, title="Product Manager", content="Develop a strategy. " * 20),
            ad(8, application_deadline="2020-01-01"),
        ))
        self.assertTrue(result.succeeded, result.errors)
        self.client.fetch.assert_called_once_with(GREENHOUSE)
        self.assertEqual([job.requisition_id for job in result.jobs], ["1", "6"])
        self.assertEqual(result.jobs[0].url, BOARD + "1?gh_jid=1")

    def test_incomplete_feed_falls_back_without_duplicate_alerts(self):
        result = self.check(feed(ad(1), total=2), page([row("1"), row("2")], total=2),
                            detail("2", "Bachelor's required"))
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual([job.requisition_id for job in result.jobs], ["1", "2"])

    def test_stale_fallback_does_not_erase_unverified_listings(self):
        result = self.check(feed(ad(1), ad(2, content="Loading...")),
                            page([row("1"), row("3")], total=2), detail("3", "BA required"))
        self.assertFalse(result.succeeded)
        self.assertIn("omitted Greenhouse postings", result.errors[0])
        self.assertEqual([job.requisition_id for job in result.jobs], ["1", "3"])

    def test_fallback_repairs_only_unreadable_details(self):
        result = self.check(feed(ad(1, content=DESCRIPTION + "MBA required."), ad(2, content="")),
                            page([row("1"), row("2")], total=2), detail("2", "BA required"))
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual([job.requisition_id for job in result.jobs], ["2"])
        self.assertEqual([c.args[0] for c in self.client.fetch.call_args_list],
                         [GREENHOUSE, BOARD, BOARD + "2/apm/"])

    def test_missing_count_or_repeated_ids_preserves_valid_matches_without_claiming_coverage(self):
        for response in (json.dumps({"jobs": [ad(1)]}), feed(ad(1), ad(1)), feed(ad(1), total=2)):
            with self.subTest(response=response):
                result = self.check(response, FetchError("HTTP 403"))
                self.assertFalse(result.succeeded)
                self.assertEqual([job.requisition_id for job in result.jobs], ["1"])

    def test_both_feeds_limited_keep_verified_jobs_and_report_the_errors(self):
        for invalid in (ad(1, content=""), ad(1, location={}), ad(1, company_name="Unrelated"),
                        ad(1, absolute_url=BOARD + "2?gh_jid=2"), ad(1, title=""), None):
            with self.subTest(invalid=invalid):
                result = self.check(feed(invalid, ad(2)), FetchError("HTTP 403"))
                self.assertFalse(result.succeeded)
                self.assertIn("HTTP 403", result.errors[0])
                self.assertEqual([job.requisition_id for job in result.jobs], ["2"])

    def test_official_pages_and_descriptions_preserve_filters(self):
        result = self.check(
            FetchError("Greenhouse unavailable"),
            page([row("1", "Spain"), row("2", title="Senior Product Manager")], pages=2, total=4),
            page([row("3"), row("4", "Remote - Canada")], number=2, pages=2, total=4),
            detail("3", "Minimum qualifications: MBA required."),
            detail("4", "Bachelor's or master's degree required."),
        )
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual([job.requisition_id for job in result.jobs], ["4"])
        self.assertEqual([c.args[0] for c in self.client.fetch.call_args_list],
                         [GREENHOUSE, BOARD, BOARD + "?page=2", BOARD + "3/apm/", BOARD + "4/apm/"])

    def test_incomplete_pagination_preserves_a_verified_match(self):
        for last in (page([row("1")], number=2, pages=2, total=2),
                     page([], number=2, pages=2, total=2),
                     page([row("2")], number=2, pages=2, total=3), "<html></html>"):
            with self.subTest(last=last):
                result = self.check("{}", page([row("1")], pages=2, total=2), detail("1", "BA required"), last)
                self.assertFalse(result.succeeded)
                self.assertEqual([job.requisition_id for job in result.jobs], ["1"])

    def test_unavailable_detail_does_not_hide_later_match(self):
        result = self.check("{}", page([row("1"), row("2")], total=2),
                            detail("9", "Wrong posting."), detail("2", "Bachelor's required"))
        self.assertFalse(result.succeeded)
        self.assertEqual([job.requisition_id for job in result.jobs], ["2"])

    def test_zero_jobs_requires_explicit_count(self):
        self.assertTrue(self.check(feed()).succeeded)
        self.assertTrue(self.check("{}", page([], pages=0, total=0)).succeeded)
        self.assertFalse(self.check("{}", "<h1>Careers</h1>").succeeded)
        self.assertFalse(self.check("{}", page([row("1", "France")], total=2)).succeeded)
