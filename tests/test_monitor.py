from pathlib import Path
import json
import tempfile
import threading
import unittest
from unittest.mock import patch

from apm_notifier.fetch import HttpClient
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Job, Source, SourceResult
from apm_notifier.monitor import Monitor
from apm_notifier.notify import NotificationOutcome
from apm_notifier.state import StateStore


class FakeClient:
    timeout_seconds = 5

    def fetch(self, url, extra_headers=None, method="GET", body=""):
        return FetchResult(
            requested_url=url,
            final_url=url,
            content_type="text/html",
            text='<a href="/jobs/123">Product Manager Intern — Summer 2027 — New York</a>',
        )


class FakeNotifier:
    configured_channels = ("fake",)

    def __init__(self):
        self.sent = []

    def send_job(self, job):
        self.sent.append(job)
        return NotificationOutcome(delivered=True)

    def send_health(self, result):
        return NotificationOutcome(delivered=True)


class GraduateClient:
    timeout_seconds = 5

    def __init__(self, details):
        self.details = details

    def fetch(self, url, extra_headers=None, method="GET", body=""):
        if url.endswith("/7673256057754290437"):
            text = self.details
        else:
            text = """
            <a href="https://lifeattiktok.com/search/7673256057754290437">
              <span>Creative Product Manager Graduate - 2027 Start</span>
              <span>San Jose</span><span>Product</span>
            </a>
            """
        return FetchResult(
            requested_url=url,
            final_url=url,
            content_type="text/html",
            text=text,
        )


