# Profiling (cProfile)

Step profiled: `analysis_worker.findings.group_by_topic`, run after
`validate_findings`. It turns the checked model findings into topics, with quotes
and times taken from the transcript.

Saved input: `input_fictional.json`. It is a fictional 4000-turn session with
3000 findings and holds no real transcript. `make_input.py` recreates it with a
fixed seed.

```bash
docker run --rm -v "$PWD":/src -w /src python:3.12-slim python profiling/profile_grouping.py profiling/input_fictional.json
```

Before the change, `evidence()` rebuilt the turn-id index (one dict over the whole
transcript) for every finding, which is O(findings × turns). The profile showed
almost all of the time inside `evidence`. Now `group_by_topic` builds the index
once and passes it in. `findings_before.py` is the copy from before the change.
The script runs both versions on the same input and compares the sha256 of their
JSON output.

Results are in `results/`: `summary.txt`, `profile_before.txt` and
`profile_after.txt`.
