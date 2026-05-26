"""Append distilled learnings from a loop run to playbook.md.

After a loop run finishes, this script asks Claude to read the records
(every move, accepted/rejected, score delta, DRC delta) and write 2-5 short
bullet points capturing transferable lessons about *this kind of optimization*
— not facts about this specific board. The bullets get appended to playbook.md,
and the proposer loads playbook.md as part of its system prompt next run.

Cross-run memory: lets the LLM accumulate domain understanding without retraining.

Usage:
  python scripts/update_playbook.py \\
      --records experiments/loop_claude_v2/records.jsonl \\
      --summary experiments/loop_claude_v2/summary.json \\
      --playbook playbook.md
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path


SUMMARIZE_TOOL = {
    "name": "record_lessons",
    "description": (
        "Record 2-5 concise lessons (one sentence each) that would help a "
        "PCB-placement optimizer make better moves in FUTURE runs. Lessons "
        "should be transferable advice about *strategy*, not facts about "
        "this specific board (e.g., not 'U1 belongs at (140, 115)' but rather "
        "'when DRC dominates, prefer spreading components apart over clustering')."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "lessons": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 6,
                "description": "Each item: one sentence of transferable advice.",
            },
        },
        "required": ["lessons"],
    },
}


def _format_records_for_summary(records: list[dict], max_chars: int = 12000) -> str:
    """Compact representation of the full run."""
    lines = []
    init = next((r for r in records if r.get("phase") == "init"), None)
    if init is not None:
        bd = init["breakdown"]
        lines.append(f"INIT  score={init['score']:.0f}  drc={bd['drc']}  unconnected={bd['unconnected']}  len={bd['len']:.0f}mm")
    for r in records:
        if r.get("phase") != "step":
            continue
        m = r["move"]
        ok = "KEEP " if r["accepted"] else "REVERT"
        b_b = r["breakdown_before"]; b_a = r["breakdown_after"]
        delta = r["score_after"] - r["score_before"]
        # v3 records moves as operations list; older records may have flat ref/x/y/rot.
        ops = m.get("operations")
        if ops:
            if len(ops) == 1:
                o = ops[0]
                move_str = f"move {o['ref']} ({o['x_mm']:.1f},{o['y_mm']:.1f})"
            else:
                move_str = "edit " + " ; ".join(f"{o['ref']}->({o['x_mm']:.1f},{o['y_mm']:.1f})" for o in ops)
        else:
            move_str = f"move {m['ref']} ({m['x_mm']:.1f},{m['y_mm']:.1f})"
        lines.append(
            f"i{r['iter']:03d} {ok} {move_str} "
            f"score {r['score_before']:.0f} -> {r['score_after']:.0f} (Δ {delta:+.0f})  "
            f"drc {b_b['drc']}->{b_a['drc']}  "
            f"reason: {m.get('reasoning','')[:120]}"
        )
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n... (truncated)"
    return text


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--playbook", type=Path, default=Path("playbook.md"))
    parser.add_argument("--model", default="claude-sonnet-4-6")
    parser.add_argument("--label", default=None,
                        help="Short tag to attach to these lessons (defaults to records' parent dir)")
    args = parser.parse_args()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set — skipping playbook update.", file=sys.stderr)
        return 0

    import anthropic
    client = anthropic.Anthropic()

    records = [json.loads(l) for l in open(args.records)]
    summary = json.loads(args.summary.read_text())
    label = args.label or args.records.parent.name

    user_msg = (
        f"Summary of this run:\n{json.dumps(summary, indent=2)}\n\n"
        f"Full move log (i### KEEP/REVERT move REF -> (x,y) score before -> after, drc before->after, reasoning):\n"
        f"{_format_records_for_summary(records)}\n\n"
        "Based on what worked and what didn't in this run, call record_lessons "
        "with 2-5 transferable strategy lessons for future PCB-placement loops. "
        "Focus on patterns: which decisions led to large score drops, which "
        "decisions wasted iterations, when to switch strategy, etc. "
        "Each lesson must be a single self-contained sentence."
    )

    resp = client.messages.create(
        model=args.model,
        max_tokens=1024,
        tools=[SUMMARIZE_TOOL],
        tool_choice={"type": "tool", "name": "record_lessons"},
        system="You are a researcher distilling lessons from a single optimization-loop run.",
        messages=[{"role": "user", "content": user_msg}],
    )

    lessons = None
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use" and block.name == "record_lessons":
            lessons = block.input.get("lessons", [])
            break
    if not lessons:
        print("No lessons returned. Raw response:")
        print(resp)
        return 1

    # Append to playbook.md
    args.playbook.parent.mkdir(parents=True, exist_ok=True)
    header_existed = args.playbook.exists()
    with open(args.playbook, "a") as f:
        if not header_existed:
            f.write("# AutoPCB Playbook\n\n")
            f.write("Lessons distilled from each loop run. The proposer reads this file at\n")
            f.write("the start of every run and includes it as part of its system context.\n\n")
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        f.write(f"## {label} ({timestamp})\n\n")
        f.write(f"Start score: {summary.get('start_score', '?'):.0f}, "
                f"final: {summary.get('final_score', '?'):.0f}, "
                f"best: {summary.get('best_score', '?'):.0f}, "
                f"accept rate: {summary.get('accept_rate', 0):.0%}, "
                f"iters: {summary.get('iters', '?')}\n\n")
        for lesson in lessons:
            f.write(f"- {lesson.strip()}\n")
        f.write("\n")

    print(f"appended {len(lessons)} lesson(s) to {args.playbook}")
    for l in lessons:
        print(f"  - {l}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
