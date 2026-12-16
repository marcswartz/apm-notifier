"""Read Nike and ServiceNow job sitemaps and verify matching employer job ads."""
from __future__ import annotations

from collections.abc import Iterator
from html import unescape
import json
import logging
import re
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

from .extract import CareerHTMLParser, _matches_title, _walk_json
from .fetch import FetchError, HttpClient
from .filtering import RoleFilter
from .models import Job, Source, canonical_url, normalize_space


_PATHS = {
    "nike": re.compile(r"/(?P<slug>[^/]+)/job/(?P<req>R-\d+)/?", re.I),
    "servicenow": re.compile(r"/jobs/(?P<req>JBR\d+)/(?P<slug>[^/]+)/?", re.I),
}

# The employer's posting on Dec 16, 2026 specified Dublin, Ireland and
# mandatory master's enrollment. Its Apply Now link identifies the employer
# application below. Never transfer those facts to another posting version.
_SERVICENOW_EXCLUSIONS = {
    ("https://careers.servicenow.com/jobs/jbr0003216/outbound-product-manager-intern/",
     "2026-11-25T00:00:00Z"): (
        "https://servicenow.avature.net/careersmarketplace/ApplicationMethods?jobId=6414",
        "Outbound Product Manager Intern", "Dublin, Ireland",
    ),
}


def _outside_region(client: HttpClient, url: str, modified: str, roles: RoleFilter) -> bool:
    """Only reuse a verified exclusion while its original application is still live."""
    evidence = _SERVICENOW_EXCLUSIONS.get((url, modified))
    if not evidence:
        return False
    application, title, location = evidence
    if roles.matches_location(location):
        return False
    response = client.fetch(application)
    if response.final_url != application:
        return False
    # The public ATS page has the employer and role, but no country. Check
    # both the document title and visible heading. A generic login/closed
    # page or a redirect to a different application cannot verify this job.
    for tag, expected in (("title", f"Applying to {title} – ServiceNow"), ("h1", title)):
        values = re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", response.text, re.I | re.S)
        if len(values) != 1 or normalize_space(unescape(values[0])) != expected:
            return False
    if re.search(r"\b(?:no longer (?:available|accepting|open)|position (?:has been )?filled|"
                 r"job (?:has )?(?:expired|closed))\b", response.text, re.I):
        return False
    logging.getLogger("apm_notifier").info(
        "ServiceNow detail denied for %s. Matched live application and sitemap version %s. "
        "Using previously verified location %s.", url, modified, location
    )
    return True


def _directory(client: HttpClient, source: Source) -> dict[str, tuple[str, str, str]]:
    root = ET.fromstring(client.fetch(source.urls[0]).text)
    host = f"careers.{source.id}.com"
    if source.id == "nike":
        # The filename changes as Nike rebuilds its index. Other languages repeat
        # the same requisitions, and the content sitemap is unrelated to jobs.
        english = [
            normalize_space(node.text) for node in root.findall("{*}sitemap/{*}loc")
            if re.fullmatch(r"https://careers\.nike\.com/sitemap-[^/]+-en\.xml", normalize_space(node.text))
        ]
        if len(english) != 1:
            raise ValueError("Nike omitted its English jobs sitemap or returned multiple indexes")
        root = ET.fromstring(client.fetch(english[0]).text)

    postings = {}
    for entry in root.findall("{*}url"):
        url = normalize_space(entry.findtext("{*}loc"))
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != host:
            raise ValueError(f"Unexpected host or missing entry in {source.name} sitemap")
        if source.id == "servicenow" and (
            not parts.path.startswith("/jobs/") or parts.path == "/jobs/"
        ):
            continue  # ServiceNow indexes its landing pages alongside the ads.
        match = _PATHS[source.id].fullmatch(parts.path)
        if not match:
            raise ValueError(f"Unrecognized {source.name} posting path: {parts.path}")
        req = match["req"].upper()
        # Some slugs contain international characters, and the ServiceNow
        # sitemap occasionally includes the same posting twice.
        slug = normalize_space(unquote(match["slug"]).replace("-", " "))
        href = quote(url, safe="/:%")
        record = (slug, href, normalize_space(entry.findtext("{*}lastmod")))
        if req in postings and postings[req] != record:
            raise ValueError(f"Conflicting {source.name} sitemap entries for {req}")
        postings[req] = record
    if not postings:
        raise ValueError(f"{source.name} sitemap had no job URLs")
    return postings


