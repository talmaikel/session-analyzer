"""Media worker: consumes media_jobs.

For each job it prepares the excerpt with FFmpeg:
- full_video: cut excerpt_start .. excerpt_start + excerpt_duration from the uploaded video
- clip: use the uploaded pre-cut clip as supplied
then extracts the clip's audio, stores both in SeaweedFS (S3), reports the keys on
job_events and hands the job to transcription_jobs with the audio key.
"""

import hashlib
import logging
import tempfile
from pathlib import Path, PurePath
from typing import Any

from media_worker.ffmpeg import MediaError, cut_excerpt, extract_audio, probe
from common.config import load_settings
from common.rabbitmq import MEDIA_JOBS, TRANSCRIPTION_JOBS, Outbox
from common.storage import get_s3_client
from common.worker import run_worker
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

log = logging.getLogger("media_worker")

STAGE = "media"
# A full video may end a little before start + duration (rounding of the user's times).
END_TOLERANCE_SECONDS = 1.0

settings = load_settings()
s3 = get_s3_client(settings)


def fmt(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_job(message: dict[str, Any]) -> tuple[str, str, float, float]:
    try:
        media_key = str(message["media_key"])
        media_kind = message["media_kind"]
        start = float(message["excerpt_start"])
        duration = float(message["excerpt_duration"])
    except (KeyError, TypeError, ValueError):
        raise MediaError("the job message is missing media_key, media_kind or excerpt times") from None
    if media_kind not in ("full_video", "clip") or start < 0 or duration <= 0:
        raise MediaError("the job message has an invalid media_kind or excerpt times")
    return media_key, media_kind, start, duration


def prepare(job_id: str, message: dict[str, Any], workdir: Path) -> dict[str, str]:
    """Do the work; returns the S3 keys of the stored clip and audio."""
    media_key, media_kind, start, duration = read_job(message)
    src = workdir / f"source{PurePath(media_key).suffix.lower()}"
    s3.download_file(settings.s3_bucket, media_key, str(src))

    source_sha256 = sha256_file(src)
    info = probe(src)
    if not info.has_audio:
        raise MediaError("the uploaded file has no audio track")

    if media_kind == "full_video":
        if start >= info.duration:
            raise MediaError(f"the excerpt starts at {fmt(start)} but the uploaded video is only "
                             f"{fmt(info.duration)} long")
        if start + duration > info.duration + END_TOLERANCE_SECONDS:
            raise MediaError(f"the excerpt ends at {fmt(start + duration)} but the uploaded video is only "
                             f"{fmt(info.duration)} long")
        clip = workdir / ("clip.mp4" if info.has_video else "clip.m4a")
        cut_excerpt(src, clip, start, duration, info.has_video)
        clip_key = f"clips/{job_id}{clip.suffix}"
        s3.upload_file(str(clip), settings.s3_bucket, clip_key,
                       ExtraArgs={"ContentType": "video/mp4" if info.has_video else "audio/mp4"})
    else:
        clip = src  # the pre-cut clip is used as supplied and is already stored
        clip_key = media_key

    audio = workdir / "audio.flac"
    extract_audio(clip, audio)
    audio_key = f"audio/{job_id}.flac"
    s3.upload_file(str(audio), settings.s3_bucket, audio_key, ExtraArgs={"ContentType": "audio/flac"})
    return {"clip_key": clip_key, "audio_key": audio_key, "source_sha256": source_sha256}


def handle(outbox: Outbox, message: dict[str, Any]) -> None:
    job_id = message["job_id"]
    log.info("job %s: preparing media", job_id)
    span = trace.get_current_span()
    span.set_attributes({"job.stage": STAGE, "media.kind": str(message.get("media_kind")),
                         "media.excerpt_duration_s": float(message.get("excerpt_duration") or 0)})
    outbox.event(job_id, STAGE, "running")
    try:
        with tempfile.TemporaryDirectory(prefix="media-") as tmp:
            keys = prepare(job_id, message, Path(tmp))
    except MediaError as exc:
        log.info("job %s: failed: %s", job_id, exc)
        trace.get_current_span().set_status(Status(StatusCode.ERROR, str(exc)))
        outbox.event(job_id, STAGE, "failed", str(exc))
        return
    except Exception:
        log.exception("job %s: unexpected error", job_id)
        trace.get_current_span().set_status(Status(StatusCode.ERROR, "internal error"))
        outbox.event(job_id, STAGE, "failed", "internal error while preparing the media; please submit it again")
        return

    # Report first, then hand off, so the api never sees transcription events before this one.
    outbox.event(job_id, "transcription", "waiting", clip_key=keys["clip_key"], audio_key=keys["audio_key"])
    outbox.publish(TRANSCRIPTION_JOBS, {
        "job_id": job_id,
        "audio_key": keys["audio_key"],
        # What identifies "the same excerpt": lets transcription reuse an earlier transcript.
        "owner": message.get("owner"),
        "source_sha256": keys["source_sha256"],
        "media_kind": message.get("media_kind"),
        "excerpt_start": message.get("excerpt_start"),
        "excerpt_duration": message.get("excerpt_duration"),
    })
    log.info("job %s: media ready, queued for transcription", job_id)


if __name__ == "__main__":
    run_worker("media_worker", MEDIA_JOBS, handle)
