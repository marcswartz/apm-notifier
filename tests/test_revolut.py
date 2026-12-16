import json
import unittest
from dataclasses import replace
from unittest.mock import patch
from urllib.error import HTTPError

from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source
from apm_notifier.revolut import POSTINGS, SEARCHES, SITEMAP, search_jobs


BOARD = "https://jobs.pointnine.com/jobs?organization.id=21659"
SOURCE = Source("revolut", "Revolut", (BOARD,), "https://www.revolut.com/careers/",
                verify_all_education=True)
UX = "89644052-graduate-programme-2027-product-owner-ux"
TECH = "89644100-graduate-programme-2027-product-owner-technical"
UX_ID = "48244271-6656-42f9-ab2c-caf4531593d3"
TECH_ID = "554c4b14-c988-4c35-bd06-702acf4f36f7"


def page(**jobs):
    data = {"props": {"pageProps": {"initialState": {"jobs": jobs}}}}
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + '</script>'


def posting(slug, **kwargs):
    title = "Graduate Programme 2027: Product Owner " + ("(UX)" if slug == UX else "(Technical)")
    row = dict(slug=slug, title=title, organization={"name": "Revolut"}, status="active",
               locations=[{"name": "Madrid, Spain"}, {"name": "London, UK"}],
               url="https://www.revolut.com/careers/position/" + (UX_ID if slug == UX else TECH_ID),
               description="<h3>What you'll need</h3><li>A bachelor's or master's degree</li>")
    return {**row, **kwargs}


class Board:
    def __init__(self, latest=(TECH,), indexed=(UX, TECH), total=2):
        self.calls = []
        self.pages = {
            BOARD: page(total=total, found=[posting(slug, locations=[]) for slug in latest]),
            **{f"{BOARD}&q={term}": page(total=0, found=[]) for term in SEARCHES},
            SITEMAP: '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                     + ''.join(f'<url><loc>{POSTINGS}{slug}</loc></url>' for slug in indexed)
                     + '</urlset>',
            POSTINGS + UX: page(currentJob=posting(UX)),
            POSTINGS + TECH: page(currentJob=posting(TECH)),
        }

    def fetch(self, url):
        self.calls.append(url)
        text = self.pages[url]
        if isinstance(text, HTTPError):
            text.close()
            raise FetchError(str(text)) from text
        return FetchResult(url, url, "text/html", text)


