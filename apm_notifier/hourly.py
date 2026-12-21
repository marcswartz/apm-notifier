"""Supplement the normal scan once per UTC hour, under its existing cache lock."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .config import Settings, load_sources
from .discovery_boards import SOURCE, parse_url, resolve
from .discovery_fit import review
from .discovery_identity import History
from .discovery_search import TinySearch, discover
from .eligibility import PostingClosed
from .fetch import HttpClient, FetchError
from .filtering import RoleFilter
from .models import posting_key
from .notify import NotificationManager
from .state import StateStore


def employer_names(sources):
    names = {}
    for source in sources:
        parts = urlsplit(source.urls[0])
        if parts.hostname in {"boards-api.greenhouse.io", "api.greenhouse.io", "api.lever.co",
                              "api.ashbyhq.com", "jobs.ashbyhq.com"}:
            board = parts.path.strip("/").removesuffix("/jobs").split("/")[-1]
            names[board.casefold()] = source.name
    return names


def due(store, now):
    row = store.connection.execute("SELECT value FROM meta WHERE key='discovery_hour'").fetchone()
    return store.is_initialized() and (not row or row[0] < now.strftime("%Y-%m-%dT%H"))


def deliver(store, notifier, jobs, deadline):
    """Work only on fresh reviewed matches, never drain the regular pending queue."""
    delivered = 0
    failures = 0
    for job in jobs:
        if History(store.connection).contains(job):
            continue
        store.record_jobs((job,))
        pending = next((row for row in store.pending_jobs() if row.role_key == job.role_key or
                        posting_key(row.company, row.url) == posting_key(job.company, job.url)), None)
        if pending is None:
            continue
        if time.monotonic() >= deadline:
            failures += 1  # Persisted pending row is reverified next hour.
            continue
        outcome = notifier.send_job(job)
        if outcome.delivered:
            store.mark_notified(pending)
            delivered += 1
            print(f"Alert delivered: {job.company} — {job.title}", flush=True)
        else:
            failures += 1
    return delivered, failures


def run(store, notifier, search, roles, names, now):
    if not due(store, now):
        print("Hourly discovery skipped: already checked this hour or no verified history.")
        return
    start = time.monotonic()
    posts, stats = discover(search, now, roles.target_year, start + 30)
    # Recheck failed Telegram deliveries and transient verification gaps even if
    # a posting drops off the next search page. Store only board URLs.
    pending = [job.url for job in store.pending_jobs() if job.source_id == SOURCE]
    retry = [url for (url,) in store.connection.execute(
        "SELECT value FROM meta WHERE key LIKE 'discovery-retry:%'")]
    candidates = {}
    for item in [*(parse_url(url) for url in pending), *posts, *(parse_url(url) for url in retry)]:
        if item:
            candidates.setdefault(item.key, item)
    history = History(store.connection)
    client = HttpClient(5, attempts=1)
    client.deadline = start + 60

    def verify(item):
        if ("board", *item.key) in history.keys:
            return None, False
        try:
            job = resolve(client, item, now, names)
            if job and not history.contains(job):
                return review(job, roles), False
        except PostingClosed:
            pass
        except FetchError as error:
            cause = error.__cause__
            if isinstance(cause, HTTPError):
                # Many indexed openings have already closed. Release the error
                # response here instead of waiting for interpreter shutdown.
                cause.close()
                if cause.code in (404, 410):
                    return None, False
            return None, True
        except Exception:
            return None, True
        return None, False

    matches, deferred = [], []
    with ThreadPoolExecutor(6) as pool:
        for item, (job, failed) in zip(candidates.values(), pool.map(verify, candidates.values())):
            if job:
                matches.append(job)
            if failed:
                deferred.append(item.url())
    delivered, failures = deliver(store, notifier, matches, start + 74)
    with store.connection:
        store.connection.execute("DELETE FROM meta WHERE key LIKE 'discovery-retry:%'")
        store.connection.executemany("INSERT INTO meta(key,value) VALUES(?,?)",
                                     [(f"discovery-retry:{i}", url) for i, url in enumerate(deferred[:120])])
        if stats["searches"] or not stats["errors"]:
            store.connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('discovery_hour',?)",
                                     (now.strftime("%Y-%m-%dT%H"),))
    print(f"Hourly discovery: {stats['searches']} searches, {stats['errors']} search errors, "
          f"{stats['leads']} indexed leads, {len(candidates)} distinct candidates, "
          f"{len(deferred)} deferred, {len(matches)} verified matches, {delivered} sent, "
          f"{failures} delivery failures.", flush=True)
    if failures or stats["errors"] or deferred:
        print("::warning::Hourly discovery partially incomplete. See discovery counts. No status message sent.")


def main():
    settings = Settings.from_environment()
    key = os.getenv("TINYFISH_API_KEY", "").strip()
    if not key or not settings.state_path.is_file():
        print("::warning::Hourly discovery skipped: missing configuration or history.")
        return
    store = StateStore(settings.state_path)
    try:
        roles = RoleFilter(settings.target_year, settings.excluded_years, settings.allowed_countries)
        notifier = NotificationManager(settings.telegram_bot_token, settings.telegram_chat_id, "", "", 6)
        if notifier.configured_channels != ("Telegram",):
            print("::warning::Hourly discovery skipped: Telegram unavailable.")
            return
        run(store, notifier, TinySearch(key), roles, employer_names(load_sources(settings.sources_path)),
            datetime.now(timezone.utc))
    finally:
        store.close()


if __name__ == "__main__":
    main()
