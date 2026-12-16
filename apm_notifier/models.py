from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


TRACKING_PARAMETERS = {
    "gh_src",
    "lever-source",
    "source",
    "src",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_space(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def canonical_url(value: str) -> str:
    """Remove fragments and common tracking parameters without changing job IDs."""
    parts = urlsplit(value)
    query = [
        (key, item)
        for key, item in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMETERS
    ]
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path.rstrip("/") or "/",
            urlencode(query),
            "",
        )
    )


_WORKDAY_REQUISITIONS = {
    "mastercard.wd1.myworkdayjobs.com": r"R-\d+",
    "adobe.wd5.myworkdayjobs.com": r"R\d+",
    "nvidia.wd5.myworkdayjobs.com": r"JR\d+",
    "autodesk.wd1.myworkdayjobs.com": r"\d{2}WD\d+",
    "visa.wd5.myworkdayjobs.com": r"REF\d+[A-Z]?",
}

# Previously alerted 2027 UK ads. Match these exact LinkedIn IDs to Revolut's
# job IDs so the board migration preserves delivery history without merging titles.
_REVOLUT_LINKEDIN_IDS = {
    "4418838411": "554c4b14-c988-4c35-bd06-702acf4f36f7",
    "4418824827": "48244271-6656-42f9-ab2c-caf4531593d3",
    "4418834492": "9bb26c86-9461-4e89-a460-7dc9a067b018",
    "4419088946": "d19156aa-506a-4cf5-bea2-2f4c999a1c41",
}


def posting_key(company: str, url: str, requisition_id: str = "") -> tuple[str, str]:
    """Match employer requisitions across boards without merging jobs by title."""
    if not requisition_id:
        parts = urlsplit(url)
        if parts.hostname in {"www.amazon.jobs", "amazon.jobs"}:
            if match := re.search(r"/jobs/(\d+)(?:/|$)", parts.path):
                requisition_id = match[1]
        if parts.hostname in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
            if match := re.fullmatch(r"/(?!cloudflare/)[\w-]+/jobs/(\d+)/?", parts.path):
                requisition_id = match[1]
        if parts.hostname == "stripe.com":
            requisition_id = dict(parse_qsl(parts.query)).get("gh_jid", "")
        if parts.hostname == "block.xyz" and parts.scheme == "http":
            url = urlunsplit(parts._replace(scheme="https"))
        if parts.hostname == "careers.walmart.com" and re.fullmatch(r"[A-Z]+-\d+", parts.fragment):
            requisition_id = parts.fragment
        if normalize_space(company).casefold() == "revolut":
            if parts.hostname == "uk.linkedin.com":
                ad = re.fullmatch(r"/jobs/view/(?:[^/]+-)?(\d+)/?", parts.path)
                if ad:
                    requisition_id = _REVOLUT_LINKEDIN_IDS.get(ad[1], "")
            elif parts.hostname == "www.revolut.com":
                posting = re.search(
                    r"/careers/(?:position|apply)/(?:[^/]+-)?"
                    r"([a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})/?$", parts.path, re.I,
                )
                if posting:
                    requisition_id = posting[1]
        if parts.hostname in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
            match = re.fullmatch(r"/cloudflare/jobs/(\d+)/?", parts.path)
            if match:
                return normalize_space(company).casefold(), f"cloudflare:{match[1]}"
        pattern = _WORKDAY_REQUISITIONS.get(parts.hostname or "")
        if pattern and (match := re.search(rf"_({pattern})(?:-\d+)?/?$", parts.path, re.I)):
            requisition_id = match.group(1)
    identifier = f"req:{requisition_id.upper()}" if requisition_id else canonical_url(url)
    return normalize_space(company).casefold(), identifier


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    urls: tuple[str, ...]
    career_url: str
    enabled: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    url_template: str = ""
    render: bool = False
    request_method: str = "GET"
    request_bodies: tuple[str, ...] = ()
    verify_job_links: bool = False
    verify_graduate_education: bool = False
    include_adjacent_marketing: bool = False
    include_growth_product_roles: bool = False
    include_product_specialists: bool = True
    paginate: bool = False
    priority: bool = False
    backup_board: str = ""
    include_general_product_roles: bool = False
    verify_all_education: bool = False
    job_board: str = ""
    require_early_career: bool = False


@dataclass(frozen=True)
class Job:
    source_id: str
    company: str
    title: str
    url: str
    location: str = ""
    discovered_at: str = field(default_factory=utc_now)
    requirements: str = ""
    requisition_id: str = ""
    detail_url: str = ""
    enrollment_note: str = ""

    @property
    def role_key(self) -> tuple[str, str]:
        return posting_key(self.company, self.url, self.requisition_id)

    @property
    def fingerprint(self) -> str:
        material = "|".join(
            (
                normalize_space(self.company).casefold(),
                normalize_space(self.title).casefold(),
                canonical_url(self.url),
            )
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FetchResult:
    requested_url: str
    final_url: str
    content_type: str
    text: str


@dataclass(frozen=True)
class SourceResult:
    source: Source
    jobs: tuple[Job, ...]
    fetched_urls: int
    errors: tuple[str, ...] = ()
    complete_backup: bool = False

    @property
    def succeeded(self) -> bool:
        return self.complete_backup or (self.fetched_urls == len(self.source.urls) and not self.errors)
