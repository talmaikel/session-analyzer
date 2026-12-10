"""Turning model answers into findings that can be trusted.

The model only names a topic, a feeling and the ids of the client turns that show
it. Everything displayed (quote, speaker, times) is then looked up in this
session's stored transcript, never taken from the model's text.
"""

import hashlib
from typing import Any

MIXED = "mixed"
UNCLEAR = "unclear"
UNCLEAR_NOTE = "the feeling could not be told from this part of the excerpt"


def windows(turns: list[dict[str, Any]], max_windows: int, min_size: int = 6, overlap: int = 2) -> list[list[dict]]:
    """Split the transcript into short exchanges, at most `max_windows` of them.

    Consecutive windows share `overlap` turns, so a question and its answer are
    not cut apart at a boundary.
    """
    if not turns:
        return []
    size = max(min_size, -(-len(turns) // max_windows) + overlap)
    step = max(1, size - overlap)
    result = []
    for start in range(0, len(turns), step):
        result.append(turns[start:start + size])
        if start + size >= len(turns):
            break
    return result[:max_windows]


def role_of(speaker: str, roles: dict[str, str]) -> str:
    if speaker == roles["client"]:
        return "client"
    if speaker == roles["therapist"]:
        return "therapist"
    return "other"


def item_id(prefix: str, *parts: Any) -> str:
    """A stable id from the item's content: the same finding or question gets the same id
    when the analysis is reused from cache or run again, so the therapist's marks stay attached."""
    return f"{prefix}-" + hashlib.sha256(repr(parts).encode()).hexdigest()[:10]


def citation_problem(ids: Any, by_id: dict[str, dict], roles: dict[str, str]) -> str | None:
    """Why these cited turn ids cannot support a statement about the client, or None if they can.
    Shared by findings and follow-up questions."""
    if not isinstance(ids, list) or not ids:
        return "cites no client turn"
    ids = [str(i) for i in ids]
    missing = [i for i in ids if i not in by_id]
    if missing:
        return f"cites turn ids that are not in this session: {', '.join(missing)}"
    not_client = [i for i in ids if role_of(by_id[i]["speaker"], roles) != "client"]
    if not_client:
        whose = {role_of(by_id[i]["speaker"], roles) for i in not_client}
        return f"uses {' and '.join(sorted(whose))} turn(s) {', '.join(not_client)} as client evidence"
    return None


def unique(ids: list) -> list[str]:
    ids = [str(i) for i in ids]
    return sorted(set(ids), key=ids.index)


def validate_findings(
    response: Any, turns: list[dict[str, Any]], roles: dict[str, str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Check every item of a model response against this session's transcript.

    Returns (kept, rejected). An item is rejected, with a reason, when it cites no
    client turn, cites a turn id that is not in this session, or uses a turn that is
    not the client's (for example the therapist's) as evidence of the client's
    feeling. Valid items of the same response are kept.
    """
    by_id = {t["id"]: t for t in turns}
    items = response.get("findings") if isinstance(response, dict) else None
    if not isinstance(items, list):
        return [], [{"item": None, "reason": "the model response has no list of findings"}]

    kept, rejected = [], []
    for item in items:
        if not isinstance(item, dict):
            rejected.append({"item": item, "reason": "the item is not an object"})
            continue
        topic = str(item.get("topic") or "").strip().lower()
        feeling = str(item.get("feeling") or "").strip().lower() or UNCLEAR
        if not topic:
            rejected.append({"item": item, "reason": "the item has no topic"})
            continue
        problem = citation_problem(item.get("client_turn_ids"), by_id, roles)
        if problem:
            rejected.append({"item": item, "reason": f"the item {problem}"
                             if problem == "cites no client turn" else problem})
            continue
        kept.append({"topic": topic, "feeling": feeling, "client_turn_ids": unique(item["client_turn_ids"])})
    return kept, rejected


MAX_QUESTIONS = 3
TOO_LITTLE_EVIDENCE = "the excerpt gives too little evidence to suggest follow-up questions"


def validate_questions(
    response: Any, turns: list[dict[str, Any]], roles: dict[str, str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Check suggested follow-up questions with the same citation rules as findings.

    Returns (kept, rejected, note). At most three questions are kept; each needs a
    question, a short reason and client turns that it builds on. `note` explains
    when no question can be suggested.
    """
    by_id = {t["id"]: t for t in turns}
    items = response.get("questions") if isinstance(response, dict) else None
    if not isinstance(items, list):
        return [], [{"item": None, "reason": "the model response has no list of questions"}], TOO_LITTLE_EVIDENCE

    kept, rejected = [], []
    for item in items:
        if not isinstance(item, dict):
            rejected.append({"item": item, "reason": "the question is not an object"})
            continue
        question = str(item.get("question") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not question or not reason:
            rejected.append({"item": item, "reason": "the question has no text or no reason"})
            continue
        problem = citation_problem(item.get("client_turn_ids"), by_id, roles)
        if problem:
            rejected.append({"item": item, "reason": f"the question {problem}"
                             if problem == "cites no client turn" else problem})
            continue
        if len(kept) == MAX_QUESTIONS:
            rejected.append({"item": item, "reason": f"more than {MAX_QUESTIONS} questions were suggested"})
            continue
        kept.append({
            "id": item_id("q", question),
            "question": question[:300],
            "reason": reason[:300],
            "evidence": evidence(unique(item["client_turn_ids"]), turns, roles, by_id),
        })
    note = None if kept else TOO_LITTLE_EVIDENCE
    return kept, rejected, note


def evidence(turn_ids: list[str], turns: list[dict[str, Any]], roles: dict[str, str],
             by_id: dict[str, dict] | None = None) -> list[dict[str, Any]]:
    """Quote, speaker and times for the cited turns, from the stored transcript.

    Pass `by_id` (turn id -> turn) when calling this for many items of one transcript,
    so the index is built once instead of once per item.
    """
    if by_id is None:
        by_id = {t["id"]: t for t in turns}
    return [
        {
            "turn_id": i,
            "speaker": by_id[i]["speaker"],
            "role": role_of(by_id[i]["speaker"], roles),
            "start": by_id[i]["start"],
            "end": by_id[i]["end"],
            "quote": by_id[i]["text"],
        }
        for i in sorted(turn_ids, key=lambda i: by_id[i]["start"])
    ]


def group_by_topic(kept: list[dict[str, Any]], turns: list[dict[str, Any]], roles: dict[str, str]) -> list[dict]:
    """Group findings by topic. Each mention keeps its own feeling and evidence, in
    time order, so a change of feeling stays visible instead of being averaged away."""
    seen: set[tuple[str, tuple[str, ...]]] = set()
    topics: dict[str, list[dict]] = {}
    by_id = {t["id"]: t for t in turns}  # built once for all findings (was once per finding)
    for finding in kept:
        # Overlapping windows can report the same evidence twice, sometimes with a
        # near-synonym ("nervous" / "nervousness"): keep the first reading only.
        key = (finding["topic"], tuple(sorted(finding["client_turn_ids"])))
        if key in seen:
            continue
        seen.add(key)
        quotes = evidence(finding["client_turn_ids"], turns, roles, by_id)
        mention = {
            "id": item_id("f", finding["topic"], finding["feeling"], tuple(sorted(finding["client_turn_ids"]))),
            "feeling": finding["feeling"],
            "start": quotes[0]["start"],
            "end": quotes[-1]["end"],
            "evidence": quotes,
        }
        if finding["feeling"] == UNCLEAR:
            mention["feeling_note"] = UNCLEAR_NOTE
        topics.setdefault(finding["topic"], []).append(mention)

    result = []
    for topic, mentions in topics.items():
        mentions.sort(key=lambda m: m["start"])
        sequence = []
        for m in mentions:
            if not sequence or sequence[-1] != m["feeling"]:
                sequence.append(m["feeling"])
        result.append({
            "topic": topic,
            "feelings_in_order": sequence,
            "feeling_changed": len(set(sequence)) > 1,
            "mentions": mentions,
        })
    result.sort(key=lambda t: t["mentions"][0]["start"])
    return result
