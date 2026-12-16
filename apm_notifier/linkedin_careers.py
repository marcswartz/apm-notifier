"""LinkedIn's employer-published SmartRecruiters board."""
from __future__ import annotations

from collections.abc import Iterator
import json
from urllib.parse import urlsplit

from .extract import _matches_title
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source, normalize_space


def _postings(client: HttpClient, board: str) -> Iterator[dict]:
    seen: set[str] = set()
    total = None
    while total is None or len(seen) < total:
        page = json.loads(client.fetch(f"{board}?limit=100&offset={len(seen)}").text)
        if not isinstance(page, dict) or page.get("offset") != len(seen):
            raise ValueError("LinkedIn careers returned an unexpected page")
        rows, count = page.get("content"), page.get("totalFound")
        # A retired tenant also responds with HTTP 200 and an empty collection.
        if type(count) is not int or count <= 0 or not isinstance(rows, list) or not rows:
            raise ValueError("LinkedIn careers returned no readable postings")
        if total is None:
            total = count
        if count != total or len(seen) + len(rows) > total:
            raise ValueError("LinkedIn careers result count changed during pagination")
        for row in rows:
            company = row.get("company") if isinstance(row, dict) else None
            if not isinstance(company, dict) or company.get("identifier") != "LinkedIn3":
                raise ValueError("Unexpected employer in LinkedIn careers directory")
            job_id = row.get("id")
            if not isinstance(job_id, str) or not job_id.isdigit() or job_id in seen:
                raise ValueError("LinkedIn careers returned a missing or repeated posting ID")
            if not isinstance(row.get("name"), str) or not row["name"].strip():
                raise ValueError("LinkedIn careers omitted a posting title")
            seen.add(job_id)
            yield row


def _details(client: HttpClient, board: str, job_id: str) -> tuple[str, str]:
    detail = json.loads(client.fetch(f"{board}/{job_id}").text)
    if detail.get("id") != job_id or detail.get("active") is not True:
        raise ValueError("posting unavailable")
    url = detail.get("postingUrl", "")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "jobs.smartrecruiters.com":
        raise ValueError("invalid application link")
    sections = detail.get("jobAd", {}).get("sections", {})
    requirements = "\n\n".join(
        sections.get(key, {}).get("text") or "" for key in ("jobDescription", "qualifications")
    ).strip()
    if not requirements:
        raise ValueError("posting omitted the job description")
    return url, requirements


def _available_postings(client: HttpClient, board: str, errors: list[str]) -> Iterator[dict]:
    # Finish verifying matches from earlier pages even if a later page failed.
    try:
        yield from _postings(client, board)
    except (ValueError, RuntimeError) as error:
        errors.append(str(error))


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    board = source.urls[0].split("?", 1)[0].rstrip("/")
    countries = {"gb" if code == "UK" else code.lower() for code in role_filter.allowed_countries}
    # Multiple public ads for one requisition can each name a different office.
    matching: dict[str, list[dict]] = {}
    errors = []
    for row in _available_postings(client, board, errors):
        title = normalize_space(row["name"])
        if not _matches_title(role_filter, title, source) or not role_filter.allows_bachelors("", title):
            continue
        location = row.get("location")
        if not isinstance(location, dict) or not location.get("country"):
            errors.append(f"{row['id']}: missing country")
            continue
        if location["country"].lower() not in countries:
            continue
        matching.setdefault(row.get("refNumber") or row["id"], []).append(row)

    for requisition, ads in matching.items():
        locations = dict.fromkeys(
            ad["location"].get("fullLocation") or ad["location"]["country"].upper() for ad in ads
        )
        for row in ads:
            title = normalize_space(row["name"])
            try:
                url, requirements = _details(client, board, row["id"])
            except (ValueError, RuntimeError, TypeError, AttributeError) as error:
                errors.append(f"{row['id']}: {error}")
                continue
            if role_filter.allows_bachelors(requirements, title):
                yield Job(source.id, source.name, title, url, "; ".join(locations),
                          requirements=requirements, requisition_id=requisition)
            break
    if errors:
        raise ValueError("LinkedIn careers scan incomplete: " + "; ".join(errors))
