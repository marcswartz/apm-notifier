"""Paginated employer searches, with country codes checked before matching jobs."""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from urllib.parse import quote, urlencode, urljoin

from .extract import GOOGLE_INIT_DATA, _json_array_at, _matches_title
from .fetch import FetchError, HttpClient
from .filtering import COUNTRY_CODES, RoleFilter
from .models import Job, Source, normalize_space


COUNTRIES = {"US": "United States", "UK": "United Kingdom", "CA": "Canada"}
READ_ERRORS = (ValueError, FetchError, KeyError, TypeError, IndexError, AttributeError)


def _locations(places, roles: RoleFilter) -> str:
    # Never match a region abbreviation as a country, e.g. TN in Chennai, India.
    accepted = {code for country in roles.allowed_countries for code in COUNTRY_CODES[country]}
    names = {}
    for country, location in places:
        if not country:
            raise ValueError("missing country code")
        if country in accepted:
            names[normalize_space(location) or country] = None
    return "; ".join(names)


def _google(client, source, roles, errors):
    base = source.urls[0]
    params = {"target_level": ["EARLY", "INTERN_AND_APPRENTICE"],
              "location": [COUNTRIES[c] for c in roles.allowed_countries]}
    seen = set()
    page = 1
    total = None
    while True:
        url = base + "?" + urlencode(dict(params, page=page), doseq=True, quote_via=quote)
        text = client.fetch(url).text
        marker = GOOGLE_INIT_DATA.search(text)
        payload = _json_array_at(text, marker.end()) if marker else None
        if not payload or len(payload) < 4:
            raise ValueError("Google search data missing")
        rows, _, count, size = payload[:4]
        if total is None:
            total = count
        if count != total or size <= 0 or len(rows) != min(size, total - (page - 1) * size):
            raise ValueError(f"incomplete Google search page {page}")
        for row in rows:
            try:
                req, title = str(row[0]), normalize_space(row[1])
                if not req.isdigit() or req in seen or not title:
                    raise ValueError("missing or repeated job")
                seen.add(req)
                if not _matches_title(roles, title, source):
                    continue
                # CapitalG publishes directory links alongside Google's actual
                # requisitions. These cards have no job or qualification text.
                if title.endswith("Career Opportunities, CapitalG Portfolio Companies"):
                    continue
                if not row[9]:
                    raise ValueError("missing locations")
                location = _locations(((place[5], place[0]) for place in row[9]), roles)
                if not location:
                    continue
                if not normalize_space(row[4][1]):
                    raise ValueError("missing qualifications")
                yield Job(source.id, source.name, title, urljoin(base, req), location,
                          requirements=row[4][1], requisition_id=req)
            except READ_ERRORS as error:
                errors.append(f"Google page {page}: {error}")
        if page * size >= total:
            break
        page += 1


def _oracle(client, source, roles, errors):
    # Oracle can return a different primary country for multinational postings.
    # Check all advertised offices and resolve shared requisitions only once.
    emitted = set()
    for country in roles.allowed_countries:
        seen = set()
        base = source.urls[0] + ",location=" + quote(COUNTRIES[country])
        offset = 0
        total = None
        restarted = False
        try:
            while total is None or offset < total:
                url = f"{base},limit=200,offset={offset}"
                data = json.loads(client.fetch(url).text)["items"][0]
                if total is None:
                    total = data["TotalJobsCount"]
                rows = data["requisitionList"]
                if data["TotalJobsCount"] != total and not restarted:
                    # Insertions can shift every subsequent offset. Restart this
                    # country once, keeping emitted IDs for deduplication.
                    restarted = True
                    offset, total = 0, None
                    seen.clear()
                    continue
                if (data["Offset"] != offset or data["TotalJobsCount"] != total
                        or len(rows) != min(200, total - offset)):
                    raise ValueError("incomplete page or count changed")
                for row in rows:
                    req, title = str(row["Id"]), normalize_space(row["Title"])
                    if not req.isdigit() or not title or req in seen:
                        errors.append(f"Oracle {country} missing or repeated job")
                        continue
                    seen.add(req)
                    if req in emitted or not _matches_title(roles, title, source):
                        continue
                    places = [(row["PrimaryLocationCountry"], row["PrimaryLocation"])]
                    places.extend((loc["CountryCode"], loc["Name"]) for loc in row["secondaryLocations"])
                    location = _locations(places, roles)
                    if location:
                        emitted.add(req)
                        # eligibility.read_description fetches the official detail
                        # for this exact requisition before any alert can be sent.
                        yield Job(source.id, source.name, title, source.url_template.format(id=req),
                                  location, requisition_id=req)
                offset += 200
        except READ_ERRORS as error:
            errors.append(f"Oracle {country} offset {offset}: {error}")


def _amazon_page(client, base, params, offset):
    query = urlencode(dict(params, sort="recent", result_limit=100, offset=offset), doseq=True)
    data = json.loads(client.fetch(base + "?" + query).text)
    if data.get("error"):
        raise ValueError(str(data["error"]))
    count = data["hits"]
    if count < 0 or len(data["jobs"]) != min(100, count - offset):
        raise ValueError(f"incomplete Amazon page at offset {offset}")
    return data


