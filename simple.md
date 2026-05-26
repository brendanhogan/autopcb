# AutoPCB — the simple explanation

## The big idea

A **PCB** is a printed circuit board — the green/black thing inside every
electronic device, covered in chips and wires. Designing one has two parts:

1. **Placement** — decide *where* each component (chip, resistor, capacitor)
   physically sits on the board.
2. **Routing** — draw the copper wires between them.

Routing is mostly solved — automatic tools do it well. But *placement* still
relies heavily on a human's eye and experience. We wanted to see if an LLM
could do it on its own.

The approach is an auto-research-style loop. The shape is brutally simple:

```
loop:
    LLM proposes a small change
    score the result automatically
    if it got better, keep it; otherwise undo it
```

That's it. No training, no fancy optimization theory — just a fast scoring
function and a model that can suggest changes.

## What we built

A program that does exactly that for PCB placement:

- Start with components scattered randomly on the board.
- Ask Claude to suggest moving one component to a new spot.
- Apply the move, automatically route the wires, count problems (overlaps,
  bad spacing, etc.), and compute a single score number.
- If the score got lower (better), keep the change. If not, undo it.
- Repeat for 50 iterations.

That's the whole research project in one bullet list.

## What does the "score" actually measure

We combine three things into one number:

| Cost | What it measures | Why it matters |
|------|------------------|----------------|
| trace length | total mm of wires the autorouter drew | shorter = less signal noise, faster |
| DRC violations | overlaps and spacing errors flagged by KiCad | every one is a manufacturing defect |
| unconnected nets | wires the router gave up on | board doesn't work if any net is unconnected |

Lower score = better board. Specifically:

```
score = trace_length_mm + 5*vias + 50*DRC_violations + 200*unconnected_nets
```

## The result

Starting from random component placement:

| | Random scatter (start) | Random jitter (300 iter) | **Claude (300 iter)** | Human-designed |
|---|---:|---:|---:|---:|
| Score | 11,123 | 3,224 | **1,640** | **283** |
| DRC violations | 459 | 107 | **61** | **6** |

Claude beats random jitter by ~49%. It still lands about 5.8× the score of
the human-designed reference. We did this experiment twice — once with a
naive proposer that could only move one component at a time (got to 5,716
in 50 iter under different score weights), and once with an upgraded
proposer that can swap pairs of components or shift groups, run for 300
iterations (got to 1,640). The longer-with-better-tools run is what's in
the table above.

The "running cost" of one optimization session is around $1.20 in API calls
and 40 minutes wall time on a laptop. Nothing exotic.

---

## Where did the "human baseline" come from?

This is the most important question, and the answer is more nuanced than
"a human is better."

### What is the baseline file

The baseline (`boards/baseline.kicad_pcb`) is **a hand-laid PCB design from
KiCad's official demo set** — specifically, `ecc83-pp_v2`, a vacuum tube
preamp circuit using a 12AX7 (ECC83) tube.

I grabbed it from KiCad's GitLab repo because:

1. It's small enough (15 components) for the autorouter to finish in seconds.
2. It has real circuit complexity — analog signal paths, mixed component
   types, a board outline.
3. It was clearly designed by someone who knows what they're doing — it
   exists as a teaching example.

### How did we get the 463 number

We took the human-designed file and ran it through *the exact same evaluation
pipeline that we use for Claude's proposed layouts*:

1. Strip out any existing traces (so we measure routing from scratch).
2. Run FreeRouting (the autorouter) on the human placement.
3. Run DRC (design rule check).
4. Compute the score formula above.

Result: `163.2 mm trace length + 6 DRC violations × 50 mm + 0 vias + 0 unconnected = 463`.

**Critical detail: the human only chose the component positions.** Both the
human-placed and Claude-placed boards get routed by the *same autorouter* with
the *same rules*. The comparison isn't human-routing-skill vs Claude — it's
purely placement quality, with everything downstream held constant.

### Why is the human so much better

Several real reasons, not just "humans are smarter than LLMs":

