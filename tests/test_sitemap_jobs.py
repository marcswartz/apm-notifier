import json
from unittest import TestCase
from urllib.error import HTTPError

from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.sitemap_jobs import search_jobs


NIKE = Source("nike", "Nike", ("https://careers.nike.com/sitemap.xml",),
              "https://careers.nike.com/", include_adjacent_marketing=True)
NOW = Source("servicenow", "ServiceNow", ("https://careers.servicenow.com/sitemap.xml",),
             "https://careers.servicenow.com/", include_adjacent_marketing=True)
EN = "https://careers.nike.com/sitemap-12345-en.xml"
FILTER = RoleFilter(2027, (2026,))


def sitemap(*urls, index=False):
    root, row = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    entries = "".join(f"<{row}><loc>{url}</loc></{row}>" for url in urls)
    return f'<{root} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</{root}>'


def detail(title, req, countries=("CA",), description="Bachelor's required."):
    data = {"@type": "JobPosting", "title": title, "description": description,
            "identifier": {"value": req},
            "jobLocation": [{"address": {"addressCountry": c}} for c in countries]}
    return '<script type="application/ld+json">' + json.dumps({"@graph": [data]}) + "</script>"


class Client:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        result = self.data[url]
        if isinstance(result, FetchResult):
            return result
        if isinstance(result, int):
            error = HTTPError(url, result, "blocked", {}, None)
            error.close()
            raise FetchError("blocked") from error
        return FetchResult(url, url, "", result)


class SitemapJobsTests(TestCase):
    def test_english_sitemap_uses_current_index_and_checks_qualifications(self):
        job = "https://careers.nike.com/marketing-associate/job/R-"
        client = Client({
            NIKE.urls[0]: sitemap(EN, EN.replace("-en.", "-fr."), index=True),
            EN: sitemap(*(job + str(i) for i in range(1, 5))),
            job + "1": detail("Marketing Associate", "R-1", ("DE", "GB")),
            job + "2": detail("Marketing Associate", "R-2", ("DE",)),
            job + "3": detail("Marketing Associate", "R-3", description="MBA required."),
            job + "4": detail("Senior Marketing Manager", "R-4"),
        })
        jobs = list(search_jobs(client, NIKE, FILTER))
        self.assertEqual([j.requisition_id for j in jobs], ["R-1"])
        self.assertEqual(jobs[0].location, "GB")
        self.assertIn("Bachelor", jobs[0].requirements)
        self.assertEqual(len(client.calls), 6)

    def test_servicenow_deduplicates_and_preserves_verified_jobs_amid_detail_errors(self):
        urls = [f"https://careers.servicenow.com/jobs/jbr{i}/graduate-product-manager/" for i in range(1, 6)]
        client = Client({
            NOW.urls[0]: sitemap("https://careers.servicenow.com/jobs/", urls[0], *urls),
            urls[0]: "<html>shell</html>",
            urls[1]: detail("Graduate Product Manager", "JBR2", description=""),
            urls[2]: detail("Graduate Product Manager", "JBR8"),
            urls[3]: 403,
            urls[4]: detail("Graduate Product Manager", "JBR5"),
        })
        jobs = search_jobs(client, NOW, FILTER)
        self.assertEqual(next(jobs).requisition_id, "JBR5")
        with self.assertRaisesRegex(ValueError, "detail checks incomplete"):
            next(jobs)
        self.assertEqual(client.calls, [NOW.urls[0], *urls])

    def test_stop_on_rate_limit_or_repeated_access_denial(self):
        urls = [f"https://careers.servicenow.com/jobs/jbr{i}/graduate-product-manager/" for i in range(3)]
        for code, count in ((403, 2), (429, 1)):
            client = Client({NOW.urls[0]: sitemap(*urls), **dict.fromkeys(urls, code)})
            with self.assertRaisesRegex(ValueError, "detail checks incomplete"):
                list(search_jobs(client, NOW, FILTER))
            self.assertEqual(client.calls, [NOW.urls[0], *urls[:count]])

    def test_verified_location_requires_version_and_live_employer_application(self):
        url = "https://careers.servicenow.com/jobs/jbr0003216/outbound-product-manager-intern/"
        application = "https://servicenow.avature.net/careersmarketplace/ApplicationMethods?jobId=6414"
        live = ("<title data-au='title'>\n Applying to Outbound Product Manager Intern &ndash; ServiceNow </title>"
                "<h1 class='banner'>Outbound Product Manager Intern</h1>")
        version = "2026-11-25T00:00:00Z"
        index = sitemap(url).replace("</url>", f"<lastmod>{version}</lastmod></url>")
        client = Client({NOW.urls[0]: index, url: 403, application: live})
        for _ in range(2):
            client.calls.clear()
            with self.assertLogs("apm_notifier", level="INFO") as logs:
                self.assertEqual(list(search_jobs(client, NOW, FILTER)), [])
            self.assertIn("previously verified location Dublin", logs.output[0])
            self.assertEqual(client.calls, [NOW.urls[0], url, application])
        client.calls.clear()
        client.data[url] = detail("Outbound Product Manager Intern", "JBR0003216")
        self.assertEqual(len(list(search_jobs(client, NOW, FILTER))), 1)
        self.assertEqual(client.calls, [NOW.urls[0], url])
        for page, status in (
            (index.replace("11-25", "11-26"), 403),
            (sitemap(url), 403),
            (index, 429),
        ):
            client = Client({NOW.urls[0]: page, url: status})
            with self.subTest(page=page, status=status), self.assertRaisesRegex(ValueError, "detail checks incomplete"):
                list(search_jobs(client, NOW, FILTER))
            self.assertEqual(client.calls, [NOW.urls[0], url])

        for invalid in (
            live.replace("ServiceNow", "Other employer"),
            live.replace("Outbound", "Inbound"),
            live.replace("h1", "div"),
            live + "<p>This job is no longer available.</p>",
            FetchResult(application, application.replace("6414", "6415"), "text/html", live),
            403, 429, 503,
        ):
            with self.subTest(invalid=invalid):
                later = url.replace("3216", "3217")
                client = Client({
                    NOW.urls[0]: index.replace("</urlset>", f"<url><loc>{later}</loc></url></urlset>"),
                    url: 403, application: invalid,
                    later: detail("Outbound Product Manager Intern", "JBR0003217"),
                })
                jobs = search_jobs(client, NOW, FILTER)
                self.assertEqual(next(jobs).requisition_id, "JBR0003217")
                with self.assertRaisesRegex(ValueError, "detail checks incomplete"):
                    next(jobs)

    def test_no_results_invalid_paths_and_wrong_hosts_are_errors(self):
        for source, data in (
            (NIKE, sitemap("https://example.org/sitemap-12345-en.xml", index=True)),
            (NOW, sitemap("https://careers.servicenow.com/")),
            (NOW, sitemap("https://careers.servicenow.com/jobs/unknown/graduate-product-manager/")),
            (NOW, sitemap("https://example.org/jobs/jbr123/graduate-product-manager/")),
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                list(search_jobs(Client({source.urls[0]: data}), source, FILTER))
