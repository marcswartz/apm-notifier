"""Search the employer-branded Eightfold sites when their Workday feeds fail."""
from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
import re
from urllib.parse import urlencode

from .eligibility import _description
from .fetch import FetchError, HttpClient
from .filtering import RoleFilter
from .models import Job, Source


DOMAINS = {"autodesk-canada": "autodesk.com", "nvidia": "nvidia.com"}


def _positions(client: HttpClient, domain: str, query: dict[str, str]) -> Iterator[dict]:
    seen_ids: set[int] = set()
    total = None
    # Only the full NVIDIA campus directory rotates. Always see the newest
    # page first. After an interruption, visit the unfinished tail next, then
    # wrap around. A successful pass still requires ALL IDs in this run.
    directory = getattr(client, "cache_dir", None)
    resume = None
    campus = domain == "nvidia.com" and query == {"query": "", "filter_job_category": "univ employment"}
    if campus and isinstance(directory, (str, Path)):
        resume = Path(directory) / "nvidia-backup-offset.json"
    offset = 0
    first_size = 0
    while total is None or len(seen_ids) < total:
        params = urlencode({"domain": domain, **query, "start": offset})
        try:
            payload = json.loads(client.fetch(f"https://jobs.{domain}/api/pcsx/search?{params}").text)
        except (FetchError, ValueError):
            if resume and offset:
                resume.parent.mkdir(parents=True, exist_ok=True)
                temp = resume.with_suffix(".tmp")
                temp.write_text(json.dumps(offset), encoding="utf-8")
                temp.replace(resume)
            raise
        data = payload.get("data")
        if payload.get("status") != 200 or not isinstance(data, dict):
            raise ValueError(f"{domain} careers search returned an error")
        count = data.get("count")
        rows = data.get("positions")
        if type(count) is not int or count < 0 or not isinstance(rows, list):
            raise ValueError(f"{domain} careers search returned invalid pagination")
        if total is None:
            total = count
            first_size = len(rows)
            if campus and total == 0:
                raise ValueError("NVIDIA campus directory returned no listings")
        if (count != total or len(seen_ids) + len(rows) > total or offset + len(rows) > total
                or (not rows and len(seen_ids) < total)):
            raise ValueError(f"{domain} careers search changed or ended before all results were read")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen_ids:
                raise ValueError(f"{domain} careers search returned a missing or repeated posting ID")
            if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("name", "atsJobId")):
                raise ValueError(f"{domain} careers search omitted a title or requisition ID")
            seen_ids.add(row["id"])
            yield row
        next_offset = offset + len(rows)
        if resume and not offset and first_size and resume.is_file():
            try:
                saved = json.loads(resume.read_text(encoding="utf-8"))
                if type(saved) is int and first_size <= saved < total and saved % first_size == 0:
                    next_offset = saved
            except (OSError, ValueError):
                pass
            resume.unlink(missing_ok=True)
        offset = first_size if next_offset >= total else next_offset


def _detail(client: HttpClient, domain: str, row: dict) -> str:
    params = urlencode({"domain": domain, "position_id": row["id"], "hl": "en"})
    detail = json.loads(client.fetch(f"https://jobs.{domain}/api/pcsx/position_details?{params}").text)
    posting = detail.get("data")
    if (detail.get("status") != 200 or not isinstance(posting, dict)
            or posting.get("atsJobId") != row["atsJobId"]
            or not isinstance(posting.get("jobDescription"), str) or not posting["jobDescription"].strip()):
        raise ValueError(f"{domain} careers page omitted qualifications for {row['atsJobId']}")
    return posting["jobDescription"]


def nvidia_description(client: HttpClient, job: Job) -> str:
    """Use the exact requisition from an already location-checked Workday card."""
    match = re.fullmatch(r"req:(JR[0-9]+)", job.role_key[1])
    if job.source_id != "nvidia" or not match:
        raise ValueError("missing NVIDIA requisition ID")
    domain = DOMAINS["nvidia"]
    params = {"query": match[1], "filter_job_category": "univ employment"}
    for row in _positions(client, domain, params):
        if row["atsJobId"] == match[1]:
            return _description(_detail(client, domain, row))
    raise ValueError(f"NVIDIA careers did not confirm {match[1]}")


def search_jobs(client: HttpClient, source: Source, role_filter: RoleFilter,
                notified: frozenset[tuple[str, str]] = frozenset()) -> Iterator[Job]:
    domain = DOMAINS[source.id]
    countries = {"GB" if code == "UK" else code for code in role_filter.allowed_countries}
    if source.id == "autodesk-canada":
        countries &= {"CA"}
        queries = [{"location": "Canada"}]
    else:
        # Mirror the configured Workday campus and keyword filters.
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
    unreadable: list[str] = []
    for query in queries:
        for row in _positions(client, domain, query):
            position_id = row["id"]
            if position_id in checked:
                continue
            checked.add(position_id)
            if (source.id == "nvidia" and (source.name.casefold(), "req:" + row["atsJobId"].upper()) in notified):
                continue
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
                try:
                    description = _detail(client, domain, row)
                    if source.id == "nvidia" and source.require_early_career:
                        description = _description(description)
                except (FetchError, ValueError) as error:
                    if source.id != "nvidia":
                        raise
                    # Other pages can still contain new eligible roles.
                    unreadable.append(f"{row['atsJobId']}: {error}")
                    continue
                if not role_filter.allows_bachelors(description, title):
                    continue
            # Hand each verified posting to Monitor before reading more pages.
            # A later timeout must still fail coverage without losing these jobs.
            yield Job(
                source.id, source.name, title, f"https://jobs.{domain}/careers/job/{position_id}",
                "; ".join(locations), requirements=description, requisition_id=row["atsJobId"],
            )
    if unreadable:
        raise ValueError("incomplete NVIDIA details: " + "; ".join(unreadable))
