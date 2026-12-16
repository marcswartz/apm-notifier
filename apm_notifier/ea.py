"""Follow EA's Avature directory until every advertised posting has been read."""
from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import urljoin, urlsplit

from .extract import EAJobCardParser
from .fetch import HttpClient
from .models import FetchResult


def search_pages(client: HttpClient, url: str) -> Iterator[FetchResult]:
    total = None
    seen: set[str] = set()
    for _ in range(50):
        response = client.fetch(url)
        page = EAJobCardParser()
        page.feed(response.text)
        if total is None:
            total = page.total
        if total is None or page.total != total or (total and not page.cards):
            raise ValueError("EA careers directory omitted or changed its result count")
        for _, _, href, _ in page.cards:
            posting_id = urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1]
            if not posting_id.isdigit() or posting_id in seen:
                raise ValueError("EA careers directory returned an invalid or repeated job ID")
            seen.add(posting_id)
        yield response
        if not page.next_href:
            if len(seen) != total:
                raise ValueError(f"EA careers directory ended after {len(seen)} of {total} postings")
            return
        url = urljoin(response.final_url, page.next_href)
        if urlsplit(url).hostname != "jobs.ea.com" or len(seen) >= total:
            raise ValueError("EA careers directory returned an invalid next page")
    raise ValueError("EA careers directory exceeded 50 pages")
