import subprocess
import io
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
        sleep.assert_called_once_with(0.75)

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
        self.assertIn("Product Manager Intern", result.text)


if __name__ == "__main__":
    unittest.main()