class MonitorTests(unittest.TestCase):
    def test_empty_browser_shell_gets_one_fresh_render_and_stays_flagged_if_unreadable(self):
        url = "https://example.com/search"
        source = Source("meta", "Meta", (url,), url, render=True)
        monitor = Monitor((source,), FakeClient(), RoleFilter(2027, (2026,)), None, None, 1, False)
        blank = FetchResult(url, url, "text/html", "<main>Loading</main>")
        for retry, ok in ((blank, False), (FakeClient().fetch(url), True)):
            with patch.object(monitor.browser, "fetch", side_effect=[blank, retry]) as fetch:
                result = monitor._check_source(source)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(result.succeeded, ok)
            self.assertEqual(len(result.jobs), int(ok))

    def test_soft_deadline_keeps_verified_alerts_and_resets_next_scan(self):
        source = Source("company", "Company", ("https://example.org/a", "https://example.org/b"),
                        "https://example.org")
        job = Job(source.id, source.name, "Product Manager Intern", "https://example.org/job/1")
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            self.addCleanup(store.close)
            client = HttpClient(25)
            notifier = FakeNotifier()
            monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), store, notifier, 1, True,
                              scan_budget_seconds=260)

            def check(source, index, url, cursor):
                if index == 0:
                    yield job
                elif client.deadline == 360:
                    # Simulate a later page starting after the scan deadline.
                    with patch("apm_notifier.fetch.time.monotonic", return_value=361):
                        client.fetch(url)

            with patch.object(monitor, "_source_jobs", side_effect=check), \
                    patch("apm_notifier.monitor.time.monotonic", return_value=100) as clock, \
                    patch("apm_notifier.fetch.urlopen") as network, self.assertLogs("apm_notifier"):
                partial = monitor.run_once()
                self.assertEqual((partial.sources_failed, partial.alerts_delivered), (1, 1))
                self.assertEqual(monitor.browser.deadline, 360)
                clock.return_value = 400
                complete = monitor.run_once()
                self.assertEqual((complete.sources_ok, complete.alerts_delivered), (1, 0))
                self.assertEqual(client.deadline, 660)
                self.assertEqual(monitor.browser.deadline, 660)
                network.assert_not_called()

    def test_greenhouse_uses_job_descriptions_and_keeps_scanning_after_a_failed_detail(self) -> None:
        board = "https://boards-api.greenhouse.io/v1/boards/cloudflare/jobs"
        source = Source("cloudflare", "Cloudflare", (board,), "https://www.cloudflare.com/careers/",
                        url_template="https://job-boards.greenhouse.io/cloudflare/jobs/{id}", verify_all_education=True)

        def fetch(url, *args, **kwargs):
            if url == board:
                payload = {"jobs": [{"id": n, "title": "Product Manager Intern", "location": "Austin, US"}
                                    for n in (1, 2, 3)]}
            elif url == board + "/1":
                raise ValueError("page unavailable")
            elif url == board + "/2":
                payload = {"id": 2, "content": "Currently pursuing a degree (Bachelor's or Master's)."}
            elif url == board + "/3":
                payload = {"id": 3, "content": "Required qualifications: MBA required."}
            else:
                raise AssertionError("Expected the structured posting instead of the application form")
            return FetchResult(url, url, "application/json", json.dumps(payload))

        client = FakeClient()
        monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), None, None, 1, False)
        with patch.object(client, "fetch", side_effect=fetch):
            result = monitor._check_source(source)
        self.assertFalse(result.succeeded)
        self.assertIn("page unavailable", result.errors[0])
        self.assertEqual([job.url for job in result.jobs], ["https://job-boards.greenhouse.io/cloudflare/jobs/2"])

    def test_primary_failure_checks_backup_and_only_counts_complete_coverage_as_healthy(self) -> None:
        for board, complete in (("phenom", True), ("visa-linkedin", False)):
            with self.subTest(board=board):
                source = Source("example", "Example", ("https://example.com/jobs",), "https://example.com", backup_board=board)
                monitor = Monitor((source,), FakeClient(), RoleFilter(2027, (2026,)), None, None, 1, False)
                job = Job("example", "Example", "Associate Product Manager", "https://example.com/jobs/1")
                with patch.dict("apm_notifier.monitor.BACKUP_SEARCHES", {board: lambda *_: (job,)}):
                    with patch.object(monitor, "_source_responses", side_effect=ValueError("HTTP 521")):
                        result = monitor._check_source(source)
                    self.assertEqual(result.succeeded, complete)
                    self.assertEqual(result.jobs, (job,))
                    self.assertIn("HTTP 521", result.errors)
                def incomplete(*_):
                    yield job
                    raise ValueError("unreadable second page")
                with patch.dict("apm_notifier.monitor.BACKUP_SEARCHES", {board: incomplete}), \
                        patch.object(monitor, "_source_responses", side_effect=ValueError("HTTP 521")):
                    result = monitor._check_source(source)
                    self.assertFalse(result.succeeded)
                    self.assertEqual(result.jobs, (job,))

    def test_workday_qualification_uses_job_description_for_an_unlabeled_internship(self) -> None:
        client = FakeClient()
        monitor = Monitor((), client, RoleFilter(2027, (2026,)), None, None, 1, False)
        base = "https://adobe.wd5.myworkdayjobs.com"
        path = "/job/New-York/Product-Management-Intern_R123"
        job = Job("adobe", "Adobe", "Product Management Intern", base + "/external_experienced" + path)
        search = base + "/wday/cxs/adobe/external_experienced/jobs"
        description = json.dumps({"jobPostingInfo": {"jobDescription": "Minimum Qualifications: MBA required."}})
        with patch.object(client, "fetch", return_value=FetchResult("", "", "application/json", description)) as fetch:
            self.assertFalse(monitor._bachelors_eligible(job, search))
            fetch.assert_called_once_with(search.removesuffix("/jobs") + path)

    def test_career_site_warnings_share_a_cooldown_across_searches_and_restarts(self) -> None:
        first = Source("product", "Example", ("https://jobs.example.com/a",), "https://jobs.example.com/")
        second = Source("general", "Example", ("https://jobs.example.com/b",), "https://jobs.example.com")
        independent = Source("ca", "Example", ("https://ca.example.com/a",), "https://ca.example.com")
        sources = (first, second, independent)
        failing = {first.id, second.id, independent.id}

        def check(source):
            if source.id in failing:
                return SourceResult(source, (), 0, ("HTTP Error 521: <none>",))
            return SourceResult(source, (), 1)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.db"

            def scan(when, delivery_ok=True):
                store = StateStore(path)
                try:
                    notifier = FakeNotifier()
                    monitor = Monitor(sources, FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 1, True)
                    with (
                        patch.object(monitor, "_check_source", side_effect=check),
                        patch("apm_notifier.state.utc_now", return_value=when),
                        patch.object(notifier, "send_health", return_value=NotificationOutcome(delivery_ok)) as send,
                        self.assertLogs("apm_notifier", level="INFO"),
                    ):
                        result = monitor.run_once()
                        self.assertEqual(result.delivery_failures, 0 if delivery_ok else send.call_count)
                    return sorted(call.args[0].source.career_url.rstrip("/") for call in send.call_args_list)
                finally:
                    store.close()

            both_sites = ["https://ca.example.com", "https://jobs.example.com"]
            self.assertEqual(scan("2026-11-13T18:00:00+00:00"), [])
            self.assertEqual(scan("2026-11-14T00:00:00+00:00", delivery_ok=False), both_sites)
            self.assertEqual(scan("2026-11-14T00:05:00+00:00"), both_sites)
            failing.remove(first.id)
            self.assertEqual(scan("2026-11-14T00:10:00+00:00"), [])
            failing.clear()
            self.assertEqual(scan("2026-11-14T00:15:00+00:00"), [])
            failing.add(second.id)
            self.assertEqual(scan("2026-11-14T01:00:00+00:00"), [])
            self.assertEqual(scan("2026-11-14T07:00:00+00:00"), [])
            self.assertEqual(scan("2026-11-21T00:04:59+00:00"), [])
            self.assertEqual(scan("2026-11-21T00:05:00+00:00"), ["https://jobs.example.com"])
            failing.clear()
            self.assertEqual(scan("2026-11-21T00:10:00+00:00"), [])
            failing.add(first.id)
            self.assertEqual(scan("2026-11-22T00:00:00+00:00"), [])
            self.assertEqual(scan("2026-11-22T06:00:00+00:00"), [])

    def test_priority_alert_and_health_are_recorded_before_slow_source_finishes(self) -> None:
        slow_started = threading.Event()
        alert_sent = threading.Event()
        slow_finished = threading.Event()
        priority = Source("tiktok", "TikTok", ("https://example.com/priority",), "https://example.com", priority=True)
        slow = Source("slow", "Slow", ("https://example.com/slow",), "https://example.com")
        job = Job("tiktok", "TikTok", "Product Manager Graduate 2027", "https://example.com/jobs/1")

        def check_source(source):
            if source.priority:
                self.assertTrue(slow_started.wait(timeout=3), "Slow source never started")
                return SourceResult(source, (job,), 1)
            slow_started.set()
            self.assertTrue(alert_sent.wait(timeout=3), "Priority alert waited for the slow source")
            slow_finished.set()
            return SourceResult(source, (), 1)

        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            try:
                notifier = FakeNotifier()
                original_send = notifier.send_job

                def send_job(ready_job):
                    self.assertFalse(slow_finished.is_set())
                    self.assertEqual(store.status_rows()[0]["source_name"], "TikTok")
                    outcome = original_send(ready_job)
                    alert_sent.set()
                    return outcome

                notifier.send_job = send_job
                monitor = Monitor((slow, priority), FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 2, True)
                with patch.object(monitor, "_check_source", side_effect=check_source):
                    summary = monitor.run_once()
                self.assertTrue(slow_finished.is_set())
                self.assertEqual(summary.sources_failed, 0)
                self.assertEqual(summary.alerts_delivered, 1)
                self.assertEqual(summary.alerts_pending, 0)
            finally:
                store.close()

    def test_employer_delivery_does_not_wait_for_a_slow_community_feed(self):
        direct = Source("example", "Example", ("https://example.org",), "https://example.org",
                        require_early_career=True)
        backup = Source("newgrad-community-backcheck", "Community", ("https://example.com",),
                        "https://example.com", require_early_career=True)
        job = Job(direct.id, direct.name, "Marketing Graduate", "https://example.org/jobs/1")
        sent = threading.Event()
        store = StateStore(Path(":memory:"))
        self.addCleanup(store.close)
        notifier = FakeNotifier()
        monitor = Monitor((direct, backup), FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 2, True)

        def check(source):
            if source == direct:
                return SourceResult(source, (job,), 1)
            if not sent.wait(timeout=2):
                raise RuntimeError("Employer alert did not arrive during the community check")
            duplicate = Job(backup.id, job.company, "Graduate Marketing", job.url)
            return SourceResult(source, (duplicate,), 1)

        def send(ready):
            sent.set()
            return NotificationOutcome(delivered=True)

        with patch.object(monitor, "_check_source", side_effect=check), \
                patch.object(notifier, "send_job", side_effect=send) as delivery:
            summary = monitor.run_once()
        delivery.assert_called_once_with(job)
        self.assertEqual((summary.sources_ok, summary.alerts_delivered, summary.alerts_pending), (2, 1, 0))

    def test_priority_source_is_submitted_first_with_one_worker(self) -> None:
        priority = Source("tiktok", "TikTok", ("https://example.com/priority",), "https://example.com", priority=True)
        regular = Source("regular", "Regular", ("https://example.com/regular",), "https://example.com")
        checked = []

        def check_source(source):
            checked.append(source.id)
            return SourceResult(source, (), 1)

        community = Source("newgrad-community-backcheck", "Community", ("https://example.com/list",),
                           "https://example.com")
        monitor = Monitor((regular, community, priority), FakeClient(), RoleFilter(2027, (2026,)), None, None, 1, True)
        with patch.object(monitor, "_check_source", side_effect=check_source), patch.object(monitor, "_print_dry_run"):
            monitor.run_once(dry_run=True)
        self.assertEqual(checked, ["tiktok", "regular", "newgrad-community-backcheck"])

    def test_priority_source_honors_baseline_and_dry_run(self) -> None:
        priority = Source("tiktok", "TikTok", ("https://example.com/priority",), "https://example.com", priority=True)
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), tempfile.TemporaryDirectory() as directory:
                store = StateStore(Path(directory) / "state.sqlite3")
                try:
                    notifier = FakeNotifier()
                    monitor = Monitor((priority,), FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 1, False)
                    with patch.object(monitor, "_print_dry_run"):
                        summary = monitor.run_once(dry_run=dry_run)
                    self.assertEqual(notifier.sent, [])
                    self.assertEqual(summary.alerts_delivered, 0)
                    self.assertEqual(store.pending_jobs(), ())
                    self.assertEqual(store.is_initialized(), not dry_run)
                    self.assertEqual(store.job_counts(), (0, 0) if dry_run else (1, 0))
                    self.assertEqual(len(store.status_rows()), 0 if dry_run else 1)
                finally:
                    store.close()

    def test_priority_and_backcheck_title_variants_only_alert_once(self) -> None:
        priority = Source("tiktok", "TikTok", ("https://example.com/priority",), "https://example.com", priority=True)
        backcheck = Source("community-backcheck", "Community", ("https://example.com/community",), "https://example.com")
        priority_job = Job("tiktok", "TikTok", "Product Manager Graduate - 2027 Start", "https://example.com/jobs/1")
        variant = Job("community-backcheck", "TikTok", "Product Manager Graduate", "https://example.com/jobs/1?utm_source=tracker")

        def check_source(source):
            return SourceResult(source, (priority_job if source.priority else variant,), 1)

        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            try:
                notifier = FakeNotifier()
                monitor = Monitor((backcheck, priority), FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 1, True)
                with patch.object(monitor, "_check_source", side_effect=check_source):
                    self.assertEqual(monitor.run_once().alerts_delivered, 1)
                    self.assertEqual(monitor.run_once().alerts_delivered, 0)
                self.assertEqual(len(notifier.sent), 1)
                self.assertEqual(store.job_counts(), (1, 0))
            finally:
                store.close()

    def test_priority_delivery_failure_remains_pending_for_next_scan(self) -> None:
        priority = Source("tiktok", "TikTok", ("https://example.com/priority",), "https://example.com", priority=True)
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            try:
                notifier = FakeNotifier()
                monitor = Monitor((priority,), FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 1, True)
                with patch.object(notifier, "send_job", return_value=NotificationOutcome(
                    delivered=False, errors=("unavailable",)
                )) as send, self.assertLogs("apm_notifier", level="ERROR"):
                    summary = monitor.run_once()
                    self.assertEqual(send.call_count, 1)
                self.assertEqual(summary.alerts_pending, 1)
                self.assertEqual(summary.delivery_failures, 1)
                self.assertEqual(monitor.run_once().alerts_delivered, 1)
            finally:
                store.close()

    def test_retry_accepts_same_application_if_backup_omits_id(self):
        source = Source("test", "Test", ("https://example.com/",), "https://example.com",
                        require_early_career=True)
        store = StateStore(Path(":memory:"))
        self.addCleanup(store.close)
        notifier = FakeNotifier()
        monitor = Monitor((source,), FakeClient(), RoleFilter(2027, (2026,)), store, notifier, 1, True)
        url = "https://example.com/jobs/123"
        store.record_jobs((Job("test", "Test", "New grad", url, requisition_id="123"),))
        wrong = Job("backup", "Test", "New grad", url, requisition_id="456")
        self.assertEqual(monitor._deliver_pending_jobs(set(), (wrong,)), 0)
        latest = Job("backup", "Test", "New grad marketing", url + "?src=backup")
        self.assertEqual(monitor._deliver_pending_jobs(set(), (latest,)), 1)
        self.assertEqual(notifier.sent, [latest])
        self.assertFalse(store.pending_jobs())

    def test_graduate_education_details_are_cached_across_search_pages(self) -> None:
        source = Source("tiktok", "TikTok", ("https://example.com/search1", "https://example.com/search2"), "https://example.com", verify_graduate_education=True)
        client = GraduateClient("Minimum Qualifications: Bachelor's degree in business.")
        monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), None, None, 1, True)
        with patch.object(client, "fetch", wraps=client.fetch) as fetch:
            result = monitor._check_source(source)
        self.assertTrue(result.succeeded)
        self.assertEqual(len(result.jobs), 1)
        self.assertEqual(sum(call.args[0].endswith("/7673256057754290437") for call in fetch.call_args_list), 1)

    def test_inline_graduate_requirements_avoid_detail_fetch(self) -> None:
        source = Source("tiktok", "TikTok", ("https://example.com/search",), "https://example.com", verify_graduate_education=True)
        job = Job("tiktok", "TikTok", "Product Manager Graduate 2027", "https://example.com/jobs/1", requirements="Minimum Qualifications: Bachelor's degree in business.")
        client = FakeClient()
        monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), None, None, 1, True)
        with patch("apm_notifier.monitor.extract_jobs", return_value=(job,)), patch.object(client, "fetch", wraps=client.fetch) as fetch:
            result = monitor._check_source(source)
        self.assertTrue(result.succeeded)
        self.assertEqual(result.jobs, (job,))
        self.assertEqual(fetch.call_count, 1)

    def test_disney_api_pages_are_unwrapped_and_all_scanned(self) -> None:
        from urllib.parse import parse_qs, urlsplit
        class DisneyClient(FakeClient):
            def fetch(self, url, extra_headers=None, method="GET", body=""):
                page = int(parse_qs(urlsplit(url).query)["CurrentPage"][0])
                title = "Senior Product Manager" if page == 1 else "Junior Product Owner"
                html = f'<section data-current-page="{page}" data-total-pages="2"><a data-job-id="{page}" href="/en/job/toronto/owner/1/{page}"><h2>{title}</h2><span class="job-location">Toronto, Canada</span></a></section>'
                return FetchResult(url, url, "application/json", json.dumps({"results": html}))
        source = Source("disney", "Disney", ("https://www.disneycareers.com/en/search-jobs/results?CurrentPage=1",), "https://www.disneycareers.com", paginate=True)
        monitor = Monitor((source,), DisneyClient(), RoleFilter(2027, (2026,)), None, None, 1, False)
        result = monitor._check_source(source)
        self.assertTrue(result.succeeded)
        self.assertEqual(len(result.jobs), 1)
        self.assertTrue(result.jobs[0].url.endswith("/2"))

    def test_html_next_page_is_scanned(self) -> None:
        class HtmlClient(FakeClient):
            def fetch(self, url, extra_headers=None, method="GET", body=""):
                text = '<a href="/jobs/old">Senior Product Manager</a><a href="/page2">Next</a>' if url.endswith("page1") else '<a href="/jobs/new">Junior Product Owner - Toronto</a>'
                return FetchResult(url, url, "text/html", text)
        source = Source("example", "Example", ("https://example.com/page1",), "https://example.com", paginate=True)
        monitor = Monitor((source,), HtmlClient(), RoleFilter(2027, (2026,)), None, None, 1, False)
        result = monitor._check_source(source)
        self.assertTrue(result.succeeded)
        self.assertEqual(len(result.jobs), 1)

    def test_different_postings_with_the_same_title_both_alert(self) -> None:
        class TwoJobsClient(FakeClient):
            def fetch(self, url, extra_headers=None, method="GET", body=""):
                payload = {"jobs": [
                    {"title": "Associate Product Manager", "url": "https://example.com/jobs/1", "location": "Toronto"},
                    {"title": "Associate Product Manager", "url": "https://example.com/jobs/2", "location": "London"},
                ]}
                return FetchResult(url, url, "application/json", json.dumps(payload))
        source = Source("example", "Example", ("https://example.com/jobs",), "https://example.com")
        notifier = FakeNotifier()
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            try:
                monitor = Monitor((source,), TwoJobsClient(), RoleFilter(2027, (2026,)), store, notifier, 1, True)
                self.assertEqual(monitor.run_once().alerts_delivered, 2)
                self.assertEqual(monitor.run_once().alerts_delivered, 0)
            finally:
                store.close()

    def test_linkedin_empty_fragment_is_a_valid_end_of_results(self) -> None:
        class EmptyClient(FakeClient):
            def fetch(self, url, extra_headers=None, method="GET", body=""):
                return FetchResult(url, url, "text/html", '<!DOCTYPE html>\n\n<!---->  ')
        source = Source("revolut", "Revolut", ("https://www.linkedin.com/jobs-guest/jobs/api/search",), "https://www.revolut.com/careers", paginate=True)
        monitor = Monitor((source,), EmptyClient(), RoleFilter(2027, (2026,)), None, None, 1, False)
        self.assertTrue(monitor._check_source(source).succeeded)

    def test_transient_workday_duplicates_are_retried_without_discarding_matches(self):
        source = Source("visa", "Visa", ("https://visa.wd5.myworkdayjobs.com/jobs",),
                        "https://visa.com", request_method="POST", paginate=True,
                        request_bodies=(json.dumps({"offset": 0, "limit": 2}),))
        for persistent in (True, False):
            with self.subTest(persistent=persistent), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                client.cache_dir = Path(directory)
                def page(ids):
                    rows = [{"title": "Product Manager Intern", "externalPath": f"/job/NY/Role_REF{i}",
                             "locationsText": "New York, NY"} for i in ids]
                    return FetchResult(source.urls[0], source.urls[0], "application/json",
                                       json.dumps({"total": 2, "jobPostings": rows}))
                monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), None, None, 1, False)
                with patch.object(client, "fetch", side_effect=[page([1, 1]), page([1, 1] if persistent else [1, 2])]) as fetch:
                    result = monitor._check_source(source)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(result.succeeded, not persistent)
                self.assertEqual(len(result.jobs), 1 if persistent else 2)
                self.assertEqual((Path(directory) / "workday-visa.json").exists(), not persistent)

    def test_workday_missing_card_does_not_block_valid_later_listings(self):
        source = Source("visa", "Visa", ("https://visa.wd5.myworkdayjobs.com/jobs",),
                        "https://visa.com", request_method="POST", paginate=True,
                        request_bodies=(json.dumps({"offset": 0, "limit": 2}),))
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            client.cache_dir = Path(directory)
            def page(rows):
                return FetchResult(source.urls[0], source.urls[0], "application/json",
                                   json.dumps({"total": 3, "jobPostings": rows}))
            def row(i):
                return {"title": "Product Manager Intern", "externalPath": f"/job/NY/Role_REF{i}",
                        "locationsText": "New York, NY"}
            monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), None, None, 1, False)
            pages = [page([row(1), {"bulletFields": ["REF9999W"]}]), page([row(3)])]
            with patch.object(client, "fetch", side_effect=pages):
                result = monitor._check_source(source)
            self.assertFalse(result.succeeded)
            self.assertIn("REF9999W", result.errors[0])
            self.assertEqual(len(result.jobs), 2)
            self.assertFalse((Path(directory) / "workday-visa.json").exists())

    def test_workday_overlap_requires_distinct_positions_and_all_existing_paths(self):
        source = Source("visa", "Visa", ("https://visa.wd5.myworkdayjobs.com/jobs",),
                        "https://visa.com", request_method="POST", paginate=True,
                        request_bodies=(json.dumps({"offset": 0, "limit": 20}),))
        for changed in (True, False):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                client = FakeClient()
                client.cache_dir = Path(directory)
                def fetch(url, headers, method, body):
                    offset = json.loads(body)["offset"]
                    ids = list(range(offset, min(40, offset + 20)))
                    if offset == 20:
                        ids[8] = ids[7]
                    if offset == 30 and changed:
                        ids[-1] = 99
                    rows = [{"title": "Product Manager Intern", "externalPath": f"/job/NY/Role_REF{i}",
                             "locationsText": "New York, NY"} for i in ids]
                    return FetchResult(url, url, "application/json",
                                       json.dumps({"total": 40 if not offset else 0, "jobPostings": rows}))
                monitor = Monitor((source,), client, RoleFilter(2027, (2026,)), None, None, 1, False)
                with patch.object(client, "fetch", side_effect=fetch):
                    result = monitor._check_source(source)
                self.assertEqual(result.succeeded, not changed)
                if not changed:
                    self.assertEqual(len(result.jobs), 40)
                else:
                    self.assertIn("could not be verified", result.errors[0])

    def test_scans_later_pages_and_rejects_repeated_pages(self) -> None:
        for offset_key, total_key in (("offset", "total"), ("paginationStart", "maxCount")):
            for repeated in (False, True):
                with self.subTest(offset_key=offset_key, repeated=repeated):
                    source = Source(
                        id="example", name="Example", urls=("https://jobs.example.com/api",),
                        career_url="https://jobs.example.com", request_method="POST", paginate=True,
                        request_bodies=(json.dumps({offset_key: 0, "limit": 1}),),
                    )
                    class PagedClient:
                        timeout_seconds = 5
                        def fetch(self, url, extra_headers=None, method="GET", body=""):
                            offset = json.loads(body)[offset_key]
                            title = "Senior Product Manager" if offset < 2 or repeated else "Product Manager: New Grad Accelerator"
                            reported_total = 0 if total_key == "total" and offset else 3
                            payload = {total_key: reported_total, "jobPostings": [{"title": title, "url": "/jobs/1" if repeated else f"/jobs/{offset + 1}", "location": "New York"}]}
                            return FetchResult(url, url, "application/json", json.dumps(payload))
                    monitor = Monitor((source,), PagedClient(), RoleFilter(2027, (2026,)), None, None, 1, False)
                    result = monitor._check_source(source)
                    self.assertEqual(result.succeeded, not repeated)
                    self.assertEqual(len(result.jobs), 0 if repeated else 1)
                    if repeated:
                        self.assertIn("repeated a page", result.errors[0])

    def test_partial_source_fetch_is_not_healthy(self) -> None:
        source = Source(
            id="example",
            name="Example",
            urls=("https://jobs.example.com/one", "https://jobs.example.com/two"),
            career_url="https://jobs.example.com/",
        )
        result = SourceResult(source=source, jobs=(), fetched_urls=1, errors=("second failed",))
        self.assertFalse(result.succeeded)

    def test_delivers_each_job_only_once(self) -> None:
        source = Source(
            id="example",
            name="Example",
            urls=("https://jobs.example.com/search",),
            career_url="https://jobs.example.com/",
        )
        notifier = FakeNotifier()
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "state.sqlite3")
            try:
                monitor = Monitor(
                    sources=(source,),
                    client=FakeClient(),
                    role_filter=RoleFilter(2027, (2024, 2025, 2026)),
                    store=store,
                    notifier=notifier,
                    concurrency=1,
                    alert_on_first_run=True,
                )
                first = monitor.run_once()
                second = monitor.run_once()
                self.assertEqual(first.alerts_delivered, 1)
                self.assertEqual(second.alerts_delivered, 0)
                self.assertEqual(len(notifier.sent), 1)
                self.assertEqual(store.pending_jobs(), ())
            finally:
                store.close()

    def test_suppresses_masters_only_graduate_role_after_detail_check(self) -> None:
        source = Source(
            id="tiktok",
            name="TikTok",
            urls=("https://lifeattiktok.com/search?keyword=product-manager-graduate",),
            career_url="https://lifeattiktok.com/",
            verify_graduate_education=True,
        )
        client = GraduateClient(
            "Minimum Qualifications: Applicants must be completing a Master's degree."
        )
        monitor = Monitor(
            sources=(source,),
            client=client,
            role_filter=RoleFilter(2027, (2024, 2025, 2026)),
            store=None,
            notifier=None,
            concurrency=1,
            alert_on_first_run=True,
        )

        result = monitor._check_source(source)

        self.assertTrue(result.succeeded)
        self.assertEqual(result.jobs, ())


if __name__ == "__main__":
    unittest.main()
