"""Bloomberg Avature search and Netflix's public careers directory."""
from __future__ import annotations

from collections.abc import Iterator
import json
import re
from urllib.error import HTTPError
from urllib.parse import unquote, urljoin, urlsplit
import xml.etree.ElementTree as ET

from .extract import CareerHTMLParser, _location_text, _matches_title
from .fetch import FetchError, HttpClient
from .filtering import RoleFilter
from .models import Job, Source, canonical_url, normalize_space
from .new_boards import _description
from .sitemap_jobs import _locations


NETFLIX_SITEMAP = "https://explore.jobs.netflix.net/careers/sitemap.xml?domain=netflix.com&microsite=netflix.com"
NETFLIX_JOBS = "https://explore.jobs.netflix.net/careers/job/"
BLOOMBERG_AD = re.compile(r"https://bloomberg\.avature\.net/careers/JobDetail/[^/]+/(\d+)/?")
ARTICLE = re.compile(r'<article\b[^>]*class="[^"]*\barticle--(\w+)\b[^"]*"[^>]*>(.*?)</article>', re.S)


class _BloombergCountChanged(ValueError):
    pass


def _bloomberg_cards(client: HttpClient, url: str) -> Iterator[tuple[str, str, str, str]]:
    # New listings can shift every offset. Restart once, retaining the jobs
    # already read without fetching their descriptions a second time.
    emitted = set()
    for attempt in range(2):
        try:
            for card in _bloomberg_pass(client, url):
                if card not in emitted:
                    emitted.add(card)
                    yield card
            return
        except _BloombergCountChanged:
            if attempt:
                raise


def _bloomberg_pass(client: HttpClient, url: str) -> Iterator[tuple[str, str, str, str]]:
    seen = set()
    total = None
    while total is None or len(seen) < total:
        page = url if not seen else f"{url}?jobRecordsPerPage=12&jobOffset={len(seen)}"
        html = client.fetch(page).text
        count = re.search(r'aria-label="([\d,]+) results?"', html)
        if not count:
            raise ValueError("Bloomberg omitted its search count")
        actual = int(count[1].replace(",", ""))
        if total is None:
            total = actual
        if actual != total:
            raise _BloombergCountChanged("Bloomberg search count changed during pagination")
        before = len(seen)
        for kind, article in ARTICLE.findall(html):
            if kind != "result":
                continue
            parser = CareerHTMLParser()
            parser.feed(article)
            link, title = next(((urljoin(url, href), label) for href, label in parser.anchors
                                if "/JobDetail/" in href and label.casefold() != "apply"), ("", ""))
            req = BLOOMBERG_AD.fullmatch(link)
            location = re.search(r'<span class="list-item-location">(.*?)</span>', article, re.S)
            if not req or not title or req[1] in seen or not location:
                raise ValueError("Bloomberg supplied an incomplete or repeated listing")
            seen.add(req[1])
            yield req[1], title, _description(location[1]), link
        if len(seen) > total or (total and len(seen) == before):
            raise ValueError(f"Bloomberg read {len(seen)} of {total} job IDs")


def _bloomberg(client: HttpClient, source: Source, roles: RoleFilter) -> Iterator[Job]:
    errors = []
    for req, title, location, link in _bloomberg_cards(client, source.urls[0]):
        if not _matches_title(roles, title, source) or not roles.matches_location(location.rsplit(",", 1)[-1]):
            continue
        try:
            response = client.fetch(link)
            if canonical_url(response.final_url) != canonical_url(link):
                raise ValueError("posting redirected")
            text = next((_description(html) for kind, html in ARTICLE.findall(response.text)
                         if kind == "details" and re.search(r"Description\s*(?:&amp;|&)\s*Requirements", html)), "")
            if not text.removeprefix("Description & Requirements").strip():
                raise ValueError("missing job description")
        except (FetchError, ValueError) as error:
            errors.append(f"{req} {error}")
            continue
        yield Job(source.id, source.name, title, link, location, requirements=text, requisition_id=req)
    if errors:
        raise ValueError("Bloomberg detail checks incomplete: " + "; ".join(errors))


