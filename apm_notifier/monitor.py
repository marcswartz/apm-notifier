from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from collections.abc import Iterator
import logging
import json
import re
import time
from pathlib import Path

from .extract import CareerHTMLParser, LinkedInJobCardParser, extract_jobs, response_has_job_signal
from . import ea, eightfold, hubspot, linkedin_careers, partner_boards, phenom, revolut, uber
from . import eligibility, listings, new_boards, search_pages, sitemap_jobs, targeted
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from .fetch import BrowserRenderer, FetchError, HttpClient, ScanBudgetExceeded
from .filtering import INTERNSHIP, RoleFilter
from .models import FetchResult, Job, Source, SourceResult, canonical_url, posting_key
from .notify import NotificationManager
from .state import StateStore
from . import tiktok
from .workday_cursor import VisaRejections, WorkdayCursor


LOGGER = logging.getLogger("apm_notifier")

# Leave time for in-flight HTTP requests, delivery and saving history before
# the next five-minute dispatch. The main employer feeds have their own limits.
COMMUNITY_LOOKUP_SECONDS = 180

JOB_BOARDS = {
    "search-pages": search_pages.search_jobs,
    "targeted": targeted.search_jobs,
    "employer-feed": new_boards.search_jobs,
    "listings": listings.search_jobs,
    "nike": sitemap_jobs.search_jobs,
    "servicenow": sitemap_jobs.search_jobs,
    "hubspot": hubspot.search_jobs,
    "linkedin": linkedin_careers.search_jobs,
    "revolut": revolut.search_jobs,
    "uber": uber.search_jobs,
}

BACKUP_SEARCHES = {
    "eightfold": eightfold.search_jobs,
    "phenom": phenom.search_jobs,
    "visa-linkedin": partner_boards.search_jobs,
}


@dataclass(frozen=True)
class RunSummary:
    sources_ok: int
    sources_failed: int
    matches: int
    alerts_delivered: int
    alerts_pending: int
    delivery_failures: int = 0


