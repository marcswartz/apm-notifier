"""Bound repeated checks of large Workday directories without skipping new pages."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import logging
import re

from .fetch import FetchError, HttpClient
from .models import FetchResult, Job, Source


class VisaRejections:
    """Avoid repeatedly fetching the same ineligible ad from Visa's rate-limited board."""

    TTL = timedelta(hours=2).total_seconds()

    def __init__(self, directory: Path, year: int) -> None:
        self.path = directory / f"visa-ineligible-{year}.json"
        self.now = datetime.now(timezone.utc).timestamp()
        self.entries: dict[str, float] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.entries = {key: stamp for key, stamp in data.items()
                                if type(stamp) in (float, int) and self.now - self.TTL < stamp <= self.now}
        except (OSError, ValueError):
            pass

    @staticmethod
    def key(job: Job) -> str:
        return json.dumps([job.url, job.title, job.location, job.requisition_id])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.entries), encoding="utf-8")
        temp.replace(self.path)


def _requisition(row: dict) -> str:
    fields = row.get("bulletFields")
    if isinstance(fields, list) and len(fields) == 1 and isinstance(fields[0], str):
        if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", fields[0]):
            return fields[0]
    return ""


def _complete(row: dict) -> bool:
    return all(isinstance(row.get(field), str) and row[field].strip()
               for field in ("title", "externalPath"))


