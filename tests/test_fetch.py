from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import io
import threading
import unittest
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError

from apm_notifier.fetch import BrowserRenderer, FetchError, HttpClient
from urllib.request import Request


class BrowserRendererTests(unittest.TestCase):
    def test_community_requests_are_short_and_share_primary_pacing(self):
        client = HttpClient(25)
        details = client.for_community_details()
        self.assertEqual((details.timeout_seconds, details.attempts), (8, 1))
        self.assertEqual((client.timeout_seconds, client.attempts), (25, 2))
        self.assertEqual(HttpClient(4).for_community_details().timeout_seconds, 4)
        with patch("apm_notifier.fetch.time.monotonic", side_effect=(100, 100, 101, 103)), \
                patch("apm_notifier.fetch.time.sleep") as sleep:
            client._pace_linkedin("https://www.linkedin.com/jobs")
            details._pace_linkedin("https://linkedin.com/jobs")
        sleep.assert_called_once_with(2.0)
        with patch("apm_notifier.fetch.urlopen", side_effect=TimeoutError) as request:
            self.assertTrue(details.url_exists("https://example.com/jobs/123", timeout=3))
            self.assertEqual(request.call_args.kwargs["timeout"], 3)

    def test_board_pacing_includes_detail_pages_and_is_independent_by_host(self):
        client = HttpClient(5)
        with patch("apm_notifier.fetch.time.monotonic", side_effect=(100, 100, 100, 100, 100.5, 101.25)), \
                patch("apm_notifier.fetch.time.sleep") as sleep:
            client._pace_board("https://visa.wd5.myworkdayjobs.com/jobs")
            client._pace_board("https://nvidia.wd5.myworkdayjobs.com/jobs")
            client._pace_board("https://visa.wd5.myworkdayjobs.com/job/123")
        sleep.assert_called_once_with(7.5)

    def test_visa_cooldown_is_shared_by_details_and_searches(self):
        client = HttpClient(25, attempts=1)
        url = "https://visa.wd5.myworkdayjobs.com/jobs"
        error = HTTPError(url, 429, "Too Many Requests", {"Retry-After": "90"}, None)
        with patch("apm_notifier.fetch.time.monotonic", return_value=100), \
                patch.object(client, "_open_request", side_effect=error) as request, \
                patch("apm_notifier.fetch.time.sleep") as sleep:
            with self.assertRaisesRegex(FetchError, "429"):
                client.fetch(url)
            with self.assertRaisesRegex(FetchError, "Retry-After"):
                client.for_community_details().fetch(url + "/123")
            sleep.assert_not_called()
            request.assert_called_once()

    def test_visa_brief_limit_waits_before_single_retry(self):
        client = HttpClient(25)
        url = "https://visa.wd5.myworkdayjobs.com/jobs"
        error = HTTPError(url, 429, "Too Many Requests", {}, None)
        with patch("apm_notifier.fetch.time.monotonic", return_value=100), \
                patch.object(client, "_open_request", side_effect=error) as request, \
                patch("apm_notifier.fetch.time.sleep") as sleep:
            with self.assertRaisesRegex(FetchError, "429"):
                client.fetch(url)
            sleep.assert_called_once_with(30)
            self.assertEqual(request.call_count, 2)

    def test_requests_share_deadline_across_clients_and_bound_socket_time(self):
        client = HttpClient(25)
        client.deadline = 103
        details = client.for_community_details()
        url = "https://example.com/jobs"
        with patch("apm_notifier.fetch.time.monotonic", return_value=100), \
                patch("apm_notifier.fetch.urlopen", side_effect=TimeoutError) as request:
            with self.assertRaises(FetchError):
                details.fetch(url)
            self.assertEqual(request.call_args.kwargs["timeout"], 3)
        with patch("apm_notifier.fetch.time.monotonic", return_value=103), \
                patch("apm_notifier.fetch.urlopen") as request, patch("apm_notifier.fetch.time.sleep") as sleep:
            for read in (details.fetch, details.url_exists, client.fetch):
                with self.assertRaisesRegex(FetchError, "scan budget exhausted"):
                    read(url)
            request.assert_not_called()
            sleep.assert_not_called()

    def test_retry_cannot_spend_time_reserved_for_delivery(self):
        client = HttpClient(25)
        client.deadline = 101
        with patch("apm_notifier.fetch.time.monotonic", return_value=100), \
                patch("apm_notifier.fetch.urlopen", side_effect=TimeoutError) as request, \
                patch("apm_notifier.fetch.time.sleep") as sleep:
            with self.assertRaisesRegex(FetchError, "not enough scan time"):
                client.fetch("https://example.com/jobs")
            request.assert_called_once()
            sleep.assert_not_called()

    def test_long_retry_after_defers_to_next_scan(self):
        client = HttpClient(5)
        url = "https://jobs.nvidia.com/api/pcsx/search"
        error = HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, None)
        with patch.object(client, "_open_request", side_effect=error) as request:
            with self.assertRaisesRegex(FetchError, "429"):
                client.fetch(url)
        request.assert_called_once()

    def test_linkedin_employer_feeds_share_a_request_budget(self) -> None:
        client = HttpClient(5)
        with patch("apm_notifier.fetch.time.monotonic", side_effect=(100, 100, 101, 103)), patch("apm_notifier.fetch.time.sleep") as sleep:
            client._pace_linkedin("https://www.linkedin.com/jobs-guest/search?f_C=1")
            client._pace_linkedin("https://uk.linkedin.com/jobs-guest/search?f_C=2")
            client._pace_linkedin("https://jobs.example.com/jobs")
        sleep.assert_called_once_with(2.0)

    def test_dayforce_search_bootstraps_anonymous_csrf_session(self) -> None:
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = io.BytesIO(b'{"csrfToken":"public-test-token"}')
        request = Request("https://jobs.dayforcehcm.com/api/geo/qfg/jobposting/search", data=b'{}', method="POST")
        with patch("apm_notifier.fetch.build_opener", return_value=opener):
            HttpClient(5)._open_request(request)
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(request.get_header("X-csrf-token"), "public-test-token")

    def test_retries_a_transient_browser_timeout(self) -> None:
        renderer = BrowserRenderer(5)
        renderer.executable = "/bin/true"
        success = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='<a href="/jobs/1">Product Manager Intern</a>',
            stderr="",
        )
        with (
            patch(
                "apm_notifier.fetch.subprocess.run",
                side_effect=(subprocess.TimeoutExpired("chromium", 5), success),
            ) as run,
            patch("apm_notifier.fetch.time.sleep"),
        ):
            result = renderer.fetch("https://jobs.example.com")

        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        self.assertIn("Product Manager Intern", result.text)

    def test_two_browser_slots_use_separate_temporary_profiles(self) -> None:
        renderer = BrowserRenderer(25)
        renderer.executable = "/bin/true"
        barrier = threading.Barrier(2, timeout=5)
        profiles = []

        def render(command, **kwargs):
            option = next(arg for arg in command if arg.startswith("--user-data-dir="))
            profile = Path(option.split("=", 1)[1])
            profiles.append(profile)
            self.assertTrue(profile.is_dir())
            barrier.wait()
            self.assertFalse(renderer._render_slots.acquire(blocking=False))
            barrier.wait()
            return subprocess.CompletedProcess(command, 0, "<html>jobs</html>", "")

        with patch("apm_notifier.fetch.subprocess.run", side_effect=render), \
                ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(renderer.fetch, ("https://a.example.com", "https://b.example.com")))
        self.assertEqual(len(set(profiles)), 2)
        self.assertFalse(any(path.exists() for path in profiles))

    def test_browser_budget_includes_wait_and_prevents_late_retry(self) -> None:
        renderer = BrowserRenderer(25)
        renderer.executable = "/bin/true"
        renderer.deadline = 100
        with (
            patch("apm_notifier.fetch.time.monotonic", side_effect=(90, 97, 100)),
            patch("apm_notifier.fetch.time.sleep") as sleep,
            patch("apm_notifier.fetch.subprocess.run",
                  side_effect=subprocess.TimeoutExpired("chromium", 3)) as run,
        ):
            with self.assertRaisesRegex(FetchError, "budget exhausted"):
                renderer.fetch("https://jobs.example.com")
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["timeout"], 3)
            sleep.assert_not_called()

    def test_exhausted_browser_budget_does_not_start_process(self) -> None:
        renderer = BrowserRenderer(25)
        renderer.executable = "/bin/true"
        renderer.deadline = 0
        with patch("apm_notifier.fetch.subprocess.run") as run:
            with self.assertRaisesRegex(FetchError, "budget exhausted"):
                renderer.fetch("https://jobs.example.com")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
