# AutoPCB

**An auto-research-style loop, applied to physical hardware design.**

The pattern is simple: *LLM proposes a change → automated eval scores it →
keep or revert → repeat*. It can run hundreds of experiments overnight and
find real improvements with zero human oversight. It works anywhere you have
a fast, deterministic evaluator and a scalar metric.

We applied it to **PCB component placement**, the first domain in physical
electronic design where the eval is exact enough for the loop to climb.

---

## TL;DR

Starting from a *random scatter* of components on a real vacuum-tube preamp
PCB, a Sonnet 4.6 loop drops the composite score from **11,123 → 1,640
in 300 iterations (40 minutes wall-clock, ~$1.20 in API)**, beating a
random-jitter baseline by **49%** and landing **5.8× over the human-designed
reference** layout.

| Proposer | Iters | Start | End | DRC violations |
|----------|------:|------:|----:|---------------:|
| Random jitter | 300 | 11,123 | 3,224 | 107 |
| **Claude Sonnet 4.6 (v3: multi-move + playbook)** | **300** | **11,123** | **1,640** | **61** |
| Human-designed baseline (target) | — | — | 283 | 6 |

![score trajectory](experiments/v3_comparison.png)

The trajectory is the kind of curve you'd want to see: fast initial descent
(both proposers nuke obvious overlaps), then a longer tail where the LLM keeps
finding refinements that random can't.

> **Note on weights.** The v3 score uses a soft DRC penalty of 20 mm per
> violation (down from 50 mm in earlier runs), so trace length becomes a
> relevant gradient before DRC reaches zero. Earlier runs (v2 prompt, 50 iter,
> DRC=50 weight) ended around 5,716 — equivalent to ~2,096 under v3 weights,
> so v3 is a real ~22% improvement on top of the weight change.

---

## What changes during a run

| Stage | Render |
|------|--------|
| **Initial random scatter** — components placed uniformly within the board outline, with no regard for connectivity. C2 hangs off the edge; P3/P7 collide with R2; the tube socket (U1) overlaps the electrolytic cap. **Score: 11,123 — 459 DRC violations.** | ![random init](assets/v3/random_init.png) |
| **Claude v3's best, iter 300** — the loop pulled U1 into the center, pushed C1 (the big electrolytic) to its right, slid C2 down to the bottom edge, lined the resistors along the left side, and pushed the pin headers out to the perimeter. **Score: 1,640 — 61 DRC violations.** | ![claude best](assets/v3/claude_best.png) |
| **Human-designed reference** — the original ecc83-pp_v2 layout from KiCad's demo set. Tight, centered, every component snapped to a grid. **Score: 283 — 6 DRC violations.** | ![human baseline](assets/v3/baseline.png) |

---

## How it works

```
        ┌────────────────────────────┐
        │  random_placements_in()    │   one-time
        │  scatter components inside │
        │  board outline             │
        └─────────────┬──────────────┘
                      │
            ┌─────────▼──────────┐
            │  Claude proposes   │   ◄─── system prompt + playbook (cached)
            │  ONE move (ref,    │       user msg: cost breakdown +
            │  x, y, rot)        │       current state + rejected list
            └─────────┬──────────┘
                      │
        ┌─────────────▼─────────────┐
        │  Apply move →             │
        │  export Specctra DSN →    │
        │  FreeRouting (1.9.0 jar)  │
        │  → import SES →           │   ~4s per eval
        │  → kicad-cli pcb drc →    │
        │  → compute score          │
        └─────────────┬─────────────┘
                      │
        ┌─────────────▼──────────────┐
        │ score < current?           │
        │   YES → keep, update best  │
        │   NO  → revert             │
        │ log to records.jsonl       │
        └─────────────┬──────────────┘
                      │
                      └────── back to Claude with updated history
```

**Score formula** (lower = better):

```
score = trace_length_mm
      + 5   × via_count
      + 20  × placement_DRC_violations    ← dominant cost from random starts
      + 200 × unconnected_nets
```

**Why these specific tools.** KiCad 10's `kicad-cli` no longer exposes Specctra
DSN export, so we bridge through KiCad's bundled Python (`pcbnew.ExportSpecctraDSN`)
via a small worker script. FreeRouting 2.x is broken on this input (infinite
recursion in `PolylineTrace.combine`); 1.9.0 routes in 0.1s. The autorouter's
confirmation dialog steals focus by default — `-dct 0` skips it and
`-Dapple.awt.UIElement=true` hides the Dock icon, so 50 routing iterations
run completely invisibly.

---

## The eval was the hard part

Before building the LLM loop, we ran a **perturbation sweep** to verify the
evaluation actually correlates with placement quality. Without that, the whole
loop is dead on arrival: a noisy autorouter would mean a "good" move scores
worse than a "bad" one just from routing variance.

We jittered every component on the human baseline by Gaussian noise of magnitude
σ ∈ {0, 0.1, 0.5, 1, 2, 5} mm and re-evaluated. 60 trials total.

![score vs sigma](experiments/full_sweep/score_vs_sigma.png)

Key findings:

1. **Score is sharply monotonic in σ in the small-perturbation regime.** A 0.1mm
   jitter triples the score (463 → 1,353). A 1mm jitter sends it to 3,000+. This
   is the regime the LLM operates in, and the signal-to-noise is 2–10×.
2. **Trace length is a useless metric on its own** — flat ~163mm regardless of
   placement quality, because the autorouter just zigzags more to fit. The real
   signal is **DRC violation count**, which scales cleanly with σ.
