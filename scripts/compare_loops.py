"""Plot the score trajectory of N loops side by side.

Usage:
  python scripts/compare_loops.py \\
      --label "random" --records experiments/loop_random50/records.jsonl \\
      --label "claude v2" --records experiments/loop_claude_v2/records.jsonl \\
      --out experiments/compare.png
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def load(records_path: Path) -> tuple[list[int], list[float], list[float], list[int]]:
    records = [json.loads(l) for l in open(records_path)]
    init = next((r for r in records if r.get("phase") == "init"), None)
    steps = [r for r in records if r.get("phase") == "step"]
    iters = [-1] + [r["iter"] for r in steps]
    score = [init["score"]] + [r["score_after"] for r in steps]
    drc = [init["breakdown"]["drc"]] + [r["breakdown_after"]["drc"] for r in steps]
    # Running best
    best = []
    cur = score[0]
    for s, r in zip(score, steps):
        if r is None or (not isinstance(r, dict)):
            cur = min(cur, s)
        else:
            if r.get("accepted") and s < cur:
                cur = s
        best.append(cur)
    # We always include the init point, so re-derive best simply:
    best = [score[0]]
    cur = score[0]
    for s, step in zip(score[1:], steps):
        if step["accepted"] and s < cur:
            cur = s
        best.append(cur)
    return iters, score, best, drc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", action="append", required=True)
    parser.add_argument("--records", action="append", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--human-baseline", type=float, default=463.2)
    args = parser.parse_args()

    if len(args.label) != len(args.records):
        raise SystemExit("Need one --label per --records")

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 8), sharex=True)

    colors = ["C0", "C1", "C2", "C3"]
    for label, recs, color in zip(args.label, args.records, colors):
        iters, score, best, drc = load(recs)
        ax1.plot(iters, best, color=color, linewidth=2, label=f"{label} (best)")
        ax1.scatter(iters[1:], score[1:], color=color, alpha=0.25, s=15)
        ax2.plot(iters, drc, color=color, label=label)

    ax1.axhline(args.human_baseline, color="black", linestyle="--", alpha=0.6,
                label=f"human baseline ({args.human_baseline:.0f})")
    ax1.set_ylabel("composite score")
    ax1.set_title("Score trajectory comparison")
    ax1.set_yscale("log")
    ax1.legend(loc="upper right")
    ax1.grid(True, alpha=0.3, which="both")

    ax2.set_xlabel("iteration")
    ax2.set_ylabel("DRC violations (post-move)")
    ax2.set_title("DRC violations over iterations")
    ax2.legend()
    ax2.grid(True, alpha=0.3)

    fig.tight_layout()
    fig.savefig(args.out, dpi=140)
    print(f"plot -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
