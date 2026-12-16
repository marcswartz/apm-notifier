"""Bound repeated checks of large Workday directories without skipping new pages."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json


class WorkdayCursor:
    """Read the newest pages through the previous first page, then rotate older pages."""

    def __init__(self, path: Path, query: str) -> None:
        self.path = path
        self.query = query
        self.first: list[str] = []
        self.previous: set[str] = set()
        self.newest = True
        self.cursor = 0
        self.next = 0
        self.rotated = 0
        self.seen: set[str] = set()
        self.now = datetime.now(timezone.utc)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            checked = datetime.fromisoformat(data["checked"])
            if (data["query"] == query and self.now - timedelta(hours=2) <= checked <= self.now
                    and type(data["next"]) is int and data["next"] >= 0
                    and isinstance(data["first"], list) and all(isinstance(x, str) for x in data["first"])):
                self.previous = set(data["first"])
                self.cursor = data["next"]
        except (OSError, ValueError, TypeError, KeyError):
            pass  # A cold start always reads every page.

    def advance(self, rows: list[dict], offset: int, total: int) -> int | None:
        ids = [row.get("externalPath") for row in rows]
        if not all(ids) or len(set(ids)) != len(ids) or self.seen.intersection(ids):
            raise ValueError("missing or repeated Workday posting during pagination")
        self.seen.update(ids)
        if not offset:
            self.first = ids
        end = offset + len(rows)
        if end >= total:
            self.next = 0
            return None
        if not self.previous:
            return end
        if self.newest:
            # Always refresh at least two pages. If a burst pushed the saved
            # listings further down, continue until the two searches overlap.
            if not offset or self.seen.isdisjoint(self.previous):
                return end
            self.newest = False
            return max(end, self.cursor) if self.cursor < total else end
        self.rotated += 1
        if self.rotated >= 3:
            self.next = end
            return None
        return end

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"checked": self.now.isoformat(), "first": self.first,
                                         "query": self.query, "next": self.next}), encoding="utf-8")
        temporary.replace(self.path)
