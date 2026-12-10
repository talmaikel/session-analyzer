"""SQLite storage for jobs, session metadata and transcript turns."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Stages a job goes through. "roles" means: waiting for the owner to confirm
# which speaker is the client and which is the therapist.
STAGE_MEDIA = "media"
STAGE_TRANSCRIPTION = "transcription"
STAGE_ROLES = "roles"
STAGE_ANALYSIS = "analysis"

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

-- One row per job: what the user submitted and where its files are in S3.
CREATE TABLE IF NOT EXISTS sessions (
    job_id            TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
    youtube_url       TEXT NOT NULL,
    excerpt_start     REAL NOT NULL,
    excerpt_duration  REAL NOT NULL,
    input_type        TEXT NOT NULL CHECK (input_type IN ('media', 'transcript')),
    media_kind        TEXT CHECK (media_kind IN ('full_video', 'clip')),
    media_key         TEXT,
    clip_key          TEXT,
    audio_key         TEXT,
    transcript_key    TEXT,
    result_key        TEXT,
    transcript_cache_hit INTEGER,
    analysis_cache_hit INTEGER,
    trace_context     TEXT,   -- W3C trace context of the job's first span (JSON headers)
    analysis_queued_at  TEXT,
    analysis_started_at TEXT,
    client_speaker    TEXT,
    therapist_speaker TEXT
);

-- Transcript turns; times are seconds from the start of the excerpt.
CREATE TABLE IF NOT EXISTS turns (
    job_id   TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    idx      INTEGER NOT NULL,
    turn_id  TEXT,
    speaker  TEXT NOT NULL,
    start    REAL NOT NULL,
    end      REAL NOT NULL,
    text     TEXT NOT NULL,
    PRIMARY KEY (job_id, idx)
);

-- Findings of the analysis, one row per mention, for searching topics across sessions.
CREATE TABLE IF NOT EXISTS findings (
    job_id    TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    topic     TEXT NOT NULL,
    feeling   TEXT NOT NULL,
    turn_ids  TEXT NOT NULL,   -- JSON list of the client turn ids that support it
    start     REAL NOT NULL,
    end       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_job ON findings(job_id);

-- The therapist's own marks on analysis items (findings and follow-up questions).
-- item_id is derived from the item's content, so marks stay attached when the same
-- analysis is reused from cache or run again.
CREATE TABLE IF NOT EXISTS reviews (
    job_id     TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    item_id    TEXT NOT NULL,
    verdict    TEXT NOT NULL CHECK (verdict IN ('agree', 'disagree')),
    note       TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (job_id, item_id)
);

CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(owner, created_at);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(path: str) -> sqlite3.Connection:
    """Open a new connection. Each thread (and each request) uses its own connection."""
    # check_same_thread=False: FastAPI may open the connection in one thread and use it in
    # another; each connection is still used by one request at a time, never concurrently.
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # lets readers and the event writer work together
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        with conn:
            conn.executescript(SCHEMA)
            # Columns added after the first release: add them to existing databases.
            for table, column, kind in (
                ("sessions", "audio_key", "TEXT"),
                ("sessions", "transcript_cache_hit", "INTEGER"),
                ("sessions", "analysis_cache_hit", "INTEGER"),
                ("sessions", "trace_context", "TEXT"),
                ("sessions", "analysis_queued_at", "TEXT"),
                ("sessions", "analysis_started_at", "TEXT"),
                ("turns", "turn_id", "TEXT"),
            ):
                existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    finally:
        conn.close()


def check(path: str) -> None:
    conn = sqlite3.connect(path, timeout=3)
    try:
        conn.execute("SELECT 1 FROM jobs LIMIT 1")
    finally:
        conn.close()


# ---------------------------------------------------------------- writes


def create_session(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    owner: str,
    title: str,
    stage: str,
    session: dict[str, Any],
    turns: list[dict[str, Any]] | None = None,
) -> None:
    """Insert the job, its session metadata and (for transcript input) its turns, atomically."""
    now = utc_now()
    with conn:
        conn.execute(
            "INSERT INTO jobs (job_id, owner, title, stage, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'waiting', ?, ?)",
            (job_id, owner, title, stage, now, now),
        )
        conn.execute(
            "INSERT INTO sessions (job_id, youtube_url, excerpt_start, excerpt_duration, input_type,"
            " media_kind, media_key, transcript_key, client_speaker, therapist_speaker, trace_context)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                session["youtube_url"],
                session["excerpt_start"],
                session["excerpt_duration"],
                session["input_type"],
                session.get("media_kind"),
                session.get("media_key"),
                session.get("transcript_key"),
                session.get("client_speaker"),
                session.get("therapist_speaker"),
                session.get("trace_context"),
            ),
        )
        if turns:
            _insert_turns(conn, job_id, turns)


def turn_id(index: int) -> str:
    """Stable id of a turn inside its session: t1, t2, ..."""
    return f"t{index + 1}"


def _insert_turns(conn: sqlite3.Connection, job_id: str, turns: list[dict[str, Any]]) -> None:
    conn.execute("DELETE FROM turns WHERE job_id = ?", (job_id,))
    conn.executemany(
        "INSERT INTO turns (job_id, idx, turn_id, speaker, start, end, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(job_id, i, t.get("id") or turn_id(i), t["speaker"], t["start"], t["end"], t["text"])
         for i, t in enumerate(turns)],
    )


def set_job_state(
    conn: sqlite3.Connection, job_id: str, stage: str, status: str, error_reason: str | None = None
) -> None:
    with conn:
        conn.execute(
            "UPDATE jobs SET stage = ?, status = ?, error_reason = ?, updated_at = ? WHERE job_id = ?",
            (stage, status, error_reason, utc_now(), job_id),
        )


def set_analysis_queued(conn: sqlite3.Connection, job_id: str, queued_at: str) -> None:
    with conn:
        conn.execute("UPDATE sessions SET analysis_queued_at = ?, analysis_started_at = NULL WHERE job_id = ?",
                     (queued_at, job_id))


def set_roles(conn: sqlite3.Connection, job_id: str, client: str, therapist: str) -> None:
    with conn:
        conn.execute(
            "UPDATE sessions SET client_speaker = ?, therapist_speaker = ? WHERE job_id = ?",
            (client, therapist, job_id),
        )


def apply_event(
    conn: sqlite3.Connection,
    event: dict,
    turns: list[dict[str, Any]] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> bool:
    """Apply a job_events message. Returns False if the job is unknown.

    Optional event fields record where a worker stored its output in S3:
    clip_key and audio_key (media worker), transcript_key (transcription worker; its turns are
    passed in `turns`), result_key (analysis worker).
    """
    job_id = event["job_id"]
    with conn:
        cur = conn.execute(
            "UPDATE jobs SET stage = COALESCE(?, stage), status = ?, error_reason = ?, updated_at = ?"
            " WHERE job_id = ?",
            (event.get("stage"), event["status"], event.get("error_reason"), utc_now(), job_id),
        )
        if cur.rowcount == 0:
            return False
        for column in ("clip_key", "audio_key", "transcript_key", "result_key"):
            if event.get(column):
                conn.execute(f"UPDATE sessions SET {column} = ? WHERE job_id = ?", (event[column], job_id))
        if event.get("stage") == STAGE_ANALYSIS and event["status"] == "running":
            # When the worker actually started (its "running" report), next to when it was queued.
            conn.execute("UPDATE sessions SET analysis_started_at = ? WHERE job_id = ?",
                         (event.get("started_at") or event.get("timestamp") or utc_now(), job_id))
        for flag in ("transcript_cache_hit", "analysis_cache_hit"):
            if isinstance(event.get(flag), bool):
                conn.execute(f"UPDATE sessions SET {flag} = ? WHERE job_id = ?", (int(event[flag]), job_id))
        if findings is not None:
            conn.execute("DELETE FROM findings WHERE job_id = ?", (job_id,))
            conn.executemany(
                "INSERT INTO findings (job_id, topic, feeling, turn_ids, start, end) VALUES (?, ?, ?, ?, ?, ?)",
                [(job_id, f["topic"], f["feeling"], json.dumps(f["turn_ids"]), f["start"], f["end"])
                 for f in findings],
            )
        if turns is not None:
            _insert_turns(conn, job_id, turns)
            # A finished transcript needs the owner to confirm speaker roles before analysis.
            conn.execute(
                "UPDATE jobs SET stage = ?, status = 'waiting', error_reason = NULL WHERE job_id = ?",
                (STAGE_ROLES, job_id),
            )
    return True


# ---------------------------------------------------------------- reads


SESSION_COLUMNS = """
    j.job_id, j.owner, j.title, j.stage, j.status, j.error_reason, j.created_at, j.updated_at,
    s.youtube_url, s.excerpt_start, s.excerpt_duration, s.input_type, s.media_kind,
    s.media_key, s.clip_key, s.audio_key, s.transcript_key, s.result_key, s.transcript_cache_hit, s.analysis_cache_hit,
    s.trace_context, s.analysis_queued_at, s.analysis_started_at, s.client_speaker, s.therapist_speaker
