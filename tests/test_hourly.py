from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from apm_notifier.discovery_boards import parse_url, resolve, SOURCE
from apm_notifier.discovery_fit import review
from apm_notifier.discovery_search import discover
from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.hourly import deliver, due, run
from apm_notifier.models import Job
from apm_notifier.notify import NotificationOutcome
from apm_notifier.state import StateStore


NOW = datetime(2026, 12, 21, 13, 30, tzinfo=timezone.utc)
ROLE = RoleFilter(2027, (2025, 2026))
TEXT = """We are a fintech startup building a payments platform for global merchants.
What you'll do
Conduct user interviews, help shape the roadmap and ship new features to customers.
Analyze market research, improve messaging and measure campaign performance.
Requirements
New graduates are welcome. Excellent written communication and analytical skills."""
URL = "https://job-boards.greenhouse.io/example/jobs/12345"
APM = Job(SOURCE, "Example", "Associate Product Manager", URL, "Toronto, Canada",
          requirements=TEXT, requisition_id="12345")
UUID = "ee8ee239-ad20-4c1e-868d-3357799589ea"


class FitTests(unittest.TestCase):
    def test_accept_high_signal_matches_only(self):
        for title in ("Product Management Intern - Summer 2027", "Growth Associate",
                      "Graduate GTM Analyst", "Product Manager Graduate - 2027 Start",
                      "Product Marketing Intern Summer 2027", "Associate Product Manager"):
            with self.subTest(title=title):
                self.assertIsNotNone(review(replace(APM, title=title), ROLE))
        for title in ("Senior Product Manager", "Growth SDR", "GTM Engineer", "Marketing Assistant",
                      "Product Design Intern Summer 2027", "Product Marketing Intern Fall 2027",
                      "Product Manager Intern", "Product Manager MBA Intern Summer 2027",
                      "Product Marketing Associate II", "Product Manager Graduate 2026"):
            with self.subTest(title=title):
                self.assertIsNone(review(replace(APM, title=title), ROLE))

    def test_reject_unverified_or_misleading_matches(self):
        for extra in ("Cold call prospects and book demos.", "Master's degree required.",
                      "Must have active security clearance.", "Minimum 2 years of work experience.",
                      "Commission-based role.", "A minimum of one year of professional experience required."):
            with self.subTest(extra=extra):
                self.assertIsNone(review(replace(APM, title="Growth Associate", requirements=TEXT + "\n" + extra), ROLE))
        self.assertIsNone(review(replace(APM, location="Paris, France"), ROLE))
        self.assertIsNone(review(replace(APM, requirements="AI product and user interviews"), ROLE))
        self.assertIsNone(review(replace(APM, title="Marketing Intern Summer 2027",
            requirements=TEXT.replace("market research", "the news").replace("messaging", "writing")), ROLE))
        self.assertIsNone(review(replace(APM, title="Growth Associate",
            requirements=TEXT.replace("New graduates", "All candidates")), ROLE))

    def test_return_to_school_warning(self):
        job = replace(APM, title="GTM Intern Summer 2027",
                      requirements=TEXT + " Must return to school after the internship.")
        self.assertTrue(review(job, ROLE).enrollment_note)