def _netflix_latest(text: str) -> tuple[int, dict[str, tuple[str, str]]]:
    parser = CareerHTMLParser()
    parser.feed(text)
    for block in parser.json_code_blocks:
        data = json.loads(block)
        if not isinstance(data, dict) or "positions" not in data:
            continue
        count, rows = data.get("count"), data["positions"]
        if type(count) is not int or not isinstance(rows, list) or not rows or len(rows) > count:
            raise ValueError("Netflix returned an invalid job count")
        latest = {}
        for row in rows:
            ad, title = str(row.get("id")), normalize_space(row.get("name"))
            location = _location_text(row.get("locations") or row.get("location"))
            if not ad.isdigit() or not title or not location or ad in latest:
                raise ValueError("Netflix returned an incomplete or repeated job")
            latest[ad] = (title, location)
        return count, latest
    raise ValueError("Netflix returned no current jobs")


def _netflix_index(text: str) -> dict[str, tuple[str, str]]:
    jobs = {}
    for row in ET.fromstring(text).findall("{*}url"):
        url = normalize_space(row.findtext("{*}loc"))
        if urlsplit(url).path == "/careers":
            continue
        if not url.startswith(NETFLIX_JOBS):
            raise ValueError("Unexpected URL in Netflix job sitemap")
        ad, _, slug = urlsplit(url).path.rsplit("/", 1)[-1].partition("-")
        if not ad.isdigit() or not slug or ad in jobs:
            raise ValueError("Invalid or repeated Netflix sitemap listing")
        # The slug contains the title and location. Verify both on the real ad.
        candidate = normalize_space(unquote(slug).replace("-", " "))
        jobs[ad] = (candidate, candidate)
    if not jobs:
        raise ValueError("Netflix job sitemap is empty")
    return jobs


def _netflix_detail(client: HttpClient, source: Source, roles: RoleFilter, ad: str) -> Job | None:
    url = NETFLIX_JOBS + ad
    parser = CareerHTMLParser()
    parser.feed(client.fetch(url).text)
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        if not re.match(re.escape(url) + r"(?:[-/?]|$)", data.get("url", "")):
            continue
        title = normalize_space(data.get("title"))
        if not title:
            raise ValueError("missing Netflix title")
        if not _matches_title(roles, title, source):
            return None
        # Netflix includes the country again after the region (e.g. "CA,US").
        locations = [re.sub(r",\s*([A-Z]{2}), \1$", r", \1", location)
                     for location in _locations(data, roles)]
        if not locations:
            return None
        return Job(source.id, source.name, title, url, "; ".join(locations),
                   requirements=_description(data.get("description")), requisition_id=ad)
    raise ValueError("missing matching Netflix job posting")


def _netflix(client: HttpClient, source: Source, roles: RoleFilter) -> Iterator[Job]:
    # Netflix repeats page one for every HTML offset. The official job sitemap
    # supplies the rest of the directory, with new ads added from the live page.
    errors = []
    latest, indexed, count = {}, {}, 0
    try:
        count, latest = _netflix_latest(client.fetch(source.urls[0]).text)
    except (FetchError, ValueError) as error:
        errors.append(str(error))
    try:
        indexed = _netflix_index(client.fetch(NETFLIX_SITEMAP).text)
    except (FetchError, ValueError, ET.ParseError) as error:
        errors.append(str(error))
    candidates = indexed | latest
    if len(candidates) < count:
        errors.append(f"only {len(candidates)} of {count} jobs indexed")
    for ad, (title, location) in candidates.items():
        if not _matches_title(roles, title, source) or not roles.matches_location(location):
            continue
        try:
            job = _netflix_detail(client, source, roles, ad)
        except FetchError as error:
            cause = error.__cause__
            if ad not in latest and isinstance(cause, HTTPError) and cause.code in {404, 410}:
                continue
            errors.append(str(error))
            continue
        except (TypeError, ValueError) as error:
            errors.append(f"{ad} {error}")
            continue
        if job:
            yield job
    if errors:
        raise ValueError("Netflix scan incomplete: " + "; ".join(errors))


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    if source.id == "bloomberg":
        yield from _bloomberg(client, source, role_filter)
    elif source.id == "netflix":
        yield from _netflix(client, source, role_filter)
    else:
        raise ValueError(f"Unknown careers directory for {source.name}")
