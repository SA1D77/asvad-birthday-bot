"""Docker HEALTHCHECK: healthy when the scheduler heartbeat is fresh and the DB opens.

Exit code 0 = healthy, 1 = unhealthy. Prints no secrets.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

MAX_AGE_SECONDS = 180


def check(heartbeat: Path, db_path: Path, now: datetime | None = None) -> tuple[bool, str]:
    now = now or datetime.now(UTC)
    try:
        stamp = datetime.fromisoformat(heartbeat.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False, "no heartbeat"
    age = (now - stamp).total_seconds()
    if age > MAX_AGE_SECONDS:
        return False, f"heartbeat stale ({int(age)}s)"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            conn.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False, "database unavailable"
    return True, "ok"


def main() -> None:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    heartbeat = Path(os.environ.get("HEARTBEAT_PATH", str(data_dir / "heartbeat")))
    db_path = Path(os.environ.get("DB_PATH", str(data_dir / "birthday.sqlite3")))
    ok, reason = check(heartbeat, db_path)
    print(reason)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
