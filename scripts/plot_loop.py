"""Plot the score trajectory of a loop run.

Reads records.jsonl from a loop output directory, plots (a) per-iteration
score with KEEP/REVERT markers, (b) running best score, (c) DRC violation
count over time.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    records = [json.loads(l) for l in open(args.records)]
    init = next((r for r in records if r.get("phase") == "init"), None)
    steps = [r for r in records if r.get("phase") == "step"]

    iters = [r["iter"] for r in steps]
    score_after = [r["score_after"] for r in steps]
    accepted = [r["accepted"] for r in steps]
    drc_after = [r["breakdown_after"]["drc"] for r in steps]

    # running best (start with init score)
    best = []
    cur = init["score"] if init else score_after[0]
    for s, ok in zip(score_after, accepted):
        if ok and s < cur:
            cur = s
        best.append(cur)

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7), sharex=True)

    # Per-iter score, colored by accept
    keep_x = [i for i, ok in zip(iters, accepted) if ok]
    keep_y = [s for s, ok in zip(score_after, accepted) if ok]
    rev_x  = [i for i, ok in zip(iters, accepted) if not ok]
    rev_y  = [s for s, ok in zip(score_after, accepted) if not ok]

    ax1.scatter(rev_x, rev_y, marker="x", color="C3", label="proposed (rejected)", alpha=0.6)
    ax1.scatter(keep_x, keep_y, marker="o", color="C2", s=60, label="accepted")
    ax1.plot(iters, best, color="C0", linewidth=2, label="running best")
    if init is not None:
        ax1.axhline(init["score"], color="grey", linestyle=":", alpha=0.5, label=f"start ({init['score']:.0f})")
    ax1.axhline(463, color="black", linestyle="--", alpha=0.5, label="human baseline (463)")
    ax1.set_ylabel("composite score (lower = better)")
    ax1.set_title("Loop score trajectory")
    ax1.legend(loc="upper right")
    ax1.grid(True, alpha=0.3)

    ax2.plot(iters, drc_after, marker=".", color="C3")
    ax2.set_xlabel("iteration")
    ax2.set_ylabel("DRC violations after proposed move")
    ax2.set_title("DRC violation count per iteration")
    ax2.grid(True, alpha=0.3)

    fig.tight_layout()
    out = args.out or args.records.parent / "trajectory.png"
    fig.savefig(out, dpi=140)
    print(f"plot -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
