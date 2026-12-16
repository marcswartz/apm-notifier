import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

from apm_notifier.config import load_sources
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult
from apm_notifier.monitor import Monitor


BOARD = "https://careers.hubspot.com/en/jobs/"


def row(job_id, location="Remote - USA", title="Associate Product Manager"):
    return {"id": job_id, "title": title, "locations": location, "url": f"/en/jobs/{job_id}/apm/"}


def page(rows, number=1, pages=1, total=1):
    payload = json.dumps({"jobs": rows, "totalPages": pages, "totalJobs": total,
                          "currentPage": number}, separators=(",", ":"))
    return "".join(f"<script>self.__next_f.push({json.dumps([1, part])})</script>"
                   for part in (payload[:25], payload[25:]))


def detail(job_id, description):
    data = {"@type": "JobPosting", "description": description, "url": f"{BOARD}{job_id}/apm/"}
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


class HubSpotTests(TestCase):
    def setUp(self):
        sources = load_sources(Path(__file__).resolve().parents[1] / "config/sources.json")
        self.source = next(s for s in sources if s.id == "hubspot")
        self.client = Mock(timeout_seconds=5)
        self.monitor = Monitor((self.source,), self.client, RoleFilter(2027, (2026,)),
                               None, None, 1, True)

    def check(self, *responses):
        self.client.fetch.side_effect = [FetchResult("", "", "text/html", s) for s in responses]
        return self.monitor._check_source(self.source)

    def test_official_pages_and_descriptions_preserve_filters(self):
        result = self.check(
            page([row("1", "Spain"), row("2", title="Senior Product Manager")], pages=2, total=4),
            page([row("3"), row("4", "Remote - Canada")], number=2, pages=2, total=4),
            detail("3", "Minimum qualifications: MBA required."),
            detail("4", "Bachelor's or master's degree required."),
        )
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual([job.requisition_id for job in result.jobs], ["4"])
        self.assertEqual([c.args[0] for c in self.client.fetch.call_args_list],
                         [BOARD, BOARD + "?page=2", BOARD + "3/apm/", BOARD + "4/apm/"])

    def test_incomplete_pagination_preserves_a_verified_match(self):
        for last in (page([row("1")], number=2, pages=2, total=2),
                     page([], number=2, pages=2, total=2),
                     page([row("2")], number=2, pages=2, total=3), "<html></html>"):
            with self.subTest(last=last):
                result = self.check(page([row("1")], pages=2, total=2), detail("1", "BA required"), last)
                self.assertFalse(result.succeeded)
                self.assertEqual([job.requisition_id for job in result.jobs], ["1"])

    def test_unavailable_detail_does_not_hide_later_match(self):
        result = self.check(page([row("1"), row("2")], total=2),
                            detail("9", "Wrong posting."), detail("2", "Bachelor's required"))
        self.assertFalse(result.succeeded)
        self.assertEqual([job.requisition_id for job in result.jobs], ["2"])

    def test_zero_jobs_requires_explicit_count(self):
        self.assertTrue(self.check(page([], pages=0, total=0)).succeeded)
        self.assertFalse(self.check("<h1>Careers</h1>").succeeded)
        self.assertFalse(self.check(page([row("1", "France")], total=2)).succeeded)
