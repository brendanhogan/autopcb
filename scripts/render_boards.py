"""Generate renders of the key boards for the README.

Three boards:
  - human baseline (boards/baseline.kicad_pcb, then routed)
  - initial random scatter at seed 0 (synthesized fresh, then routed)
  - Claude v2's best placement (experiments/loop_claude_v2/best.kicad_pcb, routed)

For each, we route via the eval pipeline, then call kicad-cli pcb render to
produce a top-down PNG.

Run after the loop has produced its best.kicad_pcb.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autopcb.eval import DEFAULT_JAVA, DEFAULT_KICAD_CLI, DEFAULT_KICAD_PYTHON, evaluate
from autopcb.placements import (
    clone_with_placements,
    get_board_outline,
    get_placements,
    load_pcb,
    random_placements_in,
)


def render_board(routed_pcb: Path, out_png: Path, kicad_cli: str) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        kicad_cli, "pcb", "render",
        "--output", str(out_png),
        "--side", "top",
        "--width", "1400",
        "--height", "1100",
        "--background", "opaque",
        "--quality", "high",
        str(routed_pcb),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not out_png.exists():
        raise RuntimeError(f"render failed:\n{res.stdout}\n{res.stderr}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, default=Path("boards/baseline.kicad_pcb"))
    parser.add_argument("--claude-best", type=Path, default=Path("experiments/loop_claude_v2/best.kicad_pcb"))
    parser.add_argument("--seed", type=int, default=0, help="Seed for the random-scatter render")
    parser.add_argument("--freerouting", type=Path, default=Path("tools/freerouting.jar"))
    parser.add_argument("--out-dir", type=Path, default=Path("assets"))
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)

    # Reconstruct the seed=0 random scatter the same way loop.py does, so the
    # picture matches the run we're reporting.
    tree = load_pcb(args.baseline)
    outline = get_board_outline(tree)
    refs_with_rot = [(p.ref, p.rot_deg) for p in get_placements(tree)]
    random_placements = random_placements_in(outline, refs_with_rot, seed=args.seed)

    targets = {
        "baseline": (args.baseline, None),
        "random_init": (None, random_placements),
        "claude_best": (args.claude_best, None),
    }

    for name, (pcb_src, placements) in targets.items():
        work = args.out_dir / f"work_{name}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        candidate = work / "candidate.kicad_pcb"

        if placements is not None:
            clone_with_placements(args.baseline, candidate, placements)
        else:
            clone_with_placements(pcb_src, candidate, get_placements(load_pcb(pcb_src)))

        print(f"[{name}] routing and rendering...", flush=True)
        result = evaluate(candidate, work, args.freerouting)
        if not result.routed:
            print(f"  WARNING: routing failed ({result.error}). Rendering placement-only board.")
            routed = candidate
        else:
            routed = work / "routed.kicad_pcb"

        out_png = args.out_dir / f"{name}.png"
        render_board(routed, out_png, DEFAULT_KICAD_CLI)
        print(f"  score={result.score:.1f} drc={result.drc_violations} len={result.trace_length_mm:.1f}mm  ->  {out_png}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
