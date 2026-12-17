import json
from unittest import TestCase

from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.listings import NETFLIX_JOBS, NETFLIX_SITEMAP, search_jobs
from apm_notifier.models import FetchResult, Source


BLOOMBERG = "https://bloomberg.avature.net/careers/SearchJobs/"
BLOOMBERG_AD = "https://bloomberg.avature.net/careers/JobDetail/APM/"
NETFLIX = "https://explore.jobs.netflix.net/careers?domain=netflix.com&start=0"
ROLES = RoleFilter(2027, (2026,))
TITLE = "Associate Product Manager"


class Client:
    def __init__(self, responses):
        self.calls = []
        self.responses = responses

    def fetch(self, url):
        self.calls.append(url)
        text = self.responses[url]
        if isinstance(text, Exception):
            raise text
        return FetchResult(url, url, "text/html", text)


def card(req, location="London, United Kingdom"):
    return f'''<article class="article article--result"><a href="{BLOOMBERG_AD}{req}">{TITLE}</a>
        <span class="list-item-location">{location}</span><a href="{BLOOMBERG_AD}{req}">Apply</a></article>'''


def bloomberg_detail(text):
    return f'''<article class="article article--details"><h2>Description &amp; Requirements</h2>
               <div><p>{text}</p></div></article>'''


def latest(count, req):
    payload = {"count": count, "positions": [{"id": req, "name": TITLE, "location": "Vancouver, Canada"}]}
    return "<code>" + json.dumps(payload) + "</code>"


def index(*rows):
    return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>{NETFLIX_JOBS}{slug}</loc></url>" for slug in rows) + "</urlset>")


def netflix_detail(req, country="US"):
    data = {"@type": "JobPosting", "title": TITLE, "url": NETFLIX_JOBS + str(req) + "-apm?domain=netflix.com",
            "jobLocation": {"address": {"addressCountry": {"name": country}, "addressRegion": "NY," + country,
                                        "addressLocality": "New York"}},
            "description": "Minimum qualifications: Bachelor's or master's degree."}
    return '<script type="application/ld+json">' + json.dumps(data) + '</script>'


class ListingsTests(TestCase):
    bloomberg = Source("bloomberg", "Bloomberg", (BLOOMBERG,), BLOOMBERG, include_adjacent_marketing=True)
    netflix = Source("netflix", "Netflix", (NETFLIX,), NETFLIX, include_adjacent_marketing=True)

    def test_bloomberg_paginates_ignores_apply_duplicates_and_skips_non_target_offices(self):
        count = '<div aria-label="3 results"></div>'
        client = Client({
            BLOOMBERG: count + card(1, "Sydney, New South Wales, Australia") + card(2),
            BLOOMBERG_AD + "2": bloomberg_detail("Bachelor's degree."),
            BLOOMBERG + "?jobRecordsPerPage=12&jobOffset=2": count + card(3, "Austin, United States"),
            BLOOMBERG_AD + "3": bloomberg_detail("Master's degree required."),
        })
        jobs = list(search_jobs(client, self.bloomberg, ROLES))
        self.assertEqual([job.requisition_id for job in jobs], ["2", "3"])
        self.assertEqual(len(client.calls), 4)
        self.assertIn("Bachelor's", jobs[0].requirements)
        self.assertFalse(ROLES.allows_bachelors(jobs[1].requirements))

    def test_bloomberg_page_errors_do_not_lose_earlier_match(self):
        count = '<div aria-label="2 results"></div>'
        for broken in (count + card(1), count, "Unavailable", '<div aria-label="1 result"></div>'):
            client = Client({
                BLOOMBERG: count + card(1),
                BLOOMBERG_AD + "1": bloomberg_detail("Bachelor's degree."),
                BLOOMBERG + "?jobRecordsPerPage=12&jobOffset=1": broken,
            })
            jobs = search_jobs(client, self.bloomberg, ROLES)
            self.assertEqual(next(jobs).requisition_id, "1")
            with self.assertRaises(ValueError):
                next(jobs)

    def test_bloomberg_recovers_a_changed_count_without_repeating_alerts(self):
        first = '<div aria-label="2 results"></div>'
        updated = '<div aria-label="3 results"></div>'
        client = Client({
            BLOOMBERG: first + card(1),
            BLOOMBERG + "?jobRecordsPerPage=12&jobOffset=1": updated + card(1),
            **{BLOOMBERG_AD + str(i): bloomberg_detail("Bachelor's degree.") for i in (1, 2, 3)},
        })
        jobs = search_jobs(client, self.bloomberg, ROLES)
        self.assertEqual(next(jobs).requisition_id, "1")
        client.responses[BLOOMBERG] = updated + card(3) + card(1) + card(2)
        self.assertEqual([job.requisition_id for job in jobs], ["3", "2"])
        self.assertEqual(client.calls.count(BLOOMBERG), 2)
        self.assertEqual(client.calls.count(BLOOMBERG_AD + "1"), 1)

    def test_bloomberg_unavailable_job_detail_does_not_hide_next_match(self):
        client = Client({
            BLOOMBERG: '<div aria-label="2 results"></div>' + card(1) + card(2),
            BLOOMBERG_AD + "1": bloomberg_detail(""),
            BLOOMBERG_AD + "2": bloomberg_detail("Bachelor's degree."),
        })
        jobs = search_jobs(client, self.bloomberg, ROLES)
        self.assertEqual(next(jobs).requisition_id, "2")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            next(jobs)

    def test_netflix_uses_index_and_newest_jobs_then_verifies_country_and_title(self):
        client = Client({
            NETFLIX: latest(4, 1),
            NETFLIX_SITEMAP: index("2-associate-product-manager-new-york-united-states",
                                   "3-associate-product-manager-sydney-australia",
                                   "4-associate-product-manager-london-united-kingdom"),
            NETFLIX_JOBS + "1": netflix_detail(1),
            NETFLIX_JOBS + "2": netflix_detail(2),
            NETFLIX_JOBS + "4": netflix_detail(4, "FR"),
        })
        jobs = list(search_jobs(client, self.netflix, ROLES))
        self.assertEqual({job.requisition_id for job in jobs}, {"1", "2"})
        self.assertNotIn(NETFLIX_JOBS + "3", client.calls)
        self.assertEqual(jobs[0].location, "New York, NY, US")
        self.assertIn("Minimum qualifications", jobs[0].requirements)

    def test_netflix_missing_or_incomplete_sitemap_keeps_newest_roles(self):
        for missing in (index("1-associate-product-manager-toronto-canada"), FetchError("blocked"), "<xml>"):
            client = Client({NETFLIX: latest(3, 1), NETFLIX_SITEMAP: missing, NETFLIX_JOBS + "1": netflix_detail(1)})
            jobs = search_jobs(client, self.netflix, ROLES)
            self.assertEqual(next(jobs).title, TITLE)
            with self.assertRaisesRegex(ValueError, "scan incomplete"):
                next(jobs)

    def test_netflix_wrong_detail_is_not_a_confirmed_match(self):
        client = Client({
            NETFLIX: latest(1, 1), NETFLIX_SITEMAP: index("1-associate-product-manager-toronto-canada"),
            NETFLIX_JOBS + "1": netflix_detail(12),
        })
        with self.assertRaisesRegex(ValueError, "missing matching Netflix"):
            list(search_jobs(client, self.netflix, ROLES))
