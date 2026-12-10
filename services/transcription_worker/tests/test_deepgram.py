"""Deepgram response -> turns, and retries, with a fictional fixture (no network)."""

import httpx
import pytest

from transcription_worker import deepgram
from transcription_worker.deepgram import TranscriptionError, to_turns, transcribe

# Shape of a Deepgram pre-recorded response with utterances=true and diarize=true.
FIXTURE = {
    "metadata": {"duration": 20.0},
    "results": {
        "utterances": [
            {"start": 0.4, "end": 3.1, "speaker": 0, "transcript": "How did the week go?"},
            {"start": 3.6, "end": 6.0, "speaker": 1, "transcript": "Busy. The hiring event is close."},
            {"start": 6.2, "end": 9.8, "speaker": 1, "transcript": "I keep worrying I will pick the wrong person."},
            {"start": 10.1, "end": 10.3, "speaker": 0, "transcript": "  "},
            {"start": 10.5, "end": 13.0, "speaker": 0, "transcript": "What makes it feel so risky?"},
        ]
    },
}


def test_utterances_become_turns_with_ids_labels_and_times():
    turns = to_turns(FIXTURE)
    assert [t["id"] for t in turns] == ["t1", "t2", "t3"]
    assert [t["speaker"] for t in turns] == ["SPEAKER_0", "SPEAKER_1", "SPEAKER_0"]
    # Consecutive utterances of the same speaker are merged into one turn.
    assert turns[1] == {
        "id": "t2", "speaker": "SPEAKER_1", "start": 3.6, "end": 9.8,
        "text": "Busy. The hiring event is close. I keep worrying I will pick the wrong person.",
    }
    # Empty utterances are dropped; times are seconds from the start of the excerpt audio.
    assert (turns[2]["start"], turns[2]["end"]) == (10.5, 13.0)


def test_no_speech_and_missing_diarization_are_reported():
    with pytest.raises(TranscriptionError, match="no speech"):
        to_turns({"results": {"utterances": []}})
    with pytest.raises(TranscriptionError, match="no utterances"):
        to_turns({"results": {"channels": []}})


def client_with(*responses: httpx.Response) -> tuple[httpx.Client, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    replies = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return next(replies)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_transient_errors_are_retried(monkeypatch):
    monkeypatch.setattr(deepgram.time, "sleep", lambda _s: None)
    client, seen = client_with(httpx.Response(503), httpx.Response(429), httpx.Response(200, json=FIXTURE))
    params = deepgram.request_params("nova-3", "en")
    assert transcribe(b"audio", "audio/flac", "fake-key", params, client) == FIXTURE
    assert len(seen) == 3
    assert seen[0].url.params["diarize"] == "true"
    assert seen[0].headers["authorization"] == "Token fake-key"


def test_permanent_errors_fail_with_a_reason_without_the_key():
    client, seen = client_with(httpx.Response(400, json={"err_msg": "corrupt or unsupported data"}))
    with pytest.raises(TranscriptionError) as err:
        transcribe(b"audio", "audio/flac", "secret-key-123", {}, client)
    assert "corrupt or unsupported data" in str(err.value) and "secret-key-123" not in str(err.value)
    assert len(seen) == 1

    client, _ = client_with(httpx.Response(401))
    with pytest.raises(TranscriptionError, match="rejected the API key"):
        transcribe(b"audio", "audio/flac", "bad", {}, client)
