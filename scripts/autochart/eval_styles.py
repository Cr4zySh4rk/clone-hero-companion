"""The three styles side by side, each scored against every official dev chart (both official styles).

    python eval_styles.py dev [--mode sep|true] [--json out.json] [--instruments bass]
    python eval_styles.py officials          # what the grammar's rules find in the official charts
    python eval_styles.py dev --instruments bass --step-bonus 4     # sweep hybridbass.STEP_BONUS

Parts are built exactly as generate() builds them (generate.build_levels), and a second time with the
grammar switched off ("raw"), to show what it has to mend. Reported per style, instrument and difficulty:
onset F, lanes, NPS ratio, chords, where notes sit on the grid, timing offset of matched notes, sustains,
rule violations; for bass also fret movement and the open notes.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import density_ref  # noqa: E402
import eval_generate as E  # noqa: E402
import gen_data as G  # noqa: E402
from chcompanion.autochart import chartio, density, drums, generate, grammar, hybridbass, pitched  # noqa: E402

STYLES = ("harmonix", "neversoft", "hybrid")
DIFFS = ("expert", "hard", "medium", "easy")
INSTRUMENTS = ("drums", "bass", "guitar")
GAPS = (("<1/8", 0.12), ("1/8", 0.13), ("-1/4", 0.26), ("-1/2", 0.51), (">1/2", np.inf))
KINDS = ("sustain_overlap", "release_gap", "note_in_sustain", "crowded", "too_close", "short_sustain")


def grid_class(tick: int, res: int) -> str:
    for name, part in (("beat", 1), ("8th", 2), ("16th", 4)):
        step = res / part
        if abs(tick - round(tick / step) * step) <= 1:
            return name
    return "other"


class Stats:
    def __init__(self):
        self.c = Counter()
        self.lengths, self.gaps, self.offsets = [], [], []
        self.open_prev, self.open_next = [], []

    def part(self, notes: list, res: int, inst: str):
        """What can be said of a part by itself."""
        c = self.c
        c["notes"] += len(notes)
        c["chord"] += sum(len([l for l in n.lanes if inst != "drums" or l != chartio.KICK]) > 1 for n in notes)
        for n in notes:
            c[grid_class(n.tick, res)] += 1
        if inst == "drums":
            return
        for i, n in enumerate(notes):
            if n.length > 0:
                c["held"] += 1
                self.lengths.append(n.length / res)
                if i + 1 < len(notes):
                    self.gaps.append((notes[i + 1].tick - n.tick - n.length) / res)
        if inst == "bass":
            self.frets(notes, res)

    def frets(self, notes: list, res: int):
        c = self.c
        low = [(n.tick / res, -1 if n.lanes[0] == chartio.OPEN else n.lanes[0]) for n in notes]
        for i, (_t, f) in enumerate(low):
            if f < 0:
                c["open"] += 1
                c["open_" + grid_class(notes[i].tick, res)] += 1
                if i:
                    self.open_prev.append(low[i][0] - low[i - 1][0])
                if i + 1 < len(low):
                    self.open_next.append(low[i + 1][0] - low[i][0])
        for name, seq in (("", [x for x in low if x[1] >= 0]), ("o_", low)):     # frets; opens as a lane too
            f = np.array([x[1] for x in seq])
            if len(f) < 2:
                continue
            d = np.abs(np.diff(f))
            c[name + "pairs"] += len(d)
            c[name + "change"] += int((d > 0).sum())
            c[name + "jump"] += int(d.sum())
            c[name + "big"] += int((d >= 2).sum())
            if not name:
                c["run_notes"] += len(f)
                c["runs"] += int((d > 0).sum()) + 1
                for k in range(5):
                    c[f"f{k}"] += int((f == k).sum())
                window = (np.array([x[0] for x in seq]) // 8).astype(int)
                for w in np.unique(window):
                    if (window == w).sum() >= 4:
                        c["phrases"] += 1
                        c["distinct"] += len(np.unique(f[window == w]))

    def against(self, d, inst: str, gen: list, ref: list):
        """Matched against an official part."""
        d.score(inst, gen, self.c, ref)
        ref_t = G.times(d.chart, [n.tick for n in ref], G.delay_of(d.song))
        tempos, _first = d.grid.tempo_map()
        gen_t = G.times(chartio.Chart(192, tempos), [n.tick for n in gen])
        pairs = E.match(ref_t, gen_t)
        self.offsets += [abs(float(ref_t[i] - gen_t[j])) for i, j in pairs]
        if inst != "drums":     # which matched notes are held, in the official part and in ours
            rr = d.chart.resolution
            for i, j in pairs:
                r_held, g_held = ref[i].length >= rr // 8, gen[j].length >= 192 // 8
                self.c["sus_ref"] += r_held
                self.c["sus_gen"] += g_held
                self.c["sus_tp"] += r_held and g_held

    def row(self, inst: str) -> dict:
        c = self.c
        n = max(c["notes"], 1)
        out = {"chord": c["chord"] / n, **{k: c[k] / n for k in ("beat", "8th", "16th", "other")}}
        if c["ref"]:
            out.update(F=E.f1(c)[2], nps=c["gen"] / c["ref"], lanes=c["exact"] / max(c["tp"], 1),
                       offset_ms=1000 * float(np.mean(self.offsets)))
        if inst == "drums":
            return out
        out["sus"] = c["held"] / n
        if c["ref"]:
            p, r = c["sus_tp"] / max(c["sus_gen"], 1), c["sus_tp"] / max(c["sus_ref"], 1)
            out.update(sus_P=p, sus_R=r, sus_F=2 * p * r / max(p + r, 1e-9))
        out["sus_len"] = float(np.median(self.lengths)) if self.lengths else 0.0
        gaps, lo = np.array(self.gaps), -np.inf
        for name, hi in GAPS:
            out["gap " + name] = float(((gaps > lo) & (gaps <= hi)).mean()) if len(gaps) else 0.0
            lo = hi
        if inst == "bass":
            for p, label in (("", ""), ("o_", "o_")):
                m = max(c[p + "pairs"], 1)
                out.update({label + k: c[p + k] / m for k in ("change", "jump", "big")})
            out["run"] = c["run_notes"] / max(c["runs"], 1)
            out["frets_2bar"] = c["distinct"] / max(c["phrases"], 1)
            out["lanes%"] = [round(100 * c[f"f{k}"] / max(c["run_notes"], 1)) for k in range(5)]
            out["open"] = c["open"] / n
            if c["open"] and self.open_prev and self.open_next:
                out.update(open_beat=c["open_beat"] / c["open"], open_8th=c["open_8th"] / c["open"],
                           open_prev_min=min(self.open_prev), open_prev_med=float(np.median(self.open_prev)),
                           open_next_min=min(self.open_next), open_next_med=float(np.median(self.open_next)))
        return out


def build(d, inst: str, style: str) -> dict:
    if inst == "drums":
        hits = drums.decode(d.prob[inst], d.grid, style)
        split = (hits, hits, None)
    else:
        params = {"shape_beta": density.SEPARATED_BETA[inst]} if d.separated else None
        ev = pitched.events(d.prob[inst], d.grid, inst, style, params)
        split = pitched.split_events(inst, d.audio[inst], ev, style)
    tempos, _first = d.grid.tempo_map()
    chart = chartio.Chart(192, tempos, [(0, d.grid.beats_per_bar, 4)])
    return generate.build_levels(inst, split[0], split[1], chart, style, extra=split[2])[1]


def evaluate(split: str, mode: str, instruments: list) -> dict:
    stats, broken = defaultdict(Stats), defaultdict(Counter)
    clean = grammar.clean
    for song in E.songs_of(split):
        d = E.SongData(song, mode, instruments)
        if not d.ok:
            continue
        for inst in instruments:
            if inst not in d.prob:
                continue
            made = {}
            for style in STYLES:
                made[style] = build(d, inst, style)
                grammar.clean = lambda notes, *a, **k: list(notes)
                try:
                    raw = build(d, inst, style)
                finally:
                    grammar.clean = clean
                for when, parts in (("raw", raw), ("out", made[style])):
                    for diff, notes in parts.items():
                        key = f"{style} {inst} {diff} {when}"
                        broken[key].update(grammar.violations(notes, inst, diff, style, 192))
                        broken[key]["notes"] += len(notes)
            for diff in DIFFS:
                ref = d.chart.parts.get((inst, diff))
                if not ref:
                    continue
                groups = ["all"] + (["ns"] if song["style"] == "neversoft" else ["hx"])
                for group in groups:
                    official = stats[f"official-{group} {inst} {diff}"]
                    official.part(ref, d.chart.resolution, inst)
                    for style in STYLES:
                        gen = made[style].get(diff, [])
                        s = stats[f"{style}-vs-{group} {inst} {diff}"]
                        s.part(gen, 192, inst)
                        s.against(d, inst, gen, ref)
        print(song["key"], flush=True)
    return {"parts": {k: s.row(k.split()[1]) for k, s in stats.items()},
            "violations": {k: dict(v) for k, v in broken.items()}}


def officials() -> dict:
    """What the rules find in the official charts, per official style and difficulty."""
    found = defaultdict(Counter)
    for style, _md5, chart in density_ref.official_charts():
        for (inst, diff), notes in chart.parts.items():
            if inst not in INSTRUMENTS or len(notes) < 24:
                continue
            key = f"{style} {inst} {diff}"
            found[key].update(grammar.violations(notes, inst, diff, style, chart.resolution))
            found[key]["notes"] += len(notes)
            if inst != "drums":
                for a, b in zip(notes, notes[1:]):
                    if a.length >= chart.resolution // 8:
                        found[key]["sustains"] += 1
                        found[key]["touching"] += a.tick + a.length >= b.tick
    return {"violations": {k: dict(v) for k, v in found.items()}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("split", choices=("dev", "final", "officials"))
    ap.add_argument("--mode", default="sep", choices=("sep", "true"))
    ap.add_argument("--instruments", nargs="*", default=list(INSTRUMENTS))
    ap.add_argument("--json")
    ap.add_argument("--styles", nargs="*", default=["harmonix", "neversoft", "hybrid"])
    ap.add_argument("--step-bonus", type=float, help="try another hybridbass.STEP_BONUS")
    args = ap.parse_args()
    globals()["STYLES"] = tuple(args.styles)
    if args.step_bonus is not None:
        hybridbass.STEP_BONUS = args.step_bonus
    result = officials() if args.split == "officials" else evaluate(args.split, args.mode, args.instruments)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1))
    for section in result.values():
        for key, row in sorted(section.items()):
            print(f"{key:40}", " ".join(f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}" for k, v in row.items()))


if __name__ == "__main__":
    main()
