"""Job descriptions from public Greenhouse, Lever, Ashby and Rippling boards."""
from __future__ import annotations

from collections.abc import Iterator
from html import unescape
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .extract import CareerHTMLParser, _location_text, _matches_title
from .fetch import FetchError, HttpClient
from .filtering import INTERNSHIP, RoleFilter, US_STATE_ABBREVIATION
from .models import Job, Source, normalize_space


SPOTIFY_DIRECTORY = "https://api.lifeatspotify.com/wp-json/animal/v1/job/search"


def _description(value: str) -> str:
    """Keep qualification headings and list items separate without markup or style attributes."""
    if not isinstance(value, str):
        raise ValueError("missing role description")
    text = re.sub(r"<(?:script|style)\b.*?</(?:script|style)>", "", value, flags=re.S | re.I)
    text = re.sub(r"</?(?:br|p|div|li|h[1-6])\b[^>]*>", "\n", text, flags=re.I)
    text = unescape(re.sub(r"<[a-zA-Z/][^>]*>", "", text))
    paragraphs = [normalize_space(line) for line in text.splitlines() if line.strip()]
    if not paragraphs:
        raise ValueError("empty role description")
    return "\n\n".join(paragraphs)


def _greenhouse(client: HttpClient, source: Source, roles: RoleFilter) -> Iterator[Job]:
    # The content option returns all public ads with the description for each.
    parts = urlsplit(source.urls[0])
    query = dict(parse_qsl(parts.query))
    query["content"] = "true"
    board = urlunsplit(parts._replace(query=urlencode(query)))
    data = json.loads(client.fetch(board).text)
    rows = data.get("jobs")
    total = data.get("meta", {}).get("total")
    if not isinstance(rows, list) or type(total) is not int or total < 0:
        raise ValueError("Greenhouse omitted its job list or count")
    seen = set()
    errors = []
    for row in rows:
        ad = str(row.get("id", ""))
        title = normalize_space(row.get("title"))
        if not ad.isdigit() or ad in seen or not title:
            errors.append(f"invalid or repeated ad {ad}")
            continue
        seen.add(ad)
        if not _matches_title(roles, title, source):
            continue
        locations = [_location_text(row.get("location")), _location_text(row.get("offices"))]
        locations.extend(
            _location_text(field.get("value")) for field in row.get("metadata") or ()
            if field.get("name") == "Job Posting Location"
        )
        location = "; ".join(dict.fromkeys(filter(None, locations)))
        # Sydney offices include "New South Wales", which is not in the UK.
        if not roles.matches_location(re.sub(r"\bNew South Wales\b", "NSW", location, flags=re.I), title):
            continue
        url = source.url_template.format(id=ad) if source.url_template else row.get("absolute_url")
        if source.id == "block" and (url or "").startswith("http://block.xyz/"):
            url = "https://" + url.removeprefix("http://")
        if not url or urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
            errors.append(f"{ad} missing job link")
            continue
        try:
            # Greenhouse sends HTML-escaped markup, unlike the other boards.
            text = _description(unescape(row.get("content") or ""))
        except ValueError as error:
            errors.append(f"{ad} {error}")
            continue
        # Public ads with different titles may share a single internal hiring ID.
        # Cloudflare already has cross-board URL identity in models.posting_key.
        yield Job(source.id, source.name, title, url, location, requirements=text,
                  requisition_id="" if source.id == "cloudflare" else ad)
    if len(seen) != total:
        errors.append(f"received {len(seen)} of {total} postings")
    if errors:
        raise ValueError("Greenhouse scan incomplete: " + "; ".join(errors))


def _lever(client: HttpClient, source: Source, roles: RoleFilter) -> Iterator[Job]:
    # Lever returns the entire public board when neither skip nor limit is supplied.
    rows = json.loads(client.fetch(source.urls[0]).text)
    if not isinstance(rows, list):
        raise ValueError("Invalid Lever job directory")
    if not rows:
        if source.id == "spotify" and json.loads(client.fetch(SPOTIFY_DIRECTORY).text).get("result") == []:
            return
        raise ValueError("Lever returned no postings and the empty board could not be confirmed")
    seen = set()
    errors = []
    for row in rows:
        ad, title = row.get("id"), normalize_space(row.get("text"))
        if not ad or ad in seen or not title:
            errors.append(f"invalid or repeated ad {ad}")
            continue
        seen.add(ad)
        if not _matches_title(roles, title, source):
            continue
        fields = row.get("categories", {})
        country = normalize_space(row.get("country"))
        locations = _location_text(fields.get("allLocations")) or _location_text(fields.get("location"))
        location = ", ".join(filter(None, (locations, country)))
        if not roles.matches_location(country or locations):
            continue
        url = row.get("hostedUrl", "")
        if not url.startswith(f"https://jobs.lever.co/{source.id}/") or urlsplit(url).path.rsplit("/", 1)[-1] != ad:
            errors.append(f"{ad} invalid Lever link")
            continue
        # The introduction alone typically lacks the entire qualifications section.
        sections = [row.get("description") or row.get("descriptionPlain") or ""]
        for section in row.get("lists") or ():
            sections.extend([section.get("text") or "", section.get("content") or ""])
        try:
            text = _description("\n".join(sections))
            extra = row.get("additional") or row.get("additionalPlain")
            if extra and unescape(re.sub(r"<[^>]+>", "", extra)).strip():
                text += "\n\n" + _description(extra)
        except ValueError as error:
            errors.append(f"{ad} {error}")
            continue
        yield Job(source.id, source.name, title, url, location, requirements=text, requisition_id=ad)
    if errors:
        raise ValueError("Lever scan incomplete: " + "; ".join(errors))


