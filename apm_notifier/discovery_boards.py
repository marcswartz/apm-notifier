"""Resolve web results on supported employer boards. Never fetch a search result URL."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import re
from urllib.parse import urlsplit

from . import eligibility
from .extract import CareerHTMLParser, _json_object_after, _location_text
from .filtering import INTERNSHIP
from .models import Job, normalize_space


SOURCE = "hourly-discovery"
BOARDS = ("job-boards.greenhouse.io", "boards.greenhouse.io", "jobs.ashbyhq.com", "jobs.lever.co")


@dataclass(frozen=True)
class Posting:
    host: str
    board: str
    ad: str

    def url(self) -> str:
        mid = "jobs/" if self.host == BOARDS[0] else ""
        return f"https://{self.host}/{self.board}/{mid}{self.ad}"

    @property
    def key(self):
        return self.host, self.board.casefold(), self.ad


def parse_url(url: str) -> Posting | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = parts.netloc.lower()
    if parts.scheme not in {"http", "https"} or host not in BOARDS:
        return None
    if host in BOARDS[:2]:
        match = re.fullmatch(r"/([\w-]{1,100})/jobs/(\d{1,18})/?", parts.path, re.ASCII)
        host = BOARDS[0]
    else:
        match = re.fullmatch(
            r"/([\w-]{1,100})/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:/apply|/application)?/?",
            parts.path, re.ASCII | re.I,
        )
    return Posting(host, match[1], match[2].lower()) if match else None


def _recent(value, now):
    if not value:
        return False
    if isinstance(value, int):
        stamp = datetime.fromtimestamp(value / 1000, timezone.utc)
    else:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not stamp.tzinfo:
            stamp = stamp.replace(tzinfo=timezone.utc)
    # Include delayed indexing and date-only postings without backfilling old ads.
    return now - timedelta(days=7) <= stamp <= now + timedelta(hours=1)


def _ashby(client, p: Posting, now):
    response = client.fetch(p.url())
    page = response.text
    posting = (_json_object_after(page, "window.__appData =") or {}).get("posting") or {}
    if posting.get("id") != p.ad or not posting.get("isListed") or posting.get("isConfidential"):
        return None
    parser = CareerHTMLParser()
    parser.feed(page)
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        if (data.get("identifier") or {}).get("value") != p.ad or not _recent(data.get("datePosted"), now):
            continue
        eligibility._check_end_date(data.get("validThrough") or posting.get("applicationDeadline"))
        company = (data.get("hiringOrganization") or {}).get("name")
        location = _location_text(data.get("jobLocation")) or posting.get("locationName")
        if data.get("jobLocationType") == "TELECOMMUTE" and data.get("applicantLocationRequirements"):
            location = "Remote, " + _location_text(data["applicantLocationRequirements"])
        detail = eligibility._description(posting.get("descriptionHtml"))
        return company, posting.get("title"), location, posting.get("employmentType"), detail
    return None


def _greenhouse(client, p: Posting, now):
    url = f"https://boards-api.greenhouse.io/v1/boards/{p.board}/jobs/{p.ad}"
    row = json.loads(client.fetch(url).text)
    if str(row.get("id")) != p.ad or not _recent(row.get("first_published"), now):
        return None
    eligibility._check_end_date(row.get("application_deadline"))
    kind = next((field.get("value") for field in row.get("metadata") or []
                 if field.get("name", "").casefold() in {"employment type", "job type"}), "")
    return (row.get("company_name"), row.get("title"), _location_text(row.get("location")),
            kind, eligibility._description(unescape(row.get("content") or "")))


def _lever(client, p: Posting, now):
    url = f"https://api.lever.co/v0/postings/{p.board}/{p.ad}?mode=json"
    row = json.loads(client.fetch(url).text)
    hosted = parse_url(row.get("hostedUrl") or "")
    if not hosted or hosted.key != p.key or row.get("id") != p.ad or not _recent(row.get("createdAt"), now):
        return None
    fields = row.get("categories") or {}
    location = ", ".join(filter(None, (fields.get("location"), row.get("country"))))
    sections = [row.get("descriptionPlain") or row.get("description") or ""]
    for entry in row.get("lists") or ():
        sections.extend((entry.get("text") or "", entry.get("content") or ""))
    sections.append(row.get("additionalPlain") or row.get("additional") or "")
    return p.board, row.get("text"), location, fields.get("commitment"), eligibility._description("\n".join(sections))


def resolve(client, p: Posting, now: datetime, names: dict[str, str]) -> Job | None:
    reader = {BOARDS[0]: _greenhouse, BOARDS[2]: _ashby, BOARDS[3]: _lever}[p.host]
    result = reader(client, p, now)
    if result is None:
        return None
    company, title, location, kind, text = result
    company = names.get(p.board.casefold()) or normalize_space(company)
    title, location = normalize_space(title), normalize_space(location)
    if not company or not title or not location or len(company) > 130:
        return None
    kind = re.sub(r"[^a-z]", "", str(kind or "").casefold())
    if kind in {"intern", "internship", "coop"}:
        if not INTERNSHIP.search(title):
            title += " Intern"
    elif kind and kind not in {"fulltime", "permanent", "regular", "regularfulltime"}:
        return None
    return Job(SOURCE, company, title, p.url(), location, requirements=text,
               requisition_id="" if p.board.casefold() == "cloudflare" else p.ad)
