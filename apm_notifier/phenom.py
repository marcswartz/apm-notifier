"""Read the independent public directory on an employer's Phenom careers site."""
from __future__ import annotations

import json
import re

from .extract import _json_object_after
from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source


# The refNum is the public site identifier from each careers page.
SITES = {
    "mastercard": ("https://careers.mastercard.com", "MASRUS"),
    "adobe": ("https://careers.adobe.com", "ADOBUS"),
}


def _job_description(client: HttpClient, url: str, req_id: str) -> str:
    state = _json_object_after(client.fetch(url).text, "phApp.ddo =")
    detail = state.get("jobDetail") if isinstance(state, dict) else None
    data = detail.get("data") if isinstance(detail, dict) and detail.get("status") == 200 else None
    job = data.get("job") if isinstance(data, dict) else None
    if isinstance(job, dict) and job.get("jobId") == req_id:
        description = job.get("description")
        if isinstance(description, str) and re.sub(r"<[^>]+>", "", description).strip():
            return description
    raise ValueError(f"Careers page did not return the job description for {req_id}")


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> tuple[Job, ...]:
    """Scan the whole public directory; an incomplete search must not report recovery."""
    site, ref_num = SITES[source.id]
    query = {
        "lang": "en_us", "deviceType": "desktop", "country": "us", "ddoKey": "refineSearch",
        "jobs": True, "from": 0, "size": 500, "counts": True, "selected_fields": {},
        "sort": {"order": "desc", "field": "postedDate"},
        "pageName": "search-results", "keywords": "", "global": True,
        "refNum": ref_num, "siteType": "external",
    }
    seen: set[str] = set()
    matches: list[Job] = []
    expected_total = None
    for _ in range(100):
        response = client.fetch(
            f"{site}/widgets", {"Content-Type": "application/json"},
            method="POST", body=json.dumps(query),
        )
        payload = json.loads(response.text)
        search = payload.get("refineSearch") if isinstance(payload, dict) else None
        if not isinstance(search, dict) or search.get("status") != 200:
            raise ValueError(f"{source.name} careers search returned an error")
        data = search.get("data")
        rows = data.get("jobs") if isinstance(data, dict) else None
        total = search.get("totalHits")
        if expected_total is None:
            expected_total = total
        if (not isinstance(rows, list) or type(total) is not int or total < 0
                or total != expected_total or search.get("hits") != len(rows) or len(seen) + len(rows) > total):
            raise ValueError(f"{source.name} careers search returned invalid pagination")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"{source.name} careers search returned an unreadable job")
            req_id, title = row.get("jobId"), row.get("title")
            if (not isinstance(req_id, str) or not re.fullmatch(r"R-?\d+", req_id)
                    or not isinstance(title, str) or not title.strip()):
                raise ValueError(f"{source.name} careers search omitted a job ID or title")
            if req_id in seen:
                raise ValueError(f"{source.name} careers search repeated job {req_id} while paging")
            seen.add(req_id)
            if not role_filter.matches(
                title, include_adjacent_marketing=source.include_adjacent_marketing,
                include_growth_product_roles=source.include_growth_product_roles,
                include_product_specialists=source.include_product_specialists,
            ):
                continue
            locations = row.get("multi_location") or [row.get("location")]
            if not isinstance(locations, list) or not all(isinstance(loc, str) for loc in locations):
                raise ValueError(f"{source.name} careers search returned unreadable locations for {req_id}")
            location = "; ".join(dict.fromkeys(locations))
            if not role_filter.matches_location(location, title):
                continue
            url = f"{site}/us/en/job/{req_id}"
            description = ""
            if source.verify_graduate_education or source.verify_all_education:
                if not role_filter.allows_bachelors("", title):
                    continue
                description = _job_description(client, url, req_id)
                if not role_filter.allows_bachelors(description, title):
                    continue
            matches.append(Job(source.id, source.name, title, url, location, requirements=description, requisition_id=req_id))
        if len(seen) == total:
            return tuple(matches)
        if not rows:
            raise ValueError(f"{source.name} careers search ended before all {total} jobs were checked")
        query["from"] = len(seen)
    raise ValueError(f"{source.name} careers search exceeded 100 pages")
