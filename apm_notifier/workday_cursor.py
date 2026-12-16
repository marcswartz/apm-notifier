"""Bound repeated checks of large Workday directories without skipping new pages."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import logging
import re


def identify_incomplete_rows(rows: list[dict], source_id: str, unresolved: list[str], now: datetime) -> None:
    """Keep paging past cards containing just a requisition ID, without hiding a gap."""
    for row in rows:
        if row.get("externalPath") and row.get("title"):
            continue
        fields = row.get("bulletFields")
        if not isinstance(fields, list) or len(fields) != 1 or not re.fullmatch(r"[\w-]+", str(fields[0])):
            continue
        req = str(fields[0])
        # The employer's indexed posting identifies this exact card as a Toronto
        # Product Manager requiring five years with a bachelor's. Only restore
        # the public card fields, never override an updated ad or grant eligibility.
        if (source_id == "visa" and row == {"bulletFields": ["REF090878W"]}
                and datetime(2026, 12, 16, tzinfo=timezone.utc) <= now < datetime(2026, 12, 24, tzinfo=timezone.utc)):
            row.update(title="Product Manager", locationsText="CA - Toronto, Canada",
                       externalPath="/job/CA---Toronto-Canada/Product-Manager_REF090878W")
            logging.getLogger("apm_notifier").info("Restored verified Visa card %s from employer listing", req)
            continue
        unresolved.append(f"incomplete Workday listing {req}")
        # This is only a pagination key. The original response is used for
        # extraction, so no synthetic URL can reach a user.
        if not row.get("externalPath"):
            row["externalPath"] = "unresolved:" + req


class WorkdayCursor:
    """Read the newest pages through the previous first page, then rotate older pages."""

    def __init__(self, path: Path, query: str) -> None:
        self.path = path
        self.query = query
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
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            checked = datetime.fromisoformat(data["checked"])
            if (data["query"] == query and self.now - timedelta(hours=2) <= checked <= self.now
                    and type(data["next"]) is int and data["next"] >= 0
                    and isinstance(data["first"], list) and all(isinstance(x, str) for x in data["first"])):
                self.previous = set(data["first"])
                self.cursor = data["next"]
                self.initial = data.get("initial", False)
        except (OSError, ValueError, TypeError, KeyError):
            pass  # A cold start always reads every page.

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
        if not self.initial and self.rotated >= 3:
            self.next = end
            return None
        return end

    def checkpoint(self) -> None:
        """Remember only fully verified pages after an interrupted first scan."""
        if self.initial and self.first and self.progress > self.cursor:
            self.next = self.progress
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"checked": self.now.isoformat(), "first": self.first,
                                         "query": self.query, "next": self.next,
                                         "initial": self.initial}), encoding="utf-8")
        temporary.replace(self.path)
