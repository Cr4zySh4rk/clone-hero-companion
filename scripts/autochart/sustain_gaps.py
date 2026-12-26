"""Where official sustains end relative to the next note, in beats, per style/instrument/difficulty."""
import json, sys
from collections import defaultdict
import density_ref

BINS = [(-1e9, 0, "overlap"), (0, 1e-9, "touch"), (1e-9, 1/32, "<1/32"), (1/32, 1/16, "1/32-1/16"),
        (1/16, 1/12, "1/16-1/12"), (1/12, 1/8, "1/12-1/8"), (1/8, 1/4, "1/8-1/4"), (1/4, 1e9, ">=1/4")]
acc = defaultdict(lambda: defaultdict(int))
for style, _m, chart in density_ref.official_charts():
    r = chart.resolution
    for (inst, diff), notes in chart.parts.items():
        if inst not in ("guitar", "bass") or len(notes) < 24:
            continue
        notes = sorted(notes, key=lambda n: n.tick)
        a = acc[f"{style} {inst} {diff}"]
        for x, y in zip(notes, notes[1:]):
            if y.tick == x.tick:
                continue
            a["pairs"] += 1
            if x.length < r // 8:
                continue
            a["sustains"] += 1
            g = (y.tick - (x.tick + x.length)) / r
            for lo, hi, name in BINS:
                if lo <= g < hi or (name == "overlap" and g < 0):
                    a[name] += 1
                    break
            a["len_sum"] += x.length / r
            a["space_sum"] += (y.tick - x.tick) / r
out = {}
for k, a in sorted(acc.items()):
    s = max(a["sustains"], 1)
    out[k] = {"sustain_share": round(a["sustains"] / max(a["pairs"], 1), 3),
              "fill": round(a["len_sum"] / max(a["space_sum"], 1e-9), 3),
              **{n: round(a[n] / s, 3) for _l, _h, n in BINS}}
    print(k, out[k], flush=True)
json.dump(out, open(sys.argv[1], "w"), indent=1)
