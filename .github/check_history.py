"""Check the cloud cache without creating a replacement for a missing database."""
import json
import os
from pathlib import Path
import sqlite3


path = Path(os.environ["STATE_PATH"]).resolve()
with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise SystemExit("Notification history failed the SQLite integrity check.")
    if db.execute("SELECT value FROM meta WHERE key='initialized'").fetchone() != ("true",):
        raise SystemExit("Refusing to use uninitialized notification history.")
    total, pending = db.execute("SELECT COUNT(*), COUNT(*) - COUNT(notified_at) FROM jobs").fetchone()
    print(f"Verified history with {total} tracked roles and {pending} pending.")
    if os.environ.get("SCAN_OUTCOME") and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(f"**Notification history** · {total} tracked · {pending} pending", file=summary)
            if os.environ["SCAN_OUTCOME"] != "success":
                print("Scan failed. Check the run log for delivery failures or an interrupted scan.", file=summary)
            else:
                sources = json.loads(Path(os.environ["SOURCES_PATH"]).read_text())["sources"]
                active = {s["id"]: s["name"] for s in sources if s.get("enabled", True)}
                healthy = {row[0] for row in db.execute(
                    "SELECT source_id FROM source_health WHERE consecutive_failures = 0"
                )}
                missing = sorted(name for key, name in active.items() if key not in healthy)
                print(f"\n**Coverage** · {len(active) - len(missing)} of {len(active)} sources OK", file=summary)
                if missing:
                    note = "Incomplete coverage for " + ", ".join(missing)
                    print(f"::warning::{note}")
                    print(note, file=summary)
