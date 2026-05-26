"""Read a perturbation sweep's records.jsonl and emit a go/no-go report.

Three quantitative tests for whether the eval signal is usable as a fitness
function for the optimization loop:

  1. Monotonicity: does score_mean strictly increase with sigma?
  2. Signal vs noise: is the gap between consecutive sigma buckets larger
     than the within-bucket stddev? (Crude SNR > 1 check.)
  3. Routability: at the operating sigma the loop will work in (small jitters),
     does the autorouter succeed reliably enough that wasted-eval rate is
     tolerable (>= 80% route success)?

Pass all three -> green light for the LLM loop. Fail any -> reconsider.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path


def load_records(records_path: Path) -> list[dict]:
    return [json.loads(line) for line in open(records_path) if line.strip()]


def group_by_sigma(records: list[dict]) -> dict[float, list[dict]]:
    out: dict[float, list[dict]] = {}
    for r in records:
        out.setdefault(r["sigma_mm"], []).append(r)
    return out


def report(records: list[dict]) -> str:
    groups = group_by_sigma(records)
    sigmas = sorted(groups.keys())
    lines: list[str] = []

    lines.append("=" * 72)
    lines.append("PERTURBATION SWEEP — GO/NO-GO REPORT")
    lines.append("=" * 72)
    lines.append(f"sigmas tested: {sigmas}")
    lines.append(f"total trials: {len(records)}")
    lines.append("")
    lines.append(f"{'sigma':>8} {'n':>4} {'route%':>7} {'score_mean':>12} {'score_std':>11} {'drc_mean':>9} {'len_mean':>9}")
    lines.append("-" * 72)

    per_bucket = {}
    for s in sigmas:
        rs = groups[s]
        routed = [r for r in rs if r["routed"]]
        scores = [r["score"] for r in routed]
        lengths = [r["trace_length_mm"] for r in routed]
        drcs = [r["drc_violations"] for r in routed]
        m = statistics.mean(scores) if scores else None
        sd = statistics.pstdev(scores) if len(scores) > 1 else 0.0
        dm = statistics.mean(drcs) if drcs else None
        lm = statistics.mean(lengths) if lengths else None
        per_bucket[s] = {"n": len(rs), "n_routed": len(routed), "score_mean": m,
                        "score_std": sd, "drc_mean": dm, "length_mean": lm}
        route_pct = 100 * len(routed) / len(rs) if rs else 0
        m_s = f"{m:.1f}" if m is not None else "—"
        dm_s = f"{dm:.1f}" if dm is not None else "—"
        lm_s = f"{lm:.1f}" if lm is not None else "—"
        lines.append(f"{s:>8.2f} {len(rs):>4d} {route_pct:>6.0f}% {m_s:>12} {sd:>11.1f} {dm_s:>9} {lm_s:>9}")
    lines.append("")

    # Test 1: monotonicity
    valid = [(s, per_bucket[s]["score_mean"]) for s in sigmas if per_bucket[s]["score_mean"] is not None]
    monotonic = all(valid[i][1] < valid[i + 1][1] for i in range(len(valid) - 1))
    lines.append(f"[1] Monotonicity: score strictly increases with sigma? {'PASS' if monotonic else 'FAIL'}")
    if valid:
        lines.append("    sequence: " + " -> ".join(f"{v[1]:.1f}" for v in valid))

    # Test 2: SNR between consecutive non-zero sigmas
    snr_ok = True
    snr_details = []
    nonzero = [s for s in sigmas if s > 0 and per_bucket[s]["score_mean"] is not None]
    for i in range(len(nonzero) - 1):
        s_lo, s_hi = nonzero[i], nonzero[i + 1]
        gap = per_bucket[s_hi]["score_mean"] - per_bucket[s_lo]["score_mean"]
        noise = max(per_bucket[s_lo]["score_std"], per_bucket[s_hi]["score_std"])
        snr = gap / noise if noise > 0 else float("inf")
        snr_details.append(f"{s_lo}->{s_hi}: gap={gap:.1f} noise={noise:.1f} snr={snr:.2f}")
        if snr < 1.0:
            snr_ok = False
    lines.append(f"[2] Signal vs noise: consecutive-bucket SNR >= 1.0? {'PASS' if snr_ok else 'FAIL'}")
    for d in snr_details:
        lines.append(f"    {d}")

    # Test 3: routability at small sigma (use the smallest nonzero sigma as proxy)
    small = next((s for s in sigmas if s > 0), None)
    route_ok = True
    if small is not None:
        rate = per_bucket[small]["n_routed"] / per_bucket[small]["n"] if per_bucket[small]["n"] else 0
        route_ok = rate >= 0.8
        lines.append(f"[3] Routability at sigma={small}: rate={rate:.0%}, need >= 80%. "
                     f"{'PASS' if route_ok else 'FAIL'}")
    else:
        lines.append("[3] Routability: no nonzero-sigma data available.")

    lines.append("")
    lines.append("=" * 72)
    verdict = "GO" if (monotonic and snr_ok and route_ok) else "NO-GO"
    lines.append(f"VERDICT: {verdict}")
    if verdict == "GO":
        lines.append("  The eval signal is monotonic, distinguishable from noise, and")
        lines.append("  reliably produces a score. The LLM optimization loop is worth building.")
    else:
        lines.append("  The eval doesn't meet the criteria for a reliable fitness signal.")
        lines.append("  Inspect failing tests above and decide whether to:")
        lines.append("   - swap the autorouter for something less noisy,")
        lines.append("   - rebalance the scoring weights,")
        lines.append("   - or pick a smaller / different baseline board.")
    lines.append("=" * 72)

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None, help="Optional: write report to this path")
    args = parser.parse_args()

    records = load_records(args.records)
    txt = report(records)
    print(txt)
    if args.out:
        args.out.write_text(txt + "\n")
        print(f"\nreport -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
