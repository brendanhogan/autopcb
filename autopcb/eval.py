"""Evaluation pipeline: routed .kicad_pcb -> scalar score.

Pipeline:
  1. Caller has already written a .kicad_pcb with the placements they want scored
     and with all routing artifacts stripped (autopcb.placements.clone_with_placements
     does this for you).
  2. Export to Specctra DSN via the pcbnew bridge (kicad_worker.py).
  3. Run FreeRouting headless on the DSN -> Specctra .ses.
  4. Import .ses back into the board via the same bridge.
  5. Run `kicad-cli pcb drc` for a JSON DRC report.
  6. Parse the routed board to compute total trace length (sum of segment lengths)
     and via count.
  7. Combine: score = trace_length_mm + via_penalty_mm * via_count.
     DRC violations > 0 => score = +inf (hard reject).

KiCad 10 dropped Specctra DSN export/import from kicad-cli, but pcbnew Python
still exposes ExportSpecctraDSN()/ImportSpecctraSES(). The bridge script lives
in kicad_worker.py and runs under KiCad's bundled Python 3.9 — we shell out
to it whenever we need those operations.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, asdict
from pathlib import Path

import sexpdata
from sexpdata import Symbol

from .placements import _find_all, _is_sym, load_pcb


# Tunables — surfaced so the perturbation sweep can sanity-check defaults.
# v3 rebalance: dropped DRC weight from 50mm to 20mm so trace length becomes
# meaningful before DRC reaches zero. Under v2 weights (DRC=50) the eval was
# 92% dominated by DRC count from a random start, which made the loop a
# "fix overlaps" tetris game with no trace-length gradient until violations
# were nearly resolved.
VIA_PENALTY_MM = 5.0
DRC_PENALTY_MM = 20.0
UNCONNECTED_PENALTY_MM = 200.0
ROUTE_TIMEOUT_S = 60   # median ~8s on ecc83; longer than ~7x median is almost certainly a hang
DRC_TIMEOUT_S = 60

# Static board-quality issues, unrelated to placement / routing. We exclude these
# from the violation count we score on. The list will grow as we hit more cases.
IGNORED_DRC_TYPES = frozenset({
    "lib_footprint_issues",        # "library 'Foo' not in current configuration"
    "lib_footprint_mismatch",
    "courtyards_overlap",          # static; not changed by trace routing
})

# Default install locations on macOS.
DEFAULT_KICAD_CLI = "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"
DEFAULT_KICAD_PYTHON = (
    "/Applications/KiCad/KiCad.app/Contents/Frameworks/"
    "Python.framework/Versions/3.9/bin/python3.9"
)
DEFAULT_JAVA = "/opt/homebrew/opt/openjdk/bin/java"
WORKER_PATH = Path(__file__).resolve().parent / "kicad_worker.py"


@dataclass
class EvalResult:
    score: float
    drc_violations: int             # placement/routing-relevant only (ignored types filtered)
    drc_violations_raw: int         # everything kicad-cli flagged, for debugging
    unconnected_count: int          # nets the autorouter couldn't connect
    trace_length_mm: float
    via_count: int
    route_runtime_s: float
    total_runtime_s: float
    routed: bool  # False if autorouter failed to produce a session file
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _run(cmd: list[str], cwd: Path | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def export_dsn(pcb_path: Path, dsn_path: Path, kicad_python: str = DEFAULT_KICAD_PYTHON) -> None:
    res = _run([kicad_python, str(WORKER_PATH), "export-dsn", str(pcb_path), str(dsn_path)])
    if res.returncode != 0 or not dsn_path.exists():
        raise RuntimeError(f"pcbnew export-dsn failed (rc={res.returncode}):\n{res.stderr}")


def run_freerouting(
    dsn_path: Path,
    ses_path: Path,
    freerouting_jar: Path,
    timeout: float = ROUTE_TIMEOUT_S,
    java: str = DEFAULT_JAVA,
    max_passes: int = 1,
) -> float:
    """Run FreeRouting headless. Returns runtime in seconds."""
    t0 = time.time()
    # -de input.dsn -do output.ses is the standard headless invocation for 1.7+.
    # -mp caps passes — for the validation sweep we want consistent runtime; the LLM
    # loop later may want a higher value.
    # -dct 0 sets the "are you sure?" GUI dialog's countdown timeout to 0 seconds.
    # Without this, FreeRouting pops a focus-stealing window for ~17s before each
    # route. Combined with -Dapple.awt.UIElement=true the JVM also stops showing
    # up in the Dock, so the routes run invisibly.
    # -Xss16m raises the JVM thread stack; PolylineTrace.combine can recurse
    # deeply on real boards.
    cmd = [
        java,
        "-Dapple.awt.UIElement=true",
        "-Xss16m",
        "-jar", str(freerouting_jar),
        "-de", str(dsn_path),
        "-do", str(ses_path),
        "-mp", str(max_passes),
        "-dct", "0",
    ]
    res = _run(cmd, timeout=timeout)
    runtime = time.time() - t0
    if not ses_path.exists():
        raise RuntimeError(
            f"FreeRouting did not produce {ses_path}.\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        )
    return runtime


def import_ses(pcb_path: Path, ses_path: Path, out_pcb: Path, kicad_python: str = DEFAULT_KICAD_PYTHON) -> None:
    """Merge a Specctra session back into a .kicad_pcb. Writes to out_pcb."""
    res = _run([
        kicad_python, str(WORKER_PATH), "import-ses",
        str(pcb_path), str(ses_path), str(out_pcb),
    ])
    if res.returncode != 0 or not out_pcb.exists():
        raise RuntimeError(f"pcbnew import-ses failed (rc={res.returncode}):\n{res.stderr}")


def run_drc(pcb_path: Path, report_path: Path, kicad_cli: str = DEFAULT_KICAD_CLI) -> tuple[int, int, int]:
    """Run DRC. Returns (filtered_violation_count, raw_violation_count, unconnected_count).

    The filtered count excludes IGNORED_DRC_TYPES — categories that are static
    board-quality issues independent of placement/routing (e.g. stale library
    references). The raw count is exposed for debugging.
    """
    res = _run([
        kicad_cli, "pcb", "drc",
        "--output", str(report_path),
        "--format", "json",
        "--exit-code-violations",
        str(pcb_path),
    ], timeout=DRC_TIMEOUT_S)
    # exit code is non-zero on violations when --exit-code-violations is set; that is
    # expected, so we don't treat it as a failure. We do want to fail on tool errors,
    # which we detect by the report file not being produced.
    if not report_path.exists():
        raise RuntimeError(f"kicad-cli drc did not write report:\n{res.stderr}")
    with open(report_path) as f:
        report = json.load(f)
    violations = report.get("violations", [])
    raw = len(violations)
    filtered = sum(1 for v in violations if v.get("type") not in IGNORED_DRC_TYPES)
    unconnected = len(report.get("unconnected_items", []))
    return filtered, raw, unconnected


def _segment_length_mm(seg_node) -> float:
    """Length of a (segment (start x y) (end x y) ...) node."""
    start = None
    end = None
    for child in seg_node[1:]:
        if _is_sym(child, "start") and len(child) >= 3:
            start = (float(child[1]), float(child[2]))
        elif _is_sym(child, "end") and len(child) >= 3:
            end = (float(child[1]), float(child[2]))
    if start is None or end is None:
        return 0.0
    return math.hypot(end[0] - start[0], end[1] - start[1])


def measure_routing(pcb_path: Path) -> tuple[float, int]:
    """Return (total_trace_length_mm, via_count) for a routed board."""
    tree = load_pcb(pcb_path)
    length = 0.0
    via_count = 0
    for node in tree:
        if _is_sym(node, "segment"):
            length += _segment_length_mm(node)
        elif _is_sym(node, "via"):
            via_count += 1
        elif _is_sym(node, "arc"):
            # Approximate arc length with chord length; arcs are rare in autorouted boards.
            length += _segment_length_mm(node)
    return length, via_count


def evaluate(
    pcb_path: Path,
    work_dir: Path,
    freerouting_jar: Path,
    kicad_cli: str = DEFAULT_KICAD_CLI,
    kicad_python: str = DEFAULT_KICAD_PYTHON,
    java: str = DEFAULT_JAVA,
    via_penalty_mm: float = VIA_PENALTY_MM,
    max_routing_passes: int = 1,
) -> EvalResult:
    """Full pipeline: route, DRC, measure, score.

    pcb_path: a .kicad_pcb with placements set and traces stripped.
    work_dir: scratch directory for intermediate files. Should already exist.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    dsn = work_dir / "board.dsn"
    ses = work_dir / "board.ses"
    routed = work_dir / "routed.kicad_pcb"
    drc_report = work_dir / "drc.json"

    t0 = time.time()
    try:
        export_dsn(pcb_path, dsn, kicad_python=kicad_python)
        route_runtime = run_freerouting(dsn, ses, freerouting_jar, java=java, max_passes=max_routing_passes)
        import_ses(pcb_path, ses, routed, kicad_python=kicad_python)
        drc_filtered, drc_raw, unconnected = run_drc(routed, drc_report, kicad_cli=kicad_cli)
        length_mm, via_count = measure_routing(routed)
    except Exception as e:
        return EvalResult(
            score=float("inf"),
            drc_violations=-1,
            drc_violations_raw=-1,
            unconnected_count=-1,
            trace_length_mm=float("nan"),
            via_count=-1,
            route_runtime_s=float("nan"),
            total_runtime_s=time.time() - t0,
            routed=False,
            error=str(e),
        )

    # Soft scoring: every quality dimension contributes additively, so the score
    # stays informative even when the routed board doesn't fully pass DRC.
    score = (
        length_mm
        + via_penalty_mm * via_count
        + DRC_PENALTY_MM * drc_filtered
        + UNCONNECTED_PENALTY_MM * unconnected
    )

    return EvalResult(
        score=score,
        drc_violations=drc_filtered,
        drc_violations_raw=drc_raw,
        unconnected_count=unconnected,
        trace_length_mm=length_mm,
        via_count=via_count,
        route_runtime_s=route_runtime,
        total_runtime_s=time.time() - t0,
        routed=True,
    )
