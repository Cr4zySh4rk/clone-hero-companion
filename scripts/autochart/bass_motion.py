"""How official bass moves around the neck, per style and difficulty.

    python bass_motion.py --json out.json

Counts, for each pair of neighbouring notes (a chord counts as its lowest lane):
how often the lane changes (with and without opens), how far fretted jumps go,
how many lanes a 4-beat window uses, and changes per second.
"""
import argparse
import json
import sys
from collections import defaultdict

import density_ref
from chcompanion.autochart import chartio

OPEN = chartio.OPEN


def pos(note):
    return OPEN if OPEN in note.lanes else min(note.lanes)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json")
    args = ap.parse_args()
    acc = defaultdict(lambda: defaultdict(float))
    for style, _md5, chart in density_ref.official_charts():
        for (inst, diff), notes in chart.parts.items():
            if inst != "bass" or len(notes) < 24:
                continue
            notes = sorted((n for n in notes if n.lanes), key=lambda n: n.tick)
            a = acc[f"{style} {diff}"]
            a["charts"] += 1
            a["notes"] += len(notes)
            a["opens"] += sum(pos(n) == OPEN for n in notes)
            dur = chart.seconds(notes[-1].tick) - chart.seconds(notes[0].tick)
            a["seconds"] += max(dur, 1e-6)
            for x, y in zip(notes, notes[1:]):
                p, q = pos(x), pos(y)
                a["pairs"] += 1
                a["changes_any"] += p != q
                if p != OPEN and q != OPEN:
                    a["fret_pairs"] += 1
                    if p != q:
                        d = abs(p - q)
                        a["fret_changes"] += 1
                        a["jump_sum"] += d
                        a["jump2"] += d >= 2
                        a["jump3"] += d >= 3
            beat = chart.resolution * 4
            windows = defaultdict(set)
            for n in notes:
                windows[n.tick // beat].add(pos(n))
            a["windows"] += len(windows)
            a["lanes_in_window"] += sum(len(s) for s in windows.values())
    out = {}
    for key, a in sorted(acc.items()):
        fc = max(a["fret_changes"], 1)
        out[key] = {
            "charts": int(a["charts"]),
            "nps": round(a["notes"] / a["seconds"], 3),
            "open_share": round(a["opens"] / a["notes"], 3),
            "change_rate_incl_open": round(a["changes_any"] / a["pairs"], 3),
            "change_rate_fretted": round(a["fret_changes"] / max(a["fret_pairs"], 1), 3),
            "changes_per_sec": round(a["changes_any"] / a["seconds"], 3),
            "mean_jump": round(a["jump_sum"] / fc, 3),
            "jump_ge2": round(a["jump2"] / fc, 3),
            "jump_ge3": round(a["jump3"] / fc, 3),
            "lanes_per_bar": round(a["lanes_in_window"] / max(a["windows"], 1), 3),
        }
    for k, v in out.items():
        print(k, v, flush=True)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(out, f, indent=1)


if __name__ == "__main__":
    sys.exit(main())