def _amazon_job(row, req, source, roles):
    title = normalize_space(row["title"])
    if not title:
        raise ValueError(f"missing Amazon title for {req}")
    if not _matches_title(roles, title, source):
        return None
    places = [(row["country_code"], row.get("normalized_location") or row["location"])]
    for item in row.get("locations") or []:
        place = json.loads(item) if isinstance(item, str) else item
        places.append((place.get("normalizedCountryCode") or place["countryIso3a"],
                       place.get("normalizedLocation") or place.get("location")))
    location = _locations(places, roles)
    if not location:
        return None
    if not row["job_path"].startswith(f"/en/jobs/{req}/") or not normalize_space(row["basic_qualifications"]):
        raise ValueError(f"missing Amazon link or qualifications for {req}")
    description = (f"Employment type: {row.get('job_schedule_type') or ''}\n\n"
                   f"{row.get('description') or ''}\n\nBasic qualifications\n\n{row['basic_qualifications']}")
    return Job(source.id, source.name, title, urljoin(source.urls[0], row["job_path"]), location,
               requirements=description, requisition_id=req)


def _amazon_group(client, source, roles, errors, params, index):
    # Read every ad initially. With a recent checkpoint, read new pages through
    # the previous first page and rotate older pages for edits and backdated ads.
    directory = getattr(client, "cache_dir", None)
    path = Path(directory) / f"amazon-{index}.json" if isinstance(directory, (str, Path)) else None
    now = datetime.now(timezone.utc)
    previous, cursor = set(), 0
    if path:
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            checked = datetime.fromisoformat(saved["checked"])
            if saved["params"] == params and now - timedelta(days=1) <= checked <= now:
                cursor = int(saved["cursor"])
                previous = set(saved["first"])
        except (OSError, ValueError, TypeError, KeyError):
            pass

    base = source.urls[0]
    first = _amazon_page(client, base, params, 0)
    total = first["hits"]
    if total >= 10000:
        raise ValueError("Amazon result cap reached")
    seen = set()
    start_errors = len(errors)

    def consume(data):
        page_ids = set()
        for row in data["jobs"]:
            req = str(row["id_icims"])
            # Some Amazon job IDs use an SF prefix.
            if not re.fullmatch(r"[A-Za-z]*[0-9]+", req) or req in page_ids:
                raise ValueError("missing or repeated Amazon job")
            page_ids.add(req)
            if req in seen:
                continue
            seen.add(req)
            try:
                job = _amazon_job(row, req, source, roles)
                if job:
                    yield job
            except READ_ERRORS as error:
                errors.append(f"Amazon {req}: {error}")

    def advance(position, data):
        nonlocal total
        ids = {str(row["id_icims"]) for row in data["jobs"]}
        if ids and ids <= seen:
            raise ValueError(f"repeated Amazon page at offset {position}")
        if data["hits"] != total or ids & seen:
            # Live postings and closures can move a page boundary even when
            # the total doesn't change. Recheck the boundary and the head.
            if data["hits"] >= 10000 or abs(data["hits"] - total) >= 100:
                raise ValueError("Amazon listing count changed substantially")
            for boundary in dict.fromkeys((0, position - 100)):
                yield from consume(_amazon_page(client, base, params, boundary))
            total = data["hits"]
        yield from consume(data)

    yield from consume(first)
    head = list(seen)
    start, end = 100, total
    if previous:
        while start < total and (start == 100 or seen.isdisjoint(previous)):
            yield from advance(start, _amazon_page(client, base, params, start))
            start += 100
        start = max(start, cursor if cursor < total else 0)
        end = min(total, start + 500)
    with ThreadPoolExecutor(max_workers=2) as pool:
        offset = start
        while offset < end:
            numbers = range(offset, min(offset + 200, end), 100)
            pages = pool.map(lambda n: _amazon_page(client, base, params, n), numbers)
            for position, data in zip(numbers, pages):
                yield from advance(position, data)
                end = min(total, start + 500) if previous else total
            offset += len(numbers) * 100
    if not previous and len(seen) < total:
        raise ValueError(f"Amazon returned {len(seen)} of {total} jobs")
    if path and len(errors) == start_errors:
        path.parent.mkdir(parents=True, exist_ok=True)
        progress = {"checked": now.isoformat(), "params": params, "first": head,
                    "cursor": end if end < total else 0}
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(progress), encoding="utf-8")
        temporary.replace(path)


def _amazon(client, source, roles, errors):
    # The search service caps results at 10,000. Its business-category facet
    # partitions all postings, including the explicit no-business-category bin.
    params = {"normalized_country_code[]": [COUNTRY_CODES[c][-1] for c in roles.allowed_countries]}
    survey = _amazon_page(client, source.urls[0], {**params, "facets[]": "business_category"}, 0)
    if survey["hits"] < 10000:
        yield from _amazon_group(client, source, roles, errors, params, 0)
        return
    counts = {k: v for pair in survey["facets"]["business_category_facet"] for k, v in pair.items()}
    if sum(counts.values()) < 10000:
        raise ValueError("incomplete Amazon category list")
    groups = [[]]
    size = 0
    for category in sorted(counts):
        if size and size + counts[category] > 9000:
            groups.append([])
            size = 0
        groups[-1].append(category)
        size += counts[category]
    for index, categories in enumerate(groups):
        try:
            query = {**params, "business_category[]": categories}
            yield from _amazon_group(client, source, roles, errors, query, index)
        except READ_ERRORS as error:
            errors.append(f"Amazon group {index}: {error}")


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    errors = []
    reader = {"google": _google, "oracle": _oracle, "amazon": _amazon}[source.id]
    yield from reader(client, source, role_filter, errors)
    if errors:
        raise ValueError("; ".join(dict.fromkeys(errors))[:900])
