"""Read, write, and perturb component placements in a KiCad .kicad_pcb file.

Uses S-expression parsing (via sexpdata) rather than the pcbnew Python bindings
so the orchestrator can run under any Python — pcbnew lives inside KiCad's
bundled interpreter and tying ourselves to it complicates dependency management.

A "placement" is a dict: {"ref": str, "x_mm": float, "y_mm": float, "rot_deg": float}.
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import sexpdata
from sexpdata import Symbol


@dataclass
class Placement:
    ref: str
    x_mm: float
    y_mm: float
    rot_deg: float


def _is_sym(node, name: str) -> bool:
    return isinstance(node, list) and node and isinstance(node[0], Symbol) and node[0].value() == name


def _find_first(node, name: str):
    if not isinstance(node, list):
        return None
    for child in node:
        if _is_sym(child, name):
            return child
    return None


def _find_all(node, name: str):
    if not isinstance(node, list):
        return []
    return [c for c in node if _is_sym(c, name)]


def _footprint_ref(fp_node) -> str | None:
    # The reference is stored as a (property "Reference" "U1" ...) entry in modern
    # KiCad files, or (fp_text reference "U1" ...) in older ones.
    for prop in _find_all(fp_node, "property"):
        if len(prop) >= 3 and prop[1] == "Reference":
            return prop[2]
    for txt in _find_all(fp_node, "fp_text"):
        if len(txt) >= 3 and isinstance(txt[1], Symbol) and txt[1].value() == "reference":
            return txt[2]
    return None


def load_pcb(path: Path):
    """Parse a .kicad_pcb file into its S-expression tree."""
    with open(path, "r") as f:
        return sexpdata.loads(f.read())


def dump_pcb(tree, path: Path) -> None:
    """Serialize an S-expression tree back to a .kicad_pcb file."""
    with open(path, "w") as f:
        f.write(sexpdata.dumps(tree))


def get_placements(tree) -> list[Placement]:
    """Return one Placement per footprint in the board."""
    placements: list[Placement] = []
    for fp in _find_all(tree, "footprint"):
        at = _find_first(fp, "at")
        if at is None:
            continue
        ref = _footprint_ref(fp)
        if ref is None:
            continue
        x = float(at[1])
        y = float(at[2])
        rot = float(at[3]) if len(at) > 3 else 0.0
        placements.append(Placement(ref=ref, x_mm=x, y_mm=y, rot_deg=rot))
    return placements


def set_placements(tree, placements: Iterable[Placement]) -> None:
    """Mutate the tree in place: update each footprint's (at x y rot) to match."""
    by_ref = {p.ref: p for p in placements}
    for fp in _find_all(tree, "footprint"):
        ref = _footprint_ref(fp)
        if ref is None or ref not in by_ref:
            continue
        p = by_ref[ref]
        at = _find_first(fp, "at")
        if at is None:
            continue
        at[1] = p.x_mm
        at[2] = p.y_mm
        if len(at) > 3:
            at[3] = p.rot_deg
        else:
            at.append(p.rot_deg)


def strip_traces(tree) -> int:
    """Remove all (segment ...) and (via ...) entries. Returns count removed.

    Routing artifacts must be cleared before re-running the autorouter, otherwise
    the router has to honor existing copper.
    """
    if not isinstance(tree, list):
        return 0
    removed = 0
    i = 0
    while i < len(tree):
        node = tree[i]
        if _is_sym(node, "segment") or _is_sym(node, "via") or _is_sym(node, "arc"):
            tree.pop(i)
            removed += 1
        else:
            i += 1
    return removed


def perturb(placements: list[Placement], sigma_mm: float, seed: int) -> list[Placement]:
    """Return a copy of placements with each (x, y) jittered by N(0, sigma_mm^2).

    Rotation is left untouched for this first sweep — we want to isolate the
    geometric sensitivity of the eval signal before adding angular degrees of freedom.
    """
    rng = random.Random(seed)
    out = []
    for p in placements:
        out.append(
            Placement(
                ref=p.ref,
                x_mm=p.x_mm + rng.gauss(0.0, sigma_mm),
                y_mm=p.y_mm + rng.gauss(0.0, sigma_mm),
                rot_deg=p.rot_deg,
            )
        )
    return out


def clone_with_placements(src_path: Path, dst_path: Path, placements: list[Placement]) -> None:
    """Read src_path, replace placements, strip traces, write to dst_path."""
    tree = load_pcb(src_path)
    set_placements(tree, placements)
    strip_traces(tree)
    dump_pcb(tree, dst_path)


