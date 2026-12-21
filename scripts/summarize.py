"""Summarize an evaluation run directory written by scripts/eval.sh.

Usage: python scripts/summarize.py <run dir> [<run dir> ...]
Reads episodes.jsonl (one line per episode), run.txt (start/resume/stopped/end) and gpu.csv.
"""

import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path


def run_hours(run_dir):
    """Running time: from start or resume to the next stopped or end (a resumed run has several)."""
    seconds, begin = 0.0, None
    for line in (run_dir / "run.txt").read_text().splitlines():
        key, _, value = line.partition(": ")
        if key in ("start", "resume", "stopped", "end"):
            t = datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S")
            if key in ("start", "resume"):
                begin = t
            elif begin is not None:
                seconds += (t - begin).total_seconds()
                begin = None
    return seconds / 3600 if seconds else None


def gpu_peak_mib(run_dir):
    path = run_dir / "gpu.csv"
    if not path.exists():
        return None
    values = [int(line.split(",")[1]) for line in path.read_text().splitlines() if line]
    return max(values) if values else None


def summarize(run_dir):
    run_dir = Path(run_dir)
    rows = [json.loads(line) for line in (run_dir / "episodes.jsonl").read_text().splitlines()]
    planned = sum(1 for line in (run_dir / "episodes.txt").read_text().splitlines() if line)
    n = len(rows)
    print(f"== {run_dir.name}: {n}/{planned} episodes")
    if not n:
        return
    mean = lambda key: sum(r[key] for r in rows) / n
    print(f"SR {100 * mean('success'):.2f}  SPL {100 * mean('spl'):.2f}  "
          f"SoftSPL {100 * mean('soft_spl'):.2f}  steps {mean('steps'):.1f}  "
          f"DTG {mean('distance_to_goal'):.3f}")

    print("failure types:")
    for failure, count in Counter(r["failure"] for r in rows).most_common():
        print(f"  {failure:32s} {count:5d}  {100 * count / n:6.2f}%")

    steps = sum(r["steps"] for r in rows)
    # The model requests of a step's frame are made together: `models` is the time until all
    # had answered, BLIP-2 and SAM3 (the target detection) the time of each of the two.
    per_step = lambda key: sum(r[key] for r in rows) / max(steps, 1)
    requests = (f"models {per_step('model_seconds'):.3f} s (BLIP-2 {per_step('itm_seconds'):.3f} s, "
                f"SAM3 {per_step('detect_seconds'):.3f} s)")
    print(f"time per episode {mean('seconds'):.1f} s; per step: total {per_step('seconds'):.3f} s, "
          f"{requests}")
    hours = run_hours(run_dir)
    if hours:
        print(f"wall {hours:.2f} h, {n / hours:.1f} episodes/h")
    peak = gpu_peak_mib(run_dir)
    if peak:
        print(f"GPU memory peak {peak} MiB (whole GPU, 5 s samples)")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        summarize(arg)