class BoardTests(unittest.TestCase):
    def test_linkedin_is_only_an_index_lead(self):
        def fake(query, domains, country):
            if domains == "linkedin.com":
                return [{"url": "https://linkedin.com/jobs/view/role-99", "title": "Product Owner at Example"},
                        {"url": "https://linkedin.com/posts/1", "title": "Growth Associate at Test"}]
            if query == "Product Owner at Example":
                return [{"url": URL, "title": APM.title},
                        {"url": URL + "?gh_src=x", "title": APM.title},
                        {"url": "https://unrelated.example/jobs/55", "title": APM.title}]
            return []
        posts, stats = discover(fake, NOW, 2027, time.monotonic() + 10)
        self.assertEqual([p.url() for p in posts], [URL])
        self.assertEqual(stats["leads"], 1)

    def test_greenhouse_date_id_and_company(self):
        client = Mock()
        row = dict(id=12345, title=APM.title, company_name="Example", location={"name": "Toronto"},
                   content=TEXT, first_published=NOW.isoformat())
        def get(**change):
            client.fetch.return_value.text = json.dumps(row | change)
            return resolve(client, parse_url(URL), NOW, {})
        self.assertEqual(get().company, "Example")
        self.assertIsNone(get(id=56789))
        self.assertIsNone(get(first_published=(NOW - timedelta(days=8)).isoformat()))
        self.assertIsNone(get(first_published=None))
        self.assertIsNone(parse_url(URL.replace("greenhouse.io", "greenhouse.io.example")))
        self.assertIsNone(parse_url("https://jobs.ashbyhq.com/test/../a"))

    def test_ashby_public_posting(self):
        client = Mock()
        url = "https://jobs.ashbyhq.com/Example/" + UUID
        posting = dict(id=UUID, title=APM.title, descriptionHtml=TEXT, isListed=True, employmentType="FullTime")
        data = {"@type": "JobPosting", "identifier": {"value": UUID}, "datePosted": "2026-12-20",
                "hiringOrganization": {"name": "Example"}, "jobLocation": {"address": {"addressCountry": "US"}}}
        def get():
            client.fetch.return_value.text = ('<script type="application/ld+json">' + json.dumps(data)
                + '</script><script>window.__appData = ' + json.dumps({"posting": posting}) + ';</script>')
            return resolve(client, parse_url(url + "/application?src=x"), NOW, {})
        self.assertEqual(get().url, url)
        posting["isListed"] = False
        self.assertIsNone(get())

    def test_lever_reads_requirements_from_lists(self):
        client = Mock()
        url = "https://jobs.lever.co/example/" + UUID
        data = dict(text=APM.title, id=UUID, hostedUrl=url, createdAt=int(NOW.timestamp()*1000),
                    categories={"location": "Canada", "commitment": "Full-time"},
                    descriptionPlain=TEXT, lists=[{"text": "Qualifications", "content": "An MBA is required."}])
        client.fetch.return_value.text = json.dumps(data)
        job = resolve(client, parse_url(url + "/apply"), NOW, {})
        self.assertIn("MBA", job.requirements)
        self.assertIsNone(review(job, ROLE))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.store = StateStore(Path(":memory:"))
        self.addCleanup(self.store.close)
        self.store.mark_initialized()
        self.notifier = Mock()
        self.notifier.send_job.return_value = NotificationOutcome(True)

    def scan(self, when=NOW, result=APM, rows=True):
        with patch("apm_notifier.hourly.resolve", return_value=result) as reader:
            search = Mock(return_value=([dict(title=APM.title, url=URL)] if rows else []))
            run(self.store, self.notifier, search, ROLE, {}, when)
            return search, reader

    def test_empty_and_duplicate_hour_are_silent(self):
        self.scan(rows=False)
        search, _ = self.scan()
        search.assert_not_called()
        self.notifier.send_job.assert_not_called()
        self.assertTrue(due(self.store, NOW + timedelta(hours=1)))

    def test_shared_history_and_reverse_order(self):
        self.scan()
        self.scan(NOW + timedelta(hours=1))
        self.notifier.send_job.assert_called_once_with(APM)
        tracker = Job("tracker", "Example Inc.", "New Grad Product", URL.replace("job-boards.", "boards.") +
                      "?src=tracker", "Remote")
        self.store.record_jobs((tracker,))
        self.assertEqual(self.store.job_counts(), (1, 0))
        separate = replace(APM, source_id="employer", title="Associate Product Manager - Ads",
                           requisition_id="234", url=URL.replace("12345", "234"))
        self.store.record_jobs((separate,))
        self.assertEqual(self.store.job_counts(), (2, 1))

    def test_existing_employer_alert_repost_and_unrelated_pending(self):
        prior = replace(APM, source_id="direct", url="https://example.com/apply/12345")
        other = Job("other", "Another", "APM", "https://another.example/jobs/1")
        self.store.record_jobs((prior, other))
        self.store.mark_notified(prior)
        self.scan()
        self.assertEqual(deliver(self.store, self.notifier, [replace(APM, requisition_id="5678",
            url=URL.replace("12345", "5678"), title=APM.title + " (Reposted)")], time.monotonic()+5), (0, 0))
        self.notifier.send_job.assert_not_called()
        self.assertEqual(len(self.store.pending_jobs()), 1)

    def test_no_alert_for_unqualified_fallback(self):
        self.scan(result=replace(APM, requirements=TEXT + " Cold calling is required."))
        self.assertEqual(self.store.job_counts(), (0, 0))
        self.notifier.send_job.assert_not_called()

    def test_failed_send_must_requalify_and_retry_only_once(self):
        self.notifier.send_job.return_value = NotificationOutcome(False)
        self.scan()
        self.assertEqual(self.store.job_counts(), (1, 1))
        self.notifier.send_job.return_value = NotificationOutcome(True)
        self.scan(NOW + timedelta(hours=1), result=None, rows=False)
        self.assertEqual(self.notifier.send_job.call_count, 1)
        self.scan(NOW + timedelta(hours=2), rows=False)
        self.assertEqual(self.notifier.send_job.call_count, 2)
        self.assertEqual(self.store.job_counts(), (1, 0))

    def test_closed_employer_response_is_released_and_not_retried(self):
        body = BytesIO(b"Job closed")
        def closed(*args):
            raise FetchError("removed") from HTTPError(URL, 404, "Not Found", {}, body)
        with patch("apm_notifier.hourly.resolve", side_effect=closed):
            run(self.store, self.notifier, Mock(return_value=[dict(url=URL, title=APM.title)]), ROLE, {}, NOW)
        self.assertTrue(body.closed)
        _, reader = self.scan(NOW + timedelta(hours=1), rows=False)
        reader.assert_not_called()
        self.notifier.send_job.assert_not_called()

    def test_retry_unreadable_posting_without_new_search_hit(self):
        with patch("apm_notifier.hourly.resolve", side_effect=FetchError("timed out")):
            run(self.store, self.notifier, Mock(return_value=[dict(url=URL, title=APM.title)]), ROLE, {}, NOW)
        self.notifier.send_job.assert_not_called()
        self.scan(NOW + timedelta(hours=1), rows=False)
        self.notifier.send_job.assert_called_once_with(APM)