@dataclass
class BoardOutline:
    """Axis-aligned bounding box of the board's Edge.Cuts geometry (mm).

    Most KiCad boards have rectangular or near-rectangular outlines, so a
    bounding box is enough to define "inside the board" for random placement.
    """
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @property
    def width(self) -> float:
        return self.x_max - self.x_min

    @property
    def height(self) -> float:
        return self.y_max - self.y_min


def _iter_edge_cuts_points(tree):
    """Yield (x, y) points from every Edge.Cuts geometry node."""
    if not isinstance(tree, list):
        return
    for node in tree:
        if not isinstance(node, list) or not node:
            continue
        if not isinstance(node[0], Symbol):
            continue
        name = node[0].value()
        if name not in ("gr_line", "gr_arc", "gr_rect", "gr_circle", "gr_poly"):
            continue
        layer = _find_first(node, "layer")
        if layer is None or len(layer) < 2 or layer[1] != "Edge.Cuts":
            continue
        for child in node[1:]:
            if isinstance(child, list) and child and isinstance(child[0], Symbol):
                tag = child[0].value()
                if tag in ("start", "end", "mid", "center", "pts"):
                    if tag == "pts":
                        for pt in child[1:]:
                            if isinstance(pt, list) and len(pt) >= 3 and pt[0] == Symbol("xy"):
                                yield (float(pt[1]), float(pt[2]))
                    elif len(child) >= 3:
                        yield (float(child[1]), float(child[2]))


def get_board_outline(tree) -> BoardOutline:
    pts = list(_iter_edge_cuts_points(tree))
    if not pts:
        raise ValueError("No Edge.Cuts geometry found in board")
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return BoardOutline(x_min=min(xs), y_min=min(ys), x_max=max(xs), y_max=max(ys))


POWER_NET_PATTERNS = ("GND", "VCC", "+", "-", "VBUS", "VDD", "VSS")


def _is_power_net(name: str) -> bool:
    if not name or name in ('""', '"Net-(NoConn)"'):
        return True
    upper = name.upper()
    return any(upper.startswith(p) or upper == p for p in POWER_NET_PATTERNS)


def get_signal_adjacency(tree) -> dict[str, set[str]]:
    """For each component reference, return the set of other refs it shares a
    signal net with. Power nets (GND, VCC, +X, etc.) are excluded because they
    typically connect almost every footprint and dominate any naive adjacency
    metric — they're routed via copper pours, not as point-to-point traces."""
    from collections import defaultdict

    fp_nets: dict[str, set[str]] = {}
    for fp in _find_all(tree, "footprint"):
        ref = _footprint_ref(fp)
        if ref is None:
            continue
        nets: set[str] = set()
        for pad in _find_all(fp, "pad"):
            n = _find_first(pad, "net")
            if n is not None and len(n) >= 3:
                name = str(n[2])
                if not _is_power_net(name):
                    nets.add(name)
        fp_nets[ref] = nets

    net_refs: dict[str, set[str]] = defaultdict(set)
    for r, ns in fp_nets.items():
        for n in ns:
            net_refs[n].add(r)

    adj: dict[str, set[str]] = defaultdict(set)
    for n, rs in net_refs.items():
        for a in rs:
            for b in rs:
                if a != b:
                    adj[a].add(b)
    return dict(adj)


def get_footprint_types(tree) -> dict[str, str]:
    """Map ref -> footprint type string (e.g. "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal").

    Useful so the proposer LLM knows what kind of component each reference is.
    """
    types: dict[str, str] = {}
    for fp in _find_all(tree, "footprint"):
        ref = _footprint_ref(fp)
        if ref is None or len(fp) < 2:
            continue
        # First positional arg of (footprint "Library:Name" ...) is the fp ID
        types[ref] = str(fp[1])
    return types


def random_placements_in(
    outline: BoardOutline,
    refs_with_rot: list[tuple[str, float]],
    seed: int,
    margin_mm: float = 1.0,
) -> list[Placement]:
    """Scatter components uniformly in the board outline (minus margin).

    Rotation is preserved from the baseline (passed in alongside the ref) — the
    autorouter handles orientation, and constraining rotation to the baseline's
    keeps each component's footprint usable. The LLM proposer can later choose
    to rotate during the loop.
    """
    rng = random.Random(seed)
    x_lo = outline.x_min + margin_mm
    x_hi = outline.x_max - margin_mm
    y_lo = outline.y_min + margin_mm
    y_hi = outline.y_max - margin_mm
    return [
        Placement(
            ref=ref,
            x_mm=rng.uniform(x_lo, x_hi),
            y_mm=rng.uniform(y_lo, y_hi),
            rot_deg=rot,
        )
        for ref, rot in refs_with_rot
    ]
