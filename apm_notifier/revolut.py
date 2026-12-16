"""Monitor Revolut through Point Nine's public portfolio board, linking to Revolut."""
from __future__ import annotations

from collections.abc import Iterator
import json
import re
import time
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

from .extract import CareerHTMLParser, _matches_title
from .fetch import FetchError, HttpClient
from .filtering import RoleFilter
from .models import Job, Source, normalize_space


SITEMAP = "https://jobs.pointnine.com/sitemap.xml"
# Point Nine ranks titles first but also searches descriptions. "Growth" by
# itself matches virtually every Revolut posting because of company boilerplate.
# Narrow supplemental searches avoid the 20-card cap. The sitemap and newest
# results are still checked across every job family.
SEARCHES = (
    "graduate+programme", "graduate", "new+grad",
    "product+owner", "product+manager",
    "graduate+growth", "growth+associate", "growth+analyst",
    "graduate+marketing", "marketing+associate", "marketing+analyst",
    "go+to+market", "gtm",
)
POSTINGS = "https://jobs.pointnine.com/companies/revolut-com/jobs/"
SLUG = re.compile(r"(\d+)-([a-z0-9-]+)")
POSITION = re.compile(
    r"https://www\.revolut\.com/careers/position/(?:[a-z0-9-]+-)?"
    r"([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})/?"
)


def _board_data(text: str) -> dict:
    parser = CareerHTMLParser()
    parser.feed(text)
    for script in parser.json_scripts:
        try:
            jobs = json.loads(script)["props"]["pageProps"]["initialState"]["jobs"]
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
        if isinstance(jobs, dict):
            return jobs
    raise ValueError("Point Nine omitted its job data")


def _latest(text: str, *, allow_empty: bool = False) -> tuple[int, dict[str, str]]:
    data = _board_data(text)
    total, rows = data.get("total"), data.get("found")
    if allow_empty and total == 0 and rows == []:
        return 0, {}
    if type(total) is not int or not isinstance(rows, list) or not rows or len(rows) > total:
        raise ValueError("Point Nine returned an empty or invalid Revolut directory")
    titles = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("organization"), dict):
            raise ValueError("Invalid Revolut employer information")
        slug, title = row.get("slug") or "", normalize_space(row.get("title"))
        if (row["organization"].get("name") != "Revolut"
                or not SLUG.fullmatch(slug) or not title or slug in titles):
            raise ValueError("Invalid posting in Point Nine's Revolut directory")
        titles[slug] = title
    return total, titles


def _sitemap(text: str) -> dict[str, str]:
    titles = {}
    for entry in ET.fromstring(text).findall("{*}url"):
        url = normalize_space(entry.findtext("{*}loc"))
        if url.startswith(POSTINGS):
            slug = url.removeprefix(POSTINGS)
            match = SLUG.fullmatch(slug)
            if not match:
                raise ValueError("Invalid Revolut link in Point Nine sitemap")
            titles[slug] = match[2].replace("-", " ")
    if not titles:
        raise ValueError("Point Nine sitemap omitted Revolut")
    return titles


def _posting(text: str, slug: str, source: Source, role_filter: RoleFilter) -> Job | None:
    row = _board_data(text).get("currentJob")
    if not isinstance(row, dict) or row.get("slug") != slug:
        raise ValueError("Point Nine returned the wrong posting")
    if row.get("status") in {"deactivated", "closed", "expired"} or row.get("closedAt"):
        return None
    employer = row.get("organization")
    if (row.get("status") != "active" or not isinstance(employer, dict)
            or employer.get("name") != "Revolut"):
        raise ValueError("Point Nine did not confirm an active Revolut posting")
    title = normalize_space(row.get("title"))
    position = POSITION.fullmatch(row.get("url") or "")
    if not title or not position:
        raise ValueError("Missing Revolut title or official posting URL")
    if not _matches_title(role_filter, title, source):
        return None
    # The search cards sometimes omit all locations, including London. The full
    # posting lists each office and remote country separately.
    places = [normalize_space(item.get("name")) for item in row.get("locations") or []
              if isinstance(item, dict)]
    if not any(places):
        raise ValueError("Missing Revolut job locations")
    eligible = [place for place in places if role_filter.matches_location(place)]
    if not eligible:
        return None
    description = row.get("description")
    if not isinstance(description, str) or not re.sub(r"<[^>]*>", "", description).strip():
        raise ValueError("Missing Revolut job description")
    # Revolut labels mandatory qualifications this way, including list items
    # such as "A master's degree" without the word "required".
    description = re.sub(r"What you['’]ll need", "Requirements", description, flags=re.I)
    if not role_filter.allows_bachelors(description, title):
        return None
    req = position[1]
    return Job(
        source.id, source.name, title, f"https://www.revolut.com/careers/position/{req}/",
        " | ".join(dict.fromkeys(eligible)), requirements=description, requisition_id=req,
    )


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    # HTML pagination repeats the first page. Combine its newest roles with the
    # daily sitemap, then verify current status on every matching detail page.
    errors = []
    total, latest, indexed = 0, {}, {}
    try:
        total, latest = _latest(client.fetch(source.urls[0]).text)
    except (FetchError, ValueError) as error:
        errors.append(str(error))
    time.sleep(1.1)  # Point Nine asks crawlers to wait one second between requests.
    try:
        indexed = _sitemap(client.fetch(SITEMAP).text)
    except (FetchError, ValueError, ET.ParseError) as error:
        errors.append(str(error))
    # A day's worth of openings can push a job off the newest page before the
    # sitemap refreshes. Check graduate listings and each requested field.
    searched = {}
    for term in SEARCHES:
        time.sleep(1.1)
        try:
            count, rows = _latest(client.fetch(f"{source.urls[0]}&q={term}").text, allow_empty=True)
            searched.update(rows)
            if count != len(rows):
                errors.append(f"Revolut {term} search returned {len(rows)} of {count} postings")
        except (FetchError, ValueError) as error:
            errors.append(str(error))
    candidates = indexed | latest | searched
    if len(candidates) < total:
        errors.append("Revolut sitemap does not cover the directory beyond the latest page")

    seen = set()
    for slug, title in candidates.items():
        if not _matches_title(role_filter, title, source):
            continue
        time.sleep(1.1)
        try:
            job = _posting(client.fetch(POSTINGS + slug).text, slug, source, role_filter)
        except FetchError as error:
            cause = error.__cause__
            if (slug not in latest and slug not in searched
                    and isinstance(cause, HTTPError) and cause.code in {404, 410}):
                continue  # A removed posting can remain in yesterday's sitemap.
            errors.append(str(error))
            continue
        except ValueError as error:
            errors.append(f"{slug}: {error}")
            continue
        if job and job.role_key not in seen:
            seen.add(job.role_key)
            yield job
    if errors:
        raise ValueError("Revolut coverage incomplete: " + " | ".join(errors))
