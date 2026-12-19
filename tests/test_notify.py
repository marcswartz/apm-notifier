from html import unescape
import re
import unittest
from unittest.mock import patch

from apm_notifier.models import Job, Source, SourceResult
from apm_notifier.notify import NotificationManager, _health_error_summary


class TelegramMessageTests(unittest.TestCase):
    def test_long_alerts_preserve_all_links_and_enrolment_warnings(self):
        notifier = NotificationManager("test", "test", "", "", 5)
        jobs = tuple(Job("test", "A & B" * 200, "🍎" * 1000, f"https://example.com/{i}?a=1&b=2",
                         location="City " * 900, enrollment_note="Must return to school.")
                     for i in range(7))
        with patch.object(notifier, "_send_telegram") as send:
            notifier.send_job(jobs[0])
            notifier.send_summer_batch(jobs)
        self.assertEqual(send.call_count, 2)
        for call, count in zip(send.call_args_list, (1, 7)):
            text = call.args[0]
            visible = unescape(re.sub(r"<[^>]+>", "", text))
            self.assertLessEqual(len(visible.encode("utf-16-le")) // 2, 4096)
            self.assertEqual(visible.count("Must return to school."), count)
            for job in jobs[:count]:
                self.assertIn(job.url, unescape(text))


class HealthErrorSummaryTests(unittest.TestCase):
    def test_partial_detail_warning_explains_what_was_still_checked(self):
        notifier = NotificationManager("test", "test", "", "", 5)
        source = Source("summer", "Summer & Fall", ("https://example.com",), "https://example.com")
        jobs = (Job("summer", "Company", "Growth Intern", "https://example.com/1"),)
        errors = ("https://example.com/2: degree check failed: HTTP Error 403: Forbidden",)
        with patch.object(notifier, "_send_all") as send:
            notifier.send_health(SourceResult(source, jobs, 1, errors))
        for text in send.call_args.args[:2]:
            self.assertIn("Summer & Fall", unescape(text))
            self.assertIn("6 hours", text)
            self.assertIn("verify qualifications for 1 posting.", text)
            self.assertIn("1 match on this feed.", text)
            self.assertIn("retry automatically", text)
            self.assertNotIn("example.com/2", text)

    def test_explains_workday_error_without_a_reason_phrase(self) -> None:
        self.assertEqual(
            _health_error_summary(("https://example.com/jobs: HTTP Error 521: <none>",)),
            "HTTP 521: Career site's server unavailable",
        )

    def test_collapses_repeated_http_errors_without_long_urls(self) -> None:
        errors = (
            "https://example.com/a?long=query: HTTP Error 503: Service Temporarily Unavailable",
            "https://example.com/b?long=query: HTTP Error 503: Service Temporarily Unavailable",
        )

        summary = _health_error_summary(errors)

        self.assertEqual(summary, "HTTP 503: Service Temporarily Unavailable")
        self.assertNotIn("https://", summary)

    def test_summarizes_browser_timeout(self) -> None:
        summary = _health_error_summary(
            ("https://example.com: browser render failed after retry: timed out",)
        )
        self.assertEqual(summary, "Browser rendering timed out after retries")


if __name__ == "__main__":
    unittest.main()
