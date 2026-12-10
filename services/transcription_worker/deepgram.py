"""Deepgram pre-recorded transcription with speaker diarization.

Docs: https://developers.deepgram.com/reference/speech-to-text-api/listen
"""

import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

URL = "https://api.deepgram.com/v1/listen"
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4


class TranscriptionError(Exception):
    """Shown to the user as the failure reason, so it never contains the key or transcript text."""


def request_params(model: str, language: str) -> dict[str, str]:
    """The settings sent to Deepgram. They are part of the cache key: other settings, other transcript."""
    return {
        "model": model,
        "language": language,
        "diarize": "true",       # speaker labels
        "utterances": "true",    # results split into utterances with a speaker each
        "punctuate": "true",
        "smart_format": "true",
    }


def to_turns(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn Deepgram utterances into speaker turns.

    Consecutive utterances by the same speaker are merged into one turn (Deepgram
    splits on short pauses). Times stay in seconds from the start of the audio,
    which is the start of the excerpt. Turn ids are t1, t2, ... in order.
    """
    try:
        utterances = response["results"]["utterances"]
    except (KeyError, TypeError):
        raise TranscriptionError("Deepgram returned no utterances (diarization result missing)") from None

    turns: list[dict[str, Any]] = []
    for u in sorted(utterances, key=lambda u: u["start"]):
        text = (u.get("transcript") or "").strip()
        if not text:
            continue
        speaker = f"SPEAKER_{u.get('speaker', 0)}"
        start, end = round(float(u["start"]), 2), round(float(u["end"]), 2)
        if turns and turns[-1]["speaker"] == speaker:
            turns[-1]["text"] += " " + text
            turns[-1]["end"] = max(turns[-1]["end"], end)
        else:
            turns.append({"speaker": speaker, "start": start, "end": max(end, start + 0.01), "text": text})
    if not turns:
        raise TranscriptionError("no speech was found in the audio")
    return [{"id": f"t{i + 1}", **t} for i, t in enumerate(turns)]


def _error_reason(response: httpx.Response) -> str:
    try:
        body = response.json()
        detail = body.get("err_msg") or body.get("reason") or body.get("message") or ""
    except ValueError:
        detail = ""
    return f"HTTP {response.status_code}" + (f": {str(detail)[:200]}" if detail else "")


def transcribe(audio: bytes, content_type: str, api_key: str, params: dict[str, str],
               client: httpx.Client | None = None) -> dict[str, Any]:
    """Send the audio to Deepgram; retry timeouts, rate limits and server errors with backoff."""
    if not api_key:
        raise TranscriptionError("DEEPGRAM_API_KEY is not set")
    client = client or httpx.Client(timeout=httpx.Timeout(600, connect=10))
    headers = {"Authorization": f"Token {api_key}", "Content-Type": content_type}
    delay = 2.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.post(URL, params=params, headers=headers, content=audio)
        except httpx.TransportError as exc:
            reason = f"network error ({type(exc).__name__})"
        else:
            if response.status_code == 200:
                return response.json()
            if response.status_code in (401, 403):
                raise TranscriptionError("Deepgram rejected the API key (check DEEPGRAM_API_KEY)")
            if response.status_code not in RETRY_STATUS:
                raise TranscriptionError(f"Deepgram could not transcribe the audio ({_error_reason(response)})")
            reason = _error_reason(response)
            retry_after = response.headers.get("retry-after", "")
            if retry_after.isdigit():
                delay = max(delay, float(retry_after))
        if attempt == MAX_ATTEMPTS:
            raise TranscriptionError(f"Deepgram is unavailable after {attempt} attempts ({reason})")
        log.warning("Deepgram attempt %d failed (%s); retrying in %.0fs", attempt, reason, delay)
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise AssertionError("unreachable")
