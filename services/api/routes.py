"""HTTP endpoints for sessions. Every endpoint is scoped to the calling user."""

import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import PurePath
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from opentelemetry import trace
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from api import db
from api.auth import current_user
from api.schemas import (
    BatchResponse,
    ReviewIn,
    ClipLinkOut,
    ItemResult,
    MediaInput,
    Roles,
    SessionItem,
    SessionOut,
    TranscriptOut,
)
from common.rabbitmq import ANALYSIS_JOBS, MEDIA_JOBS
from common.tracing import extract_context, inject_headers, tracer
from common.youtube import youtube_link

log = logging.getLogger(__name__)
_tracer = tracer(__name__)
router = APIRouter(prefix="/sessions", tags=["sessions"])

MAX_ITEMS = 50
MAX_FILES = 20
MEDIA_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".mp4", ".mov", ".mkv", ".webm", ".avi"}


# ---------------------------------------------------------------- dependencies


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = db.connect(request.app.state.settings.sqlite_path)
    try:
        yield conn
    finally:
        conn.close()


def owned_session(job_id: str, user: str, conn: sqlite3.Connection) -> sqlite3.Row:
    """The session, if it exists and belongs to the caller. Otherwise 404, so other
    users cannot even learn that the id exists."""
    row = db.get_session(conn, job_id, user)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "session not found")
    return row