def _rippling_matches(post: dict, source: Source, url: str, ad: str) -> bool:
    return (isinstance(post, dict) and post.get("uuid") == ad and post.get("url") == url
            and post.get("companyName") == source.name and isinstance(post.get("board"), dict)
            and post["board"].get("slug") == source.id)


def _rippling_html_post(client: HttpClient, source: Source, url: str, ad: str) -> dict:
    parser = CareerHTMLParser()
    parser.feed(client.fetch(url).text)
    for script in parser.json_scripts:
        try:
            post = json.loads(script)["props"]["pageProps"]["apiData"]["jobPost"]
        except (ValueError, KeyError, TypeError):
            continue
        if _rippling_matches(post, source, url, ad):
            return post
    raise ValueError("missing matching Rippling job detail")


def _rippling_post(client: HttpClient, source: Source, url: str, ad: str) -> dict:
    # The public directory's JSON detail remains available when the
    # application website declines automated requests. Keep the HTML backup.
    try:
        post = json.loads(client.fetch(f"{source.urls[0]}/{ad}").text)
        if not _rippling_matches(post, source, url, ad):
            raise ValueError("mismatched Rippling board detail")
        return post
    except (FetchError, ValueError) as error:
        try:
            return _rippling_html_post(client, source, url, ad)
        except (FetchError, ValueError) as backup:
            raise ValueError(f"{error}; application page: {backup}") from backup


def _rippling(client: HttpClient, source: Source, roles: RoleFilter) -> Iterator[Job]:
    rows = json.loads(client.fetch(source.urls[0]).text)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Invalid or empty Rippling job directory")
    # Rippling returns one row per office, occasionally with exact duplicates.
    postings = {}
    errors = []
    for row in rows:
        ad = row.get("uuid")
        title = normalize_space(row.get("name"))
        url = row.get("url")
        if (not isinstance(ad, str) or not re.fullmatch(r"[\w-]+", ad)
                or not title or url != f"https://ats.rippling.com/{source.id}/jobs/{ad}"):
            errors.append(f"{ad} invalid listing")
            continue
        if not _matches_title(roles, title, source):
            continue
        place = normalize_space((row.get("workLocation") or {}).get("label"))
        # US state-only locations need a country label for the shared matcher.
        if len(place) == 2 and US_STATE_ABBREVIATION.fullmatch(", " + place):
            place += ", US"
        if roles.matches_location(place, title):
            postings.setdefault((ad, title, url), {})[place] = None
    for (ad, title, url), locations in postings.items():
        try:
            post = _rippling_post(client, source, url, ad)
            if post.get("unlistedFromSearch"):
                continue
            title = normalize_space(post.get("name"))
            if not title:
                raise ValueError("missing current title")
            if source.id == "opendoor" and not INTERNSHIP.search(title):
                kind = (post.get("employmentType") or {}).get("id", "")
                if re.search(r"part[ -]?time|contract|temporary", kind, re.I):
                    continue
            if not _matches_title(roles, title, source):
                continue
            text = _description((post.get("description") or {}).get("role"))
        except (ValueError, FetchError, AttributeError) as error:
            errors.append(f"{ad} {error}")
            continue
        yield Job(source.id, source.name, title, url, "; ".join(locations),
                  requirements=text, requisition_id=ad)
    if errors:
        raise ValueError("Rippling scan incomplete: " + "; ".join(errors))


def _ashby(client: HttpClient, source: Source, roles: RoleFilter) -> Iterator[Job]:
    """Read public jobs, including remote roles with country data only in the address."""
    data = json.loads(client.fetch(source.urls[0]).text)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ValueError("Ashby omitted its job list")
    errors = []
    for row in data["jobs"]:
        if not isinstance(row, dict):
            errors.append("invalid Ashby listing")
            continue
        if row.get("isListed") is False:
            continue
        ad, url = row.get("id"), row.get("jobUrl")
        title = normalize_space(row.get("title"))
        if (not isinstance(ad, str) or not re.fullmatch(r"[\w-]+", ad) or not title
                or url != f"https://jobs.ashbyhq.com/{source.id}/{ad}"):
            errors.append(f"{ad} invalid Ashby listing")
            continue
        kind = row.get("employmentType")
        if kind in {"Intern", "Internship"} and not INTERNSHIP.search(title):
            title += " Intern"
        if kind in {"Contract", "PartTime", "Temporary"} and not INTERNSHIP.search(title):
            continue
        if not _matches_title(roles, title, source):
            continue
        locations = []
        for office in [row, *(row.get("secondaryLocations") or [])]:
            address = (office.get("address") or {}).get("postalAddress") or {}
            country = address.get("addressCountry")
            place = office.get("location") or _location_text(address)
            if roles.matches_location(country or place, "" if country else title):
                locations.append(", ".join(dict.fromkeys(filter(None, (place, country)))))
        if not locations:
            continue
        try:
            text = _description(row.get("descriptionHtml") or row.get("descriptionPlain"))
        except ValueError as error:
            errors.append(f"{ad} {error}")
            continue
        yield Job(source.id, source.name, title, url, "; ".join(dict.fromkeys(locations)),
                  requirements=text, requisition_id=ad)
    if errors:
        raise ValueError("Ashby scan incomplete: " + "; ".join(errors))


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    host = urlsplit(source.urls[0]).hostname
    if host in {"api.greenhouse.io", "boards-api.greenhouse.io"}:
        yield from _greenhouse(client, source, role_filter)
    elif host == "api.lever.co":
        yield from _lever(client, source, role_filter)
    elif host == "api.rippling.com" and source.id in {"rippling", "opendoor"}:
        yield from _rippling(client, source, role_filter)
    elif host == "api.ashbyhq.com":
        yield from _ashby(client, source, role_filter)
    else:
        raise ValueError(f"Unrecognized employer feed for {source.name}")
