from html import escape
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import Mock
from urllib.error import HTTPError

from apm_notifier.eligibility import PostingClosed, _job_text, read_description
from apm_notifier.fetch import FetchError
from apm_notifier.models import FetchResult, Job


TEXT = (
    "<p>We are hiring a new graduate product analyst for our product team. "
    "You will work with design and engineering, research customer needs and develop new features. "
    "This is a full-time position based in Toronto, Canada.</p>"
    "<h2>Minimum qualifications</h2><p>Bachelor's degree in a related field or equivalent experience.</p>"
)
AD = "913623b4-4052-437b-8281-cfe9457a117d"
DETAIL = "https://simplify.jobs/p/" + AD
WORKDAY = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Toronto/Product-Manager_R100-1"


def client_for(*responses):
    client = Mock()
    client.fetch.side_effect = [
        payload if isinstance(payload, Exception) else
        FetchResult("", "", "text/html", payload) if isinstance(payload, str) else
        FetchResult("", "", "application/json", json.dumps(payload))
        for payload in responses
    ]
    return client


def page(**overrides):
    row = {
        "id": AD, "tracked_obj": "workday:External/Product-Manager_R100-1", "visible": True,
        "archive": False, "active": True, "description": TEXT, **overrides,
    }
    data = {"props": {"pageProps": {"jobPosting": row}}}
    return '<script type="application/json">' + json.dumps(data) + '</script>'


def backcheck(url=WORKDAY):
    return Job("summer-2027-community-backcheck", "Acme", "Product Manager Intern", url, detail_url=DETAIL)