class Monitor:
    def __init__(
        self,
        sources: tuple[Source, ...],
        client: HttpClient,
        role_filter: RoleFilter,
        store: StateStore,
        notifier: NotificationManager,
        concurrency: int,
        alert_on_first_run: bool,
        scan_budget_seconds: int = 0,
    ) -> None:
        self.sources = sources
        self.client = client
        self.role_filter = role_filter
        self.store = store
        self.notifier = notifier
        self.concurrency = concurrency
        self.alert_on_first_run = alert_on_first_run
        self.browser = BrowserRenderer(client.timeout_seconds)
        self.scan_budget_seconds = scan_budget_seconds
        self._notified: frozenset[tuple[str, str]] = frozenset()
        # The same career site can have several searches with different matching rules.
        sites: dict[tuple[str, str], list[str]] = {}
        for source in sources:
            key = (source.name.casefold(), canonical_url(source.career_url))
            sites.setdefault(key, []).append(source.id)
        self.health_groups = {source_id: tuple(ids) for ids in sites.values() for source_id in ids}

    def run_once(self, dry_run: bool = False) -> RunSummary:
        LOGGER.info("Checking %d career sources", len(self.sources))
        if self.scan_budget_seconds:
            self.client.deadline = self.browser.deadline = time.monotonic() + self.scan_budget_seconds
        results: list[SourceResult] = []
        baseline_only = not dry_run and not self.store.is_initialized() and not self.alert_on_first_run
        delivered = 0
        health_failures = 0
        attempted_alerts: set[str] = set()
        attempted_health: set[tuple[str, ...]] = set()
        self._notified = frozenset() if dry_run else self.store.notified_postings()
        with ThreadPoolExecutor(max_workers=self.concurrency) as executor:
            # Start the two long feeds early only if a worker remains for employers.
            sources = sorted(self.sources, key=lambda source: (
                not source.priority, self.concurrency > 2 and not source.id.endswith("community-backcheck"),
            ))
            futures = {executor.submit(self._check_source, source): source for source in sources}
            for future in as_completed(futures):
                source = futures[future]
                try:
                    result = future.result()
                except Exception as error:
                    result = SourceResult(source=source, jobs=(), fetched_urls=0, errors=(str(error),))
                results.append(result)
                level = logging.INFO if result.succeeded else logging.WARNING
                LOGGER.log(
                    level,
                    "%s: %d matching role(s), %s%s",
                    source.name,
                    len(result.jobs),
                    (f"verified via {source.backup_board}" if result.complete_backup
                     else f"{result.fetched_urls}/{len(source.urls)} configured search(es) checked"),
                    f"; {'; '.join(result.errors)}" if result.errors else "",
                )
                if not dry_run:
                    group = self.health_groups[source.id]
                    if self.store.record_source_result(result, group) and group not in attempted_health:
                        attempted_health.add(group)
                        outcome = self.notifier.send_health(result)
                        if outcome.delivered:
                            self.store.mark_health_alerted(group)
                            LOGGER.info("Coverage warning delivered: %s", source.name)
                        else:
                            health_failures += 1
                        if outcome.errors:
                            LOGGER.error("Health alert failed: %s", "; ".join(outcome.errors))
                    # A slow backup list must not hold up a verified employer alert.
                    if result.jobs and (source.priority or (
                        source.require_early_career and not source.id.endswith("backcheck")
                    )):
                        self.store.record_jobs(result.jobs)
                        if not baseline_only:
                            delivered += self._deliver_pending_jobs(attempted_alerts, result.jobs)

        jobs_by_role: dict[tuple[str, str], Job] = {}
        for result in results:
            for job in result.jobs:
                role_key = job.role_key
                current = jobs_by_role.get(role_key)
                if current is None or (
                    current.source_id.endswith("backcheck")
                    and not job.source_id.endswith("backcheck")
                ):
                    jobs_by_role[role_key] = job
        jobs = tuple(jobs_by_role.values())

        succeeded = sum(result.succeeded for result in results)
        failed = len(results) - succeeded
        if dry_run:
            self._print_dry_run(jobs)
            return RunSummary(succeeded, failed, len(jobs), 0, len(jobs))

        self.store.record_jobs(jobs)
        if baseline_only:
            self.store.silence_pending()
        if succeeded:
            self.store.mark_initialized()

        if self.notifier.configured_channels:
            delivered += self._deliver_pending_jobs(attempted_alerts, jobs)
        else:
            LOGGER.warning(
                "No phone notification channel is configured; matching jobs remain pending. "
                "Set Telegram or ntfy values in .env."
            )

        pending = len(self.store.pending_jobs())
        LOGGER.info(
            "Check complete: %d source(s) OK, %d failed, %d match(es), %d alert(s) delivered, %d pending",
            succeeded,
            failed,
            len(jobs),
            delivered,
            pending,
        )
        # A held job hasn't requalified yet. Only a failed send should fail a run.
        failures = health_failures + len(attempted_alerts) - delivered
        if failures:
            LOGGER.error("%d role or coverage alert(s) failed delivery and will retry", failures)
        return RunSummary(succeeded, failed, len(jobs), delivered, pending, failures)

    def _deliver_pending_jobs(self, attempted: set[str], verified: tuple[Job, ...]) -> int:
        if not self.notifier.configured_channels:
            return 0
        delivered = 0
        current = {job.role_key: job for job in verified}
        by_url = {posting_key(job.company, job.url): job for job in verified}
        strict = any(source.require_early_career for source in self.sources)
        summer = []
        for job in self.store.pending_jobs():
            # Hold old queue entries until a complete posting qualifies again.
            # Use its refreshed link, while retaining the stored notification ID.
            latest = current.get(job.role_key)
            if latest is None:
                # A backup may omit the employer ID on the same application.
                candidate = by_url.get(posting_key(job.company, job.url))
                if candidate and not (candidate.requisition_id and job.requisition_id):
                    latest = candidate
            if strict and latest is None:
                continue
            if job.fingerprint in attempted:
                continue
            attempted.add(job.fingerprint)
            latest = latest or job
            if (latest.source_id == "summer-2027-community-backcheck"
                    and self.notifier.configured_channels == ("Telegram",)):
                summer.append((job, latest))
                continue
            outcome = self.notifier.send_job(latest)
            if outcome.delivered:
                self.store.mark_notified(job)
                delivered += 1
                LOGGER.info("Alert delivered: %s — %s", job.company, job.title)
            if outcome.errors:
                LOGGER.error("Alert channel error for %s: %s", job.title, "; ".join(outcome.errors))
        for start in range(0, len(summer), 7):
            batch = summer[start:start + 7]
            if len(batch) == 1:
                outcome = self.notifier.send_job(batch[0][1])
            else:
                outcome = self.notifier.send_summer_batch(tuple(latest for _, latest in batch))
            if outcome.delivered:
                for stored, _ in batch:
                    self.store.mark_notified(stored)
                delivered += len(batch)
                LOGGER.info("Delivered %d summer community role(s)", len(batch))
            if outcome.errors:
                LOGGER.error("Summer alert error: %s", "; ".join(outcome.errors))
        return delivered

    def run_forever(self, interval_seconds: int) -> None:
        LOGGER.info("Starting monitor loop; checking every %d seconds", interval_seconds)
        while True:
            started = time.monotonic()
            try:
                self.run_once()
            except Exception:
                LOGGER.exception("Monitor cycle failed")
            elapsed = time.monotonic() - started
            time.sleep(max(1, interval_seconds - elapsed))

    def _source_jobs(self, source: Source, index: int, url: str,
                     cursor: WorkdayCursor | None = None) -> Iterator[Job]:
        if source.job_board:
            reader = JOB_BOARDS.get(source.job_board)
            if reader is None:
                raise ValueError(f"Unknown job board: {source.job_board}")
            yield from reader(self.client, source, self.role_filter)
            return
        for response in self._source_responses(source, index, url, cursor):
            yield from extract_jobs(
                response.text, response.content_type, source, response.final_url, self.role_filter,
            )

    def _check_source(self, source: Source) -> SourceResult:
        jobs: dict[str, Job] = {}
        errors: list[str] = []
        fetched = 0
        education_checks: dict[str, Job | None] = {}
        deferred_details: list[str] = []
        nvidia_seen: set[tuple[str, str]] = set()
        nvidia_unresolved: set[tuple[str, str]] = set()
        # One full employer directory costs far fewer requests than overlapping
        # Workday keyword searches and includes growth and GTM outside PM teams.
        directory_first = source.require_early_career and source.backup_board == "phenom"
        if directory_first:
            try:
                for job in phenom.search_jobs(self.client, source, self.role_filter):
                    if checked := self._verified_job(source, job, job.url):
                        jobs[job.fingerprint] = checked
                return SourceResult(source, tuple(jobs.values()), 0, complete_backup=True)
            except Exception as error:
                LOGGER.warning("%s directory unavailable, checking Workday: %s", source.name, error)
        directory = getattr(self.client, "cache_dir", None)
        cursor = None
        rejected = None
        if (source.paginate and len(source.request_bodies) == 1
                and (urlsplit(source.urls[0]).hostname or "").endswith(".myworkdayjobs.com")):
            path = None
            if source.id in {"visa", "salesforce", "nvidia"} and isinstance(directory, (str, Path)):
                path = Path(directory) / f"workday-{source.id}.json"
                if source.id == "visa" and source.require_early_career:
                    rejected = VisaRejections(Path(directory), self.role_filter.target_year)
            # Keep the complete newest-page overlap, but spread older
            # 20-row pages over more scans to stay within its request budget.
            limited = source.backup_board == "visa-linkedin" or source.id == "nvidia"
            cursor = WorkdayCursor(path, source.urls[0] + source.request_bodies[0],
                                   rotation_pages=1 if limited else 3)
        for index, url in enumerate(source.urls):
            try:
                if source.require_early_career and source.id.endswith("community-backcheck"):
                    self._check_community(source, index, url, jobs, errors)
                    fetched += 1
                    continue
                for job in self._source_jobs(source, index, url, cursor):
                    # Previously notified IDs can never trigger another alert.
                    # Do not spend NVIDIA's limited requests re-reading them.
                    if source.id == "nvidia" and job.role_key in self._notified:
                        nvidia_seen.add(job.role_key)
                        continue
                    if source.verify_job_links and not self.client.url_exists(job.url):
                        LOGGER.warning("Skipping confirmed dead back-check link: %s", job.url)
                        continue
                    if source.verify_all_education or (
                        source.verify_graduate_education
                        and (source.backup_board or self.role_filter.is_graduate_role(job.title))
                    ):
                        if job.fingerprint not in education_checks:
                            try:
                                education_checks[job.fingerprint] = self._verified_job(
                                    source, job, url, rejected=rejected,
                                )
                            except Exception as error:
                                # An unavailable detail page shouldn't hide later jobs on the board.
                                message = f"{job.url}: degree check failed: {error}"
                                if source.id == "nvidia":
                                    nvidia_unresolved.add(job.role_key)
                                if cursor and cursor.defer_detail(job):
                                    deferred_details.append(message)
                                else:
                                    errors.append(message)
                                continue
                        checked = education_checks[job.fingerprint]
                        if checked is None:
                            LOGGER.info(
                                "Skipping role outside eligibility rules: %s — %s",
                                source.name,
                                job.title,
                            )
                            continue
                        job = checked
                    jobs[job.fingerprint] = job
                fetched += 1
            except Exception as error:
                errors.append(str(error))
        if rejected:
            # Keep independently verified rejections even if a different page
            # failed. Unreadable details are never cached as rejections.
            rejected.save()
        if cursor:
            if not errors and fetched == len(source.urls):
                cursor.save()
            elif not any("degree check failed" in error or "boundary" in error
                         or "incomplete Workday listing" in error for error in errors):
                cursor.checkpoint()
            if source.id == "nvidia":
                if errors:
                    cursor.remember_failed_details()
                nvidia_unresolved.update((source.name.casefold(), "req:" + req.upper()) for req in cursor.pending)
                nvidia_unresolved.difference_update(self._notified)
            if cursor.pending and not any("incomplete Workday listing" in error for error in errors):
                errors.append("incomplete Workday listing " + ", ".join(cursor.pending))
            if cursor.gaps:
                errors.append("incomplete Workday listing at position " + ", ".join(map(str, sorted(cursor.gaps))))
        # The cursor records these IDs for fresh verification on the next
        # scan. Keep the warning and partial backup active until then.
        directory_failed = bool(errors)
        errors.extend(deferred_details)
        if nvidia_seen:
            LOGGER.info("NVIDIA: skipped detail requests for %d already notified requisition(s)", len(nvidia_seen))
        complete_backup = False
        # For an isolated NVIDIA detail failure the exact official backup has
        # already been tried. Don't spend another 25+ requests repeating it.
        if errors and source.backup_board and not directory_first and (directory_failed or source.id != "nvidia"):
            try:
                backup = BACKUP_SEARCHES[source.backup_board]
                recovered = 0
                options = {"notified": self._notified} if source.id == "nvidia" and self._notified else {}
                for job in backup(self.client, source, self.role_filter, **options):
                    if source.id == "nvidia" and job.requirements:
                        nvidia_unresolved.discard(job.role_key)
                    if source.require_early_career:
                        job = self._verified_job(source, job, job.url)
                        if job is None:
                            continue
                    jobs[job.fingerprint] = job
                    recovered += 1
                complete_backup = source.backup_board != "visa-linkedin" and not nvidia_unresolved
                coverage = "official directory" if complete_backup else "partial listings"
                LOGGER.info("%s: checked %s via %s, %d matching posting(s)",
                            source.name, coverage, source.backup_board, recovered)
                if nvidia_unresolved:
                    errors.append("NVIDIA backup did not verify all failed descriptions")
                elif not complete_backup:
                    errors.append("LinkedIn checked recent postings only, some Visa checks remain incomplete")
            except Exception as error:
                errors.append(f"{source.backup_board} backup: {error}")
        return SourceResult(
            source=source,
            jobs=tuple({job.role_key: job for job in jobs.values()}.values()),
            fetched_urls=fetched,
            errors=tuple(errors),
            complete_backup=complete_backup,
        )

    def _check_community(self, source: Source, index: int, url: str,
                         jobs: dict[str, Job], errors: list[str]) -> None:
        deadline = time.monotonic() + COMMUNITY_LOOKUP_SECONDS
        candidates = {job.role_key: job for job in self._source_jobs(source, index, url)}
        client = self.client.for_community_details() if isinstance(self.client, HttpClient) else self.client
        directory = getattr(self.client, "cache_dir", None)
        path = Path(directory) / f"deferred-{source.id}-{index}.json" if isinstance(directory, (str, Path)) else None
        previous = []
        if path and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list) and all(isinstance(item, str) for item in data):
                    previous = data
            except (OSError, ValueError):
                LOGGER.warning("Cannot restore %s lookup order. Checking fresh list.", source.name)

        # Rotate a backlog in its original order even when the same hosts stay
        # slow. Only IDs are persisted. Every qualification decision is fresh.
        rank = {key: i for i, key in enumerate(previous)}
        ordered = sorted(candidates.values(), key=lambda job: (
            job.role_key in self._notified or posting_key(job.company, job.url) in self._notified,
            rank.get(job.fingerprint, len(rank)),
        ))
        deferred = set()

        def verify(job: Job) -> tuple[bool, Job | None]:
            if (urlsplit(job.url).hostname == "nvidia.wd5.myworkdayjobs.com"
                    and posting_key("NVIDIA", job.url) in self._notified):
                return True, None
            if time.monotonic() >= deadline:
                return False, None
            if not self.role_filter.allows_bachelors("", job.title):
                return True, None
            if source.verify_job_links and not client.url_exists(job.url, timeout=3):
                return True, None
            return True, self._verified_job(source, job, url, client)

        with ThreadPoolExecutor(max_workers=min(5, self.concurrency)) as pool:
            pending = {pool.submit(verify, job): job for job in ordered}
            for future in as_completed(pending):
                job = pending[future]
                try:
                    started, checked = future.result()
                    if not started:
                        deferred.add(job.fingerprint)
                    elif checked:
                        jobs[job.fingerprint] = checked
                except Exception as error:
                    errors.append(f"{job.url}: degree check failed: {error}")
        if deferred:
            errors.append(f"{len(deferred)} community detail checks deferred to next scan")
        if path and deferred:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps([j.fingerprint for j in ordered if j.fingerprint in deferred]),
                            encoding="utf-8")
            temp.replace(path)
        elif path:
            path.unlink(missing_ok=True)

    def _verified_job(self, source: Source, job: Job, search_url: str, client: HttpClient | None = None,
                      *, rejected: VisaRejections | None = None) -> Job | None:
        if not source.require_early_career:
            return job if self._bachelors_eligible(job, search_url) else None
        if not self.role_filter.allows_bachelors("", job.title):
            return None
        if rejected and not job.requirements and rejected.key(job) in rejected.entries:
            return None
        try:
            if source.id in {"meta", "microsoft"} and source.render:
                detail = eligibility._job_text(self.browser.fetch(job.url).text, job.url)
            else:
                detail = eligibility.read_description(client or self.client, job, search_url)
        except eligibility.PostingClosed:
            return None
        except ScanBudgetExceeded:
            raise
        except (FetchError, ValueError) as error:
            if source.id != "nvidia" or job.requirements or source.backup_board != "eightfold":
                raise
            try:
                detail = eightfold.nvidia_description(client or self.client, job)
            except (FetchError, ValueError) as backup_error:
                raise ValueError(f"{error}; exact NVIDIA backup failed: {backup_error}") from backup_error
            LOGGER.info("NVIDIA: verified %s via official backup", job.role_key[1])
        if not eligibility.eligible(self.role_filter, job.title, detail):
            if rejected and not job.requirements:
                rejected.entries[rejected.key(job)] = rejected.now
            return None
        if INTERNSHIP.search(job.title) and eligibility.requires_later_enrolment(
            eligibility.plain(detail), self.role_filter.target_year
        ):
            return replace(job, enrollment_note="Check return-to-school or graduation date requirement.")
        return job

    def _bachelors_eligible(self, job: Job, search_url: str) -> bool:
        if not self.role_filter.allows_bachelors("", title=job.title):
            return False
        if job.requirements:
            detail = job.requirements
        elif urlsplit(search_url).hostname == "boards-api.greenhouse.io" and search_url.endswith("/jobs"):
            # Read only the posting. Application forms and CSS can contain unrelated degree terms.
            job_id = urlsplit(job.url).path.rstrip("/").rsplit("/", 1)[-1]
            if not job_id.isdigit():
                raise ValueError("Greenhouse omitted the posting ID")
            posting = json.loads(self.client.fetch(f"{search_url}/{job_id}").text)
            detail = posting.get("content")
            if str(posting.get("id")) != job_id or not isinstance(detail, str) or not detail.strip():
                raise ValueError("Greenhouse job description unavailable for degree check")
        elif (urlsplit(search_url).hostname or "").endswith(".myworkdayjobs.com"):
            # Workday's public job HTML is a shell. Its JSON detail holds the qualifications.
            posting_path = urlsplit(job.url).path.partition("/job/")[2]
            if not posting_path:
                raise ValueError("Workday omitted the job detail path")
            detail_url = search_url.removesuffix("/jobs") + "/job/" + posting_path
            payload = json.loads(self.client.fetch(detail_url).text)
            detail = payload.get("jobPostingInfo", {}).get("jobDescription")
            if not isinstance(detail, str) or not detail.strip():
                raise ValueError("Workday job description unavailable for degree check")
        else:
            detail = self.client.fetch(job.url).text
        return self.role_filter.allows_bachelors(detail, title=job.title)

    def _source_responses(self, source: Source, index: int, url: str,
                          cursor: WorkdayCursor | None = None) -> Iterator[FetchResult]:
        if source.id == "tiktok" and source.paginate and urlsplit(url).hostname == "api.lifeattiktok.com":
            yield from tiktok.search_pages(self.client, source, index)
            return
        if source.id == "ea" and source.paginate:
            yield from ea.search_pages(self.client, url)
            return
        body = source.request_bodies[index] if source.request_bodies else ""
        previous_pages: set[str] = set()
        total: int | None = None
        page_url = url
        unresolved = []
        limit = 100 if source.request_method == "POST" and "myworkdayjobs.com" in url else 50
        for _ in range(limit):
            if source.render:
                if source.request_method != "GET" or body or source.paginate:
                    raise ValueError("Rendered sources only support unpaginated GET requests")
                response = self.browser.fetch(url)
                if not response_has_job_signal(response.text, response.content_type):
                    # A successful Chrome exit can still be an empty JS shell.
                    # The normal validation below must pass on the second render.
                    response = self.browser.fetch(url)
            else:
                response = self.client.fetch(
                    page_url, source.headers, method=source.request_method, body=body,
                )
            if source.paginate and "linkedin.com/jobs-guest/" in url:
                cards = LinkedInJobCardParser()
                cards.feed(response.text)
                if not cards.cards:
                    empty_fragment = re.sub(r"<!DOCTYPE html>|<!--.*?-->", "", response.text, flags=re.IGNORECASE | re.DOTALL)
                    if not empty_fragment.strip():
                        return
                    if not response_has_job_signal(response.text, response.content_type):
                        raise ValueError(f"{page_url}: LinkedIn returned an unreadable search page")
                    return
                page_key = json.dumps(cards.cards)
                if page_key in previous_pages:
                    raise ValueError(f"{page_url}: pagination repeated a page before completion")
                previous_pages.add(page_key)
                yield response
                parts = urlsplit(page_url)
                query = dict(parse_qsl(parts.query))
                query["start"] = str(int(query.get("start", "0")) + len(cards.cards))
                page_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
                continue
            if source.paginate and "disneycareers.com" in urlsplit(url).netloc and "json" in response.content_type:
                payload = json.loads(response.text)
                html = payload.get("results")
                if not isinstance(html, str) or not response_has_job_signal(html, "text/html"):
                    raise ValueError(f"{page_url}: Disney returned unreadable job results")
                yield FetchResult(response.requested_url, response.final_url, "text/html", html)
                current = re.search(r'data-current-page="(\d+)"', html)
                total_pages = re.search(r'data-total-pages="(\d+)"', html)
                if not current or not total_pages:
                    raise ValueError(f"{page_url}: Disney omitted pagination metadata")
                page = int(current.group(1))
                if page >= int(total_pages.group(1)):
                    return
                if str(page) in previous_pages:
                    raise ValueError(f"{page_url}: pagination repeated a page before completion")
                previous_pages.add(str(page))
                parts = urlsplit(page_url)
                query = dict(parse_qsl(parts.query))
                query["CurrentPage"] = str(page + 1)
                page_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
                continue
            if not response_has_job_signal(response.text, response.content_type):
                raise ValueError(f"{url}: response contained no job records or explicit zero-result state")
            if not source.paginate:
                yield response
                return
            if source.request_method == "GET" and "json" not in response.content_type.casefold():
                if page_url in previous_pages:
                    raise ValueError(f"{page_url}: pagination repeated a page before completion")
                previous_pages.add(page_url)
                yield response
                parser = CareerHTMLParser()
                parser.feed(response.text)
                next_link = next((href for href, label in parser.anchors if label.casefold() in {"next", "next page"}), None)
                if not next_link:
                    return
                from urllib.parse import urljoin
                page_url = urljoin(response.final_url, next_link)
                continue
            request_body = json.loads(body)
            payload = json.loads(response.text)
            rows = payload.get("jobPostings")
            reported_total = payload.get("total", payload.get("maxCount"))
            if not isinstance(rows, list) or not isinstance(reported_total, int) or reported_total < 0:
                raise ValueError(f"{url}: invalid paginated job response")
            # Workday reports total=0 on later pages even while returning jobs.
            if total is None:
                total = reported_total
                if rows and total < len(rows):
                    raise ValueError(f"{url}: invalid first-page job count")
            offset_key = "paginationStart" if "paginationStart" in request_body else "offset"
            offset = request_body.get(offset_key, 0)
            if not rows and offset < total:
                raise ValueError(f"{url}: empty page before all {total} jobs were scanned")
            if cursor:
                visible = cursor.inspect_page(rows, offset, total)
                if len(visible) != len(rows):
                    response = replace(response, text=json.dumps({**payload, "jobPostings": visible}))
            page_key = json.dumps(rows, sort_keys=True)
            extracted = False
            if cursor and rows and (page_key in previous_pages or cursor.invalid_page(rows)):
                # Preserve any valid leads, then re-read this offset once.
                # A transient duplicate must not cause an unverified gap.
                original = {row.get("externalPath") for row in rows}
                yield response
                response = self.client.fetch(
                    page_url, source.headers, method=source.request_method, body=body,
                )
                retry = json.loads(response.text)
                fresh = retry.get("jobPostings")
                if (not isinstance(fresh, list) or len(fresh) != len(rows) or
                        retry.get("total", retry.get("maxCount")) != reported_total):
                    raise ValueError("Workday page changed size during retry")
                rows = fresh
                visible = cursor.inspect_page(rows, offset, total)
                if len(visible) != len(rows):
                    response = replace(response, text=json.dumps({**retry, "jobPostings": visible}))
                if cursor.invalid_page(rows) and offset >= 10 and len(rows) == 20:
                    # Workday sometimes repeats an ad within one offset. Check
                    # the same 20 positions using two pages shifted by half.
                    # Only use the replacement if it accounts for every valid
                    # original ad and all 20 positions are now distinct.
                    yield response
                    halves = []
                    for shift, part in ((-10, slice(10, 20)), (10, slice(0, 10))):
                        shifted = self.client.fetch(
                            page_url, source.headers, method=source.request_method,
                            body=json.dumps({**request_body, offset_key: offset + shift}),
                        )
                        data = json.loads(shifted.text)
                        if data.get("total") not in (0, total) or not isinstance(data.get("jobPostings"), list):
                            raise ValueError("Workday directory changed during overlap check")
                        visible = cursor.inspect_page(data["jobPostings"], offset + shift, total)
                        yield replace(shifted, text=json.dumps({**data, "jobPostings": visible}))
                        halves.extend(data["jobPostings"][part])
                    original.update(row.get("externalPath") for row in rows)
                    if (len(halves) != len(rows) or cursor.invalid_page(halves)
                            or not original.issubset(row.get("externalPath") for row in halves)):
                        raise ValueError(f"Workday offset {offset} could not be verified by overlapping pages")
                    rows = halves
                    extracted = True
                page_key = json.dumps(rows, sort_keys=True)
            if rows and page_key in previous_pages:
                raise ValueError(f"{url}: pagination repeated a page before completion")
            previous_pages.add(page_key)
            if not extracted:
                yield response
            overlap = None
            if cursor and (boundary := cursor.boundary(rows, offset)) is not None:
                bridge = self.client.fetch(page_url, source.headers, method=source.request_method,
                                           body=json.dumps({**request_body, offset_key: boundary}))
                overlap = json.loads(bridge.text).get("jobPostings")
                if not isinstance(overlap, list) or not overlap:
                    raise ValueError("invalid Workday boundary response")
                visible = cursor.inspect_page(overlap, boundary, total)
                yield replace(bridge, text=json.dumps({"jobPostings": visible}))
            try:
                next_offset = cursor.advance(rows, offset, total, overlap) if cursor else offset + len(rows)
            except ValueError as error:
                if not overlap:
                    raise
                # Keep scanning later pages for eligible jobs, but do not mark
                # the directory complete or advance past a gap.
                unresolved.append(f"offset {offset}: {error}")
                cursor = None
                next_offset = offset + len(rows)
            if next_offset is None or next_offset >= total:
                if cursor and cursor.pending:
                    yield from cursor.recover(self.client, source, total)
                if unresolved:
                    raise ValueError("; ".join(unresolved))
                return
            request_body[offset_key] = next_offset
            body = json.dumps(request_body)
        raise ValueError(f"{url}: pagination exceeded {limit} pages; scan incomplete")

    @staticmethod
    def _print_dry_run(jobs: tuple[Job, ...]) -> None:
        if not jobs:
            print("Dry run found no matching roles.")
            return
        print(f"Dry run found {len(jobs)} matching role(s):")
        for job in sorted(jobs, key=lambda item: (item.company, item.title)):
            location = f" — {job.location}" if job.location else ""
            print(f"- {job.company}: {job.title}{location}\n  {job.url}")
