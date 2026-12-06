"""Read local bot runtime state without credentials or network requests."""

import json
import sqlite3
from pathlib import Path

from jobbot.cli import process_lock


def main():
    root = Path(__file__).resolve().parents[1]
    database = root / "data/jobbot.sqlite3"
    status = {"database_exists": database.exists(), "workspace_locked": False}
    try:
        with process_lock(database.with_suffix(".lock")):
            pass
    except ValueError:
        status["workspace_locked"] = True
    if database.exists():
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            row = connection.execute("SELECT value FROM settings WHERE key='telegram_offset'").fetchone()
            status["telegram_updates_processed"] = bool(row and int(row[0]) > 0)
            status["jobs_tracked"] = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    print(json.dumps(status))


if __name__ == "__main__":
    main()