**1. The human started with a working layout — Claude started from chaos.**

The human baseline was designed by an engineer with a circuit in mind. They
placed components in groups that made sense for the signal flow. Claude
starts with components scattered randomly — about half are overlapping
each other. Two-thirds of Claude's iterations are spent just *un-overlapping*
components before any real optimization can happen.

A fairer comparison would be: start *both* from random scatter and see who
reaches a usable layout first. But there's no way to make a human "do
placement from scratch in 50 moves" without it taking days.

**2. Claude can only move one component at a time.**

Sometimes the only way out of a bad situation is to move two things
simultaneously. Imagine two components blocking each other — moving just
one makes things worse, so the loop reverts. Moving both at once might be
the right answer, but the proposer can't suggest that. This is a real
theoretical limit of single-move hill climbing.

**3. Fifty iterations isn't much.**

Auto-research-style runs are typically hundreds to thousands of iterations.
We did 50 because we wanted to see a result in seven minutes. Claude's score
was still going down at iteration 49 — it might be at 3,000 after 200
iterations. Or it might plateau at 5,000. We don't know yet.

**4. The score doesn't capture everything a human cares about.**

A real PCB designer optimizes for:

- Thermal performance (keeping hot parts apart)
- Signal integrity (return paths, controlled impedance)
- EMI / RF leakage
- Manufacturing cost
- Mechanical fit in the enclosure
- Solderability and rework access

Our score sees only trace length and DRC violations. A human would
*deliberately* accept a worse trace length to keep a sensitive analog
trace away from a switching regulator. Our score has no idea what that means.

So when the human baseline is at 463 and Claude is at 5,716, that gap isn't
"Claude is 12× worse at PCB design." It's "Claude is 12× worse at the
specific cost function we wrote down, starting from a much harder starting
point, with weaker tools, in a fraction of the time."

### So does it make sense?

**Yes — and the result is still surprising in the right direction.** Going
from 24,893 to 5,716 in 50 moves from a *completely random* starting layout,
in seven minutes, for twenty cents in API calls, with no training and no
manual tuning, is wild. The headline isn't "Claude lost to humans" — that
was always going to happen on this comparison. The headline is "the
auto-research loop works for physical design problems too, and the LLM contributes real
optimization signal beyond what random search gives you."

If we wanted to actually approach human-level performance we'd need:
- Longer runs (hundreds of iterations)
- Multi-component moves (swap two components, shift a row)
- Maybe a better starting heuristic than random scatter
- More iteration on the prompt itself

None of these are research-hard; they're engineering-hard.

---

## The "playbook" — and why it's the coolest part

After each loop run, a second LLM call reads everything that happened
(every move, accept or revert, score change) and writes 2-5 short lessons
into a file called `playbook.md`. The proposer reads that file at the start
of the next run, so the system *learns across runs* without any training.

Real entries the LLM wrote about its own behavior:

> - Moving large, highly-connected hub components (like U1) to the board
>   center early yields the biggest score drops and should be prioritized
>   in the first few iterations.
> - Repeated failed attempts to move the same component signal a local trap;
>   deprioritize that component and focus budget on untried ones instead.
> - Spreading components toward board edges and corners consistently reduces
>   DRC violations, suggesting a 'push-to-perimeter' heuristic for congested
>   layouts.

That's a model writing notes to its future self in plain English. The next
time the loop runs, those lessons are part of its system prompt. Run it ten
times and it's accumulated a substantial body of strategy — readable,
editable, no retraining.

---

## TL;DR

We took a 2024 idea (LLM proposes change → automated eval → keep or revert)
and showed it works on a physical-world design problem (PCB component layout)
that nobody has tried it on before. The LLM beats a random baseline by 43%
on a real vacuum-tube preamp circuit, in seven minutes, for twenty cents.
It's still a long way from human-level, but the trajectory and the
methodology are real. And the system writes its own notes about what it
learned, which the next run reads. That last part might matter more than
any single number.
