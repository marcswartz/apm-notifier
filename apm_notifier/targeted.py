"""Read Capital One, Intuit and Apple postings without limiting the search to interns."""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlencode, urlsplit
import xml.etree.ElementTree as ET

from .extract import CareerHTMLParser, _matches_title
from .fetch import FetchError, HttpClient
from .filtering import RoleFilter
from .models import Job, Source, canonical_url, normalize_space


CAPITAL_ONE = {
    "CA": "https://www.capitalonecareers.ca/jobs_sitemap.xml",
    "UK": "https://jobs.capitalone.co.uk/jobs_sitemap.xml",
}
APPLE_COUNTRIES = {"US": "united-states-USA", "CA": "canada-CANC", "UK": "united-kingdom-GBR"}
APPLE_PAGE_SIZE = 20
READ_ERRORS = (ValueError, FetchError, ET.ParseError, KeyError, TypeError, AttributeError)


def _description(html: str) -> str:
    # Styles and scripts can include strings that resemble degree requirements.
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html, flags=re.I | re.S)
    text = re.sub(r"</?(?:br|p|li|div|h[1-6])\b[^>]*>", "\n", text, flags=re.I)
    text = unescape(re.sub(r"<[a-zA-Z/][^>]*>", "", text))
    lines = [normalize_space(line) for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("missing job description")
    return "\n\n".join(lines)


def _employment(data: dict) -> str:
    # Capital One sometimes puts "Full-Time" or "Part-Time" in industry.
    for key in ("employmentType", "industry"):
        value = normalize_space(str(data.get(key) or "")).replace("_", "-")
        if re.match(r"(?:part[- ]time|contract|temporary|fixed[- ]term|internship)", value, re.I):
            return f"Employment type: {value}\n\n"
    return ""


def _sitemap_jobs(text: str, board: str, source: Source, roles: RoleFilter) -> Iterator[str]:
    host = urlsplit(board).hostname
    seen = set()
    for entry in ET.fromstring(text).findall("{*}url"):
        url = normalize_space(entry.findtext("{*}loc"))
        if url.rstrip("/") == f"https://{host}":
            continue
        parts = urlsplit(url)
        job = re.fullmatch(r"/job/[^/]+/([^/]+)/\d+/(\d+)/?", parts.path)
        if parts.scheme != "https" or parts.netloc != host or not job or job[2] in seen:
            raise ValueError(f"invalid or repeated job link on {host}")
        seen.add(job[2])
        # Job sitemaps include the title as a URL slug. Confirm the full title
        # from the actual ad before it is eligible for notification.
        title = unquote(job[1]).replace("-", " ").title()
        if _matches_title(roles, title, source):
            yield url
    if not seen:
        raise ValueError(f"no postings on {host}")


def _talentbrew_job(text: str, url: str, source: Source, roles: RoleFilter) -> Job | None:
    parser = CareerHTMLParser()
    parser.feed(text)
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        if canonical_url(data.get("url", "")) != canonical_url(url):
            continue
        title = normalize_space(data.get("title"))
        req = normalize_space(str(data["identifier"].get("value") or ""))
        if not title or not req:
            raise ValueError("missing title or requisition")
        if not _matches_title(roles, title, source):
            return None
        locations = data.get("jobLocation")
        if isinstance(locations, dict):
            locations = [locations]
        if not locations:
            raise ValueError("missing job locations")
        eligible = []
        for place in locations:
            address = place["address"]
            country = address.get("addressCountry")
            if not country:
                raise ValueError("missing location country")
            if roles.matches_location(country):
                fields = [address.get("addressLocality"), address.get("addressRegion"), country]
                eligible.append(", ".join(dict.fromkeys(filter(None, fields))))
        if not eligible:
            return None
        description = _employment(data) + _description(data["description"])
        education = data.get("educationRequirements")
        if isinstance(education, str) and education.strip() and education != data["description"]:
            description += "\n\nRequirements\n\n" + _description(education)
        return Job(source.id, source.name, title, url, "; ".join(dict.fromkeys(eligible)),
                   requirements=description, requisition_id=req)
    raise ValueError("no matching job description")


def _talentbrew(client: HttpClient, source: Source, roles: RoleFilter, errors: list[str]) -> Iterator[Job]:
    maps = [source.urls[0]]
    if source.id == "capital-one":
        maps.extend(url for code, url in CAPITAL_ONE.items() if code in roles.allowed_countries)
    for board in maps:
        try:
            for url in _sitemap_jobs(client.fetch(board).text, board, source, roles):
                try:
                    job = _talentbrew_job(client.fetch(url).text, url, source, roles)
                    if job:
                        yield job
                except READ_ERRORS as error:
                    errors.append(f"{url}: {error}")
        except READ_ERRORS as error:
            errors.append(f"{board}: {error}")


def _apple_data(text: str, key: str) -> dict:
    # Apple includes the server-rendered results and qualifications as JSON in
    # the HTML. Decode only the JSON string, without executing any JavaScript.
    marker = re.search(r"window\.__staticRouterHydrationData\s*=\s*JSON.parse\(", text)
    if not marker:
        raise ValueError("Apple omitted its job data")
    payload, _ = json.JSONDecoder().raw_decode(text, marker.end())
    return json.loads(payload)["loaderData"][key]


def _apple_page(client: HttpClient, board: str, country: str, number: int) -> dict:
    location = APPLE_COUNTRIES[country]
    query = urlencode({"location": location, "page": number})
    page = _apple_data(client.fetch(f"{board}?{query}").text, "search")
    codes = [place.get("code") for place in page["filters"]["locations"]]
    total = page["totalRecords"]
    if (codes != [location.split("-")[-1]] or page["page"] != number or
            type(total) is not int or not 0 < total <= 20_000):
        raise ValueError(f"unexpected Apple {country} page {number}")
    expected = min(total - (number - 1) * APPLE_PAGE_SIZE, APPLE_PAGE_SIZE)
    if not isinstance(page["searchResults"], list) or len(page["searchResults"]) != expected:
        raise ValueError(f"incomplete Apple {country} page {number}")
    return page


def _apple_cursor(path: Path | None, now: datetime) -> tuple[datetime | None, int]:
    if path:
        try:
            progress = json.loads(path.read_text(encoding="utf-8"))
            previous = datetime.fromisoformat(progress["checked"])
            if now - timedelta(days=1) <= previous <= now and isinstance(progress["next"], int):
                return previous, max(1, progress["next"])
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return None, 1


def _apple_rows(client: HttpClient, source: Source, country: str, errors: list[str]) -> Iterator[dict]:
    # First run reads all pages. On subsequent runs read the newest postings
    # with a 12-hour overlap, plus a rotating slice for edited/backdated ads.
    directory = getattr(client, "cache_dir", None)
    path = Path(directory) / f"apple-{country}.json" if isinstance(directory, (str, Path)) else None
    now = datetime.now(timezone.utc)
    previous, cursor = _apple_cursor(path, now)
    board = source.urls[0]
    first = _apple_page(client, board, country, 1)
    total = first["totalRecords"]
    pages = (total + APPLE_PAGE_SIZE - 1) // APPLE_PAGE_SIZE
    seen = set()
    start_errors = len(errors)

    def consume(data: dict) -> Iterator[dict]:
        if data["totalRecords"] != total:
            errors.append(f"Apple {country} count changed during scan")
        for row in data["searchResults"]:
            ad = row["id"]
            if not ad or ad in seen or not normalize_space(row["postingTitle"]):
                errors.append(f"Apple {country} missing or repeated job")
                continue
            seen.add(ad)
            yield row

    yield from consume(first)
    last = 1
    if previous:
        page = first
        while last < pages:
            oldest = datetime.fromisoformat(page["searchResults"][-1]["postDateInGMT"])
            if last >= 2 and oldest < previous - timedelta(hours=12):
                break
            last += 1
            page = _apple_page(client, board, country, last)
            yield from consume(page)
    start = max(last + 1, cursor if cursor <= pages else 1)
    stop = min(pages, start + 4) if previous else pages
    # Two workers keep a cold start inside the cloud workflow's time limit.
    with ThreadPoolExecutor(max_workers=2) as pool:
        for offset in range(start, stop + 1, 2):
            numbers = range(offset, min(offset + 2, stop + 1))
            for data in pool.map(lambda n: _apple_page(client, board, country, n), numbers):
                yield from consume(data)
    if not previous and len(seen) != total:
        raise ValueError(f"Apple {country} returned {len(seen)} of {total} jobs")
    if path and len(errors) == start_errors:
        path.parent.mkdir(parents=True, exist_ok=True)
        progress = {"checked": now.isoformat(), "next": stop + 1 if stop < pages else 1}
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(progress), encoding="utf-8")
        temporary.replace(path)


