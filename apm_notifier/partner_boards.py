"""Recent Visa postings on the company's LinkedIn board during Workday outages."""

from collections.abc import Iterator
import json
import re
from urllib.parse import urlencode, urlsplit

from .extract import CareerHTMLParser, LinkedInJobCardParser, _matches_title
from .fetch import FetchError, HttpClient, ScanBudgetExceeded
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
    # Give each country a turn before spending the remaining detail
    # requests. A missing page or posting can't hide the other countries.
    searches = {country: _recent_cards(client, country) for country in role_filter.allowed_countries}
    errors = []
    while searches and len(seen_ids) < 6:
        for country, cards in list(searches.items()):
            if len(seen_ids) >= 6:
                break
            try:
                title, location, href = next(cards)
            except StopIteration:
                del searches[country]
                continue
            except ScanBudgetExceeded:
                raise
            except (FetchError, ValueError) as error:
                errors.append(f"{country} search: {error}")
                del searches[country]
                continue
            if not _matches_title(role_filter, title, source) or not role_filter.matches_location(location, title):
                continue
            if source.verify_graduate_education and not role_filter.allows_bachelors("", title):
                continue
            parts = urlsplit(href)
            host = parts.hostname or ""
            job_id = re.fullmatch(r"/jobs/view/(?:[^/]+-)?(\d+)/?", parts.path)
            if parts.scheme != "https" or not host.endswith(".linkedin.com") or not job_id:
                errors.append(f"{country} search: LinkedIn returned an invalid posting link")
                continue
            if job_id[1] in seen_ids:
                continue
            seen_ids.add(job_id[1])
            url = f"https://www.linkedin.com{parts.path}"
            try:
                detail = _visa_posting(client.fetch(url).text)
            except ScanBudgetExceeded:
                raise
            except (FetchError, ValueError) as error:
                errors.append(f"{country} detail {job_id[1]}: {error}")
                continue
            employer = detail.get("hiringOrganization")
            if not isinstance(employer, dict) or employer.get("name") != "Visa":
                continue
            description = ""
            if source.verify_graduate_education or source.verify_all_education:
                description = detail.get("description")
                if not isinstance(description, str) or not description.strip():
                    errors.append(f"{country} detail {job_id[1]}: missing Visa qualifications")
                    continue
                if not role_filter.allows_bachelors(description, title):
                    continue
            identifier = detail.get("identifier")
            req = ""
            if isinstance(identifier, dict) and identifier.get("name") == "Visa":
                value = identifier.get("value")
                if isinstance(value, str) and re.fullmatch(r"REF\d+[A-Z]?", value):
                    req = value
            yield Job(source.id, source.name, title, url, location, requirements=description, requisition_id=req)
    if errors:
        raise ValueError("; ".join(errors))
