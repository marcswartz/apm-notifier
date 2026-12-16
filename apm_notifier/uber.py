"""Read Uber's full public jobs feed and check it against the careers sitemap."""
from __future__ import annotations

from collections.abc import Generator, Iterator
from html import unescape
import logging
import re
import xml.etree.ElementTree as ET

from .extract import _matches_title
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source, normalize_space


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
    text: str, source: Source, role_filter: RoleFilter, emitted: set[str],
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
    seen = yield from _feed_jobs(client.fetch(source.urls[0]).text, source, role_filter, emitted)
    expected = _sitemap_ids(client)
    if seen == expected:
        return
    # The RSS and plain XML views can refresh at different times. Verify the
    # second snapshot and preserve eligible matches from either one.
    alternate = yield from _feed_jobs(client.fetch(XML_FEED).text, source, role_filter, emitted)
    missing = expected - seen - alternate
    if alternate != expected:
        raise ValueError(
            f"Uber feeds differed from the sitemap: {len(missing)} missing, "
            f"{len((seen | alternate) - expected)} extra posting(s). "
            f"Missing IDs: {', '.join(sorted(missing)[:10]) or 'none'}"
        )
    logging.getLogger("apm_notifier").info(
        "Uber: verified %d listings against the sitemap using the XML feed", len(alternate)
    )
