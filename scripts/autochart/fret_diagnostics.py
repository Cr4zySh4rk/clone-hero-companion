"""What kind of mistakes the lead guitar frets make, on the dev songs' separated stems.

    python fret_diagnostics.py dev [--json out.json] [--no-full]

Two modes, both built like the app builds them (hybrid style):
  full    the whole generator; its notes are matched to the official ones in time.
  chart   the official notes, chords and sustains are given and only the frets are predicted, so onset
          mistakes are out of the picture: this is the fret model on its own.

Per difficulty: exact lane, chord-shape agreement, how far the wrong frets are, contour agreement (does
the fret go the same way as the official one, note to note), relative interval, hand position (mean fret
over 2 bars against the official one) and what a perfect 2-bar position would recover. Per song section for
Expert. Misses are split into chord / position (right direction, wrong place) / direction.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_generate as E  # noqa: E402
import gen_data as G  # noqa: E402
from chcompanion.autochart import chartio, density, fretv2, generate, hand, pitched  # noqa: E402
from chcompanion.autochart.chartio import OPEN  # noqa: E402

DIFFS = ("expert", "hard", "medium", "easy")
WINDOW = 8                                           # beats: two bars
SECTIONS = ("intro", "prechorus", "chorus", "verse", "bridge", "solo", "breakdown", "outro")


def root_of(note) -> int:
    return 5 if note.lanes[0] == OPEN else note.lanes[0]


def shape_key(note) -> tuple:
    return len(note.lanes), max(note.lanes) - min(note.lanes)


def section_kind(name: str) -> str:
    text = re.sub(r"[^a-z]", "", name.lower())
    return next((k for k in SECTIONS if k in text), "other")


def section_names(chart, ticks: list) -> list:
    """The section kind of each tick; "" when the chart has no sections."""
    marks = sorted(chart.sections or [])
    if not marks:
        return [""] * len(ticks)
    starts = [t for t, _n in marks]
    at = np.searchsorted(starts, ticks, side="right") - 1
    return [section_kind(marks[i][1]) if i >= 0 else "intro" for i in at]


def count(c: Counter, ref: list, gen: list, pairs: list, res: int) -> None:
    """Add one part to ``c``. ``pairs``: [(ref index, gen index)] in order; ``res``: ticks per beat of ref."""
    right_way = {}                                   # pair number -> did the fret move the official way
    for k in range(1, len(pairs)):
        (i, j), (a, b) = pairs[k - 1], pairs[k]
        if a != i + 1 or b != j + 1 or OPEN in (ref[i].lanes[0], ref[a].lanes[0]):
            continue
        want = root_of(ref[a]) - root_of(ref[i])
        got = root_of(gen[b]) - root_of(gen[j])
        right_way[k] = np.sign(want) == np.sign(got)
        c["contour_n"] += 1
        c["contour_ok"] += bool(right_way[k])
        c["interval_ok"] += want == got
        if want:
            c["move_n"] += 1
            c["move_ok"] += bool(right_way[k])
    windows = defaultdict(list)
    for k, (i, j) in enumerate(pairs):
        r, g = ref[i], gen[j]
        c["n"] += 1
        exact = r.lanes == g.lanes
        c["exact"] += exact
        c["root"] += root_of(r) == root_of(g)
        c["chord_flag_ok"] += (len(r.lanes) > 1) == (len(g.lanes) > 1)
        if len(r.lanes) > 1 and len(g.lanes) > 1:
            c["shape_n"] += 1
            c["shape_ok"] += shape_key(r) == shape_key(g)
        d = root_of(g) - root_of(r)
        if d:
            c[f"off{d:+d}"] += 1
        if not exact:
            if not d:
                c["miss_chord"] += 1
            elif k not in right_way:
                c["miss_unknown"] += 1
            else:
                c["miss_position" if right_way[k] else "miss_direction"] += 1
        windows[r.tick // (WINDOW * res)].append((root_of(r), root_of(g)))
    for notes in windows.values():
        five = [(r, g) for r, g in notes if r < 5 and g < 5]
        if len(five) < 4:
            continue
        r, g = np.array(five).T
        c["hand_n"] += 1
        c["hand_abs"] += float(abs(g.mean() - r.mean()))
        c["hand_bias"] += float(g.mean() - r.mean())
        c["shift_n"] += len(five)
        c["shift_ok"] += max(int((np.clip(g + s, 0, 4) == r).sum()) for s in range(-4, 5))
        c["shift_base"] += int((g == r).sum())


def metrics(c: Counter) -> dict:
    div = lambda a, b: round(a / b, 4) if b else 0.0
    misses = sum(c[f"miss_{k}"] for k in ("chord", "position", "direction", "unknown"))
    wrong = sum(v for k, v in c.items() if k.startswith("off"))
    return {"notes": int(c["n"]), "exact": div(c["exact"], c["n"]), "root": div(c["root"], c["n"]),
            "chord_flag": div(c["chord_flag_ok"], c["n"]), "chord_shape": div(c["shape_ok"], c["shape_n"]),
            "contour": div(c["contour_ok"], c["contour_n"]), "contour_moving": div(c["move_ok"], c["move_n"]),
            "interval": div(c["interval_ok"], c["contour_n"]), "hand_error": div(c["hand_abs"], c["hand_n"]),
            "hand_bias": div(c["hand_bias"], c["hand_n"]),
            "shift_gain": div(c["shift_ok"] - c["shift_base"], c["shift_n"]),
            "off": {f"{d:+d}": div(c[f"off{d:+d}"], wrong) for d in (-4, -3, -2, -1, 1, 2, 3, 4)},
            "misses": {k: div(c[f"miss_{k}"], misses) for k in ("chord", "position", "direction", "unknown")}}


def chart_events(chart, delay: float) -> dict:
    """pitched events of the official Expert lead (``chart`` at 192 ticks per beat)."""
    notes = chart.parts[("guitar", "expert")]
    ticks = np.array([n.tick for n in notes], np.int64)
    length = np.array([n.length for n in notes], np.int64)
    return {"ticks": ticks, "length": length, "note_length": length,
            "chord": np.array([len(n.lanes) > 1 for n in notes]),
            "open": np.array([n.lanes[0] == OPEN for n in notes]),
            "time": G.times(chart, [n.tick for n in notes], delay)}


def levels_of(notes: list, chart) -> dict:
    return generate.build_levels("guitar", notes, notes, chart, "hybrid")[1]


def song_parts(d, full: bool = True) -> tuple:
    """(official chart at 192, delay, {mode: {difficulty: (notes, their times)}})."""
    chart = d.chart if d.chart.resolution == 192 else d.chart.rescaled(192)
    delay = G.delay_of(d.song)
    official = chart.parts[("guitar", "expert")]
    ev = chart_events(chart, delay)
    # chart mode: the Expert exactly as the fret model decodes it, lower levels from the app's reducer
    expert = pitched.notes_from_events("guitar", d.audio["guitar"], ev, "hybrid")
    lower = levels_of(expert, chart)
    out = {"chart": {k: (v, G.times(chart, [n.tick for n in v], delay)) for k, v in
                     {**lower, "expert": expert}.items()}}
    assert len(expert) == len(official)
    if full:
        params = {"shape_beta": density.SEPARATED_BETA["guitar"]} if d.separated else None
        made = pitched.events(d.prob["guitar"], d.grid, "guitar", "hybrid", params)
        split = pitched.split_events("guitar", d.audio["guitar"], made, "hybrid")
        tempos, _first = d.grid.tempo_map()
        grid = chartio.Chart(192, tempos, [(0, d.grid.beats_per_bar, 4)])
        built = generate.build_levels("guitar", split[0], split[1], grid, "hybrid", extra=split[2])[1]
        out["full"] = {k: (v, G.times(grid, [n.tick for n in v])) for k, v in built.items()}
    return chart, delay, out


def evaluate(split: str = "dev", full: bool = True, songs: list | None = None) -> dict:
    total = defaultdict(Counter)
    sections = defaultdict(Counter)
    used = 0
    for song in songs or E.songs_of(split):
        d = E.SongData(song, "sep", ["guitar"])
        if not d.ok or "guitar" not in d.prob or len(d.chart.parts[("guitar", "expert")]) < 16:
            continue
        chart, delay, parts = song_parts(d, full)
        used += 1
        for mode, levels in parts.items():
            for diff in DIFFS:
                ref = chart.parts.get(("guitar", diff))
                if not ref or diff not in levels:
                    continue
                gen, gen_t = levels[diff]
                ref_t = G.times(chart, [n.tick for n in ref], delay)
                pairs = E.match(ref_t, gen_t)
                count(total[(mode, diff)], ref, gen, pairs, 192)
                if diff == "expert":
                    names = section_names(chart, [n.tick for n in ref])
                    by = defaultdict(list)
                    for i, j in pairs:
                        if names[i]:
                            by[names[i]].append((i, j))
                    for name, part in by.items():
                        count(sections[(mode, name)], ref, gen, part, 192)
        print(song["key"], flush=True)
    out = {"songs": used, "fret_model": "v2" if fretv2.enabled() else "v1",
           "hand_model": bool(fretv2.enabled() and hand.enabled()), "modes": {}, "sections": {}}
    for (mode, diff), c in total.items():
        out["modes"].setdefault(mode, {})[diff] = metrics(c)
    for (mode, name), c in sections.items():
        out["sections"].setdefault(mode, {})[name] = metrics(c)
    return out


def summary(result: dict) -> str:
    lines = [f"== lead guitar fret diagnostics: {result['songs']} dev songs, separated stems, "
             f"fret model {result['fret_model']}" + (" + hand position" if result.get("hand_model") else "")]
    keys = ("exact", "root", "chord_shape", "contour", "contour_moving", "interval", "hand_error", "hand_bias",
            "shift_gain")
    head = f"{'':22}{'notes':>8}" + "".join(f"{k[:12]:>13}" for k in keys)
    for title, table in (("by difficulty", result["modes"]), ("Expert by section", result["sections"])):
        if table:
            lines += [f"\n-- {title}", head]
        for mode in sorted(table):
            names = [n for n in DIFFS if n in table[mode]] or sorted(table[mode])
            for name in names:
                m = table[mode][name]
                lines.append(f"{mode + ' ' + name:22}{m['notes']:8d}" + "".join(f"{m[k]:13.3f}" for k in keys))
    for mode in sorted(result["modes"]):
        m = result["modes"][mode].get("expert")
        if not m:
            continue
        lines.append(f"\n{mode} Expert misses: " + ", ".join(f"{k} {v:.0%}" for k, v in m["misses"].items()))
        lines.append(f"{mode} Expert wrong root frets by distance (official -> ours): "
                     + " ".join(f"{k}:{v:.0%}" for k, v in m["off"].items()))
    lines.append("\nchart = official notes given (fret model alone); position = right direction, wrong fret; "
                 "shift_gain = root agreement gained if every 2-bar hand position were right")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("split", choices=("dev", "final"))
    ap.add_argument("--json")
    ap.add_argument("--no-full", action="store_true", help="chart mode only")
    args = ap.parse_args()
    result = evaluate(args.split, not args.no_full)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1))
    print(summary(result), flush=True)


if __name__ == "__main__":
    main()
