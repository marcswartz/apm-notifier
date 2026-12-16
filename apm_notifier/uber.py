"""Read Uber's full public jobs feed and check it against the careers sitemap."""
from __future__ import annotations

from collections.abc import Generator, Iterator
from html import unescape
import logging
import re
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

from .extract import _matches_title
from .fetch import FetchError, HttpClient
from .filtering import RoleFilter
from .models import Job, Source, normalize_space
from .sitemap_jobs import _posting


SITEMAP = "https://jobs.uber.com/en/jobs/sitemap.xml"
XML_FEED = "https://jobs.uber.com/en/jobs/xml/"
JOB_URL = re.compile(r"https://jobs\.uber\.com/en/jobs/([0-9]+)/?")


def _sitemap_ids(client: HttpClient) -> set[str]:
    root = ET.fromstring(client.fetch(SITEMAP).text)
    ids: set[str] = set()
    for entry in root.findall("{*}url"):
        match = JOB_URL.fullmatch(normalize_space(entry.findtext("{*}loc")))
        if not match or match[1] in ids:
            raise ValueError("Uber sitemap returned an invalid or repeated posting URL")
        ids.add(match[1])
    if not ids:
        raise ValueError("Uber sitemap returned no postings")
    return ids


def _feed_jobs(
    text: str, source: Source, role_filter: RoleFilter, emitted: set[str], expected: set[str],
) -> Generator[Job, None, set[str]]:
    # Uber publishes the full directory in a single XML document, with descriptions.
    feed = ET.fromstring(text)
    if feed.tag != "source" or feed.findtext("publisher") != "Uber" or feed.find("job") is None:
        raise ValueError("Uber returned an empty or invalid jobs feed")

    seen: set[str] = set()
    invalid = 0
    for entry in feed.iterfind("job"):
        req = normalize_space(entry.findtext("requisitionid"))
        url = normalize_space(entry.findtext("url"))
        match = JOB_URL.fullmatch(url)
        title = normalize_space(entry.findtext("title"))
        country = normalize_space(entry.findtext("country"))
        if (
            not match or req != match[1] or req in seen
            or entry.findtext("company") != "Uber" or not title or not country
        ):
            invalid += 1
            continue
        seen.add(req)
        # Either feed can still carry expired rows after the sitemap removes them.
        if req not in expected:
            continue
        # Use the explicit country, not a potentially ambiguous city or state name.
        if not _matches_title(role_filter, title, source) or not role_filter.matches_location(country):
            continue
        description = (entry.findtext("description") or "").strip()
        if not unescape(re.sub(r"<[^>]+>", "", description)).strip():
            invalid += 1
            continue
        if req in emitted or not role_filter.allows_bachelors(description, title):
            continue
        emitted.add(req)
        parts = [normalize_space(entry.findtext(key)) for key in ("city", "state", "country")]
        location = ", ".join(dict.fromkeys(filter(None, parts)))
        yield Job(
            source.id, source.name, title, url, location,
            requirements=description, requisition_id=req,
        )

    # Report partial coverage only after returning every usable match to the monitor.
    if invalid:
        raise ValueError(f"Uber feed contained {invalid} invalid or repeated posting(s)")
    return seen


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    emitted: set[str] = set()
    primary = client.fetch(source.urls[0]).text
    expected = _sitemap_ids(client)
    seen = yield from _feed_jobs(primary, source, role_filter, emitted, expected)
    if expected <= seen:
        return
    # The RSS and plain XML snapshots refresh independently. Both can be
    # incomplete even when their union covers every active requisition.
    alternate = yield from _feed_jobs(client.fetch(XML_FEED).text, source, role_filter, emitted, expected)
    missing = expected - seen - alternate
    errors = []
    # Check newly indexed jobs that neither feed has picked up yet. Avoid
    # turning a major feed outage into hundreds of individual requests.
    for req in sorted(missing, key=int, reverse=True)[:10]:
        try:
            job = _posting(client, source, role_filter, req, f"https://jobs.uber.com/en/jobs/{req}/")
        except (FetchError, ValueError, TypeError, AttributeError) as error:
            errors.append(f"{req} {error}")
            cause = error.__cause__
            if isinstance(cause, HTTPError) and cause.code in (403, 429):
                break
            continue
        missing.remove(req)
        if job:
            yield job
    if missing:
        raise ValueError(
            f"Uber feeds differed from the sitemap: {len(missing)} missing, "
            f"{len((seen | alternate) - expected)} extra posting(s). "
            f"Missing IDs: {', '.join(sorted(missing)[:10])}. " + "; ".join(errors)
        )
    logging.getLogger("apm_notifier").info(
        "Uber: verified %d listings against the sitemap", len(expected)
    )
