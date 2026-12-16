from unittest import TestCase
from unittest.mock import Mock

from apm_notifier.ea import search_pages
from apm_notifier.extract import extract_jobs
from apm_notifier.filtering import RoleFilter
from apm_notifier.models import FetchResult, Source


URL = "https://jobs.ea.com/en_US/careers/SearchJobs/"


def card(job_id, title, department):
    return f"""
        <article class="article article--result">
          <a class="link_result" href="/en_US/careers/JobDetail/Role/{job_id}">{title}</a>
          <span class="list-item-location">Madrid, Spain</span>
          <span class="list-item-jobPostingLocation">
            <span class="list-item-0">Vancouver, Canada, British Columbia</span>
          </span>
          <span class="list-item-department">{department}</span>
        </article>"""


class EASportsTests(TestCase):
    def test_general_product_roles_only_expand_for_sports_including_secondary_offices(self):
        source = Source("ea", "Electronic Arts (EA)", (URL,), URL, include_adjacent_marketing=True)
        html = "".join((
            card(1, "Game Product Manager", "EA Studios - SPORTS"),
            card(2, "Product Manager - EA SPORTS™ FC", "Marketing"),
            card(3, "Product Manager", "EAX"),
            card(4, "Senior Game Product Manager", "EA Studios - SPORTS"),
            card(5, "Associate Game Product Manager", "EA Studios - Respawn"),
            card(6, "Marketing Intern - Summer 2027", "EA Studios - SPORTS"),
            card(7, "Product Manager Intern - Winter 2027", "EA Studios - SPORTS"),
        ))
        jobs = extract_jobs(html, "text/html", source, URL, RoleFilter(2027, (2026,)))
        self.assertEqual([job.url.split("/")[-1] for job in jobs], ["1", "2", "5", "6"])
        self.assertIn("Vancouver", jobs[0].location)

    def test_follows_avature_next_control_and_rejects_truncated_or_repeated_pages(self):
        legend = '<div class="list-controls__text__legend" aria-label="2 results"></div>'
        first = legend + card(1, "Product Manager", "EAX")
        next_link = '<a class="paginationNextLink" href="?jobOffset=1">Next &gt;&gt;</a>'
        second = legend + card(2, "Product Manager", "EA Studios - SPORTS")

        def pages(*html):
            client = Mock()
            client.fetch.side_effect = [FetchResult(URL, URL, "text/html", text) for text in html]
            return list(search_pages(client, URL))

        self.assertEqual(len(pages(first + next_link, second)), 2)
        with self.assertRaisesRegex(ValueError, "1 of 2"):
            pages(first)
        with self.assertRaisesRegex(ValueError, "repeated"):
            pages(first + next_link, first)
