# AutoPCB Playbook

Lessons distilled from each loop run. The proposer reads this file at
the start of every run and includes it as part of its system context.

## claude_v2_seed0 (2026-05-26 10:47)

Start score: 24893, final: 5716, best: 5716, accept rate: 32%, iters: 50

- Moving large, highly-connected hub components (like U1) to the board center early yields the biggest score drops and should be prioritized in the first few iterations.
- Relocating large passive components (capacitors, connectors) to the board periphery or corners produces outsized DRC reductions, so target them after the hub component is placed.
- Rotation changes alone (e.g., flipping C2 between 0° and -90°) rarely improve scores when the component's position is already causing overlap—always pair rotation changes with a meaningful position shift.
- Repeated failed attempts to move the same component (C2 was tried 6+ times and always reverted) signal a local trap; deprioritize that component and focus budget on untried ones instead.
- Spreading components toward board edges and corners (as done successfully with P5, P7, R1, P1) consistently reduces DRC violations, suggesting a 'push-to-perimeter' heuristic for congested layouts.

## claude_v3_300iter_seed0 (2026-05-26 15:03)

Start score: 11123, final: 1640, best: 1640, accept rate: 10%, iters: 300

- When DRC violations dominate the score, prioritize moving large or highly-connected hub components (e.g., U1) to the board center early, as this single move can yield the largest score drops and unblocks subsequent improvements for surrounding components.
- Moving a single high-density connector or large component (like P2) to an open corner can cause dramatic DRC reductions (e.g., Δ-3272 in one step), so always consider relocating the most spatially-demanding unplaced component to the emptiest board region before fine-tuning clusters.
- Repeatedly proposing moves for the same congested component (e.g., R3 was proposed ~10 times in a row with mostly REVERTs) wastes iterations; after 2-3 consecutive REVERTs for a component, switch focus to a different component or try a swap instead of a direct move.
- Large components with wide footprints (e.g., axial capacitors like C2) should be moved to the board periphery or bottom edge early, as leaving them near the center causes cascading DRC violations that block improvement for many surrounding components.
- Swap moves (repositioning two components simultaneously) rarely outperformed single-component moves in this run; when DRC is high, prefer direct moves of the most-overlapping component to a clearly open region rather than swaps, which tend to just redistribute congestion.