def _apple_job(client: HttpClient, source: Source, row: dict, roles: RoleFilter) -> Job | None:
    ad = row["id"].removeprefix("PIPE-")
    slug = row["transformedPostingTitle"]
    team = row["team"]["teamCode"]
    if not re.fullmatch(r"\d+(?:-\d+)?", ad) or not re.fullmatch(r"[\w%.-]+", slug):
        raise ValueError("invalid Apple posting link")
    url = f"https://jobs.apple.com/en-us/details/{ad}/{slug}?{urlencode({'team': team})}"
    data = _apple_data(client.fetch(url).text, "jobDetails")["jobsData"]
    title = normalize_space(data.get("postingTitle"))
    if data.get("jobNumber") != ad or data.get("positionId") != row["positionId"] or not title:
        raise ValueError("Apple returned a different job")
    if not _matches_title(roles, title, source):
        return None
    eligible = []
    for place in data.get("locations") or row["locations"]:
        if roles.matches_location(place["countryName"]):
            fields = [place.get("name"), place.get("stateProvince"), place["countryName"]]
            eligible.append(", ".join(dict.fromkeys(filter(None, fields))))
    if not eligible:
        raise ValueError("Apple did not confirm a matching location")
    minimums = normalize_space(data.get("minimumQualifications"))
    if not minimums:
        raise ValueError("Apple omitted its minimum qualifications")
    fields = [data.get("jobSummary"), data.get("description"), "Minimum Qualifications",
              data["minimumQualifications"], "Preferred Qualifications", data.get("preferredQualifications")]
    detail = _employment(data) + _description("\n".join(filter(None, fields)))
    return Job(source.id, source.name, title, url, "; ".join(dict.fromkeys(eligible)),
               requirements=detail, requisition_id=row["positionId"])