@patch("apm_notifier.revolut.time.sleep")
class RevolutTests(unittest.TestCase):
    def setUp(self):
        self.roles = RoleFilter(2027, (2026,), ("UK",))

    def test_newest_and_sitemap_union_prefers_verified_details(self, sleep):
        board = Board(indexed=(UX,))
        jobs = list(search_jobs(board, SOURCE, self.roles))
        self.assertEqual({job.requisition_id for job in jobs}, {UX_ID, TECH_ID})
        for job in jobs:
            self.assertEqual(job.location, "London, UK")
            self.assertEqual(job.url, f"https://www.revolut.com/careers/position/{job.requisition_id}/")
            self.assertIn("bachelor", job.requirements)
        self.assertEqual(sleep.call_count, 3 + len(SEARCHES))
        self.assertTrue(all(call.args[0] >= 1 for call in sleep.call_args_list))

    def test_deduplicates_and_filters_location_education_and_titles(self, _):
        board = Board(indexed=(UX, TECH, "9-senior-product-manager"))
        board.pages[POSTINGS + UX] = page(currentJob=posting(
            UX, description="<h3>What you’ll need</h3><li>A master's degree in physics</li>"))
        board.pages[POSTINGS + TECH] = page(currentJob=posting(TECH, locations=[{"name": "Spain"}]))
        self.assertEqual(list(search_jobs(board, SOURCE, self.roles)), [])
        self.assertEqual(len(board.calls), 4 + len(SEARCHES))

    def test_search_closes_gap_between_latest_and_sitemap_and_detects_truncation(self, _):
        board = Board(indexed=(TECH,))
        url = BOARD + "&q=graduate+programme"
        board.pages[url] = page(total=1, found=[posting(UX)])
        jobs = list(search_jobs(board, SOURCE, self.roles))
        self.assertEqual({job.requisition_id for job in jobs}, {TECH_ID, UX_ID})
        board.pages[url] = page(total=22, found=[posting(UX)])
        with self.assertRaisesRegex(ValueError, "1 of 22"):
            list(search_jobs(board, SOURCE, self.roles))

    def test_excludes_expired_and_delisted_from_older_sitemap(self, _):
        for item in (page(currentJob=posting(UX, status="deactivated")),
                     HTTPError(POSTINGS + UX, 404, "Deleted", {}, None)):
            board = Board()
            board.pages[POSTINGS + UX] = item
            jobs = list(search_jobs(board, SOURCE, self.roles))
            self.assertEqual([job.requisition_id for job in jobs], [TECH_ID])

    def test_checks_standalone_growth_marketing_and_market_launch_searches(self, _):
        source = replace(SOURCE, include_adjacent_marketing=True)
        cases = (
            ("graduate+growth", "Growth Graduate"),
            ("graduate+marketing", "Graduate Growth Marketing Manager"),
            ("go+to+market", "Go-to-Market Graduate"),
            ("gtm", "GTM Graduate"),
        )
        for term, title in cases:
            with self.subTest(term=term):
                board = Board(indexed=(TECH,))
                slug = "100-new-opening"
                row = posting(slug, title=title, url=f"https://www.revolut.com/careers/position/{UX_ID}")
                url = BOARD + "&q=" + term
                board.pages[url] = page(total=1, found=[row])
                board.pages[POSTINGS + slug] = page(currentJob=row)
                jobs = list(search_jobs(board, source, self.roles))
                self.assertIn(url, board.calls)
                self.assertIn(title, [job.title for job in jobs])
                self.assertTrue(all("bachelor" in job.requirements for job in jobs))

    def test_growth_role_outside_allowed_countries_is_excluded(self, _):
        board = Board()
        board.pages[POSTINGS + UX] = page(currentJob=posting(
            UX, title="Graduate Growth Marketing Manager",
            locations=[{"name": "Spain"}, {"name": "Poland"}]))
        jobs = list(search_jobs(board, replace(SOURCE, include_adjacent_marketing=True), self.roles))
        self.assertEqual([job.requisition_id for job in jobs], [TECH_ID])

    def test_unreadable_sitemap_still_yields_newest_then_fails(self, _):
        board = Board()
        board.pages[SITEMAP] = "<html>Unavailable</html>"
        jobs = search_jobs(board, SOURCE, self.roles)
        self.assertEqual(next(jobs).requisition_id, TECH_ID)
        with self.assertRaisesRegex(ValueError, "sitemap"):
            next(jobs)

    def test_bad_details_do_not_mask_other_roles_or_count_as_success(self, _):
        for bad in ({"url": "https://example.org/"}, {"description": None}, {"locations": None},
                    {"organization": {"name": "Wrong Company"}}, {"slug": TECH}):
            board = Board()
            board.pages[POSTINGS + UX] = page(currentJob={**posting(UX), **bad})
            jobs = search_jobs(board, SOURCE, self.roles)
            self.assertEqual(next(jobs).requisition_id, TECH_ID)
            with self.assertRaisesRegex(ValueError, "coverage incomplete"):
                next(jobs)

    def test_unreadable_or_incomplete_directory_cannot_silently_pass(self, _):
        board = Board(total=3)
        with self.assertRaisesRegex(ValueError, "does not cover"):
            list(search_jobs(board, SOURCE, self.roles))
        board.pages[BOARD] = "<html>Blocked</html>"
        with self.assertRaisesRegex(ValueError, "omitted its job data"):
            list(search_jobs(board, SOURCE, self.roles))
