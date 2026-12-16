import json
from unittest import TestCase
from unittest.mock import Mock

from apm_notifier.filtering import RoleFilter
from apm_notifier.linkedin_careers import search_jobs
from apm_notifier.models import FetchResult, Source


BOARD = "https://api.smartrecruiters.com/v1/companies/LinkedIn3/postings"
SOURCE = Source("linkedin", "LinkedIn", (BOARD,), "https://careers.linkedin.com/", include_adjacent_marketing=True)
FILTER = RoleFilter(2027, (2026,))


def posting(job_id, country="us", req="REF1"):
    return {"id": job_id, "name": "Associate Product Builder", "refNumber": req,
            "location": {"country": country, "fullLocation": f"Office {country}"},
            "company": {"identifier": "LinkedIn3"}}


def detail(job_id, qualifications):
    return {"id": job_id, "active": True,
            "postingUrl": f"https://jobs.smartrecruiters.com/LinkedIn3/{job_id}-associate-product-builder",
            "jobAd": {"sections": {"qualifications": {"text": qualifications}}}}


def client_with(*payloads):
    client = Mock()
    client.fetch.side_effect = [FetchResult("", "", "application/json", json.dumps(data)) for data in payloads]
    return client


class LinkedInCareersTests(TestCase):
    def test_paging_locations_requisition_identity_and_bachelor_filter(self):
        client = client_with(
            {"totalFound": 5, "offset": 0, "content": [posting("1", "in"), posting("2", "gb")]},
            {"totalFound": 5, "offset": 2, "content": [
                posting("3", "ca"), posting("4", "us", "REF2"), posting("5", "us", "REF3")]},
            detail("2", "Bachelor's or master's degree required."),
            detail("4", "Minimum qualifications: MBA required."),
            detail("5", "Bachelor’s degree required."),
        )
        jobs = list(search_jobs(client, SOURCE, FILTER))
        self.assertEqual([job.requisition_id for job in jobs], ["REF1", "REF3"])
        self.assertEqual(jobs[0].location, "Office gb; Office ca")
        self.assertEqual(client.fetch.call_args_list[1].args[0], BOARD + "?limit=100&offset=2")
        self.assertEqual(client.fetch.call_args_list[2].args[0], BOARD + "/2")

    def test_retired_tenant_repeated_or_truncated_pages_are_unhealthy(self):
        first = {"totalFound": 2, "offset": 0, "content": [posting("1")]}
        for pages in (
            [{"totalFound": 0, "offset": 0, "content": []}],
            [first, {"totalFound": 2, "offset": 1, "content": []}, detail("1", "BA required.")],
            [first, {"totalFound": 2, "offset": 1, "content": [posting("1")]}, detail("1", "BA required.")],
        ):
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                list(search_jobs(client_with(*pages), SOURCE, FILTER))

    def test_page_failure_keeps_verified_first_page_matches_and_signals_error(self):
        client = client_with(
            {"totalFound": 2, "offset": 0, "content": [posting("1")]},
            {"totalFound": 2, "offset": 1, "content": []},
            detail("1", "Bachelor's degree required."),
        )
        jobs = search_jobs(client, SOURCE, FILTER)
        self.assertEqual(next(jobs).requisition_id, "REF1")
        with self.assertRaisesRegex(ValueError, "scan incomplete"):
            next(jobs)

    def test_bad_detail_keeps_other_matches_and_signals_incomplete_scan(self):
        client = client_with(
            {"totalFound": 2, "offset": 0, "content": [posting("1"), posting("2", req="REF2")]},
            {"id": "1", "active": False},
            detail("2", "Bachelor’s degree required."),
        )
        jobs = search_jobs(client, SOURCE, FILTER)
        self.assertEqual(next(jobs).requisition_id, "REF2")
        with self.assertRaisesRegex(ValueError, "posting unavailable"):
            next(jobs)

    def test_unavailable_first_ad_can_fall_back_to_another_office(self):
        client = client_with(
            {"totalFound": 2, "offset": 0, "content": [posting("1"), posting("2", "ca")]},
            {"id": "1", "active": False},
            detail("2", "Bachelor’s degree required."),
        )
        jobs = search_jobs(client, SOURCE, FILTER)
        self.assertIn("/LinkedIn3/2-", next(jobs).url)
        with self.assertRaisesRegex(ValueError, "posting unavailable"):
            next(jobs)
