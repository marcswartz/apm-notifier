import unittest

from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.uber import SITEMAP, XML_FEED, search_jobs


FEED = "https://jobs.uber.com/en/jobs/xml/?rss=true"


def posting(req, title="Associate Product Manager", country="Canada",
            description="Bachelor's degree required.", city="Toronto"):
    return f"""<job>
        <title><![CDATA[{title}]]></title><company>Uber</company>
        <requisitionid>{req}</requisitionid><url>https://jobs.uber.com/en/jobs/{req}/</url>
        <city>{city}</city><country>{country}</country>
        <description><![CDATA[<p>{description}</p>]]></description>
    </job>"""


class Client:
    def __init__(self, rows, sitemap_ids):
        self.calls = []
        self.feed = f"<source><publisher>Uber</publisher>{''.join(rows)}</source>"
        self.xml = self.feed
        links = "".join(f"<url><loc>https://jobs.uber.com/en/jobs/{req}/</loc></url>" for req in sitemap_ids)
        self.sitemap = f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{links}</urlset>'

    def fetch(self, url):
        self.calls.append(url)
        return FetchResult(url, url, "text/xml", {FEED: self.feed, XML_FEED: self.xml, SITEMAP: self.sitemap}[url])


class UberTests(unittest.TestCase):
    source = Source("uber", "Uber", (FEED,), "https://jobs.uber.com/en/jobs/",
                    include_adjacent_marketing=True, verify_all_education=True)
    roles = RoleFilter(2027, (2026,))

    def test_full_feed_uses_inline_qualifications_and_explicit_country(self):
        client = Client([
            posting(1),
            posting(2, "Marketing Coordinator", "United Kingdom", city="London"),
            posting(3, "Product Manager Graduate 2027", "United States",
                    "Minimum Qualifications: Bachelor's or Master's degree.", "Seattle"),
            posting(4, description="Minimum Qualifications: Master's degree required."),
            posting(5, country="France", city="London"),
            posting(6, "Senior Product Manager"),
            posting(7, "Product Manager Graduate 2026"),
            posting(8, "Associate Product Manager, MBA"),
            posting(9),
        ], range(1, 10))
        jobs = list(search_jobs(client, self.source, self.roles))
        self.assertEqual(client.calls, [FEED, SITEMAP])
        self.assertEqual([job.requisition_id for job in jobs], ["1", "2", "3", "9"])
        self.assertEqual(jobs[1].location, "London, United Kingdom")
        self.assertEqual(jobs[2].role_key, ("uber", "req:3"))
        self.assertIn("Bachelor's", jobs[2].requirements)

    def test_xml_view_fills_sitemap_gap_and_does_not_repeat_a_match(self):
        client = Client([posting(1), posting(2)], [2, 3, 4])
        client.xml = Client([posting(2), posting(3), posting(4, description="MBA required.")], []).feed
        jobs = list(search_jobs(client, self.source, self.roles))
        self.assertEqual(client.calls, [FEED, SITEMAP, XML_FEED])
        self.assertEqual([job.requisition_id for job in jobs], ["1", "2", "3"])

    def test_partial_or_stale_feed_keeps_matches_and_reports_mismatched_ids(self):
        jobs = search_jobs(Client([posting(1), posting(2)], [2, 3]), self.source, self.roles)
        self.assertEqual(next(jobs).requisition_id, "1")
        self.assertEqual(next(jobs).requisition_id, "2")
        with self.assertRaisesRegex(ValueError, "1 missing, 1 extra"):
            next(jobs)

    def test_invalid_postings_do_not_hide_later_valid_matches(self):
        rows = [
            posting(1).replace("jobs.uber.com", "example.org"),
            posting(2, description="&nbsp;"),
            posting(3), posting(3), posting(4),
        ]
        jobs = search_jobs(Client(rows, [1, 2, 3, 4]), self.source, self.roles)
        self.assertEqual(next(jobs).requisition_id, "3")
        self.assertEqual(next(jobs).requisition_id, "4")
        with self.assertRaisesRegex(ValueError, "3 invalid or repeated"):
            next(jobs)

    def test_empty_directory_or_sitemap_is_not_a_success(self):
        for client in [Client([], []), Client([posting(1)], [])]:
            with self.subTest(client=client), self.assertRaises(ValueError):
                list(search_jobs(client, self.source, self.roles))
