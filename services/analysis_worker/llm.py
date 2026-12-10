"""Asking the model (through OpenRouter) for findings in one short exchange."""

import hashlib
import json
import logging
import time
from typing import Any

import httpx

from analysis_worker.findings import role_of

log = logging.getLogger(__name__)

URL = "https://openrouter.ai/api/v1/chat/completions"
RETRY_STATUS = {408, 429, 500, 502, 503, 504}

SYSTEM_PROMPT = """You help a therapist review a short excerpt of a counselling conversation.
Each line is one turn: [turn id] ROLE: text.

Find what the CLIENT talks about and the feeling the CLIENT expresses about it.
Return only JSON of this shape:
{"findings": [{"topic": "...", "feeling": "...", "client_turn_ids": ["t3"]}]}

Rules:
- topic: a short, general name (1-3 words, lowercase), e.g. "work", "hiring decisions".
  Reuse a topic name from the list given, when one fits.
- feeling: one lowercase word for the client's own feeling (e.g. "worry", "frustration",
  "hope"). Use "mixed" when the client expresses opposite feelings together, and
  "unclear" when the feeling cannot be told.
- client_turn_ids: ids of CLIENT turns that show this feeling. Never cite THERAPIST turns.
- A therapist's question or guess is not the client's feeling: if the therapist asks
  "were you sad?" and the client answers "no, mostly frustrated", the feeling is
  frustration, cited by the client's answer.
- Report the same topic again when the feeling changes, so changes stay visible.
- Describe, do not diagnose. Return {"findings": []} if the client expresses nothing."""


QUESTIONS_PROMPT = """You help a therapist prepare the next meeting with a client.
You get findings from one excerpt of their conversation: a topic, the client's feeling,
and the client's own words with turn ids.

Suggest up to three follow-up questions the therapist could ask next time. Return only JSON:
{"questions": [{"question": "...", "reason": "...", "client_turn_ids": ["t3"]}]}

Rules:
- Each question builds on something this client actually said; cite those client turn ids.
- Be specific to this conversation, open and non-leading. One short sentence of reason each.
- Do not diagnose, do not suggest treatment or techniques: clinical decisions are the
  therapist's. You only suggest questions.
- If the findings give too little to go on, return {"questions": []}."""

# Changing a prompt changes this version, so cached analyses made with the old prompt
# are not reused.
PROMPT_VERSION = hashlib.sha256((SYSTEM_PROMPT + QUESTIONS_PROMPT).encode()).hexdigest()[:12]


def findings_text(topics: list[dict[str, Any]]) -> str:
    lines = []
    for topic in topics:
        for mention in topic["mentions"]:
            quotes = " ".join(f"[{e['turn_id']}] {e['quote']}" for e in mention["evidence"])
            lines.append(f"- topic: {topic['topic']}; client feeling: {mention['feeling']}; client said: {quotes}")
    return "\n".join(lines)


class AnalysisError(Exception):
    """Shown to the user as the failure reason (never contains the key or transcript text)."""


class CallLimitReached(AnalysisError):
    pass


def exchange_text(window: list[dict[str, Any]], roles: dict[str, str]) -> str:
    return "\n".join(f"[{t['id']}] {role_of(t['speaker'], roles).upper()}: {t['text']}" for t in window)


class OpenRouter:
    """Chat completions with a hard limit on the number of HTTP calls per job."""

    def __init__(self, api_key: str, model: str, max_calls: int, client: httpx.Client | None = None):
        if not api_key:
            raise AnalysisError("OPENROUTER_API_KEY is not set")
        self.api_key, self.model, self.max_calls = api_key, model, max_calls
        self.calls = 0
        self.client = client or httpx.Client(timeout=httpx.Timeout(120, connect=10))

    def ask(self, window: list[dict[str, Any]], roles: dict[str, str], known_topics: list[str]) -> Any:
        """One exchange -> parsed JSON findings (or None if the answer is not JSON)."""
        user = exchange_text(window, roles)
        if known_topics:
            user = f"Topics found so far: {', '.join(known_topics)}\n\n{user}"
        return self._complete(SYSTEM_PROMPT, user)

    def ask_questions(self, topics: list[dict[str, Any]]) -> Any:
        """Validated findings -> parsed JSON follow-up questions (or None)."""
        return self._complete(QUESTIONS_PROMPT, findings_text(topics))

    def _complete(self, system: str, user: str) -> Any:
        body = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": 1200,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        delay = 2.0
        while True:
            if self.calls >= self.max_calls:
                raise CallLimitReached(f"the limit of {self.max_calls} model calls for this job was reached")
            self.calls += 1
            try:
                response = self.client.post(URL, json=body, headers={"Authorization": f"Bearer {self.api_key}"})
            except httpx.TransportError as exc:
                reason = f"network error ({type(exc).__name__})"
            else:
                if response.status_code == 200:
                    return self._parse(response)
                if response.status_code in (401, 403):
                    raise AnalysisError("OpenRouter rejected the API key (check OPENROUTER_API_KEY)")
                if response.status_code not in RETRY_STATUS:
                    raise AnalysisError(f"the model call failed (HTTP {response.status_code})")
                reason = f"HTTP {response.status_code}"
            log.warning("model call failed (%s); retrying in %.0fs", reason, delay)
            time.sleep(delay)
            delay = min(delay * 2, 30)

    @staticmethod
    def _parse(response: httpx.Response) -> Any:
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            return None
        content = content.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            return None
