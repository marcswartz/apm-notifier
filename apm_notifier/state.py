from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import sqlite3

from .discovery_identity import History
from .models import Job, SourceResult, posting_key, utc_now


HEALTH_ALERT_AFTER = timedelta(hours=6)
PRIORITY_HEALTH_ALERT_AFTER = timedelta(minutes=15)
HEALTH_ALERT_REPEAT = timedelta(days=7)


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    fingerprint TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    location TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    notified_at TEXT,
    requisition_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS source_health (
    source_id TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    last_success_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    last_match_count INTEGER NOT NULL DEFAULT 0,
    health_alerted_at TEXT,
    failure_started_at TEXT
);
"""


class StateStore:
    def __init__(self, path: Path, read_only: bool = False) -> None:
        if read_only:
            if not path.is_file():
                raise FileNotFoundError(f"Notification history does not exist: {path}")
            self.connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        if not read_only:
            self.connection.executescript(SCHEMA)
            self._migrate_schema()
            self.connection.commit()

    def _migrate_schema(self) -> None:
        """Keep older delivery and outage histories usable across upgrades."""
        job_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(jobs)")}
        if "requisition_id" not in job_columns:
            self.connection.execute("ALTER TABLE jobs ADD COLUMN requisition_id TEXT NOT NULL DEFAULT ''")
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(source_health)").fetchall()
        }
        if "failure_started_at" not in columns:
            self.connection.execute(
                "ALTER TABLE source_health ADD COLUMN failure_started_at TEXT"
            )

    def close(self) -> None:
        self.connection.close()

    def is_initialized(self) -> bool:
        row = self.connection.execute("SELECT value FROM meta WHERE key = 'initialized'").fetchone()
        return bool(row and row["value"] == "true")

    def mark_initialized(self) -> None:
        self.connection.execute(
            "INSERT INTO meta(key, value) VALUES('initialized', 'true') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        self.connection.commit()

    def record_jobs(self, jobs: tuple[Job, ...]) -> None:
        checked_at = utc_now()
        # If the hourly pass alerted first, suppress the equivalent community
        # or employer listing too. Keep the direct feeds' existing IDs intact.
        hourly = History(self.connection, hourly_only=True)
        known_roles = {}
        for row in self.connection.execute("SELECT fingerprint, company, url, requisition_id FROM jobs"):
            known_roles[posting_key(row["company"], row["url"])] = row["fingerprint"]
            known_roles[posting_key(row["company"], row["url"], row["requisition_id"])] = row["fingerprint"]
        with self.connection:
            for job in jobs:
                # A direct feed and a back-check can describe one posting with
                # different titles. Retain its stored identity and delivery state.
                url_key = posting_key(job.company, job.url)
                existing_fingerprint = known_roles.get(job.role_key) or known_roles.get(url_key)
                if existing_fingerprint is not None:
                    self.connection.execute(
                        "UPDATE jobs SET last_seen_at = ?, location = ?, "
                        "requisition_id = COALESCE(NULLIF(?, ''), requisition_id) WHERE fingerprint = ?",
                        (checked_at, job.location, job.requisition_id, existing_fingerprint),
                    )
                    known_roles[job.role_key] = existing_fingerprint
                    known_roles[url_key] = existing_fingerprint
                    continue
                if hourly.contains(job):
                    continue
                self.connection.execute(
                    """
                    INSERT INTO jobs(
                        fingerprint, source_id, company, title, url, location,
                        first_seen_at, last_seen_at, notified_at, requisition_id
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    ON CONFLICT(fingerprint) DO UPDATE SET
                        last_seen_at = excluded.last_seen_at,
                        location = excluded.location
                    """,
                    (
                        job.fingerprint,
                        job.source_id,
                        job.company,
                        job.title,
                        job.url,
                        job.location,
                        checked_at,
                        checked_at,
                        job.requisition_id,
                    ),
                )
                known_roles[job.role_key] = job.fingerprint
                known_roles[url_key] = job.fingerprint

    def notified_postings(self) -> frozenset[tuple[str, str]]:
        """Snapshot of previously notified postings for lookup decisions. Workers cannot use the SQLite connection."""
        rows = self.connection.execute(
            "SELECT company, url, requisition_id FROM jobs WHERE notified_at IS NOT NULL"
        )
        return frozenset(posting_key(company, url, key)
                         for company, url, req in rows for key in ("", req))

    def pending_jobs(self) -> tuple[Job, ...]:
        rows = self.connection.execute(
            """
            SELECT source_id, company, title, url, location, first_seen_at, requisition_id
            FROM jobs WHERE notified_at IS NULL ORDER BY first_seen_at, company, title
            """
        ).fetchall()
        return tuple(
            Job(
                source_id=row["source_id"],
                company=row["company"],
                title=row["title"],
                url=row["url"],
                location=row["location"],
                discovered_at=row["first_seen_at"],
                requisition_id=row["requisition_id"],
            )
            for row in rows
        )

    def mark_notified(self, job: Job) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE jobs SET notified_at = ? WHERE fingerprint = ?",
                (utc_now(), job.fingerprint),
            )

    def silence_pending(self) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE jobs SET notified_at = ? WHERE notified_at IS NULL",
                (utc_now(),),
            )

    def record_source_result(self, result: SourceResult, group: tuple[str, ...] = ()) -> bool:
        """Persist health and return True when a throttled health alert is due."""
        now = utc_now()
        previous = self.connection.execute(
            """
            SELECT consecutive_failures, health_alerted_at, failure_started_at
            FROM source_health WHERE source_id = ?
            """,
            (result.source.id,),
        ).fetchone()
        prior_failures = int(previous["consecutive_failures"]) if previous else 0
        previous_alert = previous["health_alerted_at"] if previous else None
        previous_failure_start = previous["failure_started_at"] if previous else None

        if result.succeeded:
            failures = 0
            last_success = now
            last_error = "; ".join(result.errors)[:1000]
            failure_started_at = None
            # Recovery ends the outage, but a brief success must not reset
            # the seven-day limit on delivered warnings for this career site.
        else:
            failures = prior_failures + 1
            last_success = None
            last_error = "; ".join(result.errors)[:1000] or "unknown source failure"
            failure_started_at = previous_failure_start or now
            if len(group) > 1:
                # Include recovered searches in the site's delivery history.
                placeholders = ",".join("?" for _ in group)
                previous_alert = self.connection.execute(
                    f"SELECT MAX(health_alerted_at) FROM source_health "
                    f"WHERE source_id IN ({placeholders})",
                    group,
                ).fetchone()[0]

        should_alert = (
            not result.succeeded
            and self._outage_is_long_enough(
                failure_started_at,
                now,
                PRIORITY_HEALTH_ALERT_AFTER if result.source.priority else HEALTH_ALERT_AFTER,
            )
            and self._alert_is_due(previous_alert, now)
        )
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO source_health(
                    source_id, source_name, last_checked_at, last_success_at,
                    consecutive_failures, last_error, last_match_count, health_alerted_at,
                    failure_started_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_name = excluded.source_name,
                    last_checked_at = excluded.last_checked_at,
                    last_success_at = COALESCE(excluded.last_success_at, source_health.last_success_at),
                    consecutive_failures = excluded.consecutive_failures,
                    last_error = excluded.last_error,
                    last_match_count = excluded.last_match_count,
                    health_alerted_at = excluded.health_alerted_at,
                    failure_started_at = excluded.failure_started_at
                """,
                (
                    result.source.id,
                    result.source.name,
                    now,
                    last_success,
                    failures,
                    last_error,
                    len(result.jobs),
                    previous_alert,
                    failure_started_at,
                ),
            )
        return should_alert

    def mark_health_alerted(self, group: tuple[str, ...]) -> None:
        now = utc_now()
        with self.connection:
            self.connection.executemany(
                "UPDATE source_health SET health_alerted_at = ? "
                "WHERE source_id = ? AND consecutive_failures > 0",
                ((now, source_id) for source_id in group),
            )

    @staticmethod
    def _outage_is_long_enough(
        failure_started_at: str, now: str, threshold: timedelta = HEALTH_ALERT_AFTER,
    ) -> bool:
        started = datetime.fromisoformat(failure_started_at)
        checked = datetime.fromisoformat(now)
        return checked - started >= threshold

    @staticmethod
    def _alert_is_due(previous_alert: str | None, now: str) -> bool:
        if not previous_alert:
            return True
        then = datetime.fromisoformat(previous_alert)
        checked = datetime.fromisoformat(now)
        return checked - then >= HEALTH_ALERT_REPEAT

    def status_rows(self) -> tuple[sqlite3.Row, ...]:
        return tuple(
            self.connection.execute(
                """
                SELECT source_id, source_name, last_checked_at, last_success_at,
                       consecutive_failures, last_match_count, last_error
                FROM source_health
                ORDER BY consecutive_failures DESC, source_name
                """
            ).fetchall()
        )

    def history_rows(self, company: str = "") -> tuple[sqlite3.Row, ...]:
        """Return stored history; notified_at can also reflect a silenced baseline."""
        query = """
            SELECT title, url, company, first_seen_at, last_seen_at, notified_at
            FROM jobs
        """
        parameters: tuple[str, ...] = ()
        if company:
            query += " WHERE company = ? COLLATE NOCASE"
            parameters = (company,)
        query += " ORDER BY first_seen_at DESC, company COLLATE NOCASE, title, url"
        return tuple(self.connection.execute(query, parameters).fetchall())

    def job_counts(self) -> tuple[int, int]:
        row = self.connection.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN notified_at IS NULL THEN 1 ELSE 0 END) AS pending FROM jobs"
        ).fetchone()
        return int(row["total"] or 0), int(row["pending"] or 0)
