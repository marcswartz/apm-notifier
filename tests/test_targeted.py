from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from apm_notifier.eligibility import eligible
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.targeted import CAPITAL_ONE, search_jobs


def source(key, url):
    return Source(key, key.title(), (url,), url, job_board="targeted",
                  include_adjacent_marketing=True, verify_all_education=True)


INTUIT = source("intuit", "https://jobs.intuit.com/jobs_sitemap.xml")
CAPITAL = source("capital-one", "https://www.capitalonecareers.com/jobs_sitemap.xml")
APPLE = source("apple", "https://jobs.apple.com/en-us/search")


class Directory:
    def __init__(self):
        self.pages = {}
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        return FetchResult(url, url, "text/html", self.pages[url])

    def add(self, sitemap, country, number, title, qualifications="Bachelor's degree required"):
        slug = title.lower().replace(" ", "-")
        url = sitemap.removesuffix("jobs_sitemap.xml") + f"job/city/{slug}/1/{number}"
        data = {
            "@type": "JobPosting", "url": url, "identifier": {"value": f"R{number}"},
            "title": title, "description": f"<p>Basic Qualifications</p><li>{qualifications}</li>",
            "jobLocation": [{"address": {"addressCountry": country}}],
        }
        self.pages[url] = f'<script type="application/ld+json">{json.dumps(data)}</script>'
        current = self.pages.get(sitemap, "<urlset></urlset>")
        self.pages[sitemap] = current.replace("</urlset>", f"<url><loc>{url}</loc></url></urlset>")
        return url


def apple_data(key, value):
    payload = json.dumps({"loaderData": {key: value}})
    return f"<script>window.__staticRouterHydrationData = JSON.parse({json.dumps(payload)})</script>"


class Apple:
    def __init__(self, total=21):
        self.visited = []
        self.ads = {}
        self.failures = set()
        self.rows = [
            {"id": f"{n}-01", "positionId": str(n), "postingTitle": "Software Engineer",
             "transformedPostingTitle": "job", "team": {"teamCode": "MKTG"},
             "postDateInGMT": "2024-01-01T00:00:00Z"}
            for n in range(total)
        ]

    def fetch(self, url):
        args = parse_qs(urlsplit(url).query)
        if "page" in args:
            page = int(args["page"][0])
            self.visited.append(page)
            rows = self.rows[20 * (page - 1):20 * page]
            text = apple_data("search", {
                "filters": {"locations": [{"code": args["location"][0].split("-")[-1]}]},
                "page": page, "totalRecords": len(self.rows), "searchResults": rows,
            })
        else:
            ad = urlsplit(url).path.split("/")[3]
            self.ads[ad] = self.ads.get(ad, 0) + 1
            row = next(row for row in self.rows if row["id"] == ad)
            text = apple_data("jobDetails", {"jobsData": {
                "jobNumber": ad, "positionId": row["positionId"], "postingTitle": row["postingTitle"],
                "locations": [{"countryName": "United States"}, {"countryName": "India"}],
                "minimumQualifications": "" if ad in self.failures else "Bachelor's degree",
                "preferredQualifications": "MBA",
            }})
        return FetchResult(url, url, "text/html", text)


