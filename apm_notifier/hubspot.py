"""Read HubSpot's full Greenhouse feed, falling back to its paginated careers site."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import replace
import json
import re
from urllib.parse import urljoin, urlsplit

from .eligibility import PostingClosed, _check_end_date, _description as posting_description
from .extract import CareerHTMLParser, _location_text, _matches_title
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source, canonical_url, normalize_space


# The board used by the Greenhouse application form on HubSpot Careers.
GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/hubspotjobs/jobs?content=true"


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
    received = 0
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
        received += len(page["jobs"])
        yield from page["jobs"]
        if number == pages:
            if received != total:
                raise ValueError(f"HubSpot returned {received} of {total} postings")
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
            if (isinstance(data.get("url"), str) and canonical_url(data["url"]) == canonical_url(url)
                    and isinstance(detail, str) and detail.strip()):
                _check_end_date(data.get("validThrough"))
                return posting_description(detail)
    raise ValueError("HubSpot omitted the matching role description")


def _matches(client: HttpClient, source: Source, role_filter: RoleFilter,
             rows: Iterable[dict], seen: set[str], checked: set[str], *, greenhouse: bool) -> Iterator[Job]:
    board = source.urls[0]
    errors = []
    for row in rows:
        if not isinstance(row, dict):
            errors.append("malformed listing")
            continue
        job_id = str(row.get("id", ""))
        title = row.get("title")
        if not job_id.isdigit() or job_id in seen:
            errors.append(f"{job_id} missing or repeated posting ID")
            continue
        seen.add(job_id)
        if job_id in checked:
            continue
        if (not isinstance(title, str) or not title.strip()
                or row.get("company_name", source.name) != source.name):
            errors.append(f"{job_id} invalid posting title or employer")
            continue
        title = normalize_space(title)
        if not _matches_title(role_filter, title, source):
            continue
        location = (_location_text([row.get("location"), row.get("offices")])
                    if greenhouse else _location_text(row.get("locations")))
        if not location:
            errors.append(f"{job_id} missing location")
            continue
        if not role_filter.matches_location(location, title):
            continue
        try:
            if greenhouse:
                url = f"{board}{job_id}?gh_jid={job_id}"
                if row.get("absolute_url") != url:
                    raise ValueError("invalid Greenhouse posting link")
                _check_end_date(row.get("application_deadline"))
                detail = posting_description(row.get("content") or "")
            else:
                url = urljoin(board, row.get("url", ""))
                parts = urlsplit(url)
                if (parts.scheme != "https" or parts.hostname != "careers.hubspot.com"
                        or not parts.path.startswith(f"/en/jobs/{job_id}/")):
                    raise ValueError("invalid posting link")
                detail = _description(client, url)
        except PostingClosed:
            checked.add(job_id)
            continue
        except (RuntimeError, ValueError, TypeError) as error:
            errors.append(f"{job_id} {error}")
            continue
        checked.add(job_id)
        if role_filter.allows_bachelors(detail, title):
            yield Job(source.id, source.name, title, url, location,
                      requirements=detail, requisition_id=job_id)
    if errors:
        raise ValueError("HubSpot detail checks failed: " + "; ".join(errors))


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    # Check descriptions even for generic function titles, as on other
    # employer feeds. Monitor still requires evidence of new-grad eligibility.
    source = replace(source, job_board="employer-feed")
    primary_ids: set[str] = set()
    checked: set[str] = set()
    total = None
    try:
        data = json.loads(client.fetch(GREENHOUSE).text)
        rows = data.get("jobs") if isinstance(data, dict) else None
        meta = data.get("meta") if isinstance(data, dict) else None
        count = meta.get("total") if isinstance(meta, dict) else None
        if type(count) is int and count >= 0:
            total = count
        if not isinstance(rows, list):
            raise ValueError("HubSpot Greenhouse omitted its jobs")
        yield from _matches(client, source, role_filter, rows, primary_ids, checked, greenhouse=True)
        if total is None:
            raise ValueError("HubSpot Greenhouse omitted its count")
        if len(primary_ids) != total:
            raise ValueError(f"HubSpot Greenhouse returned {len(primary_ids)} of {total} jobs")
        return
    except (RuntimeError, ValueError) as error:
        primary_error = str(error)

    # Both sites use the same public posting IDs. A lagging mirror must
    # neither hide a gap nor override qualifications verified on Greenhouse.
    backup_ids: set[str] = set()
    try:
        pages = _postings(client, source.urls[0])
        yield from _matches(client, source, role_filter, pages, backup_ids, checked, greenhouse=False)
        if len(backup_ids) < (total or 0) or not primary_ids.issubset(backup_ids):
            raise ValueError("HubSpot Careers omitted Greenhouse postings")
    except (RuntimeError, ValueError) as error:
        raise ValueError(f"{primary_error}; HubSpot Careers fallback: {error}") from error
