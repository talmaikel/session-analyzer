"""SQLite storage for job state."""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id       TEXT PRIMARY KEY,
    owner        TEXT NOT NULL,
    title        TEXT NOT NULL,
    stage        TEXT,
    status       TEXT NOT NULL DEFAULT 'waiting'
                 CHECK (status IN ('waiting', 'running', 'finished', 'failed')),
    error_reason TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(path: str) -> sqlite3.Connection:
    """Open a new connection. Each thread uses its own connection."""
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")  # lets readers and the event writer work together
    return conn


def init_db(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.executescript(SCHEMA)
    # `with` commits but does not close
    conn.close()


def apply_event(conn: sqlite3.Connection, event: dict) -> bool:
    """Apply a job_events message to the jobs table. Returns False if the job is unknown."""
    with conn:
        cur = conn.execute(
            """
            UPDATE jobs
               SET stage = COALESCE(?, stage),
                   status = ?,
                   error_reason = ?,
                   updated_at = ?
             WHERE job_id = ?
            """,
            (event.get("stage"), event["status"], event.get("error_reason"), utc_now(), event["job_id"]),
        )
    return cur.rowcount > 0


def check(path: str) -> None:
    conn = sqlite3.connect(path, timeout=3)
    try:
        conn.execute("SELECT 1 FROM jobs LIMIT 1")
    finally:
        conn.close()
