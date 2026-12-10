"""cProfile the analysis step that turns checked findings into topics with evidence.

Runs validate_findings + group_by_topic on the same saved input twice: with the
version before the change (profiling/findings_before.py) and the current one
(services/analysis_worker/findings.py). Prints the time of each, the top functions
by cumulative time, and checks both outputs are identical (sha256 of the JSON).

    python profiling/profile_grouping.py profiling/input_fictional.json
"""
import cProfile
import hashlib
import io
import json
import pstats
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "services")]

import findings_before  # noqa: E402
from analysis_worker import findings as findings_after  # noqa: E402

FUNCTION = "analysis_worker.findings.group_by_topic (after validate_findings)"


def run(module, data):
    kept, _ = module.validate_findings(data["response"], data["turns"], data["roles"])
    return module.group_by_topic(kept, data["turns"], data["roles"])


def profile(label, module, data, out_dir):
    profiler = cProfile.Profile()
    started = time.perf_counter()
    profiler.enable()
    result = run(module, data)
    profiler.disable()
    seconds = time.perf_counter() - started
    text = io.StringIO()
    pstats.Stats(profiler, stream=text).sort_stats("cumulative").print_stats(8)
    (out_dir / f"profile_{label}.txt").write_text(text.getvalue())
    digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return seconds, digest, text.getvalue()


def main(path):
    data = json.loads(Path(path).read_text())
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    before, hash_before, text_before = profile("before", findings_before, data, out_dir)
    after, hash_after, text_after = profile("after", findings_after, data, out_dir)
    lines = [
        f"function: {FUNCTION}",
        f"input:    {path} ({len(data['turns'])} turns, {len(data['response']['findings'])} findings)",
        f"before:   {before:.3f} s",
        f"after:    {after:.3f} s  ({before / after:.1f}x faster)" if after < before
        else f"after:    {after:.3f} s  (slower)",
        f"output sha256 before: {hash_before}",
        f"output sha256 after:  {hash_after}",
        "outputs identical: " + ("yes" if hash_before == hash_after else "NO"),
    ]
    summary = "\n".join(lines)
    (out_dir / "summary.txt").write_text(summary + "\n")
    print(summary)
    print("\n--- top of profile BEFORE ---\n" + "\n".join(text_before.splitlines()[:22]))
    print("\n--- top of profile AFTER ---\n" + "\n".join(text_after.splitlines()[:22]))
    if hash_before != hash_after:
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1])
