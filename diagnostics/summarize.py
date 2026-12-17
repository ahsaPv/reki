"""Print a phase-breakdown table from one or more timing_probe summary JSONs.

Usage:
    python diagnostics/summarize.py diagnostics/results/summary_*.json
"""

from __future__ import annotations

import glob
import json
import sys

COLUMNS = [
    ("d_add_to_announce_sent", "add->ann"),
    ("d_announce_sent_to_reply", "ann->rep"),
    ("d_reply_to_first_peer_connect", "rep->conn"),
    ("d_peer_connect_to_metadata", "conn->meta"),
    ("d_metadata_to_first_piece", "meta->pc"),
    ("d_add_to_first_piece", "TOTAL"),
]


def fmt(v) -> str:
    return f"{v:8.2f}" if isinstance(v, (int, float)) else "     n/a"


def main() -> None:
    for pattern in sys.argv[1:]:
        for path in glob.glob(pattern):
            data = json.load(open(path, encoding="utf-8"))
            rows = data["downloads"]
            args = data.get("args", {})
            print(f"\n=== {path}")
            print(f"    label={data.get('label')} downloads={len(rows)} "
                  f"parallel={args.get('parallel')} poll={args.get('poll')} "
                  f"force_reannounce={args.get('force_reannounce')} "
                  f"peer_connect_timeout={args.get('peer_connect_timeout')}")
            header = "infohash          " + " ".join(f"{c[1]:>9s}" for c in COLUMNS)
            print(header)
            totals = []
            for r in rows:
                ih = r["infohash"][:14]
                line = f"{ih:16s} " + " ".join(fmt(r.get(c[0])) for c in COLUMNS)
                print(line)
                if r.get("d_add_to_first_piece") is not None:
                    totals.append(r["d_add_to_first_piece"])
            if totals:
                totals.sort()
                n = len(totals)
                print(f"    n={n} mean={sum(totals)/n:.2f}s "
                      f"median={totals[n//2]:.2f}s min={totals[0]:.2f}s max={totals[-1]:.2f}s")
            failed = [r["infohash"] for r in rows if r.get("d_add_to_first_piece") is None]
            if failed:
                print(f"    no-first-piece ({len(failed)}): {', '.join(i[:12] for i in failed)}")


if __name__ == "__main__":
    main()
