import json
from unittest import TestCase
from unittest.mock import Mock

from apm_notifier.config import PROJECT_ROOT, load_sources
from apm_notifier.fetch import FetchError
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Job, Source
from apm_notifier.monitor import Monitor
from apm_notifier.new_boards import SPOTIFY_DIRECTORY, search_jobs


ROLES = RoleFilter(2027, (2026,))
RIPPLING = "https://api.rippling.com/platform/api/ats/v1/board/rippling/jobs"
ATS = "https://ats.rippling.com/rippling/jobs/"


def board(name, url, **config):
    return Source(name, name.capitalize(), (url,), url, verify_all_education=True,
                  include_adjacent_marketing=True, **config)


def client_for(*responses):
    client = Mock()
    client.fetch.side_effect = [
        payload if isinstance(payload, Exception) else
        FetchResult("", "", "text/html", payload) if isinstance(payload, str) else
        FetchResult("", "", "application/json", json.dumps(payload))
        for payload in responses
    ]
    return client


def greenhouse(ad, **overrides):
    return {"id": ad, "title": "Associate Product Manager", "location": {"name": "Toronto, Canada"},
            "absolute_url": f"https://job-boards.greenhouse.io/vercel/jobs/{ad}",
            "content": "&lt;h3&gt;Minimum Qualifications&lt;/h3&gt;&lt;li&gt;Bachelor’s degree&lt;/li&gt;",
            **overrides}


def rippling(ad, place):
    return {"uuid": ad, "name": "Marketing Coordinator",
            "workLocation": {"label": place}, "url": ATS + ad}


def json_detail(ad, **overrides):
    return {"uuid": ad, "name": "Marketing Coordinator", "companyName": "Rippling",
            "board": {"slug": "rippling"}, "url": ATS + ad,
            "description": {"role": "<h2>Qualifications</h2><p>BA required.</p>"},
            "activeJobApplication": {"question": "Do you have an MBA?"}, **overrides}


def detail(ad, **overrides):
    job = json_detail(ad, **overrides)
    data = {"props": {"pageProps": {"apiData": {"jobPost": job}}}}
    return '<script type="application/json">' + json.dumps(data) + '</script>'


