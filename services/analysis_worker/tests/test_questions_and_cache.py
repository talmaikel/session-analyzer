"""Follow-up questions and the analysis cache key, on FICTIONAL text. No model calls."""

from analysis_worker.findings import (
    TOO_LITTLE_EVIDENCE, group_by_topic, validate_findings, validate_questions,
)
from analysis_worker.main import cache_key
from analysis_worker.tests.test_findings import ROLES, TURNS


def test_questions_are_checked_like_findings_and_kept_valid():
    response = {"questions": [
        {"question": "What makes closing the shop alone feel different from training someone?",
         "reason": "She described both moments with opposite feelings.", "client_turn_ids": ["t2", "t4"]},
        {"question": "Were you sad?", "reason": "The therapist asked this.", "client_turn_ids": ["t5"]},
        {"question": "What happened next?", "reason": "Unclear.", "client_turn_ids": ["t42"]},
        {"question": "How are you?", "reason": "General.", "client_turn_ids": []},
        {"question": "", "reason": "Empty.", "client_turn_ids": ["t2"]},
    ]}
    kept, rejected, note = validate_questions(response, TURNS, ROLES)
    assert note is None
    assert len(kept) == 1
    assert kept[0]["id"].startswith("q-")
    assert [e["turn_id"] for e in kept[0]["evidence"]] == ["t2", "t4"]
    assert kept[0]["evidence"][1]["quote"] == "I feel sad when I close the shop alone."  # from the transcript
    assert [r["reason"] for r in rejected] == [
        "uses therapist turn(s) t5 as client evidence",
        "cites turn ids that are not in this session: t42",
        "the question cites no client turn",
        "the question has no text or no reason",
    ]


def test_at_most_three_questions():
    question = {"reason": "r", "client_turn_ids": ["t2"]}
    response = {"questions": [{**question, "question": f"Question {i}?"} for i in range(5)]}
    kept, rejected, _ = validate_questions(response, TURNS, ROLES)
    assert len(kept) == 3 and len(rejected) == 2


def test_too_little_evidence_is_said_instead_of_inventing_questions():
    kept, rejected, note = validate_questions({"questions": []}, TURNS, ROLES)
    assert (kept, rejected, note) == ([], [], TOO_LITTLE_EVIDENCE)
    # Only invalid suggestions: still says so.
    _, _, note = validate_questions({"questions": [{"question": "q?", "reason": "r", "client_turn_ids": ["t1"]}]},
                                    TURNS, ROLES)
    assert note == TOO_LITTLE_EVIDENCE


def test_item_ids_are_stable_so_marks_stay_attached():
    response = {"findings": [{"topic": "work", "feeling": "joy", "client_turn_ids": ["t2"]}]}
    first = group_by_topic(validate_findings(response, TURNS, ROLES)[0], TURNS, ROLES)
    again = group_by_topic(validate_findings(response, TURNS, ROLES)[0], TURNS, ROLES)
    assert first[0]["mentions"][0]["id"] == again[0]["mentions"][0]["id"]


def test_cache_key_same_settings_hit_roles_or_prompt_change_miss():
    key = cache_key("user1", TURNS, ROLES)
    assert key == cache_key("user1", TURNS, dict(ROLES))                   # same -> hit
    assert key != cache_key("user1", TURNS, {"client": "SPEAKER_0", "therapist": "SPEAKER_1"})  # roles changed
    assert key != cache_key("user1", TURNS, ROLES, prompt_version="new-prompt")               # prompt changed
    assert key != cache_key("user1", TURNS, ROLES, model="another/model")
    assert key != cache_key("user2", TURNS, ROLES)                          # per user
    assert cache_key(None, TURNS, ROLES) is None


def test_transcript_cache_does_not_depend_on_roles_or_prompt():
    # So a roles or prompt change re-runs only the analysis: the transcript is reused.
    from transcription_worker.main import cache_key as transcript_key
    message = {"owner": "user1", "source_sha256": "abc", "media_kind": "clip",
               "excerpt_start": 0, "excerpt_duration": 30}
    assert transcript_key(message) == transcript_key({**message, "roles": {"client": "x", "therapist": "y"}})
