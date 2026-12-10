"""validate_findings and grouping, on a FICTIONAL conversation. No model calls."""

from analysis_worker.findings import UNCLEAR_NOTE, group_by_topic, validate_findings, windows

ROLES = {"client": "SPEAKER_1", "therapist": "SPEAKER_0"}

TURNS = [
    {"id": "t1", "speaker": "SPEAKER_0", "start": 0.0, "end": 4.0, "text": "How has work been?"},
    {"id": "t2", "speaker": "SPEAKER_1", "start": 4.0, "end": 11.0,
     "text": "I love the shifts when I train someone new."},
    {"id": "t3", "speaker": "SPEAKER_0", "start": 11.0, "end": 14.0, "text": "And the evenings?"},
    {"id": "t4", "speaker": "SPEAKER_1", "start": 14.0, "end": 20.0,
     "text": "I feel sad when I close the shop alone."},
    {"id": "t5", "speaker": "SPEAKER_0", "start": 20.0, "end": 22.0, "text": "Were you sad?"},
    {"id": "t6", "speaker": "SPEAKER_1", "start": 22.0, "end": 26.0, "text": "No, mostly frustrated."},
    {"id": "t7", "speaker": "SPEAKER_1", "start": 26.0, "end": 29.0, "text": "I don't know."},
]


def test_one_valid_item_and_one_bad_citation():
    # A prepared model response: one good item, one citing a turn that does not exist.
    response = {"findings": [
        {"topic": "Work", "feeling": "Joy", "client_turn_ids": ["t2"]},
        {"topic": "work", "feeling": "sadness", "client_turn_ids": ["t99"]},
    ]}
    kept, rejected = validate_findings(response, TURNS, ROLES)
    assert kept == [{"topic": "work", "feeling": "joy", "client_turn_ids": ["t2"]}]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "cites turn ids that are not in this session: t99"


def test_therapist_turn_is_not_client_evidence():
    kept, rejected = validate_findings(
        {"findings": [{"topic": "work", "feeling": "sadness", "client_turn_ids": ["t5"]}]}, TURNS, ROLES)
    assert kept == []
    assert rejected[0]["reason"] == "uses therapist turn(s) t5 as client evidence"


def test_item_without_client_turn_is_rejected_and_others_kept():
    response = {"findings": [
        {"topic": "work", "feeling": "worry", "client_turn_ids": []},
        {"topic": "work", "feeling": "worry"},
        {"topic": "work", "feeling": "sadness", "client_turn_ids": ["t4"]},
    ]}
    kept, rejected = validate_findings(response, TURNS, ROLES)
    assert [r["reason"] for r in rejected] == ["the item cites no client turn"] * 2
    assert kept == [{"topic": "work", "feeling": "sadness", "client_turn_ids": ["t4"]}]


def test_not_a_list_of_findings():
    kept, rejected = validate_findings({"answer": "work"}, TURNS, ROLES)
    assert kept == [] and rejected[0]["reason"] == "the model response has no list of findings"


def test_client_correction_of_the_therapist_is_attributed_to_the_client():
    # Therapist: "Were you sad?"  Client: "No, mostly frustrated."
    response = {"findings": [
        {"topic": "work", "feeling": "frustration", "client_turn_ids": ["t6"]},
        {"topic": "work", "feeling": "sadness", "client_turn_ids": ["t5"]},  # the therapist's guess
    ]}
    kept, rejected = validate_findings(response, TURNS, ROLES)
    assert kept == [{"topic": "work", "feeling": "frustration", "client_turn_ids": ["t6"]}]
    assert "therapist" in rejected[0]["reason"]
    evidence = group_by_topic(kept, TURNS, ROLES)[0]["mentions"][0]["evidence"][0]
    assert (evidence["turn_id"], evidence["role"], evidence["quote"]) == ("t6", "client", "No, mostly frustrated.")


def test_same_topic_different_feelings_stay_visible_in_time_order():
    kept, _ = validate_findings({"findings": [
        {"topic": "work", "feeling": "sadness", "client_turn_ids": ["t4"]},
        {"topic": "work", "feeling": "joy", "client_turn_ids": ["t2"]},
        {"topic": "work", "feeling": "unclear", "client_turn_ids": ["t7"]},
    ]}, TURNS, ROLES)
    [work] = group_by_topic(kept, TURNS, ROLES)
    assert work["feelings_in_order"] == ["joy", "sadness", "unclear"]
    assert work["feeling_changed"] is True
    # Quote, speaker and times come from the stored transcript, not from the model.
    first = work["mentions"][0]["evidence"][0]
    assert first == {"turn_id": "t2", "speaker": "SPEAKER_1", "role": "client", "start": 4.0, "end": 11.0,
                     "quote": "I love the shifts when I train someone new."}
    assert work["mentions"][2]["feeling_note"] == UNCLEAR_NOTE


def test_windows_overlap_and_respect_the_call_limit():
    turns = [{"id": f"t{i}"} for i in range(1, 18)]
    parts = windows(turns, max_windows=5)
    assert len(parts) <= 5
    assert parts[0][-2:] == parts[1][:2]  # overlap keeps question and answer together
    assert {t["id"] for p in parts for t in p} == {t["id"] for t in turns}


def test_the_same_evidence_from_overlapping_windows_is_kept_once():
    kept, _ = validate_findings({"findings": [
        {"topic": "work", "feeling": "nervousness", "client_turn_ids": ["t4"]},
        {"topic": "work", "feeling": "nervous", "client_turn_ids": ["t4"]},
    ]}, TURNS, ROLES)
    [work] = group_by_topic(kept, TURNS, ROLES)
    assert [m["feeling"] for m in work["mentions"]] == ["nervousness"]