3. **No layout is ever DRC-clean** — even the hand-laid baseline has 6 violations.
   A hard "must pass DRC" rule would have killed every run. The soft additive
   penalty is the right design.

Run it yourself: `python scripts/perturbation_sweep.py --baseline boards/baseline.kicad_pcb --freerouting tools/freerouting.jar --out experiments/sweep --sigmas 0 0.1 0.5 1 2 5 --trials 10`

---

## The Playbook

After every loop run, a second LLM call reads the move log and distills 2–5
transferable lessons into `playbook.md`. Future runs load that file as part of
the proposer's system prompt, so the system accumulates strategy knowledge
across sessions without retraining anything.

This is the cool part — it's *cross-run memory*. The LLM gets better at PCB
placement the more it does it, and you can read its working theories in
plain English.

Real entries from the v3 run (which had v2's lessons already in its prompt):

> - When DRC violations dominate the score, prioritize moving large or
>   highly-connected hub components (e.g., U1) to the board center early — a
>   single such move can yield the largest score drops and unblocks subsequent
>   improvements for surrounding components.
> - Repeatedly proposing moves for the same congested component (e.g., R3 was
>   proposed ~10 times in a row with mostly REVERTs) wastes iterations; after
>   2-3 consecutive REVERTs for a component, switch focus or try a swap.
> - **Swap moves (repositioning two components simultaneously) rarely
>   outperformed single-component moves in this run; when DRC is high, prefer
>   direct moves of the most-overlapping component to a clearly open region.**

That last bullet is striking: it's Claude critiquing its own use of the
multi-component swap tool we added in v3, and recommending a different
strategy for future runs. The next run will read that and adjust.

Generate after a run: `python scripts/update_playbook.py --records experiments/<run>/records.jsonl --summary experiments/<run>/summary.json`

---

## Repository layout

```
autopcb/
  placements.py        S-expr parsing / mutation of .kicad_pcb files
  eval.py              the score pipeline: route + DRC + measure
  proposer.py          Random + Claude proposers, prompt construction
  kicad_worker.py      bridge to KiCad's bundled Python 3.9 (pcbnew)
scripts/
  perturbation_sweep.py    Phase-0 eval-validation experiment
  loop.py                  the loop itself
  analyze_sweep.py         go/no-go report on a sweep
  plot_loop.py             trajectory plot for one run
  compare_loops.py         side-by-side trajectory comparison
  render_boards.py         3D PNGs of any board(s)
  update_playbook.py       distill lessons after a run
boards/
  baseline.kicad_pcb       the ecc83 push-pull preamp from KiCad demos
tools/
  freerouting.jar          → freerouting-1.9.0.jar (2.x is broken)
experiments/
  full_sweep/              the 60-trial perturbation experiment
  loop_random50/           50-iter random baseline (old weights)
  loop_claude_v2/          50-iter Claude run (old weights, single-move)
  loop_random_300/         300-iter random baseline (v3 weights)
  loop_claude_v3_300/      300-iter Claude run (v3: multi-move + new weights)
playbook.md              cross-run lessons (grows with each run)
```

---

## Run it

Prereqs (macOS):
```bash
brew install --cask kicad   # needs sudo; install KiCad 10+
brew install openjdk        # for FreeRouting

python -m venv .venv && .venv/bin/pip install -r requirements.txt

# FreeRouting jar (not committed — third-party GPL, ~4.8MB)
mkdir -p tools
curl -L -o tools/freerouting-1.9.0.jar \
    https://github.com/freerouting/freerouting/releases/download/v1.9.0/freerouting-1.9.0.jar
ln -sf freerouting-1.9.0.jar tools/freerouting.jar
# Note: avoid FreeRouting 2.x — it infinite-recurses on small boards.

export ANTHROPIC_API_KEY="sk-ant-..."
```

The whole pipeline:
```bash
# 1. Phase 0 — validate the eval signal (10 minutes)
.venv/bin/python scripts/perturbation_sweep.py \
    --baseline boards/baseline.kicad_pcb \
    --freerouting tools/freerouting.jar \
    --out experiments/sweep --sigmas 0 0.1 0.5 1 2 5 --trials 10

# 2. The loop (7 minutes, ~$0.20)
.venv/bin/python scripts/loop.py \
    --baseline boards/baseline.kicad_pcb \
    --freerouting tools/freerouting.jar \
    --out experiments/run_$(date +%Y%m%d_%H%M%S) \
    --iters 50 --seed 0 --proposer claude

# 3. Distill lessons into the playbook
.venv/bin/python scripts/update_playbook.py \
    --records experiments/run_.../records.jsonl \
    --summary experiments/run_.../summary.json

# 4. Render the result
.venv/bin/python scripts/render_boards.py \
    --claude-best experiments/run_.../best.kicad_pcb
```

---

## What's next

- **More seeds.** N=1 isn't science. Need 3–5 seeds with confidence intervals.
- **Longer runs.** Claude's trajectory was still descending at iter 50.
  Does it plateau, or reach baseline-quality with 200 iter?
- **Multi-component moves.** The current proposer can only nudge one component.
  Letting it "swap two components" or "shift a row" could unlock bigger drops.
- **Random restarts.** Detect local minima (no accepts in last N iter), reset to
  a perturbation of the current best.
- **Bigger boards.** ecc83 has 15 footprints; modern boards have hundreds. Does
  this approach scale, or does the prompt explode and the model lose track?
- **Beyond PCBs.** Same loop pattern works wherever you have a fast deterministic
  eval and a scalar metric: mechanical CAD assemblies, MEP routing, IC floorplanning.

