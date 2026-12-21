"""Search the employer-branded Eightfold sites when their Workday feeds fail."""
from __future__ import annotations

from collections.abc import Iterator
import json
from urllib.parse import urlencode

from .fetch import HttpClient
from .filtering import RoleFilter
from .models import Job, Source


DOMAINS = {"autodesk-canada": "autodesk.com", "nvidia": "nvidia.com"}


def _positions(client: HttpClient, domain: str, query: dict[str, str]) -> Iterator[dict]:
    seen_ids: set[int] = set()
    total = None
    while total is None or len(seen_ids) < total:
        params = urlencode({"domain": domain, **query, "start": len(seen_ids)})
        payload = json.loads(client.fetch(f"https://jobs.{domain}/api/pcsx/search?{params}").text)
        data = payload.get("data")
        if payload.get("status") != 200 or not isinstance(data, dict):
            raise ValueError(f"{domain} careers search returned an error")
        count = data.get("count")
        rows = data.get("positions")
        if type(count) is not int or count < 0 or not isinstance(rows, list):
            raise ValueError(f"{domain} careers search returned invalid pagination")
        if total is None:
            total = count
        if count != total or len(seen_ids) + len(rows) > total or (not rows and len(seen_ids) < total):
            raise ValueError(f"{domain} careers search changed or ended before all results were read")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen_ids:
                raise ValueError(f"{domain} careers search returned a missing or repeated posting ID")
            if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("name", "atsJobId")):
                raise ValueError(f"{domain} careers search omitted a title or requisition ID")
            seen_ids.add(row["id"])
            yield row


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter) -> Iterator[Job]:
    domain = DOMAINS[source.id]
    countries = {"GB" if code == "UK" else code for code in role_filter.allowed_countries}
    if source.id == "autodesk-canada":
        countries &= {"CA"}
        queries = [{"location": "Canada"}]
    else:
        # Mirror the primary search's campus-only product query and unrestricted marketing queries.
        queries = []
        for body in source.request_bodies:
            search = json.loads(body)
            query = {"query": search["searchText"]}
            if search["appliedFacets"].get("workerSubType"):
                query["filter_job_category"] = "univ employment"
            queries.append(query)

    if not queries:
        raise ValueError(f"{source.name} careers search has no configured queries")
    checked: set[int] = set()
    for query in queries:
        for row in _positions(client, domain, query):
            position_id = row["id"]
            if position_id in checked:
                continue
            checked.add(position_id)
            title = row["name"]
            if not role_filter.matches(
                title, include_adjacent_marketing=source.include_adjacent_marketing,
                include_growth_product_roles=source.include_growth_product_roles,
                include_product_specialists=source.include_product_specialists,
            ):
                continue
            offices = row.get("standardizedLocations")
            if not isinstance(offices, list) or not offices or not all(isinstance(x, str) and x.strip() for x in offices):
                raise ValueError(f"{domain} careers search omitted locations for {row['atsJobId']}")
            # The final component is the ISO country, so 'Santa Clara, CA, US' stays US-only.
            locations = list(dict.fromkeys(x for x in offices if x.rsplit(",", 1)[-1].strip() in countries))
            if not locations:
                continue
            description = ""
            if source.verify_graduate_education or source.verify_all_education:
                if not role_filter.allows_bachelors("", title):
                    continue
                params = urlencode({"domain": domain, "position_id": position_id, "hl": "en"})
                detail = json.loads(client.fetch(f"https://jobs.{domain}/api/pcsx/position_details?{params}").text)
                posting = detail.get("data")
                if (detail.get("status") != 200 or not isinstance(posting, dict)
                        or posting.get("atsJobId") != row["atsJobId"]
                        or not isinstance(posting.get("jobDescription"), str) or not posting["jobDescription"].strip()):
                    raise ValueError(f"{domain} careers page omitted qualifications for {row['atsJobId']}")
                description = posting["jobDescription"]
                if not role_filter.allows_bachelors(description, title):
                    continue
            # Hand each verified posting to Monitor before reading more pages.
            # A later timeout must still fail coverage without losing these jobs.
            yield Job(
                source.id, source.name, title, f"https://jobs.{domain}/careers/job/{position_id}",
                "; ".join(locations), requirements=description, requisition_id=row["atsJobId"],
            )
