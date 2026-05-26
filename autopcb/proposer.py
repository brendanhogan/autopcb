"""Proposer: given current placements + history + score, suggest the next move.

The loop calls propose() once per iteration. The proposer returns a single
component move (ref, new x, y, rot) which the loop applies, evaluates, and
keeps or reverts based on the score change.

ClaudeProposer uses Anthropic tool use for structured output and prompt
caching for the static context (board outline, component list, adjacency).
The dynamic per-iteration context (current placements, recent history) goes
in the user message uncached, since it changes every step.
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from .placements import (
    BoardOutline,
    Placement,
    get_footprint_types,
    get_signal_adjacency,
    load_pcb,
)


DEFAULT_MODEL = "claude-sonnet-4-6"
HISTORY_WINDOW = 12  # recent iterations shown in the move log
REJECTED_WINDOW = 25  # rejected (ref, x, y) tuples to forbid repeats from

# Per-violation cost weights (must match autopcb.eval). Repeated here so the
# proposer prompt can correctly compute "what fraction of score is DRC?".
VIA_PENALTY_MM = 5.0
DRC_PENALTY_MM = 20.0
UNCONNECTED_PENALTY_MM = 200.0


@dataclass
class Operation:
    """A single component placement change. A Move is a list of these
    applied atomically."""
    ref: str
    x_mm: float
    y_mm: float
    rot_deg: float


@dataclass
class Move:
    """One or more component placement changes applied as a single step.

    operations=[one]   -> simple translate / rotate
    operations=[a, b]  -> swap, group nudge, or any other 2-component edit
    operations=[a..n]  -> shift / spread / row reorganization
    """
    operations: list[Operation]
    reasoning: str = ""

    @property
    def ref(self) -> str:
        """Compact label for logs: comma-joined refs."""
        return ",".join(o.ref for o in self.operations)

    def apply(self, placements: list[Placement]) -> list[Placement]:
        by_ref = {o.ref: o for o in self.operations}
        unknown = set(by_ref) - {p.ref for p in placements}
        if unknown:
            raise ValueError(f"Move references unknown component(s): {sorted(unknown)}")
        out = []
        for p in placements:
            if p.ref in by_ref:
                o = by_ref[p.ref]
                out.append(Placement(ref=p.ref, x_mm=o.x_mm, y_mm=o.y_mm, rot_deg=o.rot_deg))
            else:
                out.append(p)
        return out


@dataclass
class HistoryEntry:
    iter: int
    move: dict           # serialized Move
    score_before: float
    score_after: float
    accepted: bool
    drc_before: int
    drc_after: int


class Proposer(ABC):
    @abstractmethod
    def propose(
        self,
        placements: list[Placement],
        history: list[HistoryEntry],
        current_score: float,
        score_breakdown: dict,
        best_score: float,
    ) -> Move:
        ...


# -------------------------------------------------------------------- Random

class RandomProposer(Proposer):
    """Baseline: pick a random component, jitter its position by N(0, sigma_mm)."""

    def __init__(self, board_outline: BoardOutline, sigma_mm: float = 2.0, seed: int = 0):
        import random as _random
        self.outline = board_outline
        self.sigma_mm = sigma_mm
        self.rng = _random.Random(seed)

    def propose(self, placements, history, current_score, score_breakdown, best_score) -> Move:
        p = self.rng.choice(placements)
        nx = max(self.outline.x_min + 1, min(self.outline.x_max - 1, p.x_mm + self.rng.gauss(0, self.sigma_mm)))
        ny = max(self.outline.y_min + 1, min(self.outline.y_max - 1, p.y_mm + self.rng.gauss(0, self.sigma_mm)))
        return Move(
            operations=[Operation(ref=p.ref, x_mm=nx, y_mm=ny, rot_deg=p.rot_deg)],
            reasoning="random jitter",
        )


# -------------------------------------------------------------------- Claude

PROPOSE_MOVE_TOOL = {
    "name": "propose_move",
    "description": (
        "Propose a single atomic edit to the PCB placement. Most edits are one "
        "component (operations list with one entry). When two components are "
        "blocking each other you can SWAP them by giving two entries with each "
        "ref taking the other's position. When several components should slide "
        "together (e.g. an entire row of connectors), give all of them with the "
        "same offset applied. Up to 6 operations per proposal. All resulting "
        "positions must stay at least 1 mm inside the board outline; rotations "
        "should be one of -90, 0, 90, or 180 degrees."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "reasoning": {
                "type": "string",
                "description": "One sentence: what kind of edit this is and why it helps.",
            },
            "operations": {
                "type": "array",
                "minItems": 1,
                "maxItems": 6,
                "description": (
                    "Each entry is one component placement change. Single-element list "
                    "for simple moves, two for swaps, more for group shifts."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string"},
                        "x_mm": {"type": "number"},
                        "y_mm": {"type": "number"},
                        "rot_deg": {"type": "number"},
                    },
                    "required": ["ref", "x_mm", "y_mm", "rot_deg"],
                },
            },
        },
        "required": ["reasoning", "operations"],
    },
}


def _build_static_context(
    outline: BoardOutline,
    refs: list[str],
    types: dict[str, str],
    adjacency: dict[str, set[str]],
) -> str:
    """The cacheable header sent every iteration."""
    lines = []
    lines.append("You are optimizing the placement of components on a printed circuit board.")
    lines.append("")
    lines.append("Score (lower is better):")
    lines.append(f"  trace_length_mm + {VIA_PENALTY_MM} * vias + {DRC_PENALTY_MM} * DRC_violations + {UNCONNECTED_PENALTY_MM} * unconnected_nets")
    lines.append("")
    lines.append("STRATEGY DEPENDS ON WHICH COST DOMINATES — check the breakdown shown every")
    lines.append("iteration before deciding what to do.")
    lines.append("  - If DRC violations dominate (typical at score > 1000): components are")
    lines.append("    OVERLAPPING or too crowded. SPREAD THEM APART. Move components AWAY from")
    lines.append("    cluttered regions. Do NOT cluster connected components together yet —")
    lines.append("    that just creates more overlap.")
    lines.append("  - If unconnected_nets > 0: the autorouter couldn't reach some pads.")
    lines.append("    Usually means a component is stuck in a corner or boxed in. Move it to")
    lines.append("    a clearer area, even if it's farther from its neighbors.")
    lines.append("  - Only AFTER DRC is near zero and nothing is unconnected, switch to")
    lines.append("    'minimize trace length' by gently pulling connected components closer.")
    lines.append("")
    lines.append("CRITICAL RULES:")
    lines.append("  1. NO-OP CHECK: do NOT propose moving a component to within 1mm of its")
    lines.append("     CURRENT position (shown to you every iteration). That's wasted work.")
    lines.append("     If you think a component is already well-placed, propose a different one.")
    lines.append("  2. Each iteration: ONE atomic edit, which is a list of 1-6 placement changes.")
    lines.append("     - 1 op: simple translate/rotate.")
    lines.append("     - 2 ops: a SWAP (two components exchange positions). Use this when")
    lines.append("       single-component moves keep getting rejected — it escapes local traps.")
    lines.append("     - 3-6 ops: a GROUP SHIFT (slide several components by the same offset)")
    lines.append("       or rearrange a row of connectors all at once.")
    lines.append("  3. ADAPTIVE STRATEGY: if the recent move log shows 2+ rejected attempts on")
    lines.append("     the same component, STOP trying that component with single moves. Either")
    lines.append("     swap it with a neighbor or move on to a different component entirely.")
    lines.append("  4. Read the CURRENT placements before reasoning. The layout may be random")
    lines.append("     scatter, not anything resembling a real PCB.")
    lines.append("  5. Reason briefly (one sentence). Long reasoning rarely yields better moves.")
    lines.append("")
    lines.append(f"Board outline (mm): x in [{outline.x_min:.2f}, {outline.x_max:.2f}], "
                 f"y in [{outline.y_min:.2f}, {outline.y_max:.2f}]")
    lines.append("Positions must be at least 1 mm inside this rectangle.")
    lines.append(f"Board size: {outline.width:.1f}mm wide x {outline.height:.1f}mm tall.")
    lines.append("")
    lines.append("Components on this board:")
    for ref in refs:
        ft = types.get(ref, "?")
        # Strip the library prefix so the type is more readable
        ft_short = ft.split(":", 1)[1] if ":" in ft else ft
        neighbors = sorted(adjacency.get(ref, set()))
        nbr_str = ",".join(neighbors) if neighbors else "(no signal connections)"
        lines.append(f"  {ref:5s}  {ft_short[:48]:48s}  ->  {nbr_str}")
    return "\n".join(lines)


def _format_placements(placements: list[Placement]) -> str:
    rows = [f"  {p.ref:6s} x={p.x_mm:7.2f} y={p.y_mm:7.2f} rot={p.rot_deg:6.1f}" for p in placements]
    return "\n".join(rows)


def _format_history(history: list[HistoryEntry], window: int = HISTORY_WINDOW) -> str:
    if not history:
        return "  (none — this is the first iteration)"
    recent = history[-window:]
    rows = []
    for h in recent:
        verdict = "KEEP" if h.accepted else "REVERT"
        m = h.move
        ops = m.get("operations") or []
        if len(ops) == 1:
            o = ops[0]
            move_str = f"move {o['ref']} to ({o['x_mm']:.1f},{o['y_mm']:.1f},rot={o['rot_deg']:.0f})"
        else:
            move_str = "edit " + " ; ".join(
                f"{o['ref']}->({o['x_mm']:.1f},{o['y_mm']:.1f},{o['rot_deg']:.0f})" for o in ops
            )
        rows.append(
            f"  iter {h.iter:3d}: {move_str}  "
            f"-> score {h.score_before:.0f} -> {h.score_after:.0f} "
            f"(drc {h.drc_before}->{h.drc_after})  [{verdict}]"
        )
    return "\n".join(rows)


class ClaudeProposer(Proposer):
    def __init__(
        self,
        baseline_pcb: Path,
        model: str = DEFAULT_MODEL,
        max_tokens: int = 1024,
        playbook_path: Optional[Path] = None,
    ):
        import anthropic
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError("ANTHROPIC_API_KEY not set in environment.")
        self.client = anthropic.Anthropic()
        self.model = model
        self.max_tokens = max_tokens

        tree = load_pcb(baseline_pcb)
        from .placements import get_board_outline, get_placements
        self.outline = get_board_outline(tree)
        baseline_placements = get_placements(tree)
        self.refs = [p.ref for p in baseline_placements]
        self.types = get_footprint_types(tree)
        self.adjacency = get_signal_adjacency(tree)

        playbook = ""
        if playbook_path is None:
            # Default: look for playbook.md at the project root (parent of this package).
            playbook_path = Path(__file__).resolve().parent.parent / "playbook.md"
        if playbook_path.exists():
            playbook = playbook_path.read_text()
        self._static_context = _build_static_context(self.outline, self.refs, self.types, self.adjacency)
        if playbook:
            self._static_context += (
                "\n\nPlaybook — lessons from prior runs (use these as priors but trust the "
                "current state more than any specific advice):\n\n" + playbook
            )

    def propose(
        self,
        placements: list[Placement],
        history: list[HistoryEntry],
        current_score: float,
        score_breakdown: dict,
        best_score: float,
    ) -> Move:
        # Cost contribution per component of the score, in mm-equivalent units.
        len_cost  = float(score_breakdown.get("len", 0))
        via_cost  = VIA_PENALTY_MM * float(score_breakdown.get("vias", 0))
        drc_cost  = DRC_PENALTY_MM * float(score_breakdown.get("drc", 0))
        unc_cost  = UNCONNECTED_PENALTY_MM * float(score_breakdown.get("unconnected", 0))
        total     = max(len_cost + via_cost + drc_cost + unc_cost, 1e-9)
        def pct(x: float) -> str:
            return f"{100 * x / total:5.1f}%"
        breakdown_block = (
            f"  trace length:    {len_cost:7.1f}  ({pct(len_cost)})\n"
            f"  via penalty:     {via_cost:7.1f}  ({pct(via_cost)})\n"
            f"  DRC penalty:     {drc_cost:7.1f}  ({pct(drc_cost)}) "
            f"[{int(score_breakdown.get('drc', 0))} violations x {DRC_PENALTY_MM:.0f}mm]\n"
            f"  unconnected:     {unc_cost:7.1f}  ({pct(unc_cost)}) "
            f"[{int(score_breakdown.get('unconnected', 0))} nets x {UNCONNECTED_PENALTY_MM:.0f}mm]"
        )

        # Determine dominant cost for explicit guidance.
        dominant = max(
            [("DRC overlaps", drc_cost),
             ("unconnected nets", unc_cost),
             ("trace length", len_cost)],
            key=lambda x: x[1],
        )[0]

        # Build rejected-moves set so we can warn about repeats. Round positions
        # to 1mm so "almost identical" moves are also caught.
        rejected_rows: list[str] = []
        for h in history:
            if h.accepted:
                continue
            ops = h.move.get("operations") or []
            parts = [
                f"{o['ref']}({round(float(o['x_mm']), 0):.0f},{round(float(o['y_mm']), 0):.0f},{round(float(o['rot_deg']), 0):.0f})"
                for o in ops
            ]
            rejected_rows.append("  " + " ; ".join(parts))
        rejected_rows = rejected_rows[-REJECTED_WINDOW:]
        rejected_block = "  (none)" if not rejected_rows else "\n".join(rejected_rows)

        # Which components have been touched recently (so the model can consider
        # something it hasn't tried).
        recently_moved: set[str] = set()
        for h in history[-HISTORY_WINDOW:]:
            for o in h.move.get("operations") or []:
                recently_moved.add(o["ref"])
        not_recent = [r for r in self.refs if r not in recently_moved]

        user_block = (
            f"=== Iteration {len(history)} ===\n"
            f"Current score: {current_score:.1f}    (best so far: {best_score:.1f})\n\n"
            f"Cost breakdown (mm-equivalent units):\n{breakdown_block}\n\n"
            f"DOMINANT COST: {dominant}\n\n"
            f"Current placements:\n{_format_placements(placements)}\n\n"
            f"Recent move log (last {HISTORY_WINDOW}):\n{_format_history(history, HISTORY_WINDOW)}\n\n"
            f"Recently rejected moves — DO NOT propose these again (or anything within 3mm):\n{rejected_block}\n\n"
            f"Components NOT touched in last {HISTORY_WINDOW} moves: {not_recent}\n\n"
            "Propose the next move. Remember:\n"
            "  - Match your strategy to the dominant cost above.\n"
            "  - Do not repeat a rejected move.\n"
            "  - Brief reasoning only (one sentence).\n"
        )

        resp = self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            tools=[PROPOSE_MOVE_TOOL],
            tool_choice={"type": "tool", "name": "propose_move"},
            system=[
                {
                    "type": "text",
                    "text": self._static_context,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_block}],
        )

        for block in resp.content:
            if getattr(block, "type", None) == "tool_use" and block.name == "propose_move":
                args = block.input
                ops_in = args.get("operations") or []
                if not ops_in:
                    # Defensive: older prompt format with a single ref/x/y/rot at top level.
                    ops_in = [{
                        "ref": args["ref"],
                        "x_mm": args["x_mm"],
                        "y_mm": args["y_mm"],
                        "rot_deg": args["rot_deg"],
                    }]
                operations = [
                    Operation(
                        ref=str(o["ref"]),
                        x_mm=float(o["x_mm"]),
                        y_mm=float(o["y_mm"]),
                        rot_deg=float(o["rot_deg"]),
                    )
                    for o in ops_in
                ]
                return Move(operations=operations, reasoning=str(args.get("reasoning", "")))
        raise RuntimeError(f"Model did not call propose_move. Raw response:\n{resp}")