def _apple_snapshot(client: HttpClient, source: Source, country: str, errors: list[str]) -> Iterator[dict]:
    # A posting added while paging can shift the entire country directory.
    # Keep any matches already read, but retry from page one before committing
    # progress. Never clear a detail failure or a persistent count mismatch.
    start = len(errors)
    changed = f"Apple {country} count changed during scan"
    try:
        yield from _apple_rows(client, source, country, errors)
    except ValueError as error:
        if changed not in errors[start:] or not str(error).startswith(f"Apple {country} returned "):
            raise
    if changed in errors[start:] and all(
        line in (changed, f"Apple {country} missing or repeated job") for line in errors[start:]
    ):
        del errors[start:]
        yield from _apple_rows(client, source, country, errors)


def _apple(client: HttpClient, source: Source, roles: RoleFilter, errors: list[str]) -> Iterator[Job]:
    successful = set()
    for country in roles.allowed_countries:
        try:
            for row in _apple_snapshot(client, source, country, errors):
                # A position can be advertised once per office. Its detail page
                # lists all offices. Retry another office if verification failed.
                if row.get("positionId") in successful:
                    continue
                if not _matches_title(roles, normalize_space(row["postingTitle"]), source):
                    continue
                try:
                    job = _apple_job(client, source, row, roles)
                    if job:
                        successful.add(job.requisition_id)
                        yield job
                except READ_ERRORS as error:
                    errors.append(f"{row['id']}: {error}")
        except READ_ERRORS as error:
            errors.append(f"{country}: {error}")


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    errors: list[str] = []
    reader = _apple if source.id == "apple" else _talentbrew
    yield from reader(client, source, role_filter, errors)
    if errors:
        raise ValueError(f"{source.name} incomplete: " + "; ".join(errors[:5]))