def _job_data(text: str, url: str, req: str) -> dict:
    parser = CareerHTMLParser()
    parser.feed(text)
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        for item in _walk_json(data):
            if item.get("@type") != "JobPosting":
                continue
            identifier = item.get("identifier")
            if isinstance(identifier, dict):
                identifier = identifier.get("value")
            if identifier and str(identifier).upper() != req:
                continue
            if item.get("url") and canonical_url(unquote(item["url"])) != canonical_url(unquote(url)):
                continue
            return item
    raise ValueError("missing matching JobPosting data")


def _locations(data: dict, roles: RoleFilter) -> list[str]:
    addresses = []
    for field in ("jobLocation", "applicantLocationRequirements"):
        values = data.get(field) or []
        for value in values if isinstance(values, list) else [values]:
            if not isinstance(value, dict):
                continue
            if value.get("@type") == "Country":
                addresses.append({"addressCountry": value.get("name")})
            elif isinstance(value.get("address"), dict):
                addresses.append(value["address"])
    if not addresses:
        raise ValueError("missing locations")
    locations = []
    for address in addresses:
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        if not isinstance(country, str) or not country.strip():
            raise ValueError("missing country")
        # Compare explicit country fields to avoid treating a city named London
        # or an ambiguous state abbreviation as evidence outside the target area.
        if roles.matches_location(country):
            fields = (address.get("addressLocality"), address.get("addressRegion"), country)
            locations.append(", ".join(dict.fromkeys(normalize_space(v) for v in fields if v)))
    return list(dict.fromkeys(locations))


def _posting(client: HttpClient, source: Source, roles: RoleFilter, req: str, url: str) -> Job | None:
    response = client.fetch(url)
    if canonical_url(unquote(response.final_url)) != canonical_url(unquote(url)):
        raise ValueError("posting redirected to another page")
    data = _job_data(response.text, url, req)
    title = normalize_space(data.get("title"))
    if not title:
        raise ValueError("missing title")
    if not _matches_title(roles, title, source):
        return None
    locations = _locations(data, roles)
    if not locations:
        return None
    description = data.get("description")
    if not isinstance(description, str) or not unescape(re.sub(r"<[^>]*>", "", description)).strip():
        raise ValueError("missing job description")
    if not roles.allows_bachelors(description, title):
        return None
    return Job(source.id, source.name, title, url, "; ".join(locations),
               requisition_id=req, requirements=description)


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    errors = []
    denied = 0
    for req, (slug, url, modified) in _directory(client, source).items():
        if not _matches_title(role_filter, slug, source) or not role_filter.allows_bachelors("", slug):
            continue
        try:
            job = _posting(client, source, role_filter, req, url)
        except FetchError as error:
            cause = error.__cause__
            code = cause.code if isinstance(cause, HTTPError) else None
            if code == 403 and source.id == "servicenow":
                try:
                    if _outside_region(client, url, modified, role_filter):
                        denied = 0
                        continue
                except FetchError as fallback_error:
                    errors.append(f"{req} application unavailable: {fallback_error}")
            errors.append(f"{req} {error}")
            denied = denied + 1 if code == 403 else 0
            if code == 429 or denied >= 2:
                break
            continue
        except (ValueError, TypeError, AttributeError) as error:
            errors.append(f"{req} {error}")
            denied = 0
            continue
        denied = 0
        if job:
            yield job
    if errors:
        raise ValueError(f"{source.name} detail checks incomplete: " + "; ".join(errors))