class EmployerBoardTests(TestCase):
    def check_board(self, key, *pages):
        source = next(s for s in load_sources(PROJECT_ROOT / "config/sources.json") if s.id == key)
        client = client_for(*pages)
        client.timeout_seconds = 5
        result = Monitor((source,), client, ROLES, None, None, 1, False)._check_source(source)
        return client, result

    def test_opendoor_uses_its_own_directory_and_verifies_each_description(self):
        board_url = "https://api.rippling.com/platform/api/ats/v1/board/opendoor/jobs"
        link = "https://ats.rippling.com/opendoor/jobs/"
        title = "Product Manager Graduate - 2027 Start"
        rows = [dict(rippling(ad, place), name=title, url=link + ad)
                for ad, place in (("1", "Toronto, Canada"), ("1", "Miami, FL"),
                                  ("2", "Toronto, Canada"), ("3", "London, UK"))]
        opendoor = dict(companyName="Opendoor", board={"slug": "opendoor"}, name=title)
        client, result = self.check_board(
            "opendoor", rows, json_detail("1", url=link + "1", **opendoor),
            FetchError("Unavailable"), detail("2", url=link + "2", **opendoor,
                                               description={"role": "MBA required."}),
            json_detail("3", url=link + "3", **opendoor, employmentType={"id": "Part-time"}),
        )
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual([c.args[0] for c in client.fetch.call_args_list],
                         [board_url, board_url + "/1", board_url + "/2", link + "2", board_url + "/3"])
        self.assertEqual(len(result.jobs), 1)
        job, = result.jobs
        self.assertEqual((job.company, job.url, job.location), ("Opendoor", link + "1", "Toronto, Canada; Miami, FL"))

    def test_opendoor_rejects_another_employer_on_both_detail_paths(self):
        url = "https://ats.rippling.com/opendoor/jobs/1"
        row = dict(rippling("1", "Toronto, Canada"), url=url)
        _, result = self.check_board("opendoor", [row], json_detail("1", url=url), detail("1", url=url))
        self.assertFalse(result.succeeded)
        self.assertEqual(result.jobs, ())

    def test_wispr_flow_uses_listed_roles_and_verifies_secondary_offices_and_degree(self):
        def listing(ad, **options):
            return {"id": ad, "jobUrl": f"https://jobs.ashbyhq.com/wispr-flow/{ad}",
                    "title": "Growth Analyst", "employmentType": "FullTime", "isListed": True,
                    "location": "Remote", "address": {"postalAddress": {"addressCountry": "United States"}},
                    "descriptionPlain": "Open to new graduates. Bachelor's degree welcome.", **options}

        rows = [listing("a"), listing("b", isListed=False), listing("c", employmentType="PartTime"),
                listing("d", title="Marketing Intern - Summer 2027", descriptionHtml="<p>MBA required.</p>"),
                listing("e", title="GTM Operations", employmentType="Intern", location="Bangalore",
                        address=None, secondaryLocations=[{"location": "Toronto", "address": {
                            "postalAddress": {"addressCountry": "Canada"}}}]),
                listing("f", title="Product Manager, New Grad", descriptionPlain="Active TS/SCI clearance required."),
                listing("g", title="Growth Intern, Fall 2027")]
        client, result = self.check_board("wispr-flow", {"jobs": rows})
        client.fetch.assert_called_once_with("https://api.ashbyhq.com/posting-api/job-board/wispr-flow")
        self.assertTrue(result.succeeded, result.errors)
        self.assertEqual([(j.company, j.requisition_id, j.location) for j in result.jobs],
                         [("Wispr Flow", "a", "Remote, United States"), ("Wispr Flow", "e", "Toronto, Canada")])

    def test_wispr_flow_does_not_silently_accept_a_missing_board_or_mismatched_url(self):
        for data in ({}, {"jobs": [{"title": "Marketing Intern", "id": "x",
                                    "jobUrl": "https://jobs.ashbyhq.com/another/x"}]}):
            _, result = self.check_board("wispr-flow", data)
            self.assertFalse(result.succeeded)
            self.assertEqual(result.jobs, ())

    def test_greenhouse_content_and_location_metadata(self):
        url = "https://boards-api.greenhouse.io/v1/boards/cloudflare/jobs"
        source = board("cloudflare", url, url_template="https://job-boards.greenhouse.io/cloudflare/jobs/{id}")
        rows = [
            greenhouse(11, location={"name": "Hybrid"}, metadata=[
                {"name": "Job Posting Location", "value": ["San Francisco, US", "Austin, US"]}]),
            greenhouse(12, location={"name": "Distributed"}, offices=[{"name": "London, UK"}]),
            greenhouse(13, location={"name": "Sydney, New South Wales, Australia"}),
        ]
        client = client_for({"jobs": rows, "meta": {"total": 3}})
        jobs = list(search_jobs(client, source, ROLES))
        client.fetch.assert_called_once_with(url + "?content=true")
        self.assertEqual(len(jobs), 2)
        self.assertIn("San Francisco", jobs[0].location)
        self.assertIn("Austin", jobs[0].location)
        self.assertEqual(jobs[0].requirements, "Minimum Qualifications\n\nBachelor’s degree")
        old = Job("tracker", source.name, "APM", "https://boards.greenhouse.io/cloudflare/jobs/11?gh_jid=11")
        self.assertEqual(jobs[0].role_key, old.role_key)

    def test_empty_content_or_count_mismatch_does_not_hide_valid_postings(self):
        url = "https://boards-api.greenhouse.io/v1/boards/vercel/jobs?content=true"
        source = board("vercel", url)
        for missing in (greenhouse(1, content=None), greenhouse(1, content="&lt;br&gt;")):
            client = client_for({"jobs": [missing, greenhouse(2)], "meta": {"total": 2}})
            found = search_jobs(client, source, ROLES)
            self.assertEqual(next(found).requisition_id, "2")
            with self.assertRaisesRegex(ValueError, "description"):
                next(found)
            client.fetch.assert_called_once_with(url)
        with self.assertRaisesRegex(ValueError, "1 of 2"):
            list(search_jobs(client_for({"jobs": [greenhouse(1)], "meta": {"total": 2}}), source, ROLES))

    def test_block_uses_official_https_link(self):
        source = board("block", "https://api.greenhouse.io/v1/boards/block/jobs")
        row = greenhouse(2, absolute_url="http://block.xyz/careers/jobs/2?gh_jid=2")
        jobs = list(search_jobs(client_for({"jobs": [row], "meta": {"total": 1}}), source, ROLES))
        self.assertEqual(jobs[0].url, "https://block.xyz/careers/jobs/2?gh_jid=2")

    def test_rippling_merges_locations_and_keeps_only_verified_descriptions(self):
        source = board("rippling", RIPPLING)
        rows = [rippling("1", "Sydney, Australia"), rippling("2", "Toronto, Canada"),
                rippling("2", "London, UK"), rippling("2", "London, UK"), rippling("3", "VA")]
        client = client_for(rows, json_detail("2"), json_detail("3"))
        jobs = list(search_jobs(client, source, ROLES))
        self.assertEqual([job.requisition_id for job in jobs], ["2", "3"])
        self.assertEqual(jobs[0].location, "Toronto, Canada; London, UK")
        self.assertEqual(jobs[1].location, "VA, US")
        self.assertEqual(jobs[0].requirements, "Qualifications\n\nBA required.")
        self.assertEqual(jobs[0].url, ATS + "2")
        self.assertEqual([call.args[0] for call in client.fetch.call_args_list],
                         [RIPPLING, RIPPLING + "/2", RIPPLING + "/3"])

    def test_rippling_recovers_with_matching_html_if_api_is_unavailable_or_mismatched(self):
        source = board("rippling", RIPPLING)
        rows = [rippling("1", "Toronto, Canada")]
        for broken in (FetchError("Unavailable"), "<html></html>", json_detail("3"),
                       json_detail("1", board={"slug": "other"}), json_detail("1", companyName="Other"),
                       json_detail("1", url=ATS + "3")):
            client = client_for(rows, broken, detail("1"))
            self.assertEqual(len(list(search_jobs(client, source, ROLES))), 1)
            client.fetch.assert_called_with(ATS + "1")

    def test_rippling_skips_unlisted_and_rejects_missing_qualifications(self):
        source = board("rippling", RIPPLING)
        rows = [rippling("1", "Toronto, Canada")]
        client = client_for(rows, json_detail("1", unlistedFromSearch=True))
        self.assertEqual(list(search_jobs(client, source, ROLES)), [])
        client = client_for(rows, json_detail("1", description={"company": "About Rippling"}))
        with self.assertRaisesRegex(ValueError, "missing role description"):
            list(search_jobs(client, source, ROLES))

    def test_bad_rippling_details_do_not_hide_other_matches(self):
        source = board("rippling", RIPPLING)
        listing = [rippling("1", "Toronto, Canada"), rippling("2", "San Francisco, CA")]
        for broken in (FetchError("Unavailable"), detail("3"), detail("1", description={}), "<html></html>"):
            jobs = search_jobs(client_for(listing, FetchError("Unavailable"), broken, json_detail("2")), source, ROLES)
            self.assertEqual(next(jobs).requisition_id, "2")
            with self.assertRaisesRegex(ValueError, "Rippling scan incomplete"):
                next(jobs)

    def test_lever_includes_new_grad_echo_team_and_full_requirements(self):
        source = board("palantir", "https://api.lever.co/v0/postings/palantir?mode=json")
        def listing(ad, title, country):
            return {"id": ad, "text": title, "country": country,
                    "categories": {"location": "Washington, D.C.", "team": "Echo"},
                    "hostedUrl": f"https://jobs.lever.co/palantir/{ad}",
                    "descriptionPlain": "Join the team", "lists": [
                        {"text": "What We Require", "content": "<ul><li>Active clearance required.</li></ul>"}],
                    "additionalPlain": "Minimum qualifications: BA required."}
        client = client_for([
            listing("1", "Deployment Strategist, New Grad - Intel, US Government", "US"),
            listing("2", "Deployment Strategist, New Grad - Commercial", "KR"),
            listing("3", "Deployment Strategist", "GB"),
        ])
        jobs = list(search_jobs(client, source, ROLES))
        self.assertEqual([job.requisition_id for job in jobs], ["1"])
        self.assertIn("Active clearance required.", jobs[0].requirements)
        self.assertIn("BA required.", jobs[0].requirements)
        client.fetch.assert_called_once_with(source.urls[0])

    def test_empty_lever_directory_must_be_confirmed_by_spotify(self):
        source = board("spotify", "https://api.lever.co/v0/postings/spotify?mode=json")
        client = client_for([], {"result": []})
        self.assertEqual(list(search_jobs(client, source, ROLES)), [])
        client.fetch.assert_called_with(SPOTIFY_DIRECTORY)
        with self.assertRaisesRegex(ValueError, "no postings"):
            list(search_jobs(client_for([], {"result": [{"title": "APM"}]}), source, ROLES))
