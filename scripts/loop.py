"""The auto-research-style optimization loop for PCB placement.

Each iteration:
  1. Proposer suggests a move (which component to move where).
  2. Apply the move -> new candidate .kicad_pcb.
  3. Evaluate (route + DRC + measure) -> score.
  4. If score_after < score_before: keep; else revert.
  5. Log to records.jsonl.

Starting placement is a random scatter inside the board outline. The baseline
.kicad_pcb is used only as a source of: component refs, rotations, footprints,
netlist, and the board outline — never as a positional starting point, so the
loop can't trivially regress toward the human-laid layout.

Output (under --out):
  records.jsonl   one row per iteration: move, score before/after, accepted, runtime
  best.kicad_pcb  the lowest-scoring placement encountered
  summary.json    final / best / start scores; accept rate; total runtime

Usage:
  python scripts/loop.py \\
      --baseline boards/baseline.kicad_pcb \\
      --freerouting tools/freerouting.jar \\
      --out experiments/loop_$(date +%Y%m%d_%H%M%S) \\
      --iters 50 --seed 0 --proposer claude
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autopcb.eval import DEFAULT_JAVA, DEFAULT_KICAD_CLI, DEFAULT_KICAD_PYTHON, evaluate
from autopcb.placements import (
    Placement,
    clone_with_placements,
    get_board_outline,
    get_placements,
    load_pcb,
    random_placements_in,
)
from autopcb.proposer import (
    ClaudeProposer,
    HistoryEntry,
    Move,
    RandomProposer,
)


def build_proposer(name: str, baseline: Path, outline, seed: int):
    if name == "claude":
        return ClaudeProposer(baseline_pcb=baseline)
    if name == "random":
        return RandomProposer(board_outline=outline, sigma_mm=2.0, seed=seed)
    raise ValueError(f"unknown proposer: {name}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--freerouting", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--iters", type=int, default=50)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--proposer", choices=["claude", "random"], default="claude")
    parser.add_argument("--kicad-cli", default=DEFAULT_KICAD_CLI)
    parser.add_argument("--kicad-python", default=DEFAULT_KICAD_PYTHON)
    parser.add_argument("--java", default=DEFAULT_JAVA)
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    work = args.out / "work"
    work.mkdir(exist_ok=True)
    records_path = args.out / "records.jsonl"
    best_pcb_path = args.out / "best.kicad_pcb"

    # ---- build initial random placement, evaluate ----
    tree = load_pcb(args.baseline)
    outline = get_board_outline(tree)
    base_placements = get_placements(tree)
    refs_with_rot = [(p.ref, p.rot_deg) for p in base_placements]
    placements = random_placements_in(outline, refs_with_rot, seed=args.seed)

    candidate = work / "current.kicad_pcb"
    clone_with_placements(args.baseline, candidate, placements)
    result = evaluate(
        candidate, work, args.freerouting,
        kicad_cli=args.kicad_cli, kicad_python=args.kicad_python, java=args.java,
    )
    current_score = result.score
    current_breakdown = {
        "len": round(result.trace_length_mm, 1),
        "vias": result.via_count,
        "drc": result.drc_violations,
        "unconnected": result.unconnected_count,
    }
    best_score = current_score
    shutil.copy(candidate, best_pcb_path)
    print(f"[init] random scatter score={current_score:.1f}  {current_breakdown}")

    proposer = build_proposer(args.proposer, args.baseline, outline, args.seed)

    history: list[HistoryEntry] = []
    log = open(records_path, "w")
    log.write(json.dumps({
        "iter": -1, "phase": "init",
        "score": current_score, "breakdown": current_breakdown,
        "placements": [asdict(p) for p in placements],
    }) + "\n")
    log.flush()

    accepted_count = 0
    t_start = time.time()
    for it in range(args.iters):
        t_iter = time.time()
        try:
            move = proposer.propose(
                placements=placements,
                history=history,
                current_score=current_score,
                score_breakdown=current_breakdown,
                best_score=best_score,
            )
        except Exception as e:
            print(f"[iter {it}] proposer error: {e}")
            log.write(json.dumps({"iter": it, "phase": "propose_error", "error": str(e)}) + "\n")
            log.flush()
            continue

        try:
            new_placements = move.apply(placements)
        except ValueError as e:
            print(f"[iter {it}] bad move ({e}); skipping")
            log.write(json.dumps({"iter": it, "phase": "bad_move", "error": str(e),
                                  "move": asdict(move)}) + "\n")
            log.flush()
            continue

        clone_with_placements(args.baseline, candidate, new_placements)
        result = evaluate(
            candidate, work, args.freerouting,
            kicad_cli=args.kicad_cli, kicad_python=args.kicad_python, java=args.java,
        )
        new_score = result.score
        new_breakdown = {
            "len": round(result.trace_length_mm, 1),
            "vias": result.via_count,
            "drc": result.drc_violations,
            "unconnected": result.unconnected_count,
        }
        accepted = new_score < current_score
        history.append(HistoryEntry(
            iter=it, move=asdict(move),
            score_before=current_score, score_after=new_score,
            accepted=accepted,
            drc_before=current_breakdown["drc"], drc_after=new_breakdown["drc"],
        ))

        log.write(json.dumps({
            "iter": it,
            "phase": "step",
            "move": asdict(move),
            "score_before": current_score,
            "score_after": new_score,
            "breakdown_before": current_breakdown,
            "breakdown_after": new_breakdown,
            "accepted": accepted,
            "iter_runtime_s": time.time() - t_iter,
            "best_score": min(best_score, new_score),
        }) + "\n")
        log.flush()

        if accepted:
            placements = new_placements
            current_score = new_score
            current_breakdown = new_breakdown
            accepted_count += 1
            if new_score < best_score:
                best_score = new_score
                shutil.copy(candidate, best_pcb_path)

        elapsed = time.time() - t_start
        print(
            f"[{elapsed:6.1f}s iter {it:3d}] move {move.ref:5s} "
            f"→ {new_score:8.1f} (current {current_score:.1f}, best {best_score:.1f}) "
            f"{'KEEP ' if accepted else 'REVERT'}  drc={new_breakdown['drc']}"
        )

    log.close()
    summary = {
        "iters": args.iters,
        "accepted": accepted_count,
        "accept_rate": accepted_count / args.iters if args.iters else 0,
        "start_score": history[0].score_before if history else current_score,
        "final_score": current_score,
        "best_score": best_score,
        "wall_time_s": time.time() - t_start,
        "proposer": args.proposer,
        "seed": args.seed,
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
