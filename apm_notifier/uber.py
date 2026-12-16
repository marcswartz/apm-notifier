"""Read Uber's full public jobs feed and check it against the careers sitemap."""
from __future__ import annotations

from collections.abc import Iterator
from html import unescape
import re
import xml.etree.ElementTree as ET

from .extract import _matches_title
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source, normalize_space


SITEMAP = "https://jobs.uber.com/en/jobs/sitemap.xml"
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


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    # Uber publishes the full directory in a single XML document, with descriptions.
    feed = ET.fromstring(client.fetch(source.urls[0]).text)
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
        if not role_filter.allows_bachelors(description, title):
            continue
        parts = [normalize_space(entry.findtext(key)) for key in ("city", "state", "country")]
        location = ", ".join(dict.fromkeys(filter(None, parts)))
        yield Job(
            source.id, source.name, title, url, location,
            requirements=description, requisition_id=req,
        )

    # Report partial coverage only after returning every usable match to the monitor.
    if invalid:
        raise ValueError(f"Uber feed contained {invalid} invalid or repeated posting(s)")
    expected = _sitemap_ids(client)
    if seen != expected:
        raise ValueError(
            f"Uber feed differed from its sitemap: {len(expected - seen)} missing, "
            f"{len(seen - expected)} extra posting(s)"
        )
