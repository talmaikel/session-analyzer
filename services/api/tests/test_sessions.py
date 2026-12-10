import json

from api.tests.conftest import USER1, USER2, audio_file

YOUTUBE = "https://www.youtube.com/watch?v=abc123"

TURNS = [
    {"speaker": "A", "start": 0.0, "end": 4.5, "text": "How was your week?"},
    {"speaker": "B", "start": 4.5, "end": 9.0, "text": "Better than last week."},
]


def media_item(title: str, field: str, start: float = 0) -> dict:
    return {
        "title": title, "youtube_url": YOUTUBE, "excerpt_start": start, "excerpt_duration": 60,
        "input": {"type": "media", "media_kind": "full_video", "file_field": field},
    }


def transcript_item(title: str, roles: dict | None) -> dict:
    data = {"type": "transcript", "turns": TURNS}
    if roles:
        data["roles"] = roles
    return {"title": title, "youtube_url": YOUTUBE, "excerpt_start": 120, "excerpt_duration": 30, "input": data}


def submit(client, headers, items, files=None):
    """Multipart (metadata + files) when there are files, plain JSON otherwise."""
    if files is None:
        return client.post("/sessions", headers=headers, json={"sessions": items})
    return client.post("/sessions", headers=headers,
                       data={"metadata": json.dumps({"sessions": items})}, files=files)


def test_batch_with_missing_attachment_processes_the_other_items(client, fakes):
    storage, publisher = fakes
    items = [
        media_item("Excerpt 1", "file1", start=0),
        media_item("Excerpt 2 (file not attached)", "file2", start=300),
        transcript_item("Transcript with roles", {"client": "B", "therapist": "A"}),
        media_item("Excerpt 3, same video as 1", "file1", start=600),
    ]
    response = submit(client, USER1, items, files={"file1": audio_file()})

    assert response.status_code == 202
    body = response.json()
    assert (body["accepted"], body["rejected"]) == (3, 1)
    first, missing, transcript, same_video = body["items"]

    # The item without its file is identified and the user is told what to attach.
    assert missing["accepted"] is False
    assert missing["error"] == "needs_attachment"
    assert missing["index"] == 1
    assert "file2" in missing["message"] and "full video" in missing["message"]
    assert "00:05:00-00:06:00" in missing["message"]  # tells the user which excerpt will be cut
    assert missing["job_id"] is None

    # The other items got job ids immediately.
    for item in (first, transcript, same_video):
        assert item["accepted"] is True and item["job_id"] and item["status"] == "waiting"
    assert first["stage"] == "media" and transcript["stage"] == "analysis"

    # Messages carry job_id and S3 keys, never the file itself.
    queued = {(q, m["job_id"]) for q, m in publisher.messages}
    assert queued == {("media_jobs", first["job_id"]), ("media_jobs", same_video["job_id"]),
                      ("analysis_jobs", transcript["job_id"])}
    media_messages = [m for q, m in publisher.messages if q == "media_jobs"]
    assert all(m["media_key"] in storage.objects for m in media_messages)
    # Two excerpts of the same video are separate jobs that share one uploaded file.
    assert media_messages[0]["media_key"] == media_messages[1]["media_key"]
    assert {m["excerpt_start"] for m in media_messages} == {0, 600}

    # The missing item did not create a job.
    assert len(client.get("/sessions", headers=USER1).json()) == 3


def test_invalid_item_does_not_block_the_batch(client):
    bad = media_item("Not YouTube", "file1") | {"youtube_url": "https://example.com/video"}
    response = submit(client, USER1, [bad, transcript_item("Good", None)], files={"file1": audio_file()})
    first, second = response.json()["items"]
    assert first["error"] == "invalid" and any("youtube_url" in d for d in first["details"])
    assert second["accepted"] is True and second["stage"] == "roles"