def session_out(row: sqlite3.Row, has_turns: bool) -> SessionOut:
    roles = None
    if row["client_speaker"] and row["therapist_speaker"]:
        roles = Roles(client=row["client_speaker"], therapist=row["therapist_speaker"])
    return SessionOut(
        job_id=row["job_id"],
        title=row["title"],
        stage=row["stage"],
        status=row["status"],
        error_reason=row["error_reason"],
        youtube_url=row["youtube_url"],
        excerpt_start=row["excerpt_start"],
        excerpt_duration=row["excerpt_duration"],
        input_type=row["input_type"],
        media_kind=row["media_kind"],
        roles=roles,
        transcript_ready=has_turns,
        transcript_from_cache=None if row["transcript_cache_hit"] is None else bool(row["transcript_cache_hit"]),
        analysis_from_cache=None if row["analysis_cache_hit"] is None else bool(row["analysis_cache_hit"]),
        result_ready=bool(row["result_key"]) and row["status"] == "finished",
        analysis_queued_at=row["analysis_queued_at"],
        analysis_started_at=row["analysis_started_at"],
        analysis_wait_seconds=wait_seconds(row["analysis_queued_at"], row["analysis_started_at"]),
        trace_id=trace_id(row["trace_context"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def wait_seconds(queued_at: str | None, started_at: str | None) -> float | None:
    if not queued_at or not started_at:
        return None
    return round((datetime.fromisoformat(started_at) - datetime.fromisoformat(queued_at)).total_seconds(), 3)


def trace_id(trace_context: str | None) -> str | None:
    """The trace id inside a stored W3C traceparent ("00-<trace id>-<span id>-01")."""
    parent = json.loads(trace_context or "{}").get("traceparent", "")
    parts = parent.split("-")
    return parts[1] if len(parts) == 4 else None


def has_turns(conn: sqlite3.Connection, job_id: str) -> bool:
    return conn.execute("SELECT 1 FROM turns WHERE job_id = ? LIMIT 1", (job_id,)).fetchone() is not None


# ---------------------------------------------------------------- submit a batch


async def read_batch(request: Request) -> tuple[list[Any], dict[str, UploadFile]]:
    """Accept multipart/form-data (field `metadata` = JSON, plus file parts) or plain JSON."""
    content_type = request.headers.get("content-type", "")
    files: dict[str, UploadFile] = {}
    if content_type.startswith("multipart/form-data"):
        form = await request.form(max_files=MAX_FILES, max_fields=MAX_FILES + 5)
        raw = form.get("metadata")
        if not isinstance(raw, str):
            raise HTTPException(422, "multipart requests need a text field named 'metadata' with the JSON batch")
        files = {name: value for name, value in form.multi_items() if isinstance(value, UploadFile)}
        try:
            metadata = json.loads(raw)
        except json.JSONDecodeError:
            raise HTTPException(422, "'metadata' is not valid JSON") from None
    elif content_type.startswith("application/json"):
        try:
            metadata = await request.json()
        except json.JSONDecodeError:
            raise HTTPException(422, "body is not valid JSON") from None
    else:
        raise HTTPException(415, "send multipart/form-data (metadata + files) or application/json")

    items = metadata.get("sessions") if isinstance(metadata, dict) else None
    if not isinstance(items, list) or not items:
        raise HTTPException(422, 'metadata must look like {"sessions": [ ... ]} with at least one item')
    if len(items) > MAX_ITEMS:
        raise HTTPException(422, f"at most {MAX_ITEMS} sessions per request")
    return items, files


def validation_details(exc: ValidationError) -> list[str]:
    # Only the location and message: never echo the submitted values (they may be transcript text).
    return [f"{'.'.join(str(p) for p in err['loc']) or 'item'}: {err['msg']}" for err in exc.errors()]


def is_media_file(upload: UploadFile) -> bool:
    content_type = (upload.content_type or "").lower()
    extension = PurePath(upload.filename or "").suffix.lower()
    return content_type.startswith(("audio/", "video/")) or extension in MEDIA_EXTENSIONS


def fmt_time(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def safe_filename(name: str | None) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", PurePath(name or "upload").name)[:100]
    return cleaned.strip("._") or "upload"


class BatchProcessor:
    """Turns validated items into jobs. Runs in a worker thread (S3 and pika are blocking)."""

    def __init__(self, request: Request, user: str, conn: sqlite3.Connection, files: dict[str, UploadFile]):
        self.storage = request.app.state.storage
        self.publisher = request.app.state.publisher
        self.user = user
        self.conn = conn
        self.files = files
        self.uploaded: dict[str, str] = {}  # file field -> S3 key (two excerpts may share one file)

    def process(self, index: int, raw: Any) -> ItemResult:
        title = raw.get("title") if isinstance(raw, dict) and isinstance(raw.get("title"), str) else None
        try:
            item = SessionItem.model_validate(raw)
        except ValidationError as exc:
            return ItemResult(index=index, title=title, accepted=False, error="invalid",
                              message="this item is not valid", details=validation_details(exc))
        job_id = str(uuid.uuid4())
        # The first span of the job's trace. Its context is stored with the job, so later
        # work (role confirmation, workers) joins the same trace.
        with _tracer.start_as_current_span("job.submit", attributes={"job.input_type": item.input.type}) as span:
            if isinstance(item.input, MediaInput):
                result = self.media_item(index, item, job_id)
            else:
                result = self.transcript_item(index, item, job_id)
            span.set_attribute("job.accepted", result.accepted)
            if result.job_id:
                span.set_attribute("job.id", result.job_id)
            if result.error:
                span.set_attribute("job.rejected_reason", result.error)
            return result

    def media_item(self, index: int, item: SessionItem, job_id: str) -> ItemResult:
        field = item.input.file_field
        upload = self.files.get(field)
        if upload is None:
            start, end = fmt_time(item.excerpt_start), fmt_time(item.excerpt_start + item.excerpt_duration)
            if item.input.media_kind == "full_video":
                what = f"the full video; the excerpt {start}-{end} will be cut from it"
            else:
                what = f"the pre-cut clip, already trimmed to the excerpt {start}-{end}"
            return ItemResult(
                index=index, title=item.title, accepted=False, error="needs_attachment",
                message=f"attach {what} (audio or video file) for '{item.title}' "
                        f"as a multipart file part named '{field}'",
            )
        if not is_media_file(upload):
            return ItemResult(index=index, title=item.title, accepted=False, error="invalid",
                              message=f"file part '{field}' is not an audio or video file")
        if upload.size == 0:
            return ItemResult(index=index, title=item.title, accepted=False, error="invalid",
                              message=f"file part '{field}' is empty")

        try:
            media_key = self.uploaded.get(field)
            if media_key is None:
                media_key = f"uploads/{uuid.uuid4()}/{safe_filename(upload.filename)}"
                upload.file.seek(0)
                self.storage.upload_file(media_key, upload.file, upload.content_type)
                self.uploaded[field] = media_key
        except Exception:
            log.exception("upload to S3 failed")
            return self.unavailable(index, item.title, None)

        db.create_session(
            self.conn, job_id=job_id, owner=self.user, title=item.title, stage=db.STAGE_MEDIA,
            session={**self.common(item), "input_type": "media", "trace_context": json.dumps(inject_headers()),
                     "media_kind": item.input.media_kind, "media_key": media_key},
        )
        message = {
            "job_id": job_id,
            "owner": self.user,  # lets later stages cache per user
            "media_key": media_key,
            "media_kind": item.input.media_kind,
            "excerpt_start": item.excerpt_start,
            "excerpt_duration": item.excerpt_duration,
        }
        return self.queue(index, item.title, job_id, db.STAGE_MEDIA, MEDIA_JOBS, message)

    def transcript_item(self, index: int, item: SessionItem, job_id: str) -> ItemResult:
        # Same turn format as the transcription worker's: id, speaker, start, end, text.
        turns = [{"id": db.turn_id(i), **t.model_dump()} for i, t in enumerate(item.input.turns)]
        roles = item.input.roles
        transcript_key = f"transcripts/{job_id}.json"
        try:
            self.storage.put_json(transcript_key, {"job_id": job_id, "turns": turns})
        except Exception:
            log.exception("upload to S3 failed")
            return self.unavailable(index, item.title, None)

        stage = db.STAGE_ANALYSIS if roles else db.STAGE_ROLES
        db.create_session(
            self.conn, job_id=job_id, owner=self.user, title=item.title, stage=stage,
            session={**self.common(item), "input_type": "transcript", "transcript_key": transcript_key,
                     "trace_context": json.dumps(inject_headers()),
                     "client_speaker": roles.client if roles else None,
                     "therapist_speaker": roles.therapist if roles else None},
            turns=turns,
        )
        if not roles:
            # Waits for POST /sessions/{job_id}/roles before analysis.
            log.info("job %s created for %s, waiting for roles", job_id, self.user)
            return ItemResult(index=index, title=item.title, accepted=True, job_id=job_id,
                              stage=stage, status="waiting",
                              message="confirm speaker roles to start the analysis")
        message = {"job_id": job_id, "owner": self.user, "transcript_key": transcript_key,
                   "roles": roles.model_dump(), "queued_at": db.utc_now()}
        return self.queue(index, item.title, job_id, stage, ANALYSIS_JOBS, message)

    def queue(self, index: int, title: str, job_id: str, stage: str, queue: str, message: dict) -> ItemResult:
        try:
            self.publisher.publish(queue, message)
        except Exception:
            log.exception("could not queue job %s", job_id)
            db.set_job_state(self.conn, job_id, stage, "failed", "could not queue the job, please submit it again")
            return self.unavailable(index, title, job_id)
        if queue == ANALYSIS_JOBS:
            db.set_analysis_queued(self.conn, job_id, message["queued_at"])
            trace.get_current_span().set_attribute("analysis.queued_at", message["queued_at"])
        log.info("job %s created for %s, queued on %s", job_id, self.user, queue)
        return ItemResult(index=index, title=title, accepted=True, job_id=job_id, stage=stage, status="waiting")

    @staticmethod
    def common(item: SessionItem) -> dict[str, Any]:
        return {"youtube_url": item.youtube_url, "excerpt_start": item.excerpt_start,
                "excerpt_duration": item.excerpt_duration}

    @staticmethod
    def unavailable(index: int, title: str, job_id: str | None) -> ItemResult:
        return ItemResult(index=index, title=title, accepted=False, job_id=job_id, error="unavailable",
                          message="storage or queue is unavailable, please submit this item again")


@router.post("", status_code=status.HTTP_202_ACCEPTED, response_model=BatchResponse)
async def submit_sessions(
    request: Request, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
) -> BatchResponse:
    """Submit one or more sessions. Each valid item gets a job id right away; items that
    are invalid or need a file attached are reported without stopping the others."""
    items, files = await read_batch(request)
    processor = BatchProcessor(request, user, conn, files)

    def run() -> list[ItemResult]:
        return [processor.process(i, raw) for i, raw in enumerate(items)]

    results = await run_in_threadpool(run)
    accepted = sum(r.accepted for r in results)
    return BatchResponse(accepted=accepted, rejected=len(results) - accepted, items=results)


# ---------------------------------------------------------------- read


@router.get("", response_model=list[SessionOut])
def list_sessions(user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """The caller's own sessions, newest first."""
    return [session_out(row, has_turns(conn, row["job_id"])) for row in db.list_sessions(conn, user)]


@router.get("/{job_id}", response_model=SessionOut)
def get_session(job_id: str, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Current stage and status of one job; error_reason is set when it failed."""
    row = owned_session(job_id, user, conn)
    return session_out(row, has_turns(conn, job_id))


@router.get("/{job_id}/transcript", response_model=TranscriptOut)
def get_transcript(job_id: str, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """The transcript, as soon as it exists (409 before that)."""
    row = owned_session(job_id, user, conn)
    turns = db.get_turns(conn, job_id)
    if not turns:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"transcript is not ready yet (stage {row['stage']}, status {row['status']})")
    out = session_out(row, True)
    return TranscriptOut(
        job_id=job_id,
        roles=out.roles,
        turns=[{**dict(t), "link": youtube_link(row["youtube_url"], row["excerpt_start"], t["start"])}
               for t in turns],
    )


@router.post("/{job_id}/roles", status_code=status.HTTP_202_ACCEPTED, response_model=SessionOut)
def confirm_roles(
    job_id: str, roles: Roles, request: Request,
    user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db),
):
    """Say which transcript speaker is the client and which the therapist; this queues the analysis."""
    row = owned_session(job_id, user, conn)
    turns = db.get_turns(conn, job_id)
    if not turns or not row["transcript_key"]:
        raise HTTPException(status.HTTP_409_CONFLICT, "transcript is not ready yet")
    if row["stage"] != db.STAGE_ROLES:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"roles can only be confirmed while waiting for them (stage is {row['stage']})")
    speakers = {t["speaker"] for t in turns}
    missing = {roles.client, roles.therapist} - speakers
    if missing:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"not speakers in this transcript: {sorted(missing)}; speakers are {sorted(speakers)}")

    # This is a new HTTP request, possibly long after the upload. Its span continues the job's
    # original trace (stored at submit) and links to this request's span, so the analysis that
    # follows shows up in the same trace as the upload, media and transcription.
    original = extract_context(json.loads(row["trace_context"] or "{}"))
    request_span = trace.get_current_span().get_span_context()
    queued_at = db.utc_now()
    with _tracer.start_as_current_span(
        "job.confirm_roles",
        context=original,
        links=[trace.Link(request_span)] if request_span.is_valid else [],
        attributes={"job.id": job_id, "analysis.queued_at": queued_at},
    ):
        # Move to analysis first, so a fast worker's "running" event is not overwritten afterwards.
        db.set_roles(conn, job_id, roles.client, roles.therapist)
        db.set_job_state(conn, job_id, db.STAGE_ANALYSIS, "waiting")
        try:
            request.app.state.publisher.publish(
                ANALYSIS_JOBS,
                {"job_id": job_id, "owner": user, "transcript_key": row["transcript_key"],
                 "roles": roles.model_dump(), "queued_at": queued_at},
            )
        except Exception:
            log.exception("could not queue analysis for job %s", job_id)
            db.set_job_state(conn, job_id, db.STAGE_ROLES, "waiting")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "queue is unavailable, please try again") from None
        db.set_analysis_queued(conn, job_id, queued_at)
    log.info("roles confirmed for job %s, analysis queued", job_id)
    return session_out(db.get_session(conn, job_id, user), True)


def finished_result(request: Request, row: sqlite3.Row) -> dict:
    """The stored analysis result, or 409 with the reason while it is not available."""
    if row["status"] == "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, f"job failed: {row['error_reason'] or 'unknown reason'}")
    if row["status"] != "finished" or not row["result_key"]:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"result is not ready yet (stage {row['stage']}, status {row['status']})")
    return request.app.state.storage.get_json(row["result_key"])


def result_items(result: dict) -> Iterator[dict]:
    """Every item the therapist can mark: each finding (mention) and each follow-up question."""
    for topic in result.get("topics", []):
        yield from topic.get("mentions", [])
    yield from result.get("follow_up_questions", [])


@router.get("/{job_id}/result")
def get_result(job_id: str, request: Request,
               user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """The analysis result once the job has finished (409 before that, with the reason if it failed).
    Each finding and question shows the model's reading next to the therapist's own mark."""
    row = owned_session(job_id, user, conn)
    result = finished_result(request, row)
    reviews = db.get_reviews(conn, job_id)
    marked = {"agree": 0, "disagree": 0}
    for item in result_items(result):
        # Playback links come from the stored transcript times, never from model text:
        # YouTube at excerpt_start + turn start, and the stored clip through /clip-url.
        for quote in item.get("evidence", []):
            quote["link"] = youtube_link(row["youtube_url"], row["excerpt_start"], quote["start"])
        item["therapist_review"] = reviews.get(item.get("id"))
        if item["therapist_review"]:
            marked[item["therapist_review"]["verdict"]] += 1
    has_clip = bool(row["clip_key"] or (row["media_key"] and row["media_kind"] == "clip"))
    return {
        "job_id": job_id,
        "title": row["title"],
        "clip_url": f"/sessions/{job_id}/clip-url" if has_clip else None,
        "review_summary": {"items": sum(1 for _ in result_items(result)), **marked},
        "result": result,
    }


@router.put("/{job_id}/reviews/{item_id}")
def put_review(job_id: str, item_id: str, review: ReviewIn, request: Request,
               user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Mark one finding or follow-up question (its `id` in the result) as agree or disagree,
    with an optional short note. Marking again replaces the earlier mark."""
    row = owned_session(job_id, user, conn)
    result = finished_result(request, row)
    if item_id not in {item.get("id") for item in result_items(result)}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no finding or question with this id in the result")
    note = review.note.strip() if review.note and review.note.strip() else None
    db.upsert_review(conn, job_id, item_id, review.verdict, note)
    log.info("review saved for job %s", job_id)  # never the note
    return {"job_id": job_id, "item_id": item_id, "verdict": review.verdict, "note": note}


@router.delete("/{job_id}/reviews/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_review(job_id: str, item_id: str,
                  user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Remove the therapist's mark from one item."""
    owned_session(job_id, user, conn)
    if not db.delete_review(conn, job_id, item_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this item has no mark")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{job_id}/clip-url", response_model=ClipLinkOut)
def get_clip_url(job_id: str, request: Request, response: Response,
                 user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """A time-limited download link to the stored clip of this session."""
    row = owned_session(job_id, user, conn)
    key = row["clip_key"] or (row["media_key"] if row["media_kind"] == "clip" else None)
    if not key:
        raise HTTPException(status.HTTP_409_CONFLICT, "no clip is stored for this session yet")
    ttl = request.app.state.settings.clip_url_ttl_seconds
    response.headers["Cache-Control"] = "no-store"  # the link is private
    return ClipLinkOut(url=request.app.state.storage.presigned_get_url(key, ttl), expires_in_seconds=ttl)


# ---------------------------------------------------------------- topic search

topics_router = APIRouter(prefix="/topics", tags=["topics"])


@topics_router.get("")
def search_topics(q: str, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Examples of a topic across the caller's own analysed sessions, with the session
    title, the client's feeling, the quote, times and a playback link in each match."""
    q = q.strip()
    if not 1 <= len(q) <= 100:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "q must be 1 to 100 characters")
    matches = []
    for row in db.search_findings(conn, user, q):
        turn_ids = json.loads(row["turn_ids"])
        texts = {t["id"]: t for t in db.get_turns(conn, row["job_id"])}
        evidence = [
            {"turn_id": i, "start": texts[i]["start"], "end": texts[i]["end"], "quote": texts[i]["text"],
             "link": youtube_link(row["youtube_url"], row["excerpt_start"], texts[i]["start"])}
            for i in turn_ids if i in texts
        ]
        matches.append({
            "job_id": row["job_id"],
            "session_title": row["title"],
            "topic": row["topic"],
            "feeling": row["feeling"],
            "feeling_note": "the feeling could not be told from this part of the excerpt"
            if row["feeling"] == "unclear" else None,
            "start": row["start"],
            "end": row["end"],
            "evidence": evidence,
        })
    return {"query": q, "count": len(matches), "matches": matches}
