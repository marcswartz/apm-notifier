"""Verify the actual qualifications before recording or delivering any role."""
from __future__ import annotations

from datetime import datetime, timezone
from html import unescape
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit, parse_qs

from .extract import CareerHTMLParser, _json_object_after, _walk_json
from .fetch import FetchError
from .filtering import (ADVANCED_DEGREE, BACHELORS_ALLOWED, EARLY_CAREER_MARKER,
                        GRADUATE_MARKER, INTERNSHIP, PRODUCT_PROGRAM, RoleFilter)
from .models import Job, normalize_space


def plain(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError("missing job description")
    text = unescape(text).replace("’", "'").replace("‘", "'").replace("\xa0", " ")
    text = re.sub(r"<(script|style|svg|noscript|form|nav|footer)\b.*?</\1>", " ", text, flags=re.I | re.S)
    text = re.sub(r"</?(?:p|div|li|br|h[1-6]|section|article)\b[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[a-zA-Z/][^>]*>", " ", text)
    return "\n\n".join(normalize_space(line) for line in text.splitlines() if line.strip())


class PostingClosed(ValueError):
    """The employer explicitly closed or removed this posting."""


def _description(text: str, *, structured: bool = True) -> str:
    content = plain(text)
    if re.search(r"job (?:is )?no longer (?:available|open)|position has been filled|"
                 r"job (?:has been )?removed|no longer accepting applications", content, re.I):
        raise PostingClosed("posting has closed")
    if len(content) < 250 or (not structured and not re.search(
        r"\b(?:qualifications?|requirements?|what (?:we|you)|what's needed|about (?:you|the role)|"
        r"skills|experience|responsibilities|eligibility|who you are|who we're looking for)\b", content, re.I,
    )):
        raise ValueError("unreadable posting or missing qualifications")
    return content


def _check_end_date(date: str | None) -> None:
    if date and re.match(r"\d{4}-\d\d-\d\d", date) and date[:10] < datetime.now(timezone.utc).date().isoformat():
        raise PostingClosed("application deadline has passed")


def _job_text(html: str, url: str) -> str:
    parts = urlsplit(url)
    if parts.hostname in {"workatastartup.com", "www.workatastartup.com"}:
        # Inertia renders multiple similar ads alongside the matching job.
        match = re.search(r'\bdata-page="([^"]+)"', html)
        data = json.loads(unescape(match[1])) if match else {}
        row = data.get("props", {}).get("job") or {}
        if not row.get("id") or str(row["id"]) != parts.path.rstrip("/").split("/")[-1]:
            raise ValueError("YC posting ID unavailable or mismatched")
        if row.get("active") is False:
            raise PostingClosed("YC posting is no longer active")
        return _description(row.get("descriptionHtml") or "")
    # An aside may contain unrelated ads, including their own JSON-LD.
    html = re.sub(r"<aside\b[^>]*>.*?</aside>", " ", html, flags=re.I | re.S)
    parser = CareerHTMLParser()
    parser.feed(html)
    postings = []
    for script in (*parser.json_scripts, *parser.json_code_blocks):
        try:
            data = json.loads(script)
        except ValueError:
            continue
        for record in _walk_json(data):
            if record.get("@type") == "JobPosting" and record.get("description"):
                if record not in postings:
                    postings.append(record)
    if len(postings) > 1:
        raise ValueError("multiple postings on job detail page")
    if postings:
        record = postings[0]
        _check_end_date(record.get("validThrough"))
        return _description("\n\n".join(str(record[k]) for k in ("title", "description", "qualifications",
            "educationRequirements", "experienceRequirements") if record.get(k)))
    if parts.hostname == "jobs.ashbyhq.com":
        payload = _json_object_after(html, "window.__appData =") or {}
        return _description((payload.get("posting") or {}).get("descriptionHtml", ""))
    # Snap and EA use multiple articles inside main. Qualifications can be
    # after the first article, which only contains the title and location.
    body = re.search(r"<main\b[^>]*>(.*?)</main>", html, re.I | re.S)
    if not body:
        body = re.search(r"<article\b[^>]*>(.*?)</article>", html, re.I | re.S)
    return _description(body[1] if body else html, structured=False)


def read_description(client, job: Job, search_url: str) -> str:
    if job.requirements.strip():
        return job.requirements
    try:
        return _employer_description(client, job, search_url)
    except PostingClosed:
        raise
    except (FetchError, ValueError) as error:
        if isinstance(error.__cause__, HTTPError) and error.__cause__.code in (404, 410):
            raise PostingClosed("posting removed by employer") from error
        if not job.detail_url or not job.source_id.endswith("community-backcheck"):
            raise
        try:
            return _community_description(client, job)
        except PostingClosed:
            raise
        except (FetchError, ValueError) as fallback:
            raise ValueError(f"{error}; community detail unavailable: {fallback}") from fallback


def _employer_description(client, job: Job, search_url: str) -> str:
    parts = urlsplit(job.url)
    host = parts.hostname or ""
    path = parts.path.rstrip("/")
    if parts.scheme not in ("https", "http") or not host:
        raise ValueError("invalid posting URL")
    if host.endswith(".myworkdayjobs.com"):
        site, sep, posting = path.partition("/job/")
        if not sep:
            raise ValueError("Workday job path unavailable")
        tenant = host.split(".")[0]
        base = f"https://{host}/wday/cxs/{tenant}/{site.split('/')[-1]}"
        if urlsplit(search_url).hostname == host and "/wday/cxs/" in search_url and search_url.endswith("/jobs"):
            base = search_url.removesuffix("/jobs")
        data = json.loads(client.fetch(f"{base}/job/{posting}").text)
        info = data.get("jobPostingInfo") or {}
        if info.get("posted") is False:
            raise PostingClosed("Workday posting removed")
        req = info.get("jobReqId")
        if req and not re.search(rf"_{re.escape(str(req))}(?:-\d+)?$", posting, re.I):
            raise ValueError("Workday requisition ID mismatch")
        _check_end_date(info.get("endDate"))
        return _description(info.get("jobDescription") or "")
    if host in ("job-boards.greenhouse.io", "boards.greenhouse.io"):
        match = re.fullmatch(r"/([\w-]+)/jobs/(\d+)", path)
        if match:
            return _greenhouse_detail(client, match[1], match[2])
    if host in {"www.rubrik.com", "rubrik.com"}:
        return _greenhouse_detail(client, "rubrik", _rubrik_id(job.url))
    if host == "stripe.com" and (job_id := parse_qs(parts.query).get("gh_jid")) and job_id[0].isdigit():
        return _greenhouse_detail(client, "stripe", job_id[0])
    if host == "apply.workable.com":
        match = re.match(r"/([\w-]+)/j/(\w+)", path)
        if match:
            data = json.loads(client.fetch(f"https://apply.workable.com/api/v2/accounts/{match[1]}/jobs/{match[2]}").text)
            if data.get("shortcode") != match[2]:
                raise ValueError("Workable posting ID unavailable or mismatched")
            if data.get("state") in ("closed", "archived"):
                raise PostingClosed("Workable posting closed")
            return _description("\n\n".join(data.get(key) or "" for key in ("description", "requirements")))
    if host == "careers.oracle.com" or host.endswith(".oraclecloud.com") and ".fa." in host:
        req = path.rsplit("/", 1)[-1]
        if not req.isdigit():
            raise ValueError("Oracle job number unavailable")
        domain = "eeho.fa.us2.oraclecloud.com" if host == "careers.oracle.com" else host
        link = f"https://{domain}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id={req}"
        data = json.loads(client.fetch(link).text)
        row = next((item for item in data.get("items", []) if str(item.get("Id")) == req), {})
        if not row:
            raise ValueError("Oracle posting ID unavailable or mismatched")
        _check_end_date(row.get("ExternalPostedEndDate"))
        return _description("\n\n".join(row.get(key) or "" for key in
            ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")))
    if (job.source_id == "snap" or (host.endswith(".myworkdaysite.com") and "/snapchat/snap/" in path)) and (
        req := re.search(r"_(R\d+)", path)
    ):
        url = "https://careers.snap.com/job?id=" + req[1]
        response = client.fetch(url)
        text = _job_text(response.text, url)
        if not re.search(rf"\b{req[1]}\b", text):
            raise ValueError("Snap requisition ID unavailable or mismatched")
        return text
    response = client.fetch(job.url)
    destination = urlsplit(response.final_url)
    if response.final_url and destination.path.rstrip("/") != path and re.fullmatch(
        r"(?:/(?:[a-z]{2}(?:-[a-z]{2})?|careers|jobs|search|openings|positions))*", destination.path.rstrip("/"), re.I,
    ) and not destination.query:
        raise ValueError("employer redirected to a general listing")
    return _job_text(response.text, job.url)


def _rubrik_id(url: str) -> str:
    parts = urlsplit(url)
    posting = re.fullmatch(r"/company/careers/departments/job\.(\d+)/?", parts.path)
    if not posting or parse_qs(parts.query).get("gh_jid", [posting[1]]) != [posting[1]]:
        raise ValueError("Rubrik posting ID unavailable or mismatched")
    return posting[1]


def _greenhouse_detail(client, board: str, ad: str) -> str:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{ad}"
    data = json.loads(client.fetch(url).text)
    if str(data.get("id")) != ad:
        raise ValueError("Greenhouse posting ID unavailable or mismatched")
    return _description(data.get("content") or "")


def _community_key(url: str) -> str:
    """Reconstruct the listing key from the employer link, never from its title."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    tenant = host.partition(".")[0]
    path = parts.path.strip("/")
    origin, _, slug = path.rpartition("/")
    query = parse_qs(parts.query)
    if host.endswith(".myworkdayjobs.com") and "/job/" in path:
        return f"workday:{path.partition('/job/')[0].split('/')[-1]}/{slug}"
    if host.endswith(".oraclecloud.com") and ".fa." in host and slug.isdigit():
        return f"oraclecloud:{tenant}/{slug}"
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        return f"greenhouse:{path}"
    if host in {"www.rubrik.com", "rubrik.com"}:
        return f"greenhouse:rubrik/jobs/{_rubrik_id(url)}"
    if host in ("triafed.com", "lucidmotors.com", "stripe.com") and "gh_jid" in query:
        board = "triafederal" if host == "triafed.com" else tenant
        return f"greenhouse:{board}/jobs/{query['gh_jid'][0]}"
    if host == "jobs.dayforcehcm.com" and "/jobs/" in path:
        return f"dayforcehcm:{origin.split('/')[1]}/{slug}"
    if host == "recruiting.ultipro.com" and "opportunityId" in query:
        return f"ultipro:{path.split('/')[0]}/{query['opportunityId'][0]}"
    if host.endswith(".avature.net"):
        return f"avature:{tenant}/{slug}"
    if host.endswith(".bamboohr.com"):
        return f"bamboohr:{tenant}/{slug}"
    if host == "amazon.jobs" and (match := re.search(r"/jobs/(\d+)/", path)):
        return f"amazon:{match[1]}"
    if host == "lifeattiktok.com":
        return f"tiktok:{slug}"
    if host == "ats.rippling.com":
        return f"rippling:{origin.split('/')[0]}/{slug}"
    if host == "jobs.ashbyhq.com":
        return "ashbyhq:" + path.removesuffix("/application")
    if host.endswith((".icims.com", ".jibeapply.com")) and (match := re.search(r"jobs/(\d+)", path)):
        return f"icims:{tenant}/{match[1]}"
    if query.get("ats") == ["successfactors"] and slug.isdigit():
        return f"successfactors:{host}/{slug}"
    if host == "recruiting.paylocity.com":
        return f"paylocity:{slug}"
    raise ValueError("unknown employer link format")


def _community_description(client, job: Job) -> str:
    """Use a complete, active copy of this exact requisition during a board outage."""
    match = re.fullmatch(r"https://simplify\.jobs/p/([a-f0-9-]{36})(?:\?[^#]*)?", job.detail_url)
    if not match:
        raise ValueError("invalid community detail link")
    expected = _community_key(job.url)
    page = client.fetch(f"https://simplify.jobs/p/{match[1]}")
    parser = CareerHTMLParser()
    parser.feed(page.text)
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        posting = data.get("props", {}).get("pageProps", {}).get("jobPosting") or {}
        if posting.get("id") != match[1] or posting.get("tracked_obj") != expected:
            continue
        if posting.get("active") is not True or posting.get("archive") is not False or posting.get("visible") is not True:
            raise ValueError("community copy is inactive")
        _check_end_date(posting.get("end_date"))
        # Use the full employer text rather than the short generated summary.
        return _description(posting.get("description") or "", structured=False)
    raise ValueError("community posting missing or mismatched")


_GRAD_TERM = (
    r"(?:(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"spring|summer|fall|autumn|winter)\s+)?20\d\d\b"
)
_GRAD_WINDOW = re.compile(
    r"\b(?:graduation(?: (?:date|timeframe|window|year))?|graduating|graduated?|class of)\b"
    r"\s*(?:(?:of|is|in|:)\s*)?"
    r"(?:(?P<limit>by|before|after|no later than|no earlier than|on or before|on or after|between|from)\s+)?"
    rf"(?P<dates>{_GRAD_TERM}(?:\s*(?:,?\s*(?:and|through|to|or)|[–—,/−-])\s*{_GRAD_TERM})*)"
    r"(?:\s+or\s+(?P<bound>later|earlier|after|before|newer|prior)\b)?", re.I,
)
_CLEARANCE_FIELD = re.compile(
    r"\b(?:security )?clearance(?: level)?(?: required)?\s*:\s*"
    r"(?:secret|top secret|TS/SCI|active|confidential|full scope poly(?:graph)?)\b", re.I,
)
_CLEARANCE = re.compile(
    r"\b(?:active|current(?:ly)?(?:\s+hold(?:ing)?)?|existing|valid|possess|already (?:hold|have)|"
    r"must (?:hold|have)|holding)\b[^.;\n]{0,65}\b(?:clearance|TS/SCI|full scope poly(?:graph)?)\b|"
    r"\b(?:clearance|TS/SCI|full scope poly(?:graph)?)\b[^.;\n]{0,50}\b(?:required|mandatory|active|at (?:hire|start))\b|"
    r"\b(?:requires?|must have) (?:an? )?(?:[\w/-]+ ){0,4}clearance\b", re.I,
)
_OPTIONAL = re.compile(r"\b(?:preferred|optional|desirable|a plus|nice to have|not required|not necessary)\b", re.I)
_PREFERRED = re.compile(r"\b(?:preferred qualifications?|nice to have|bonus (?:points|skills)|preferred experience)\b", re.I)
_YEARS = re.compile(
    r"\b(?:[1-9]\d?|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:\+|plus|or more|(?:-|–|to)\s*\d+\+?)?\s*"
    r"(?:years?|yrs?)\b'?(?:[\s,]+[\w-]+){0,18}\s+(?:experience|working|managing|building|leading|in (?:a |the )?(?:marketing|product|growth|GTM))\b", re.I,
)
_EARLY = re.compile(
    r"\b(?:new(?:ly)?[ -](?:college |university )?grad(?:uate)?s?|recent (?:college |university )?grad(?:uate)?s?|"
    r"graduating (?:in |by |between )?(?:spring |summer |fall |june |may )?20\d\d|"
    r"early[ -](?:in (?:your|their) )?career|entry[ -]level|no (?:prior |work |professional )*experience (?:is )?(?:needed|required)|"
    r"0\s*(?:[-–]|to)\s*[123]\s*(?:years?|yrs?)|zero to (?:one|two) years|0\+? years)\b", re.I,
)


def _accepts_year(window: re.Match, year: int) -> bool:
    dates = window["dates"]
    years = [int(value) for value in re.findall(r"20\d\d", dates)]
    if year in years:
        return True
    limit = (window["limit"] or "").lower()
    if limit in {"by", "before", "no later than", "on or before"}:
        return year <= max(years)
    if limit in {"after", "no earlier than", "on or after"}:
        return year >= min(years)
    if window["bound"]:
        if window["bound"].lower() in {"later", "after", "newer"}:
            return year >= min(years)
        return year <= max(years)
    # An inclusive range may contain the target year without naming it.
    if re.search(r"\b(?:and|through|to)\b|[–—−-]", dates, re.I):
        return min(years) <= year <= max(years)
    return False


def requires_later_enrolment(text: str, year: int) -> bool:
    """Check explicit conditions for students who must still be in school after summer."""
    for line in re.split(r"\n+|[.!?;]\s+", text):
        if _OPTIONAL.search(line) or re.search(r"\b(?:ideally|recent graduates?|graduated in)\b", line, re.I):
            continue
        if re.search(
            r"\b(?:expected )?graduation (?:date )?(?:after|following) (?:the |this |your )?(?:summer|internship|work term)|"
            r"\b(?:return(?:ing)? to (?:school|university|college)|remain(?:ing)? enrolled) (?:at|upon) (?:the )?completion|"
            r"\b(?:return(?:ing)? to (?:school|college|university|an? (?:degree|academic) program)"
            r".{0,55}(?:after|following)|(?:semester|term|quarter).{0,16}(?:left|remaining).{0,22}(?:after|following)|"
            r"(?:after|at the end of|following) (?:the |this |your )?(?:internship|work term).{0,50}"
            r"return to (?:school|college|university)|penultimate year|rising (?:junior|senior)s?)\b", line, re.I,
        ):
            return True
        date = re.search(
            r"\b(?:graduat(?:e|ing|ion(?: date)?)|class of)\s*"
            r"(?:(?:of|between|in|after|from|:)\s*)?(?:(\w+)\s+)?(20\d\d)\b", line, re.I,
        )
        if date and (int(date[2]) > year or (
            int(date[2]) == year and re.match(r"sep|oct|nov|dec|fall|autumn", date[1] or "", re.I)
        )):
            return True
    return False


def eligible(roles: RoleFilter, title: str, description: str) -> bool:
    """Require an early-career opportunity with no mandatory higher degree or active clearance."""
    text = plain(description)
    if not text or re.fullmatch(r"(?:undefined|null|not available|n/a|loading[. ]*)", text, re.I):
        raise ValueError("missing job description")
    text = re.sub(r"\bPh\.\s?D\.", "PhD", text, flags=re.I)
    text = re.sub(r"\bU\.S\.", "US", text, flags=re.I)
    text = re.sub(r"\b([BMP])\.\s*([ASHD])\.", r"\1\2", text, flags=re.I)
    # Keep dates and standalone field labels together when splitting clauses.
    text = re.sub(r"\b(jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.(?=\s+20\d\d\b)",
                  r"\1", text, flags=re.I)
    text = re.sub(r"(\b(?:clearance(?: level)?(?: required)?|graduation (?:date|year))\s*:)\s*\n+",
                  r"\1 ", text, flags=re.I)
    title = re.sub(r"[\u2010-\u2015]", "-", title)
    internship = bool(INTERNSHIP.search(title))
    if re.search(r"\bmaster universitaire\b", text, re.I) and not BACHELORS_ALLOWED.search(text):
        return False
    if re.search(r"\b(?:contract(?:or)?|temporary|fixed[ -]term|part[ -]time|freelance)\b", title, re.I) and not internship:
        return False
    if not roles.allows_bachelors(text, title):
        return False
    if _CLEARANCE_FIELD.search(title) or _CLEARANCE.search(title) or re.search(
        r"\b(?:TS/SCI|full scope poly|cleared applicants only|cleared only)\b", title, re.I
    ):
        return False
    required = True
    graduation_windows = []
    for line in re.split(r"\n+|[.!?;]\s+", text):
        if _PREFERRED.search(line):
            required = False
        if re.search(r"\b(?:(?:basic|minimum|required) qualifications?|requirements?|what you'll need)\b", line, re.I):
            required = True
        if _OPTIONAL.search(line) and not re.search(r"\b(?:must|mandatory|(?<!not )required)\b", line, re.I):
            continue
        # A clearance field can start a separate section after preferred skills.
        # Keep explicit preferences and clearances obtainable later eligible.
        if (_CLEARANCE_FIELD.search(line) or _CLEARANCE.search(line)) and not re.search(
            r"\b(?:ability|eligible|eligibility|able|willing|willingness)\b.{0,36}\b(?:obtain|acquire|apply for|gain)\b|"
            r"\b(?:can|may|or|must) obtain\b|no (?:active )?(?:security )?clearance", line, re.I,
        ):
            return False
        if not required and not re.search(r"\b(?:must|required|mandatory|only)\b", line, re.I):
            continue
        if not internship:
            graduation_windows.extend(_GRAD_WINDOW.finditer(line))
        if (ADVANCED_DEGREE.search(line) or re.search(
            r"\b(?:graduate[- ](?:level|students?|degree)|postgraduate|advanced degree|doctoral)\b", line, re.I,
        )) and not BACHELORS_ALLOWED.search(line):
            if re.search(r"\b(?:required|only|minimum|must|degree|pursuing|enrolled|candidates?|students?|completion)\b", line, re.I) or re.fullmatch(
                r"(?:MBA|PhD|MS|MSc)\b.*", line, re.I
            ):
                return False
        if _YEARS.search(line) and not re.search(
            r"\b(?:0|zero)\s*(?:-|–|to)\s*\d|including internships|internships? (?:will )?count|"
            r"or (?:a |an )?(?:equivalent|internship)|up to \d|less than \d", line, re.I,
        ):
            return False
    if graduation_windows and not any(_accepts_year(window, roles.target_year) for window in graduation_windows):
        return False
    if internship:
        if re.search(r"\b(?:[6-9]|1[0-9])[- ]months? (?:industrial )?(?:internship|co-op|placement)\b|"
                     r"\b(?:internship|co-op|placement)(?: (?:duration|length))?[: -]+(?:[6-9]|1[0-9])[- ]months?\b|"
                     r"\b(?:industrial placement year|year[- ]long (?:placement|internship))\b", title + "\n" + text, re.I):
            return False
        # A later graduation season isn't the internship's work term.
        term_text = re.sub(
            r"\b(?:graduat(?:e|ing|ion(?: date)?)|class of)\s*"
            r"(?:(?:of|between|in|after|from|:)\s*)?summer 20\d\d\b", "", text, flags=re.I,
        )
        terms = re.findall(r"\bsummer (20\d\d)\b", title + " " + term_text, re.I)
        if terms and str(roles.target_year) not in terms:
            return False
        if re.search(r"\binternship \(?part[ -]time\b", text, re.I) and not re.search(r"\bsummer\b", title + text, re.I):
            return False
        if re.search(r"\b(?:winter|fall|spring|autumn)\s+(?:20\d\d\s+)?(?:internship|co-op)\b", text, re.I) and not re.search(r"\bsummer\b", text + title, re.I):
            return False
        return True
    if re.search(r"\b(?:this (?:role |position )?(?:is (?:an? )?)?(?:part.time|temporary|contract|fixed.term)|"
                 r"(?:employment|job|position) type\s*:?\s*(?:part.time|contract|temporary|internship)|"
                 r"part[ -]?time (?:position|role|job)|this internship)\b", text, re.I):
        return False
    return bool(GRADUATE_MARKER.search(title) or EARLY_CAREER_MARKER.search(title)
                or PRODUCT_PROGRAM.search(title) or re.search(r"\b(?:manager|owner|analyst|specialist|coordinator) I\b", title, re.I)
                or _EARLY.search(text))