"""


def get_session(conn: sqlite3.Connection, job_id: str, owner: str) -> sqlite3.Row | None:
    """Return the session only if it belongs to `owner`, so callers cannot skip the check."""
    return conn.execute(
        f"SELECT {SESSION_COLUMNS} FROM jobs j JOIN sessions s USING (job_id)"
        " WHERE j.job_id = ? AND j.owner = ?",
        (job_id, owner),
    ).fetchone()


def list_sessions(conn: sqlite3.Connection, owner: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT {SESSION_COLUMNS} FROM jobs j JOIN sessions s USING (job_id)"
        " WHERE j.owner = ? ORDER BY j.created_at DESC",
        (owner,),
    ).fetchall()


def get_turns(conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT COALESCE(turn_id, 't' || (idx + 1)) AS id, speaker, start, end, text"
        " FROM turns WHERE job_id = ? ORDER BY idx",
        (job_id,),
    ).fetchall()


def search_findings(conn: sqlite3.Connection, owner: str, query: str, limit: int = 100) -> list[sqlite3.Row]:
    """Findings whose topic contains `query`, in the caller's own sessions only."""
    pattern = "%" + query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return conn.execute(
        "SELECT f.job_id, j.title, s.youtube_url, s.excerpt_start, f.topic, f.feeling, f.turn_ids, f.start, f.end"
        " FROM findings f JOIN jobs j USING (job_id) JOIN sessions s USING (job_id)"
        " WHERE j.owner = ? AND f.topic LIKE ? ESCAPE '\\'"
        " ORDER BY j.created_at DESC, f.start LIMIT ?",
        (owner, pattern, limit),
    ).fetchall()


def upsert_review(conn: sqlite3.Connection, job_id: str, item_id: str, verdict: str, note: str | None) -> None:
    with conn:
        conn.execute(
            "INSERT INTO reviews (job_id, item_id, verdict, note, updated_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (job_id, item_id) DO UPDATE SET verdict = excluded.verdict,"
            " note = excluded.note, updated_at = excluded.updated_at",
            (job_id, item_id, verdict, note, utc_now()),
        )


def delete_review(conn: sqlite3.Connection, job_id: str, item_id: str) -> bool:
    with conn:
        return conn.execute("DELETE FROM reviews WHERE job_id = ? AND item_id = ?", (job_id, item_id)).rowcount > 0


def get_reviews(conn: sqlite3.Connection, job_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute("SELECT item_id, verdict, note, updated_at FROM reviews WHERE job_id = ?", (job_id,))
    return {r["item_id"]: {"verdict": r["verdict"], "note": r["note"], "updated_at": r["updated_at"]} for r in rows}
