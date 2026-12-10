"""Write the saved profiling input: a FICTIONAL long session (no real transcript).

The same file is used for the before and after runs. Deterministic (fixed seed).
"""
import json
import random
import sys

random.seed(7)
TOPICS = ["work", "family", "sleep", "friends", "money", "health", "school", "moving"]
FEELINGS = ["worry", "relief", "anger", "sadness", "hope", "doubt", "joy", "unclear"]
turns, t = [], 0.0
for i in range(4000):  # about 3 hours of talk
    length = round(random.uniform(2, 8), 2)
    turns.append({"id": f"t{i + 1}", "speaker": "SPEAKER_0" if i % 2 else "SPEAKER_1",
                  "start": round(t, 2), "end": round(t + length, 2),
                  "text": f"Fictional line {i + 1} about {random.choice(TOPICS)}."})
    t += length + 0.3
client_ids = [x["id"] for x in turns if x["speaker"] == "SPEAKER_0"]
findings = []
for _ in range(3000):
    start = random.randrange(len(client_ids) - 3)
    findings.append({"topic": random.choice(TOPICS), "feeling": random.choice(FEELINGS),
                     "client_turn_ids": client_ids[start:start + random.randint(1, 3)]})
json.dump({"roles": {"client": "SPEAKER_0", "therapist": "SPEAKER_1"}, "turns": turns,
           "response": {"findings": findings}}, open(sys.argv[1], "w"))
print(f"wrote {sys.argv[1]}: {len(turns)} turns, {len(findings)} model findings")
