"""Phase-0 experiment: does the eval signal correlate with placement quality?

For each sigma in SIGMAS_MM, generate N_TRIALS perturbed copies of a baseline
board, re-route and score each, and record results. Then plot score vs sigma
(mean + stddev) so we can eyeball:

  - Is the curve monotonically increasing? (Larger perturbation -> worse score)
  - Is intra-sigma variance smaller than inter-sigma variance? (Eval signal
    distinguishable from router noise?)
  - What fraction of trials produce DRC failures vs. sigma?

If the answer to all three is yes, the LLM loop is worth building. If no,
the autorouter is too noisy for the propose-eval-keep-or-revert pattern on this domain.

Usage:
  python scripts/perturbation_sweep.py \\
      --baseline boards/baseline.kicad_pcb \\
      --freerouting /path/to/freerouting.jar \\
      --out experiments/sweep_$(date +%Y%m%d_%H%M%S)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

# Allow running this script directly without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autopcb.eval import DEFAULT_KICAD_CLI, DEFAULT_KICAD_PYTHON, DEFAULT_JAVA, evaluate
from autopcb.placements import (
    clone_with_placements,
    get_placements,
    load_pcb,
    perturb,
)


SIGMAS_MM = [0.0, 0.1, 0.5, 1.0, 2.0, 5.0]
N_TRIALS = 20


def run_one_trial(
    baseline: Path,
    sigma_mm: float,
    seed: int,
    work_root: Path,
    freerouting_jar: Path,
    kicad_cli: str,
    kicad_python: str,
    java: str,
) -> dict:
    tree = load_pcb(baseline)
    base_placements = get_placements(tree)
    new_placements = perturb(base_placements, sigma_mm=sigma_mm, seed=seed)

    trial_dir = work_root / f"sigma_{sigma_mm}_seed_{seed}"
    trial_dir.mkdir(parents=True, exist_ok=True)
    candidate = trial_dir / "candidate.kicad_pcb"

    clone_with_placements(baseline, candidate, new_placements)
    result = evaluate(
        candidate, trial_dir, freerouting_jar,
        kicad_cli=kicad_cli, kicad_python=kicad_python, java=java,
    )

    record = {"sigma_mm": sigma_mm, "seed": seed, **result.to_dict()}
    return record


def summarize(records: list[dict]) -> dict:
    """Group records by sigma; compute per-bucket means/stddevs.

    We separate three things that matter for go/no-go:
      - route_success_rate: fraction of trials where FreeRouting produced anything
      - drc_clean_rate: of routed trials, fraction with zero placement-relevant DRCs
      - score / trace_length / drc_violations means and stddevs over routed trials
        (we want the signal even on non-DRC-clean boards)
    """
    by_sigma: dict[float, list[dict]] = {}
    for r in records:
        by_sigma.setdefault(r["sigma_mm"], []).append(r)
    summary = {}
    for sigma, rs in sorted(by_sigma.items()):
        routed = [r for r in rs if r["routed"]]
        drc_clean = [r for r in routed if r.get("drc_violations", 0) == 0]
        scores = [r["score"] for r in routed]
        lengths = [r["trace_length_mm"] for r in routed]
        drcs = [r["drc_violations"] for r in routed]
        summary[sigma] = {
            "n_total": len(rs),
            "n_routed": len(routed),
            "route_success_rate": len(routed) / len(rs) if rs else 0.0,
            "n_drc_clean": len(drc_clean),
            "drc_clean_rate": len(drc_clean) / len(routed) if routed else 0.0,
            "score_mean": statistics.mean(scores) if scores else None,
            "score_stdev": statistics.pstdev(scores) if len(scores) > 1 else None,
            "trace_length_mean": statistics.mean(lengths) if lengths else None,
            "trace_length_stdev": statistics.pstdev(lengths) if len(lengths) > 1 else None,
            "drc_mean": statistics.mean(drcs) if drcs else None,
            "drc_stdev": statistics.pstdev(drcs) if len(drcs) > 1 else None,
        }
    return summary


def maybe_plot(summary: dict, out_path: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not available, skipping plot")
        return

    sigmas = sorted(summary.keys())

    def _series(key_mean, key_std=None):
        xs, ms, sds = [], [], []
        for s in sigmas:
            m = summary[s].get(key_mean)
            if m is None:
                continue
            xs.append(s)
            ms.append(m)
            sds.append(summary[s].get(key_std) or 0.0 if key_std else 0.0)
        return xs, ms, sds

    fig, ((ax_score, ax_len), (ax_drc, ax_pass)) = plt.subplots(2, 2, figsize=(12, 8))

    xs, ms, sds = _series("score_mean", "score_stdev")
    if xs:
        ax_score.errorbar(xs, ms, yerr=sds, marker="o", capsize=4)
    ax_score.set_xlabel("perturbation sigma (mm)")
    ax_score.set_ylabel("composite score (lower = better)")
    ax_score.set_title("Score vs perturbation magnitude")
    ax_score.grid(True, alpha=0.3)

    xs, ms, sds = _series("trace_length_mean", "trace_length_stdev")
    if xs:
        ax_len.errorbar(xs, ms, yerr=sds, marker="o", capsize=4, color="C2")
    ax_len.set_xlabel("perturbation sigma (mm)")
    ax_len.set_ylabel("total trace length (mm)")
    ax_len.set_title("Trace length vs perturbation magnitude")
    ax_len.grid(True, alpha=0.3)

    xs, ms, sds = _series("drc_mean", "drc_stdev")
    if xs:
        ax_drc.errorbar(xs, ms, yerr=sds, marker="o", capsize=4, color="C3")
    ax_drc.set_xlabel("perturbation sigma (mm)")
    ax_drc.set_ylabel("placement-relevant DRC violations")
    ax_drc.set_title("DRC violations vs perturbation magnitude")
    ax_drc.grid(True, alpha=0.3)

    route_rates = [summary[s]["route_success_rate"] for s in sigmas]
    clean_rates = [summary[s]["drc_clean_rate"] for s in sigmas]
    ax_pass.plot(sigmas, route_rates, marker="s", color="C0", label="route success")
    ax_pass.plot(sigmas, clean_rates, marker="^", color="C1", label="DRC-clean (of routed)")
    ax_pass.set_xlabel("perturbation sigma (mm)")
    ax_pass.set_ylabel("rate")
    ax_pass.set_ylim(-0.05, 1.05)
    ax_pass.set_title("Routability vs perturbation magnitude")
    ax_pass.legend()
    ax_pass.grid(True, alpha=0.3)

    fig.tight_layout()
    fig.savefig(out_path, dpi=140)
    print(f"plot -> {out_path}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True, help="Known-good .kicad_pcb")
    parser.add_argument("--freerouting", type=Path, required=True, help="FreeRouting JAR")
    parser.add_argument("--out", type=Path, required=True, help="Output directory")
    parser.add_argument("--kicad-cli", default=DEFAULT_KICAD_CLI)
    parser.add_argument("--kicad-python", default=DEFAULT_KICAD_PYTHON)
    parser.add_argument("--java", default=DEFAULT_JAVA)
    parser.add_argument("--sigmas", type=float, nargs="+", default=SIGMAS_MM)
    parser.add_argument("--trials", type=int, default=N_TRIALS)
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    log_path = args.out / "records.jsonl"
    log_file = open(log_path, "w")

    t0 = time.time()
    for sigma in args.sigmas:
        for seed in range(args.trials):
            print(f"[{time.time() - t0:7.1f}s] sigma={sigma:5.2f} seed={seed:2d}", flush=True)
            rec = run_one_trial(
                args.baseline, sigma, seed, args.out / "work",
                args.freerouting, args.kicad_cli, args.kicad_python, args.java,
            )
            records.append(rec)
            log_file.write(json.dumps(rec) + "\n")
            log_file.flush()
            print(
                f"  score={rec['score']:.2f} drc={rec['drc_violations']} "
                f"len={rec['trace_length_mm']:.1f}mm vias={rec['via_count']} "
                f"runtime={rec['total_runtime_s']:.1f}s"
            )
    log_file.close()

    summary = summarize(records)
    with open(args.out / "summary.json", "w") as f:
        json.dump(summary, f, indent=2)
    print(json.dumps(summary, indent=2))

    maybe_plot(summary, args.out / "score_vs_sigma.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
