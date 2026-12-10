"""One job, one trace: submit, the queued messages and the later role confirmation."""

from api.tests.conftest import USER1
from api.tests.test_sessions import submit, transcript_item


def trace_id_of(traceparent: str) -> str:
    return traceparent.split("-")[1]


def test_role_confirmation_joins_the_original_job_trace(client, fakes, spans):
    _, publisher = fakes
    spans.clear()
    job_id = submit(client, USER1, [transcript_item("Traced", None)]).json()["items"][0]["job_id"]

    [submit_span] = [s for s in spans.get_finished_spans() if s.name == "job.submit"]
    assert submit_span.attributes["job.id"] == job_id
    job_trace = format(submit_span.context.trace_id, "032x")
    session = client.get(f"/sessions/{job_id}", headers=USER1).json()
    assert session["trace_id"] == job_trace

    # A later, separate request confirms the roles...
    assert client.post(f"/sessions/{job_id}/roles", headers=USER1,
                       json={"client": "B", "therapist": "A"}).status_code == 202
    [confirm] = [s for s in spans.get_finished_spans() if s.name == "job.confirm_roles"]
    # ...and its work continues the job's original trace.
    assert format(confirm.context.trace_id, "032x") == job_trace
    assert confirm.attributes["job.id"] == job_id
    assert "analysis.queued_at" in confirm.attributes

    # The analysis message carries that trace context for the worker.
    assert trace_id_of(publisher.headers[-1]["traceparent"]) == job_trace
    assert publisher.messages[-1][1]["queued_at"] == confirm.attributes["analysis.queued_at"]
    assert client.get(f"/sessions/{job_id}", headers=USER1).json()["analysis_queued_at"] is not None


def test_analysis_wait_is_shown_when_the_worker_starts(client, fakes):
    from api import db
    from api.events import handle_event

    storage, publisher = fakes
    job_id = submit(client, USER1, [transcript_item("Waited", {"client": "B", "therapist": "A"})]).json()["items"][0]["job_id"]
    queued_at = publisher.messages[-1][1]["queued_at"]
    from datetime import datetime, timedelta
    started = (datetime.fromisoformat(queued_at) + timedelta(seconds=42.5)).isoformat()
    handle_event(db.connect(client.app.state.settings.sqlite_path), storage,
                 {"job_id": job_id, "stage": "analysis", "status": "running", "started_at": started})
    session = client.get(f"/sessions/{job_id}", headers=USER1).json()
    assert (session["analysis_queued_at"], session["analysis_started_at"]) == (queued_at, started)
    assert session["analysis_wait_seconds"] == 42.5