class DescriptionTests(TestCase):
    def test_yc_reads_only_matching_job(self):
        data = {"props": {"job": {"id": 43, "descriptionHtml": TEXT},
                          "similarJobs": [{"descriptionHtml": "Master's degree required"}]}}
        html = '<div data-page="' + escape(json.dumps(data)) + '"></div>'
        result = _job_text(html, "https://www.workatastartup.com/jobs/43")
        self.assertIn("Bachelor's", result)
        self.assertNotIn("Master", result)
        with self.assertRaisesRegex(ValueError, "mismatched"):
            _job_text(html, "https://www.workatastartup.com/jobs/44")

    def test_snap_and_ea_keep_later_articles_and_discard_sidebar(self):
        html = ("<main><article>R00474</article><article>" + TEXT + "</article>"
                "<aside>Master's degree required</aside></main><p>MBA required</p>")
        job = Job("snap", "Snap", "Product Analyst I",
                  "https://wd1.myworkdaysite.com/recruiting/snapchat/snap/job/LA/Analyst_R00474-1")
        client = client_for(html)
        result = read_description(client, job, "")
        client.fetch.assert_called_once_with("https://careers.snap.com/job?id=R00474")
        self.assertIn("Bachelor's", result)
        self.assertNotIn("Master", result)
        self.assertNotIn("MBA", result)
        with self.assertRaisesRegex(ValueError, "requisition"):
            read_description(client_for(html.replace("R00474", "R00475")), job, "")

    def test_article_without_main_and_json_ld(self):
        self.assertIn("Bachelor's", _job_text("<article>" + TEXT + "</article>", ""))
        row = {"@type": "JobPosting", "description": TEXT, "educationRequirements": "MBA mandatory"}
        self.assertIn("MBA mandatory", _job_text('<script type="application/ld+json">' + json.dumps(row) + "</script>", ""))
        with self.assertRaises(PostingClosed):
            _job_text('<script type="application/ld+json">' + json.dumps(dict(row, validThrough="2020-01-01")) + "</script>", "")

    def test_workday_validates_requisition_and_site(self):
        client = client_for({"jobPostingInfo": {"jobReqId": "R100", "jobDescription": TEXT}})
        self.assertIn("Bachelor's", read_description(client, backcheck(), WORKDAY))
        client.fetch.assert_called_once_with(
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/job/Toronto/Product-Manager_R100-1"
        )
        with self.assertRaisesRegex(ValueError, "mismatch"):
            read_description(client_for({"jobPostingInfo": {"jobReqId": "R101", "jobDescription": TEXT}}),
                             Job("acme", "Acme", "Product Manager", WORKDAY), "")

    def test_simplify_fallback_is_matched_and_checked(self):
        client = client_for(FetchError("429"), page())
        self.assertIn("Bachelor's", read_description(client, backcheck(), ""))
        self.assertEqual(client.fetch.call_args.args[0], DETAIL)
        for invalid in (page(id="another"), page(tracked_obj="workday:Other/Product-Manager_R100-1"),
                        page(active=False), page(archive=True), page(visible=False), page(description="loading")):
            with self.subTest(html=invalid), self.assertRaisesRegex(ValueError, "community detail unavailable"):
                read_description(client_for(FetchError("429"), invalid), backcheck(), "")
        with self.assertRaises(PostingClosed):
            read_description(client_for(FetchError("429"), page(end_date="2001-02-03")), backcheck(), "")

    def test_rubrik_uses_exact_greenhouse_ad_and_matching_fallback_only(self):
        url = "https://www.rubrik.com/company/careers/departments/job.8394140?gh_jid=8394140&utm_source=Simplify"
        client = client_for({"id": 8394140, "content": TEXT})
        self.assertIn("Bachelor's", read_description(client, backcheck(url), ""))
        client.fetch.assert_called_once_with("https://boards-api.greenhouse.io/v1/boards/rubrik/jobs/8394140")
        client = client_for(FetchError("403"), page(tracked_obj="greenhouse:rubrik/jobs/8394140"))
        self.assertIn("Bachelor's", read_description(client, backcheck(url), ""))
        client = client_for({"id": 123, "content": TEXT}, page(tracked_obj="greenhouse:rubrik/jobs/123"))
        with self.assertRaisesRegex(ValueError, "mismatch"):
            read_description(client, backcheck(url), "")
        client = client_for()
        with self.assertRaisesRegex(ValueError, "mismatch"):
            read_description(client, backcheck(url.replace("gh_jid=8394140", "gh_jid=123")), "")
        client.fetch.assert_not_called()

    def test_closed_ad_never_uses_mirror(self):
        error = FetchError("job missing")
        error.__cause__ = HTTPError("", 404, "Not Found", {}, BytesIO())
        self.addCleanup(error.__cause__.close)
        client = client_for(error, page())
        with self.assertRaises(PostingClosed):
            read_description(client, backcheck(), "")
        self.assertEqual(client.fetch.call_count, 1)
        with self.assertRaises(PostingClosed):
            _job_text("This position has been filled.", "")

    def test_no_copy_when_direct_page_exists_or_detail_link_untrusted(self):
        client = client_for({"jobPostingInfo": {"jobReqId": "R100", "jobDescription": TEXT}})
        read_description(client, backcheck(), "")
        self.assertEqual(client.fetch.call_count, 1)
        client = client_for(FetchError("429"))
        job = Job("newgrad-community-backcheck", "Acme", "Product Manager", WORKDAY,
                  detail_url="https://simplify.jobs.example.org/p/" + AD)
        with self.assertRaisesRegex(ValueError, "invalid community detail link"):
            read_description(client, job, "")
        self.assertEqual(client.fetch.call_count, 1)

    def test_workable_combines_qualifications_and_description(self):
        url = "https://apply.workable.com/sample/j/ABCD/apply"
        client = client_for({"shortcode": "ABCD", "state": "published", "description": TEXT,
                             "requirements": "<p>Additional education required.</p>"})
        detail = read_description(client, backcheck(url), "")
        self.assertIn("Bachelor's", detail)
        self.assertIn("Additional education", detail)

    def test_oracle_uses_correct_tenant_and_includes_responsibilities(self):
        for host, domain in (("careers.oracle.com", "eeho.fa.us2.oraclecloud.com"),
                             ("eicl.fa.em5.oraclecloud.com", "eicl.fa.em5.oraclecloud.com")):
            client = client_for({"items": [{"Id": "42", "ExternalResponsibilitiesStr": TEXT,
                                             "ExternalQualificationsStr": "Advanced degree required"}]})
            job = backcheck("https://" + host + "/en/sites/CX/job/42")
            detail = read_description(client, job, "https://raw.githubusercontent.com/list")
            self.assertIn("Advanced degree required", detail)
            self.assertIn("Bachelor's", detail)
            self.assertTrue(client.fetch.call_args.args[0].startswith(f"https://{domain}/hcmRestApi/"))
        job = backcheck("https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/42")
        client = client_for(FetchError("302: Outage"), page(tracked_obj="oraclecloud:jpmc/42"))
        self.assertIn("Bachelor's", read_description(client, job, ""))

    def test_no_unverified_content(self):
        job = Job("acme", "Acme", "Product Manager", "https://job-boards.greenhouse.io/acme/jobs/123")
        for payload in ({"id": 123, "content": "unknown"}, {"id": 124, "content": TEXT}, {}):
            with self.assertRaises(ValueError):
                read_description(client_for(payload), job, "")
        with self.assertRaises(ValueError):
            _job_text('<script type="application/ld+json">{"@type":"JobPosting","description":"Oops"}</script>', "")
