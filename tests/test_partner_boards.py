import json
import unittest
from urllib.parse import parse_qs, urlsplit

from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.partner_boards import GEO_IDS, search_jobs


def card(id):
    return f'''<div class="job-search-card">
        <a class="base-card__full-link" href="https://ca.linkedin.com/jobs/view/apm-at-visa-{id}?trk=tracking"></a>
        <h3 class="base-search-card__title">Associate Product Manager</h3>
        <span class="job-search-card__location">Toronto, Canada</span></div>'''


class VisaBoardTests(unittest.TestCase):
    def test_limited_us_page_and_uk_detail_still_check_canadian_postings(self):
        class Client:
            def fetch(self, url):
                if "jobs-guest" in url:
                    params = parse_qs(urlsplit(url).query)
                    country = params["geoId"][0]
                    if country == GEO_IDS["US"]:
                        raise FetchError("429")
                    body = card(1 if country == GEO_IDS["UK"] else 2)
                elif url.endswith("-1"):
                    raise FetchError("timed out")
                else:
                    job = {"@type": "JobPosting", "hiringOrganization": {"name": "Visa"},
                           "description": "Bachelor's degree required."}
                    body = '<script type="application/ld+json">' + json.dumps(job) + '</script>'
                return FetchResult(url, url, "text/html", body)

        source = Source("visa", "Visa", (), "", verify_all_education=True)
        jobs = search_jobs(Client(), source, RoleFilter(2027, (2026,), ("US", "UK", "CA")))
        self.assertTrue(next(jobs).url.endswith("-2"))
        with self.assertRaisesRegex(ValueError, "US search: 429.*UK detail 1: timed out"):
            next(jobs)

    def test_reads_next_page_filters_employer_and_preserves_visa_requisition(self):
        calls = []

        class Client:
            def fetch(self, url):
                calls.append(url)
                if "jobs-guest" in url:
                    offset = int(parse_qs(urlsplit(url).query)["start"][0])
                    body = card(1) if offset == 0 else card(1) + card(2) + card(3)
                else:
                    name = "Another Company" if url.endswith("-1") else "Visa"
                    job = {"@type": "JobPosting", "hiringOrganization": {"name": name},
                           "identifier": {"name": "Visa", "value": "REF000123W"},
                           "description": "Minimum Qualifications: Master's degree required."
                           if url.endswith("-3") else "Bachelor's degree required."}
                    body = '<script type="application/ld+json">' + json.dumps(job) + '</script>'
                return FetchResult(url, url, "text/html", body)

        source = Source("visa", "Visa", ("https://example.com",), "https://example.com",
                        verify_graduate_education=True)
        roles = list(search_jobs(Client(), source, RoleFilter(2027, (2026,), ("CA",))))
        self.assertEqual(len(calls), 5)
        self.assertEqual([(job.requisition_id, job.url) for job in roles], [
            ("REF000123W", "https://www.linkedin.com/jobs/view/apm-at-visa-2")])

    def test_invalid_search_page_does_not_count_as_an_empty_listing(self):
        class Client:
            def fetch(self, url):
                return FetchResult(url, url, "text/html", "<html>Retry later</html>")

        with self.assertRaisesRegex(ValueError, "unreadable Visa search"):
            list(search_jobs(Client(), Source("visa", "Visa", (), ""), RoleFilter(2027, (2026,))))
