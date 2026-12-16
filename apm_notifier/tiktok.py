from __future__ import annotations

from collections.abc import Iterator
import json
import logging
from urllib.parse import urlsplit

from .fetch import HttpClient
from .models import FetchResult, Source


SEARCH_PATH = "/api/v1/public/supplier/search/job/posts"


def search_pages(client: HttpClient, source: Source, index: int) -> Iterator[FetchResult]:
    """Count distinct listings within each TikTok query, even on a changing board."""
    url = source.urls[index]
    body = json.loads(source.request_bodies[index])
    for attempt in range(2):
        seen: set[str] = set()
        total = None
        offset = 0
        issue = "pagination limit reached"
        for _ in range(100):
            response = normalize_search_response(client.fetch(
                url, source.headers, method="POST", body=json.dumps({**body, "offset": offset}),
            ))
            data = json.loads(response.text)
            rows = data["jobPostings"]
            if total is None:
                total = data["total"]
            # Keep individually verifiable matches even if later pages fail.
            yield response
            offset += len(rows)
            seen.update(str(row["id"]) for row in rows)
            if data["total"] != total:
                issue = "listing count changed"
            elif len(seen) != offset or offset > total:
                issue = "repeated or excess listings"
            elif offset == total:
                return
            elif not rows:
                issue = "empty page before completion"
            else:
                continue
            break
        message = f"TikTok query {index + 1}: {issue} ({len(seen)} unique of {total})"
        if attempt:
            raise ValueError(message)
        logging.getLogger("apm_notifier").info("%s, checking once more", message)


def normalize_search_response(response: FetchResult) -> FetchResult:
    """Validate TikTok's public search API before using its total for pagination."""
    parts = urlsplit(response.requested_url)
    if parts.hostname != "api.lifeattiktok.com" or parts.path != SEARCH_PATH:
        return response
    payload = json.loads(response.text)
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise ValueError("TikTok search API returned an error response")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("TikTok search API omitted job data")
    rows, count = data.get("job_post_list"), data.get("count")
    if not isinstance(rows, list) or type(count) is not int or count < 0:
        raise ValueError("TikTok search API omitted valid jobs or pagination count")
    if any(
        not isinstance(row, dict)
        or not isinstance(row.get("title"), str)
        or not row["title"].strip()
        or not row.get("id")
        for row in rows
    ):
        raise ValueError("TikTok search API returned an unreadable job record")
    return FetchResult(
        requested_url=response.requested_url,
        final_url=response.final_url,
        content_type="application/json",
        text=json.dumps({"jobPostings": rows, "total": count}),
    )