class DirectoryTests(unittest.TestCase):
    roles = RoleFilter(2027, (2026,))
    us = RoleFilter(2027, (2026,), ("US",))

    def test_capital_one_reads_three_directories_and_checks_qualifications(self):
        client = Directory()
        client.add(CAPITAL.urls[0], "United States", 1, "Product Manager Graduate")
        client.add(CAPITAL_ONE["CA"], "Canada", 2, "Growth Analyst")
        client.add(CAPITAL_ONE["UK"], "United Kingdom", 3, "GTM Associate", "MBA required")
        client.add(CAPITAL.urls[0], "India", 4, "Marketing Analyst")
        jobs = list(search_jobs(client, CAPITAL, self.roles))
        self.assertEqual([j.requisition_id for j in jobs], ["R1", "R2", "R3"])
        self.assertEqual(jobs[1].location, "Canada")
        # All candidates reach the central eligibility check with their own description.
        self.assertFalse(self.roles.allows_bachelors(jobs[2].requirements, jobs[2].title))

    def test_intuit_separate_functions_and_summer_internships(self):
        client = Directory()
        titles = ["Associate Product Manager", "Go-to-Market Analyst", "Growth Associate",
                  "Marketing Coordinator", "Summer 2027 Product Manager Intern"]
        for n, title in enumerate(titles):
            client.add(INTUIT.urls[0], "US", n, title)
        jobs = list(search_jobs(client, INTUIT, self.roles))
        self.assertEqual([j.title for j in jobs], titles)
        self.assertTrue(all("Bachelor's degree" in j.requirements for j in jobs))

    def test_missing_detail_fails_coverage_but_preserves_valid_matches(self):
        client = Directory()
        bad = client.add(INTUIT.urls[0], "United States", 1, "Growth Analyst")
        client.pages[bad] = "<h1>Posting unavailable</h1>"
        client.add(INTUIT.urls[0], "Canada", 2, "Marketing Associate")
        jobs = search_jobs(client, INTUIT, self.roles)
        self.assertEqual(next(jobs).requisition_id, "R2")
        with self.assertRaisesRegex(ValueError, "no matching job description"):
            next(jobs)

    def test_rejects_part_time_even_when_title_looks_like_graduate_role(self):
        client = Directory()
        url = client.add(INTUIT.urls[0], "US", 1, "Marketing Graduate")
        client.pages[url] = client.pages[url].replace('"@type":', '"employmentType":"PART_TIME","@type":')
        job, = search_jobs(client, INTUIT, self.roles)
        self.assertFalse(eligible(self.roles, job.title, job.requirements))

    def test_empty_or_foreign_sitemap_is_unhealthy(self):
        client = Directory()
        for xml in ("<urlset/>", "<urlset><url><loc>https://example.com/job/city/apm/1/1</loc></url></urlset>"):
            client.pages[INTUIT.urls[0]] = xml
            with self.assertRaisesRegex(ValueError, "incomplete"):
                list(search_jobs(client, INTUIT, self.roles))

    def test_apple_full_scan_reads_last_page_and_deduplicates_offices(self):
        client = Apple()
        client.rows[0].update(postingTitle="Associate Product Manager")
        client.rows[1].update(postingTitle="Associate Product Manager", positionId="0")
        client.rows[-1].update(postingTitle="Business, Marketing & Creative Undergrad Internships")
        jobs = list(search_jobs(client, APPLE, self.us))
        self.assertEqual(client.visited, [1, 2])
        self.assertEqual([j.requisition_id for j in jobs], ["0", "20"])
        self.assertEqual(jobs[0].location, "United States")
        self.assertTrue(self.roles.allows_bachelors(jobs[0].requirements))
        self.assertEqual(client.ads, {"0-01": 1, "20-01": 1})

    def test_apple_refreshes_a_shifting_directory_once(self):
        class Changed(Apple):
            def fetch(self, url):
                if self.visited == [1] and "page=2" in url:
                    self.rows.insert(0, dict(self.rows[0], id="91-01", positionId="91",
                                             postingTitle="GTM Associate"))
                return super().fetch(url)

        client = Changed()
        client.rows[0].update(postingTitle="Marketing Intern")
        jobs = list(search_jobs(client, APPLE, self.us))
        self.assertEqual(client.visited, [1, 2, 1, 2])
        self.assertEqual([job.requisition_id for job in jobs], ["0", "91"])
        self.assertEqual(client.ads, {"0-01": 1, "91-01": 1})

    def test_apple_checks_newest_jobs_and_rotates_older_pages_after_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Apple(181)
            client.cache_dir = Path(directory)
            list(search_jobs(client, APPLE, self.us))
            self.assertEqual(sorted(client.visited), list(range(1, 11)))
            client.visited.clear()
            client.rows[0]["postingTitle"] = "Growth Analyst"
            client.rows[-1]["postingTitle"] = "Marketing Associate"
            self.assertEqual([j.requisition_id for j in search_jobs(client, APPLE, self.us)], ["0"])
            self.assertEqual(sorted(client.visited), list(range(1, 8)))
            client.visited.clear()
            self.assertEqual([j.requisition_id for j in search_jobs(client, APPLE, self.us)], ["0", "180"])
            self.assertEqual(sorted(client.visited), [1, 2, 8, 9, 10])
            client.visited.clear()
            stale = datetime.now(timezone.utc) - timedelta(days=2)
            (client.cache_dir / "apple-US.json").write_text(json.dumps({"checked": stale.isoformat(), "next": 7}))
            list(search_jobs(client, APPLE, self.us))
            self.assertEqual(len(client.visited), 10)

    def test_failed_page_or_qualification_does_not_advance_apple_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Apple()
            client.cache_dir = Path(directory)
            client.rows[0]["postingTitle"] = "GTM Associate"
            client.rows[1]["postingTitle"] = "New Grad Product Manager"
            client.failures.add("0-01")
            jobs = search_jobs(client, APPLE, self.us)
            self.assertEqual(next(jobs).requisition_id, "1")
            with self.assertRaisesRegex(ValueError, "minimum qualifications"):
                next(jobs)
            self.assertFalse((client.cache_dir / "apple-US.json").exists())
            client.failures.clear()
            client.rows[-1] = client.rows[0]
            with self.assertRaisesRegex(ValueError, "incomplete"):
                list(search_jobs(client, APPLE, self.us))
            self.assertFalse((client.cache_dir / "apple-US.json").exists())
