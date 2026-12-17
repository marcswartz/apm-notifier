from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from apm_notifier.config import load_sources, PROJECT_ROOT
from apm_notifier.eligibility import eligible, requires_later_enrolment
from apm_notifier.extract import _matches_title, extract_jobs
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import Job, SourceResult
from apm_notifier.monitor import Monitor
from apm_notifier.notify import NotificationManager, NotificationOutcome
from apm_notifier.state import StateStore


SOURCES = {s.id: s for s in load_sources(PROJECT_ROOT / "config/sources.json")}
ROLES = RoleFilter(2027, (2025, 2026))
OPEN = "Open to recent graduates. We welcome applicants from all fields of study."
PALANTIR = "Deployment Strategist, New Grad - Intel, US Government"


class EligibilityTests(unittest.TestCase):
    def test_four_function_families_for_every_configured_feed(self):
        for key, source in SOURCES.items():
            for title in ("Product Manager Graduate - 2027 Start", "New Grad Growth Analyst",
                          "Marketing Associate", "GTM Operations - New Grad", "Go-to-Market Graduate",
                          "Growth Intern - Summer 2027", "Go to Market Intern", "Marketing Intern",
                          "Product Specialist, Early Career", "Product Strategy New Grad"):
                with self.subTest(key=key, title=title):
                    self.assertTrue(_matches_title(ROLES, title, source))
                    self.assertTrue(eligible(ROLES, title, OPEN))
            for title in ("Product Manager Intern - Fall 2027", "GTM Internship, Spring 2027",
                          "Global Content Ecosystem Policy Operation Graduate (TikTok-Product-Content Ecosystem)",
                          "NA Regional & Product Policy Project Intern - 2027 Start",
                          "Gaming Event and Content Operations Project Intern (TikTok Product-Gaming)",
                          "Senior Growth Analyst", "Growth Engineer, New Grad", "Marketing Intern 2026",
                          "Product Designer New Grad", "Growth Intern - Winter 2027",
                          "Marketing Supervisor", "Product Security Intern"):
                with self.subTest(key=key, title=title):
                    self.assertFalse(_matches_title(ROLES, title, source))

    def test_palantir_exception_is_limited_to_new_grad_role(self):
        self.assertTrue(_matches_title(ROLES, PALANTIR, SOURCES["palantir"]))
        self.assertTrue(_matches_title(ROLES, "Deployed Strategist - New Grad", SOURCES["palantir"]))
        self.assertFalse(_matches_title(ROLES, PALANTIR, SOURCES["vercel"]))
        self.assertFalse(_matches_title(ROLES, "Deployment Strategist", SOURCES["palantir"]))

    def test_existing_clearance(self):
        for line in ("Active Full Scope Poly Level clearance.",
                     "Must already possess a Top Secret clearance.",
                     "Must hold an active U.S. Government security clearance.",
                     "Security clearance: Secret",
                     "A current TS/SCI clearance is required.", "Security clearance required at start.",
                     "Must hold active security clearance", "This position requires a Secret clearance."):
            with self.subTest(line=line):
                self.assertFalse(eligible(ROLES, PALANTIR, "Bachelor's degree.\n\n" + line))
        for line in ("Must be able to obtain a security clearance.", "No clearance is required.",
                     "Active clearance preferred.", "Ability to obtain TS/SCI clearance required."):
            self.assertTrue(eligible(ROLES, PALANTIR, line), line)

    def test_standalone_clearance_after_preferred_qualifications(self):
        header = "Bachelor's degree.\nPreferred Qualifications: Strong SQL.\n"
        for line in ("Security clearance: Secret.", "Clearance level: Full Scope Poly.",
                     "<p>Security clearance:</p><p>Top Secret</p>",
                     "Active Full Scope Poly Level clearance.", "Must already hold a Secret clearance."):
            self.assertFalse(eligible(ROLES, PALANTIR, header + line), line)
        for line in ("Active clearance preferred.", "Active clearance is not required.",
                     "Security clearance: Must be able to obtain a Secret clearance.",
                     "Active Secret clearance or ability to obtain one."):
            self.assertTrue(eligible(ROLES, PALANTIR, header + line), line)

    def test_full_time_graduation_year_and_alternatives(self):
        title = "New Grad Growth Analyst"
        for text in ("Must be graduating in May 2028.", "Must graduate in 2026.",
                     "Class of 2028 only.", "Expected graduation date: December 2028.",
                     "Graduating in Dec. 2028.", "Graduation year:\n2028.",
                     "Must graduate in 2028 or later.", "Graduation year 2026 or earlier.",
                     "Must graduate by June 2026.", "Graduation date no earlier than 2028.",
                     "Graduating between Fall 2025 and Spring 2026."):
            self.assertFalse(eligible(ROLES, title, text), text)
        for text in ("Class of 2027 only.", "Graduating in 2028 preferred.",
                     "Preferred qualifications:\nGraduating in May 2028.",
                     "Must be graduating in December 2026 or May 2027.",
                     "Graduation date between December 2026 and May 2028.",
                     "Graduation year: 2026/2027.", "Class of 2026 or later.",
                     "Graduation date of June 2028 or earlier.",
                     "Must graduate by 2028.", "Graduating after June 2026.",
                     "The company was founded in 2024. Graduates welcome."):
            self.assertTrue(eligible(ROLES, title, text), text)
        self.assertTrue(eligible(ROLES, "Marketing Intern, Summer 2027", "Class of 2028 only."))

    def test_degree_and_experience_limits(self):
        for text in ("Minimum Qualifications: Master's degree in business.",
                     "Currently enrolled in an MBA program", "Ph.D. required",
                     "Required qualifications: Bachelor's degree and a master's degree.",
                     "A bachelor’s degree in business.\nAn advanced degree is required.",
                     "Must be a graduate student.", "Graduate degree required.",
                     "3–5+ years of relevant professional experience.",
                     "5 or more years of relevant work experience with a bachelor's degree.",
                     "2+ years of product, sales or marketing experience.",
                     "1 year of full-time work experience required.",
                     "Graduation date between December 2024 and December 2026.",
                     "This position is part-time.", "Employment type: Contract"):
            with self.subTest(text=text):
                self.assertFalse(eligible(ROLES, "Growth Analyst New Grad", text))
        for text in (OPEN, "Bachelor’s degree required, MBA preferred.",
                     "Minimum qualifications: BS/MS in marketing.", "0-2 years of marketing experience.",
                     "Minimum qualifications: Bachelor's, Master's or PhD.",
                     "Required qualifications: BS, MS, MBA, or PhD.",
                     "B.S. or M.S. in Business.", "Preferred qualifications:\nMBA or PhD.",
                     "Undergraduate or graduate students are welcome.",
                     "Graduation date between December 2026 and May 2027."):
            with self.subTest(text=text):
                self.assertTrue(eligible(ROLES, "New Grad Growth Analyst", text))
        for text in (None, "", "<div> </div>", "loading..."):
            with self.assertRaises(ValueError):
                eligible(ROLES, PALANTIR, text)

    def test_summer_eligibility_for_returning_students(self):
        title = "Growth Intern, Summer 2027"
        for text in ("Must be returning to school after the internship.",
                     "At the end of the internship, you must return to school to continue your education.",
                     "Must be graduating between December 2027 and May 2028.",
                     "Graduating in 2028.", "Must be a rising junior."):
            self.assertTrue(eligible(ROLES, title, text), text)
            self.assertTrue(requires_later_enrolment(text, 2027), text)
        self.assertTrue(eligible(ROLES, title, "May 2027 graduates welcome."))
        self.assertTrue(eligible(ROLES, title, "Graduating in 2028 preferred."))
        self.assertTrue(eligible(ROLES, "Marketing Intern", "Graduating in Summer 2028."))
        self.assertFalse(requires_later_enrolment("Graduating in 2028 preferred.", 2027))
        self.assertTrue(eligible(ROLES, title, "Graduation date between December 2026 and May 2027."))
        for restriction in ("Master's required.", "Active security clearance required.", "MBA students only."):
            self.assertFalse(eligible(ROLES, title, restriction + " Must return to school afterward."))

    def test_return_to_school_note_in_individual_and_batched_alerts(self):
        source = SOURCES["intuit"]
        detail = ("Current enrollment in a degree-seeking program (associate’s, bachelor's, master's, MBA, "
                  "PhD, or the equivalent) with an expected graduation date after the internship ends. "
                  "Relevant programs include bachelor's, master’s, MBA, and PhD students studying Business.")
        job = Job(source.id, source.name, "Summer 2027 Product Manager Intern", "https://example.com/1",
                  requirements=detail)
        monitor = Monitor((source,), Mock(timeout_seconds=5), ROLES, None, None, 1, False)
        checked = monitor._verified_job(source, job, job.url)
        self.assertIn("return-to-school", checked.enrollment_note)
        ordinary = monitor._verified_job(source, replace(job, requirements=OPEN), job.url)
        self.assertFalse(ordinary.enrollment_note)
        notifier = NotificationManager("", "", "", "", 5)
        with patch.object(notifier, "_send_all") as send:
            notifier.send_job(checked)
            for message in send.call_args.args[:2]:
                self.assertIn(checked.enrollment_note, message)
            notifier.send_summer_batch((checked, ordinary))
            self.assertEqual(send.call_args.args[0].count(checked.enrollment_note), 1)

    def test_generic_titles_require_evidence_from_full_ad(self):
        for title in ("Product Manager", "Product Manager, Self-serve Growth",
                      "Product Management (Americas)", "Growth Analyst", "GTM Specialist"):
            self.assertFalse(eligible(ROLES, title, "Bachelor's degree in business."))
            self.assertTrue(eligible(ROLES, title, OPEN))
        self.assertFalse(eligible(ROLES, "Product Management Intern", "This is a 12-month placement."))
        self.assertFalse(eligible(ROLES, "Product Management Intern", "Summer 2026 internship."))

    def test_community_backcheck_and_stale_queue_do_not_bypass_verification(self):
        source = SOURCES["newgrad-community-backcheck"]
        jobs = [Job(source.id, "Example", "Marketing Graduate", f"https://example.com/jobs/{n}",
                    requirements=detail) for n, detail in enumerate((OPEN, "Active TS/SCI clearance.", "MBA required."))]
        client = Mock(timeout_seconds=5)
        client.url_exists.return_value = True
        notifier = Mock(configured_channels=("fake",))
        notifier.send_job.return_value = NotificationOutcome(True)
        with TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "test.db")
            self.addCleanup(store.close)
            store.record_jobs((jobs[1],))
            monitor = Monitor((source,), client, ROLES, store, notifier, 1, True)
            with patch.object(monitor, "_source_jobs", return_value=jobs):
                self.assertEqual(monitor.run_once().alerts_delivered, 1)
                self.assertEqual(monitor.run_once().alerts_delivered, 0)
            notifier.send_job.assert_called_once_with(jobs[0])
            self.assertEqual([j.url for j in store.pending_jobs()], [jobs[1].url])

    def test_backup_must_pass_same_eligibility_gate(self):
        source = SOURCES["nvidia"]
        monitor = Monitor((source,), Mock(timeout_seconds=5), ROLES, None, None, 1, False)
        example = Job(source.id, source.name, "Marketing Graduate", "https://example.com/1", requirements=OPEN)
        with patch.object(monitor, "_source_jobs", side_effect=ValueError("outage")), patch.dict(
            "apm_notifier.monitor.BACKUP_SEARCHES",
            {"eightfold": lambda *args: [example, replace(example, url="https://example.com/2", requirements="MBA required")]},
        ):
            result = monitor._check_source(source)
        self.assertTrue(result.succeeded)
        self.assertEqual(result.jobs, (example,))

    def test_deferred_details_resume_first_and_must_still_qualify(self):
        source = SOURCES["summer-2027-community-backcheck"]
        jobs = [Job(source.id, "Example", "Product Intern", f"https://example.org/{i}",
                    requirements=OPEN) for i in range(3)]
        with TemporaryDirectory() as directory:
            client = Mock(timeout_seconds=5, cache_dir=directory)
            client.url_exists.return_value = True
            monitor = Monitor((source,), client, ROLES, None, None, 1, True)
            with patch.object(monitor, "_source_jobs", return_value=jobs), \
                    patch("apm_notifier.monitor.time.monotonic", side_effect=[0, 1, 181, 182]):
                result = monitor._check_source(source)
            self.assertFalse(result.succeeded)
            self.assertEqual(result.jobs, (jobs[0],))
            self.assertIn("2 community detail checks deferred", result.errors[0])
            client.url_exists.reset_mock()
            monitor = Monitor((source,), client, ROLES, None, None, 1, True)
            updated = [jobs[0], jobs[2], replace(jobs[1], requirements="MBA required.")]
            with patch.object(monitor, "_source_jobs", return_value=updated):
                result = monitor._check_source(source)
            self.assertTrue(result.succeeded)
            self.assertEqual({j.url for j in result.jobs}, {jobs[0].url, jobs[2].url})
            self.assertEqual([call.args[0] for call in client.url_exists.call_args_list],
                             [jobs[i].url for i in (1, 2, 0)])
            self.assertFalse(list(Path(directory).glob("deferred-*.json")))

    def test_pending_and_unseen_community_roles_precede_already_notified(self):
        source = SOURCES["newgrad-community-backcheck"]
        jobs = [Job(source.id, "Example", "Marketing Graduate", f"https://example.org/{i}",
                    requirements=OPEN) for i in range(3)]
        client = Mock(timeout_seconds=5)
        client.url_exists.return_value = True
        notifier = Mock(configured_channels=("fake",))
        notifier.send_job.return_value = NotificationOutcome(True)
        with TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "test.db")
            self.addCleanup(store.close)
            original = replace(jobs[0], title="New Grad Marketing", source_id="example")
            store.record_jobs((original, jobs[1]))
            store.mark_notified(original)
            monitor = Monitor((source,), client, ROLES, store, notifier, 1, True)
            with patch.object(monitor, "_source_jobs", return_value=jobs):
                summary = monitor.run_once()
            self.assertEqual([call.args[0] for call in client.url_exists.call_args_list],
                             [jobs[i].url for i in (1, 2, 0)])
            self.assertEqual((summary.matches, summary.alerts_delivered, summary.alerts_pending), (3, 2, 0))

    def test_failed_summer_batch_retries_then_deduplicates(self):
        source = SOURCES["summer-2027-community-backcheck"]
        jobs = tuple(Job(source.id, "A", "Product Intern", f"https://example.org/{i}") for i in range(3))
        notifier = Mock(configured_channels=("Telegram",))
        notifier.send_summer_batch.side_effect = [NotificationOutcome(False), NotificationOutcome(True)]
        with TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "test.db")
            self.addCleanup(store.close)
            monitor = Monitor((source,), Mock(timeout_seconds=5), ROLES, store, notifier, 1, True)
            with patch.object(monitor, "_check_source", return_value=SourceResult(source, jobs, 1)):
                with self.assertLogs("apm_notifier", level="ERROR"):
                    failed = monitor.run_once()
                self.assertEqual(failed.alerts_pending, 3)
                self.assertEqual(failed.delivery_failures, 3)
                self.assertEqual(monitor.run_once().alerts_delivered, 3)
                self.assertEqual(monitor.run_once().alerts_pending, 0)
            self.assertEqual(notifier.send_summer_batch.call_count, 2)

    def test_yc_company_and_country_use_structured_results(self):
        source = SOURCES["yc-startups"]
        html = """<div data-page=''></div><div data-page="{&quot;props&quot;:{&quot;jobs&quot;:[
          {&quot;id&quot;:1,&quot;title&quot;:&quot;Growth Intern&quot;,&quot;companyName&quot;:&quot;ACME&quot;,
           &quot;jobType&quot;:&quot;Internship&quot;,&quot;location&quot;:&quot;Berlin, Berlin, DE&quot;}]}}"></div>"""
        self.assertFalse(extract_jobs(html, "text/html", source, source.urls[0], ROLES))
        job, = extract_jobs(html.replace("Berlin, Berlin, DE", "Seattle, WA, US"),
                            "text/html", source, source.urls[0], ROLES)
        self.assertEqual((job.company, job.title), ("ACME", "Growth Intern"))