def test_other_user_cannot_see_or_use_a_session(client, fakes):
    storage, _ = fakes
    clip = media_item("Private clip", "f") | {"input": {"type": "media", "media_kind": "clip", "file_field": "f"}}
    job_id = submit(client, USER1, [clip], files={"f": audio_file("clip.mp4")}).json()["items"][0]["job_id"]
    transcript_job = submit(client, USER1, [transcript_item("Private transcript", None)]).json()["items"][0]["job_id"]

    # The owner can read it and get a time-limited link to the stored clip.
    assert client.get(f"/sessions/{job_id}", headers=USER1).status_code == 200
    link = client.get(f"/sessions/{job_id}/clip-url", headers=USER1)
    assert link.status_code == 200 and link.json()["expires_in_seconds"] > 0
    assert link.headers["cache-control"] == "no-store"

    # Another user gets 404 for everything, as if the session did not exist.
    for path in (f"/sessions/{job_id}", f"/sessions/{job_id}/clip-url", f"/sessions/{job_id}/result",
                 f"/sessions/{transcript_job}/transcript"):
        response = client.get(path, headers=USER2)
        assert response.status_code == 404, path
        assert "Better than last week" not in response.text
    denied = client.post(f"/sessions/{transcript_job}/roles", headers=USER2, json={"client": "B", "therapist": "A"})
    assert denied.status_code == 404
    assert client.get("/sessions", headers=USER2).json() == []

    # Without a valid key there is no access at all.
    assert client.get("/sessions", headers={"X-API-Key": "wrong-key-0123456789"}).status_code == 401
    assert client.get("/sessions").status_code == 401


def test_transcript_without_roles_waits_for_confirmation(client, fakes):
    _, publisher = fakes
    job_id = submit(client, USER1, [transcript_item("Needs roles", None)]).json()["items"][0]["job_id"]
    assert publisher.messages == []

    transcript = client.get(f"/sessions/{job_id}/transcript", headers=USER1)
    assert transcript.status_code == 200 and len(transcript.json()["turns"]) == 2
    # Excerpt starts at 120 s, second turn at 4.5 s -> the video opens at 124 s.
    assert transcript.json()["turns"][1]["link"] == "https://www.youtube.com/watch?v=abc123&t=124"
    assert client.get(f"/sessions/{job_id}/result", headers=USER1).status_code == 409

    assert client.post(f"/sessions/{job_id}/roles", headers=USER1,
                       json={"client": "X", "therapist": "A"}).status_code == 422
    confirmed = client.post(f"/sessions/{job_id}/roles", headers=USER1, json={"client": "B", "therapist": "A"})
    assert confirmed.status_code == 202
    assert confirmed.json()["stage"] == "analysis" and confirmed.json()["roles"] == {"client": "B", "therapist": "A"}
    assert publisher.messages[0][0] == "analysis_jobs" and publisher.messages[0][1]["job_id"] == job_id

    # Confirming twice is refused.
    again = client.post(f"/sessions/{job_id}/roles", headers=USER1, json={"client": "B", "therapist": "A"})
    assert again.status_code == 409


def test_transcript_from_a_media_job_is_not_ready_at_first(client):
    job_id = submit(client, USER1, [media_item("Video", "v")], files={"v": audio_file()}).json()["items"][0]["job_id"]
    assert client.get(f"/sessions/{job_id}/transcript", headers=USER1).status_code == 409
    assert client.get(f"/sessions/{job_id}/clip-url", headers=USER1).status_code == 409


def test_result_and_topic_search_are_owner_only_with_links(client, fakes):
    from api import db
    from api.events import handle_event

    storage, _ = fakes
    job_id = submit(client, USER1, [transcript_item("Session A", {"client": "B", "therapist": "A"})]).json()["items"][0]["job_id"]
    assert client.get(f"/sessions/{job_id}/result", headers=USER1).status_code == 409

    # What the analysis worker stores and reports (fictional).
    storage.put_json(f"results/{job_id}.json", {"topics": [{
        "topic": "work", "feelings_in_order": ["relief"], "feeling_changed": False,
        "mentions": [{"feeling": "relief", "start": 4.5, "end": 9.0,
                      "evidence": [{"turn_id": "t2", "speaker": "B", "role": "client", "start": 4.5,
                                    "end": 9.0, "quote": "Better than last week."}]}]}]})
    conn = db.connect(client.app.state.settings.sqlite_path)
    handle_event(conn, storage, {"job_id": job_id, "stage": "analysis", "status": "finished",
                                 "result_key": f"results/{job_id}.json"})

    result = client.get(f"/sessions/{job_id}/result", headers=USER1).json()
    quote = result["result"]["topics"][0]["mentions"][0]["evidence"][0]
    assert quote["link"] == "https://www.youtube.com/watch?v=abc123&t=124"  # 120 + 4.5

    found = client.get("/topics", params={"q": "wor"}, headers=USER1).json()
    assert found["count"] == 1
    match = found["matches"][0]
    assert (match["session_title"], match["feeling"]) == ("Session A", "relief")
    assert match["evidence"][0]["quote"] == "Better than last week."

    # Another user finds nothing and cannot read the result.
    assert client.get("/topics", params={"q": "work"}, headers=USER2).json()["count"] == 0
    assert client.get(f"/sessions/{job_id}/result", headers=USER2).status_code == 404
