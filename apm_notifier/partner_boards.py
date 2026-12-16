"""Recent Visa postings on the company's LinkedIn board during Workday outages."""

from collections.abc import Iterator
import json
import re
from urllib.parse import urlencode, urlsplit

from .extract import CareerHTMLParser, LinkedInJobCardParser, _matches_title
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source


GEO_IDS = {"US": "103644278", "CA": "101174742", "UK": "101165590"}
SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"


def _recent_cards(client: HttpClient, country: str) -> Iterator[tuple[str, str, str]]:
    params = {
        "f_C": "2190",  # Visa's LinkedIn organization ID.
        "geoId": GEO_IDS[country],
        "f_TPR": "r604800",
        "sortBy": "DD",
        "keywords": "product OR marketing OR growth OR campaign OR GTM OR \"go to market\"",
        "start": 0,
    }
    for _ in range(2):
        response = client.fetch(f"{SEARCH_URL}?{urlencode(params)}")
        parser = LinkedInJobCardParser()
        parser.feed(response.text)
        if not parser.cards:
            fragment = re.sub(r"<!DOCTYPE html>|<!--.*?-->", "", response.text, flags=re.I | re.S)
            if fragment.strip():
                raise ValueError("LinkedIn returned an unreadable Visa search page")
            return
        yield from parser.cards
        params["start"] += len(parser.cards)


def _visa_posting(text: str) -> dict:
    page = CareerHTMLParser()
    page.feed(text)
    for script in page.json_scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return data
    raise ValueError("LinkedIn returned no readable job posting")


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    """Check two recent search pages per country. LinkedIn provides partial coverage."""
    seen_ids: set[str] = set()
    for country in role_filter.allowed_countries:
        for title, location, href in _recent_cards(client, country):
            if not _matches_title(role_filter, title, source) or not role_filter.matches_location(location, title):
                continue
            if source.verify_graduate_education and not role_filter.allows_bachelors("", title):
                continue
            parts = urlsplit(href)
            host = parts.hostname or ""
            job_id = re.fullmatch(r"/jobs/view/(?:[^/]+-)?(\d+)/?", parts.path)
            if parts.scheme != "https" or not host.endswith(".linkedin.com") or not job_id:
                raise ValueError("LinkedIn returned an invalid posting link")
            if job_id[1] in seen_ids:
                continue
            if len(seen_ids) >= 6:
                return  # Preserve the shared LinkedIn request budget during an outage.
            seen_ids.add(job_id[1])
            url = f"https://www.linkedin.com{parts.path}"
            detail = _visa_posting(client.fetch(url).text)
            employer = detail.get("hiringOrganization")
            if not isinstance(employer, dict) or employer.get("name") != "Visa":
                continue
            description = ""
            if source.verify_graduate_education or source.verify_all_education:
                description = detail.get("description")
                if not isinstance(description, str) or not description.strip():
                    raise ValueError("LinkedIn omitted the Visa job description needed to check qualifications")
                if not role_filter.allows_bachelors(description, title):
                    continue
            identifier = detail.get("identifier")
            req = ""
            if isinstance(identifier, dict) and identifier.get("name") == "Visa":
                value = identifier.get("value")
                if isinstance(value, str) and re.fullmatch(r"REF\d+[A-Z]?", value):
                    req = value
            yield Job(source.id, source.name, title, url, location, requirements=description, requisition_id=req)
