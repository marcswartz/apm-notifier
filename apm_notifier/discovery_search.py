"""Find candidate employer URLs via TinySearch. Only employers can verify a match."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import unescape
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .discovery_boards import BOARDS, parse_url
from .discovery_fit import possible
from .fetch import trusted_ssl_context


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TinySearch:
    def __init__(self, api_key: str):
        self.key = api_key
        self.context = trusted_ssl_context()

    def __call__(self, query: str, domains: str, country: str):
        params = urlencode(dict(query=query, include_domains=domains, location=country, language="en"))
        request = Request("https://api.search.tinyfish.ai/?" + params, headers={"X-API-Key": self.key})
        opener = build_opener(HTTPSHandler(context=self.context), _NoRedirect())
        with opener.open(request, timeout=6) as response:
            payload = json.loads(response.read(500_000))
        if not isinstance(payload.get("results"), list):
            raise ValueError("Missing TinySearch results")
        return payload["results"][:10]


def queries(year, now: datetime):
    # Unfiltered by index time: important new postings can lack a search date.
    # Direct sources verify employer publication dates instead.
    country, region = (("US", "USA"), ("CA", "Canada"), ("GB", "UK"))[now.hour % 3]
    for phrase in (
        f"associate product manager {year}", f"product manager new grad {year} {region}",
        f"new grad product owner product analyst {year}", f"associate product marketing manager {year}",
        "growth associate new grad startup", "go to market strategy new grad associate",
        f"marketing new grad {year} technology", f"summer {year} product management intern",
        f"summer {year} product marketing intern", f"growth marketing intern summer {year}",
        f"go to market strategy intern summer {year}",
    ):
        yield phrase, ",".join(BOARDS), country
    # Search indexed headlines only. No LinkedIn page, session or account access.
    for phrase in ("product manager new grad", "growth marketing new grad", "GTM strategy new grad",
                   "summer product management intern", "summer product marketing intern"):
        yield f"site:linkedin.com/jobs/view/ {year} {phrase}", "linkedin.com", country


def _lead(row):
    parts = urlsplit(row.get("url", ""))
    if (parts.hostname not in {"linkedin.com", "www.linkedin.com", "ca.linkedin.com", "uk.linkedin.com"}
            or not re.fullmatch(r"/jobs/view/(?:[^/]+-)?\d+/?", parts.path)):
        return None
    title = unescape(row.get("title", "")).split(" | LinkedIn")[0].split(" — ")[0].strip()
    if not possible(title) or not (" at " in title or " hiring " in title):
        return None
    return re.sub(r"[^\w .&+-]", " ", title)[:145]


def discover(search, now, year, deadline):
    candidates = {}
    leads = []
    stats = dict(searches=0, errors=0, leads=0, results=0)

    def call(item):
        if time.monotonic() >= deadline:
            return None
        try:
            return search(*item)
        except HTTPError as error:
            error.close()
            return None
        except Exception:
            return None  # Never log authenticated requests or third-party error bodies.

    def process(pool, batch):
        for (_, domains, country), rows in zip(batch, pool.map(call, batch)):
            if rows is None:
                stats["errors"] += 1
                continue
            stats["searches"] += 1
            stats["results"] += len(rows)
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                    continue
                try:
                    if domains == "linkedin.com":
                        lead = _lead(row)
                        if lead and lead not in leads:
                            leads.append(lead)
                    elif possible(row["title"]) and (posting := parse_url(row.get("url") or "")):
                        candidates.setdefault(posting.key, posting)
                except (TypeError, AttributeError, ValueError):
                    continue

    batch = list(queries(year, now))
    with ThreadPoolExecutor(5) as pool:
        process(pool, batch)
        stats["leads"] = len(leads)
        if leads:
            offset = (now.hour // 3 * 6) % len(leads)
            chosen = (leads[offset:] + leads[:offset])[:6]
            process(pool, [(text, ",".join(BOARDS), batch[0][2]) for text in chosen])
    return list(candidates.values()), stats
