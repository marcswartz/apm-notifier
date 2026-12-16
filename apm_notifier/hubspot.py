"""Read the paginated jobs and individual posting descriptions on HubSpot Careers."""
from __future__ import annotations

from collections.abc import Iterator
import json
import re
from urllib.parse import urljoin, urlsplit

from .extract import CareerHTMLParser, _matches_title
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source, canonical_url, normalize_space


def _directory_page(text: str) -> dict:
    # The Next.js page can split the job list across several inline script tags.
    decoder = json.JSONDecoder()
    parts = []
    for marker in re.finditer(r"self\.__next_f\.push\(", text):
        chunk, _ = decoder.raw_decode(text, marker.end())
        if isinstance(chunk, list) and len(chunk) == 2 and chunk[0] == 1:
            parts.append(chunk[1])
    data = "".join(parts)
    for marker in re.finditer(r'\{"jobs":\[', data):
        page, _ = decoder.raw_decode(data, marker.start())
        if all(type(page.get(key)) is int for key in ("currentPage", "totalPages", "totalJobs")):
            return page
    raise ValueError("HubSpot omitted its jobs or pagination data")


def _postings(client: HttpClient, board: str) -> Iterator[dict]:
    seen: set[str] = set()
    expected = None
    for number in range(1, 101):
        url = board if number == 1 else f"{board}?page={number}"
        page = _directory_page(client.fetch(url).text)
        total, pages = page["totalJobs"], page["totalPages"]
        if expected is None:
            expected = (total, pages)
        if page["currentPage"] != number or expected != (total, pages):
            raise ValueError("HubSpot returned an unexpected page or a changed count")
        if total == 0 and pages in (0, 1) and not page["jobs"]:
            return
        if not page["jobs"] or pages < number:
            raise ValueError("HubSpot returned an incomplete page")
        for row in page["jobs"]:
            job_id = row.get("id")
            if not isinstance(job_id, str) or not job_id.isdigit() or job_id in seen:
                raise ValueError("HubSpot returned a missing or repeated posting ID")
            if not normalize_space(row.get("title")):
                raise ValueError("HubSpot omitted a job title")
            seen.add(job_id)
            yield row
        if number == pages:
            if len(seen) != total:
                raise ValueError(f"HubSpot returned {len(seen)} of {total} postings")
            return
    raise ValueError("HubSpot exceeded the pagination limit")


def _description(client: HttpClient, url: str) -> str:
    parser = CareerHTMLParser()
    parser.feed(client.fetch(url).text)
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            detail = data.get("description")
            if (canonical_url(data.get("url", "")) == canonical_url(url)
                    and isinstance(detail, str) and detail.strip()):
                return detail
    raise ValueError("HubSpot omitted the matching role description")


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    board = source.urls[0]
    errors = []
    for row in _postings(client, board):
        title = normalize_space(row["title"])
        if not _matches_title(role_filter, title, source):
            continue
        location = normalize_space(row.get("locations"))
        job_id = row["id"]
        if not location:
            errors.append(f"{job_id} missing location")
            continue
        if not role_filter.matches_location(location, title):
            continue
        url = urljoin(board, row.get("url", ""))
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname != "careers.hubspot.com"
                or not parts.path.startswith(f"/en/jobs/{job_id}/")):
            errors.append(f"{job_id} invalid posting link")
            continue
        try:
            detail = _description(client, url)
        except (RuntimeError, ValueError) as error:
            errors.append(f"{job_id} {error}")
            continue
        if role_filter.allows_bachelors(detail, title):
            yield Job(source.id, source.name, title, url, location,
                      requirements=detail, requisition_id=job_id)
    if errors:
        raise ValueError("HubSpot detail checks failed: " + "; ".join(errors))
