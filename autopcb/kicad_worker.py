"""Runs under KiCad's bundled Python 3.9 (not the project venv).

kicad-cli 10 dropped Specctra DSN export/import, but the pcbnew Python module
still has ExportSpecctraDSN() and ImportSpecctraSES(). We invoke this script
as a subprocess from the main pipeline whenever we need those operations.

Commands:
  export-dsn  IN.kicad_pcb  OUT.dsn
  import-ses  IN.kicad_pcb  IN.ses  OUT.kicad_pcb
"""

import sys
import os


def _main():
    if len(sys.argv) < 2:
        print("usage: kicad_worker.py {export-dsn|import-ses} ...", file=sys.stderr)
        sys.exit(2)

    import pcbnew  # noqa: E402 — only resolvable under KiCad's bundled Python

    cmd = sys.argv[1]
    if cmd == "export-dsn":
        if len(sys.argv) != 4:
            print("usage: kicad_worker.py export-dsn IN.kicad_pcb OUT.dsn", file=sys.stderr)
            sys.exit(2)
        in_pcb, out_dsn = sys.argv[2], sys.argv[3]
        board = pcbnew.LoadBoard(in_pcb)
        ok = pcbnew.ExportSpecctraDSN(board, out_dsn)
        if ok is False or not os.path.exists(out_dsn):
            print(f"ExportSpecctraDSN returned {ok!r}, file exists={os.path.exists(out_dsn)}", file=sys.stderr)
            sys.exit(1)

    elif cmd == "import-ses":
        if len(sys.argv) != 5:
            print("usage: kicad_worker.py import-ses IN.kicad_pcb IN.ses OUT.kicad_pcb", file=sys.stderr)
            sys.exit(2)
        in_pcb, ses, out_pcb = sys.argv[2], sys.argv[3], sys.argv[4]
        board = pcbnew.LoadBoard(in_pcb)
        ok = pcbnew.ImportSpecctraSES(board, ses)
        if ok is False:
            print(f"ImportSpecctraSES returned {ok!r}", file=sys.stderr)
            sys.exit(1)
        pcbnew.SaveBoard(out_pcb, board)

    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    _main()