class WorkdayCursor:
    """Read the newest pages through the previous first page, then rotate older pages."""

    def __init__(self, path: Path | None, query: str, *, rotation_pages: int = 3) -> None:
        self.path = path
        self.query = query
        self.rotation_pages = rotation_pages
        self.first: list[str] = []
        self.previous: set[str] = set()
        self.initial = True
        self.progress = 0
        self.newest = True
        self.cursor = 0
        self.next = 0
        self.rotated = 0
        self.seen: set[str] = set()
        self.boundaries: set[int] = set()
        self.now = datetime.now(timezone.utc)
        # Keep a bounded per-scan lookup budget for missing ad details, separate
        # from pagination. A persistently damaged card must not stall the board.
        self.pending: dict[str, int] = {}
        self.positions: dict[str, int] = {}
        self.retry_details: dict[str, int] = {}
        self.gaps: set[int] = set()
        self.incomplete: set[str] = set()
        self.offsets: set[int] = set()
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            checked = datetime.fromisoformat(data["checked"])
            if (data["query"] == query and self.now - timedelta(hours=2) <= checked <= self.now
                    and type(data["next"]) is int and data["next"] >= 0
                    and isinstance(data["first"], list) and all(isinstance(x, str) for x in data["first"])):
                pending = data.get("pending", {})
                gaps = data.get("gaps", [])
                if not isinstance(gaps, list) or not all(type(n) is int and n >= 0 for n in gaps):
                    return
                if not isinstance(pending, dict) or not all(
                    re.fullmatch(r"[A-Za-z0-9_-]{1,80}", k) and type(v) is int and v >= 0
                    for k, v in pending.items()
                ):
                    return
                self.pending = pending
                self.gaps = set(gaps)
                self.previous = set(data["first"])
                self.cursor = data["next"]
                self.initial = data.get("initial", False)
        except (OSError, ValueError, TypeError, KeyError):
            pass  # A cold start always reads every page.

    def inspect_page(self, rows: list[dict], offset: int, total: int) -> list[dict]:
        """Omit unreadable cards from extraction, retaining their paging identities."""
        self.offsets.add(offset)
        # Without a requisition ID we can only verify that position on a later
        # pass. Keep the warning active between rotations and across restarts.
        self.gaps = {n for n in self.gaps if n < total and not offset <= n < offset + len(rows)}
        visible = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                rows[index] = row = {}
            req = _requisition(row)
            if _complete(row):
                visible.append(row)
                if req and re.search(rf"_{re.escape(req)}(?:-\d+)?$", row["externalPath"]):
                    self.positions[req] = offset
                    self.pending.pop(req, None)
                continue
            if req:
                self.pending[req] = offset
                self.incomplete.add(req)
            else:
                self.gaps.add(offset + index)
            # Only used by the cursor. Never pass a synthetic URL to extraction.
            row["externalPath"] = "unresolved:" + (req or f"position:{offset + index}")
        return visible

    def defer_detail(self, job: Job) -> bool:
        """Only advance past an unreadable detail when its exact ID can be retried."""
        patterns = {"visa": r"req:(REF[0-9]+[A-Z]?)", "nvidia": r"req:(JR[0-9]+)"}
        if self.path is None or job.source_id not in patterns or "/wday/cxs/" not in self.query:
            return False
        match = re.fullmatch(patterns[job.source_id], job.role_key[1])
        if not match or match[1] not in self.positions:
            return False
        # Defer until the next scan. Re-reading this card now would spend a
        # second request on the same rate-limited posting.
        self.retry_details[match[1]] = self.positions[match[1]]
        return True

    def recover(self, client: HttpClient, source: Source, total: int) -> list[FetchResult]:
        """Look up a few incomplete requisitions in the same employer search."""
        results = []
        url = source.urls[0]
        if "/wday/cxs/" not in url:
            raise ValueError(f"incomplete Workday listing {', '.join(self.pending)} without a requisition search endpoint")
        for req in list(self.pending)[:2]:
            # Rotate unsuccessful lookups so one broken ID cannot starve the rest.
            offset = self.pending.pop(req)
            self.pending[req] = offset
            body = json.loads(source.request_bodies[0])
            body.update(searchText=req, offset=0)
            try:
                response = client.fetch(url, source.headers, method="POST", body=json.dumps(body))
                page = json.loads(response.text)
            except (FetchError, ValueError) as error:
                logging.getLogger("apm_notifier").warning("Workday lookup for %s failed: %s", req, error)
                break
            if not isinstance(page, dict) or type(page.get("total")) is not int:
                continue
            rows = page.get("jobPostings")
            if page["total"] == 0 and rows == []:
                # An empty keyword search alone is not proof of closure. The
                # original page must also have been rechecked or disappeared.
                if req not in self.incomplete and (offset in self.offsets or offset >= total):
                    del self.pending[req]
                continue
            if page["total"] != 1 or not isinstance(rows, list) or len(rows) != 1:
                continue
            row = rows[0]
            if (isinstance(row, dict) and _complete(row) and _requisition(row) == req
                    and re.fullmatch(rf"/job/[^?#]+_{re.escape(req)}(?:-\d+)?", row["externalPath"])
                    and isinstance(row.get("locationsText"), str) and row["locationsText"].strip()):
                results.append(response)
                self.positions[req] = offset
                del self.pending[req]
        return results

    @staticmethod
    def invalid_page(rows: list[dict]) -> bool:
        paths = {row.get("externalPath") for row in rows}
        return len(paths) != len(rows) or not all(paths)

    def boundary(self, rows: list[dict], offset: int) -> int | None:
        """When the directory shifts, request a page straddling the affected boundary."""
        if not offset or not self.seen.intersection(row.get("externalPath") for row in rows):
            return None
        if offset in self.boundaries or len(self.boundaries) >= 3:
            raise ValueError("Workday results changed repeatedly during pagination")
        self.boundaries.add(offset)
        return max(0, offset - 10)

    def advance(self, rows: list[dict], offset: int, total: int, overlap: list[dict] | None = None) -> int | None:
        ids = [row.get("externalPath") for row in rows]
        repeated = self.seen.intersection(ids)
        if self.invalid_page(rows):
            raise ValueError("missing or repeated Workday posting during pagination")
        if repeated:
            recovered = {row.get("externalPath") for row in overlap or []}
            new = recovered.difference(self.seen, ids)
            if (None in recovered or len(new) < len(repeated) or not self.seen.intersection(recovered)
                    or not recovered.intersection(ids)):
                raise ValueError("Workday boundary could not be reconciled")
            self.seen.update(new)
        self.seen.update(ids)
        if not offset:
            self.first = ids
        end = offset + len(rows)
        self.progress = end
        if end >= total:
            self.next = 0
            self.initial = False
            return None
        if not self.previous:
            return end
        if self.newest:
            # Always refresh at least two pages. If a burst pushed the saved
            # listings further down, continue until the two searches overlap.
            if not offset or self.seen.isdisjoint(self.previous):
                return end
            self.newest = False
            # Recheck one page of overlap when resuming an interrupted baseline.
            resume = self.cursor - len(rows) if self.initial else self.cursor
            return max(end, resume) if resume < total else end
        self.rotated += 1
        if not self.initial and self.rotated >= self.rotation_pages:
            self.next = end
            return None
        return end

    def checkpoint(self) -> None:
        """Remember only fully verified pages after an interrupted first scan."""
        if self.initial and self.first and self.progress > self.cursor:
            self.next = self.progress
            self.save()

    def remember_failed_details(self) -> None:
        """Keep retry IDs without advancing past a later failed page."""
        if self.path is None or not self.retry_details:
            return
        saved = WorkdayCursor(self.path, self.query)
        saved.first = sorted(saved.previous)
        saved.next = saved.cursor
        saved.pending.update(self.retry_details)
        saved.save()

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"checked": self.now.isoformat(), "first": self.first,
                                         "query": self.query, "next": self.next,
                                         "initial": self.initial, "pending": self.pending | self.retry_details,
                                         "gaps": sorted(self.gaps)}), encoding="utf-8")
        temporary.replace(self.path)
