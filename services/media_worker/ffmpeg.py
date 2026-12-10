"""FFmpeg / ffprobe calls used by the media worker."""

import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30 * 60


class MediaError(Exception):
    """A problem with the user's media. The message is shown to the user as the failure reason."""


@dataclass
class MediaInfo:
    duration: float
    has_video: bool
    has_audio: bool


def _run(args: list[str], what: str) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{what} took longer than {TIMEOUT_SECONDS // 60} minutes") from None
    if result.returncode != 0:
        lines = [line for line in result.stderr.strip().splitlines() if line.strip()]
        last = lines[-1] if lines else f"exit code {result.returncode}"
        log.warning("%s failed: %s", what, last)
        # The last line explains the problem; temp paths in it mean nothing to the user.
        raise MediaError(f"{what} failed: {last.replace(str(Path(args[-1]).parent), '')[:200]}")
    return result


def probe(path: Path) -> MediaInfo:
    """Read duration and stream types. Fails for files that are not audio or video."""
    try:
        result = _run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
             "-of", "json", str(path)],
            "reading the media file",
        )
        data = json.loads(result.stdout)
        types = {s.get("codec_type") for s in data.get("streams", [])}
        duration = float(data["format"]["duration"])
    except (MediaError, KeyError, ValueError, TypeError):
        raise MediaError("the uploaded file could not be read as audio or video") from None
    return MediaInfo(duration=duration, has_video="video" in types, has_audio="audio" in types)


def cut_excerpt(src: Path, dst: Path, start: float, duration: float, has_video: bool) -> None:
    """Cut [start, start + duration) from src. Re-encodes, so the cut is exact
    (copying streams could only cut at keyframes) and the clip plays in a browser."""
    video = ["-map", "0:v:0", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"] if has_video else ["-vn"]
    _run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{duration:.3f}",
         *video, "-map", "0:a:0", "-c:a", "aac", "-movflags", "+faststart", str(dst)],
        "cutting the excerpt",
    )


def extract_audio(src: Path, dst: Path) -> None:
    """The clip's audio track, mono FLAC (lossless and accepted by speech-to-text services)."""
    _run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-c:a", "flac", str(dst)],
         "extracting the audio")
