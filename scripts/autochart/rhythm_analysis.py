"""How official rhythm guitar parts relate to lead and bass, bar by bar.

    python rhythm_analysis.py --json analysis.json --bars bars.jsonl [--workers N]

Every Harmonix / Neversoft chart under <data> (CHC_AC_DATA) that has lead guitar, bass AND rhythm guitar:
<data>/official (manifest.json, charts/<md5>/) and <data>/external/{rhythm,dev,final}/<md5>/.

Split of each song (by title, so no other version of a test song counts as training):
"final", "dev", "rhythm-test" (the test third of train_rhythm.splits()), else "train". The aggregate statistics
use "train" only (--stats-splits); the bar table has every split, tagged.

Definitions (--tol, --follow, --margin change the thresholds):
* A note is one gem tick (a chord counts once). Onsets match one to one within 1/16 beat (resolution / 16).
* f_lead / f_bass: F1 of the bar's rhythm onsets against that part's onsets.
* Class of a bar: "rest" = no rhythm onset; "follows_lead" / "follows_bass" = that F >= 0.7 and the other is
  not, or both are and this one is higher by more than 0.1; "both" = both >= 0.7 within 0.1 of each other
  (lead and bass play about the same there); "own" = neither.
* *_exact: share of matched notes with identical lanes. *_contour: share of matched note pairs where rhythm
  and the other part move the same way (up / down / stay), by lowest lane; open counts as below green.
* on_beat / on_8th / on_16th: note position on the quarter-note grid (the finest of these it lies on).
  fast_share: notes a 16th or less from a neighbour. solo_like (lead): nps >= 4, chord share <= 0.2 and 4 or
  more lanes in the bar.
"""
from __future__ import annotations

import argparse
import bisect
import json
import multiprocessing
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
from chcompanion.autochart import chartio, service  # noqa: E402
from chcompanion.autochart.chartio import DIFFICULTIES, OPEN  # noqa: E402

FOLLOW, MARGIN, TOL_BEATS = 0.7, 0.1, 1 / 16
MIN_NOTES = 24
CLASSES = ("follows_lead", "follows_bass", "both", "own", "rest")
SPLITS = ("train", "dev", "final", "rhythm-test")
LANE_NAMES = {0: "G", 1: "R", 2: "Y", 3: "B", 4: "O", OPEN: "P"}
SECTIONS = (("solo", r"solo"), ("prechorus", r"pre[ -]?chorus"), ("chorus", r"chorus|refrain"),
            ("verse", r"verse"), ("intro", r"intro"), ("outro", r"outro|ending|^end"),
            ("bridge", r"bridge"), ("breakdown", r"break"), ("riff", r"riff|interlude|jam"))


# ---------------------------------------------------------------- finding the songs

def discover(data: Path) -> list:
    """The candidate charts: {key, folder, style, name, artist, split, source}."""
    import train_rhythm

    tests = {}                              # title -> split; later ones win
    for split, songs in (("rhythm-test", train_rhythm.splits()["test"]),
                         ("dev", G.external_songs("dev")), ("final", G.external_songs("final"))):
        tests.update({s["title"]: split for s in songs})

    out, seen = [], set()

    def add(md5, folder, style, name, artist, source):
        title = G.title_key({"name": name}, md5)
        key = (title, (artist or "").lower(), style)
        if md5 in seen or key in seen or style not in ("harmonix", "neversoft") or not folder.is_dir():
            return
        seen.update((md5, key))
        out.append({"key": md5, "folder": str(folder), "style": style, "name": name, "artist": artist,
                    "split": tests.get(title, "train"), "source": source})

    for source in ("rhythm", "dev", "final"):
        for s in G.external_songs(source):
            meta = json.loads((s["folder"] / "meta.json").read_text(encoding="utf-8"))
            add(s["folder"].name, s["folder"], s["style"], meta.get("name") or s["ini"].get("name", ""),
                meta.get("artist") or s["ini"].get("artist", ""), source)
    root = data / "official"
    for row in json.loads((root / "manifest.json").read_text(encoding="utf-8")):
        if "levels" in row and "rhythm" not in row["levels"]:
            continue
        add(row["md5"], root / "charts" / row["md5"], row["style"], row.get("name", ""), row.get("artist", ""),
            "official")
    return out


def load_song(folder) -> tuple:
    """(Chart, {difficulty: rhythm notes})."""
    folder = Path(folder)
    chart = chartio.read_chart(folder)
    path = next(folder / n for n in ("notes.mid", "notes.chart") if (folder / n).is_file())
    return chart, service.read_rhythm(path.read_bytes(), chartio.read_song_ini(folder))


# ---------------------------------------------------------------- small pieces

def section_label(name: str) -> str:
    text = name.lower().replace("_", " ")
    return next((label for label, pattern in SECTIONS if re.search(pattern, text)), "other")


def bar_edges(chart, first: int, last: int) -> list:
    """Bar start ticks (plus the end) covering first..last, from the time signatures."""
    sigs = sorted(chart.timesigs) or [(0, 4, 4)]
    if sigs[0][0] > 0:
        sigs.insert(0, (0, 4, 4))
    edges = []
    for i, (t, num, den) in enumerate(sigs):
        stop = sigs[i + 1][0] if i + 1 < len(sigs) else last + 1
        step = max(1, chart.resolution * 4 * num // den)
        x = t
        while x < stop and x <= last:
            edges.append((x, step))
            x += step
    starts = [x for x, _s in edges]
    k = max(0, bisect.bisect_right(starts, first) - 1)
    edges = edges[k:]
    return [x for x, _s in edges] + [max(edges[-1][0] + edges[-1][1], last + 1)]


def match(a: list, b: list, tol: float) -> list:
    """One-to-one onset matching of two tick-sorted note lists: [(index in a, index in b)]."""
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        d = a[i].tick - b[j].tick
        if abs(d) <= tol:
            out.append((i, j))
            i, j = i + 1, j + 1
        elif d < 0:
            i += 1
        else:
            j += 1
    return out


def root(note) -> int:
    """Lowest lane, open below green."""
    return -1 if note.lanes[0] == OPEN else note.lanes[0]


def shape(lanes: tuple) -> str:
    return "".join(LANE_NAMES[l] for l in lanes)


def sign(x: int) -> int:
    return (x > 0) - (x < 0)


def f1(matched: int, a: int, b: int) -> float:
    return 2 * matched / (a + b) if a + b else 0.0


def classify(n_rhythm: int, f_lead: float, f_bass: float, follow: float = FOLLOW, margin: float = MARGIN) -> str:
    if not n_rhythm:
        return "rest"
    lead, bass = f_lead >= follow, f_bass >= follow
    if lead and bass:
        if abs(f_lead - f_bass) <= margin + 1e-9:
            return "both"
        return "follows_lead" if f_lead > f_bass else "follows_bass"
    return "follows_lead" if lead else "follows_bass" if bass else "own"


def position(tick: int, origin: int, res: int, tol: float) -> str:
    for name, step in (("on_beat", res), ("on_8th", res / 2), ("on_16th", res / 4)):
        d = (tick - origin) % step
        if min(d, step - d) <= tol:
            return name
    return "off_grid"


def features(notes: list, idx: list, seconds: float, origin: int, res: int, tol: float) -> dict:
    """One part in one bar: ``idx`` are the indices of its notes there, ``notes`` the whole part."""
    bar = [notes[i] for i in idx]
    n = len(bar)
    f = {"n": n, "nps": round(n / max(seconds, 1e-3), 3)}
    share = lambda test: round(sum(map(test, bar)) / n, 3) if n else 0.0
    f["chord"] = share(lambda x: len(x.lanes) > 1)
    f["sustain"] = share(lambda x: x.length > 0)
    f["open"] = share(lambda x: OPEN in x.lanes)
    moves = [abs(root(notes[i]) - root(notes[i - 1])) for i in idx if i]
    f["fret_move"] = round(sum(moves) / len(moves), 3) if moves else 0.0
    lanes = {l for x in bar for l in x.lanes}
    f["lanes"] = len(lanes)
    frets = [l for l in lanes if l != OPEN]
    f["span"] = max(frets) - min(frets) if frets else 0
    gap = res / 4 + tol
    fast = sum((i > 0 and notes[i].tick - notes[i - 1].tick <= gap)
               or (i + 1 < len(notes) and notes[i + 1].tick - notes[i].tick <= gap) for i in idx)
    f["fast_share"] = round(fast / n, 3) if n else 0.0
    where = Counter(position(x.tick, origin, res, tol) for x in bar)
    for k in ("on_beat", "on_8th", "on_16th"):
        f[k] = round(where[k] / n, 3) if n else 0.0
    run = best = 0
    previous = None
    for x in bar:
        run = run + 1 if x.lanes == previous else 1
        previous, best = x.lanes, max(best, run)
    f["same_run"] = best
    return f


def own_pattern(f: dict) -> str:
    """What kind of bar the rhythm plays when it follows neither part."""
    if f["chord"] >= 0.5:
        if f["sustain"] >= 0.5 or f["n"] <= 2:
            return "held_chords"
        if f["on_beat"] >= 0.99:
            return "chord_strum_beats"
        return "chord_strum_8ths" if f["on_beat"] + f["on_8th"] >= 0.99 else "chord_syncopated"
    return "held_notes" if f["sustain"] >= 0.5 else "single_note_line"


# ---------------------------------------------------------------- one song

def analyse(chart, lead: list, bass: list, rhythm: list, tol_beats: float = TOL_BEATS, follow: float = FOLLOW,
            margin: float = MARGIN, sp: dict | None = None) -> tuple:
    """(bar rows, matched-note records) for one difficulty of one song."""
    res = chart.resolution
    tol = res * tol_beats
    parts = {"l": lead, "b": bass, "r": rhythm}
    everything = [n.tick for p in parts.values() for n in p]
    first, last = min(everything), max(everything)
    edges = bar_edges(chart, max(0, first + int(tol)), last + int(tol))
    nbars = len(edges) - 1
    bar_of = lambda tick: min(nbars - 1, max(0, bisect.bisect_right(edges, tick + tol) - 1))
    in_bar = {p: [[] for _ in range(nbars)] for p in parts}
    for p, notes in parts.items():
        for i, n in enumerate(notes):
            in_bar[p][bar_of(n.tick)].append(i)
    tm = chart.tempo_map()
    t0, t1 = tm.seconds(first), tm.seconds(last)

    pairs = {p: dict(match(rhythm, parts[p], tol)) for p in ("l", "b")}     # rhythm index -> other index
    lead_bass = dict(match(lead, bass, tol))
    contour = {}                                                            # part -> rhythm index -> same way?
    for p, m in pairs.items():
        order = sorted(m)
        contour[p] = {i: sign(root(rhythm[i]) - root(rhythm[h]))
                         == sign(root(parts[p][m[i]]) - root(parts[p][m[h]])) for h, i in zip(order, order[1:])}

    sections = sorted(chart.sections)
    starts = [t for t, _n in sections]
    sp = sp if sp is not None else chart.star_power
    rows, matched = [], []
    for k in range(nbars):
        a, b = edges[k], edges[k + 1]
        half = (b - a) / 2
        seconds = tm.seconds(b) - tm.seconds(a)
        s = bisect.bisect_right(starts, a + half) - 1
        boundary = s >= 0 and starts[s] > a - half
        row = {"bar": k, "tick": a, "seconds": round(seconds, 3),
               "pos": round(min(1.0, max(0.0, (tm.seconds(a) - t0) / max(t1 - t0, 1e-6))), 4),
               "section": section_label(sections[s][1]) if s >= 0 else "none",
               "section_raw": sections[s][1] if s >= 0 else "",
               "section_start": bool(boundary), "has_sections": bool(sections)}
        idx = {p: in_bar[p][k] for p in parts}
        for p, notes in parts.items():
            row.update({f"{p}_{key}": v for key, v in features(notes, idx[p], seconds, a, res, tol).items()})
        for p, inst in (("l", "guitar"), ("b", "bass")):
            row[f"{p}_sp"] = any(t < b and t + max(length, 1) > a for t, length in sp.get(inst, []))
        row["l_solo_like"] = bool(row["l_nps"] >= 4 and row["l_chord"] <= 0.2 and row["l_lanes"] >= 4)
        ri = idx["r"]
        hit = {}
        for p, name in (("l", "lead"), ("b", "bass")):
            m = pairs[p]
            hit[p] = [i for i in ri if i in m]
            row[f"f_{name}"] = round(f1(len(hit[p]), len(ri), len(idx[p])), 3)
            row[f"r_in_{name}"] = round(len(hit[p]) / len(ri), 3) if ri else 0.0
            exact = [rhythm[i].lanes == parts[p][m[i]].lanes for i in hit[p]]
            row[f"{name}_exact"] = round(sum(exact) / len(exact), 3) if exact else None
            moves = [contour[p][i] for i in ri if i in contour[p]]
            row[f"{name}_contour"] = round(sum(moves) / len(moves), 3) if moves else None
        row["r_in_either"] = round(len(set(hit["l"]) | set(hit["b"])) / len(ri), 3) if ri else 0.0
        row["f_lead_bass"] = round(f1(sum(i in lead_bass for i in idx["l"]), len(idx["l"]), len(idx["b"])), 3)
        row["r_chord3"] = round(sum(len(rhythm[i].lanes) > 2 for i in ri) / len(ri), 3) if ri else 0.0
        row["r_held"] = any(n.length and n.tick < a and n.tick + n.length >= a + half for n in rhythm)
        row["r_pattern"] = ""
        if ri:
            slots = ["."] * max(1, round((b - a) / (res / 4)))
            for i in ri:
                slots[min(len(slots) - 1, max(0, round((rhythm[i].tick - a) / (res / 4))))] = "x"
            row["r_pattern"] = "".join(slots)
        row["class"] = classify(len(ri), row["f_lead"], row["f_bass"], follow, margin)
        row["own_pattern"] = (own_pattern({key[2:]: v for key, v in row.items() if key.startswith("r_")})
                              if row["class"] == "own" else "")
        rows.append(row)
        for i in hit["b"]:
            o = bass[pairs["b"][i]]
            matched.append((row["class"], shape(o.lanes), shape(rhythm[i].lanes),
                            None if OPEN in o.lanes or OPEN in rhythm[i].lanes
                            else rhythm[i].lanes[0] - o.lanes[0]))
    return rows, matched


def song_summary(lead: list, bass: list, rhythm: list) -> dict:
    n = len(rhythm)
    return {"rhythm_notes": n,
            "nps_ratio_lead": n / len(lead), "nps_ratio_bass": n / len(bass),
            "chord_sizes": dict(Counter(str(len(x.lanes)) for x in rhythm)),
            "sustain_share": sum(x.length > 0 for x in rhythm) / n,
            "open_share": sum(OPEN in x.lanes for x in rhythm) / n,
            "lanes": dict(Counter(LANE_NAMES[l] for x in rhythm for l in x.lanes)),
            "identical_to_lead": [(x.tick, x.lanes) for x in rhythm] == [(x.tick, x.lanes) for x in lead],
            "identical_to_bass": [(x.tick, x.lanes) for x in rhythm] == [(x.tick, x.lanes) for x in bass]}


def process(job: tuple) -> dict:
    """One song, all difficulties (runs in a worker process)."""
    song, opts = job
    result = {"song": song, "diffs": {}, "skipped": {}, "error": None}
    try:
        chart, rhythm = load_song(song["folder"])
        if not rhythm:
            result["skipped"] = {d: "no rhythm part" for d in DIFFICULTIES}
            return result
        for diff in DIFFICULTIES:
            lead, bass = chart.parts.get(("guitar", diff), []), chart.parts.get(("bass", diff), [])
            r = rhythm.get(diff, [])
            short = [name for name, p in (("lead", lead), ("bass", bass), ("rhythm", r)) if len(p) < MIN_NOTES]
            if short:
                result["skipped"][diff] = f"{'+'.join(short)} under {MIN_NOTES} notes"
                continue
            rows, matched = analyse(chart, lead, bass, r, **opts)
            result["diffs"][diff] = {"rows": rows, "matched": matched, "summary": song_summary(lead, bass, r)}
    except Exception as e:  # noqa: BLE001 - one bad chart must not stop the run
        result["error"] = f"{type(e).__name__}: {e}"
    return result


# ---------------------------------------------------------------- aggregation

def mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 4) if values else None


def quartiles(values: list) -> dict:
    if len(values) < 2:
        return {"p25": None, "median": round(values[0], 3) if values else None, "p75": None}
    a, b, c = statistics.quantiles(values, n=4, method="inclusive")
    return {"p25": round(a, 3), "median": round(b, 3), "p75": round(c, 3)}


def shares(counter: Counter, top: int | None = None) -> dict:
    total = sum(counter.values())
    return {str(k): round(v / total, 4) for k, v in counter.most_common(top)}


def switching(songs: list) -> dict:
    """``songs``: the bar rows of each song. Rest bars are skipped over for switches."""
    runs = defaultdict(list)
    pairs = Counter()
    moves = Counter()
    for rows in songs:
        length = 1
        for prev, row in zip(rows, rows[1:] + [None]):
            if row is not None and row["class"] == prev["class"]:
                length += 1
            else:
                runs[prev["class"]].append(length)
                length = 1
        previous, boundary = None, False
        for row in rows:
            boundary |= row["section_start"]
            if row["class"] == "rest":
                continue
            if previous is not None:
                switched = row["class"] != previous
                if row["has_sections"]:
                    pairs[(switched, boundary)] += 1
                moves["pairs"] += 1
                if switched:
                    moves["switches"] += 1
                    moves[f"{previous}>{row['class']}"] += 1
            previous, boundary = row["class"], False
    at = pairs[(True, True)] + pairs[(False, True)]
    switched = pairs[(True, True)] + pairs[(True, False)]
    total = sum(pairs.values())
    ratio = lambda a, b: round(a / b, 4) if b else None
    return {
        "run_bars": {c: {"runs": len(v), "mean": round(sum(v) / len(v), 2), "median": statistics.median(v),
                         "hist": {str(k): n for k, n in sorted(Counter(min(x, 17) for x in v).items())}}
                     for c, v in runs.items()},
        "switch_rate": ratio(moves["switches"], moves["pairs"]),
        "switches_at_section_start": ratio(pairs[(True, True)], switched),
        "all_bar_steps_at_section_start": ratio(at, total),
        "switch_rate_at_section_start": ratio(pairs[(True, True)], at),
        "switch_rate_inside_section": ratio(pairs[(True, False)], total - at),
        "transitions": {k: v for k, v in moves.most_common() if ">" in k},
    }


def aggregate(results: list) -> dict:
    """``results``: the per-difficulty dicts {"rows", "matched", "summary"} of the songs to count."""
    rows = [r for d in results for r in d["rows"]]
    playing = [r for r in rows if r["class"] != "rest"]
    matched = [m for d in results for m in d["matched"]]
    summaries = [d["summary"] for d in results]
    classes = Counter(r["class"] for r in rows)
    by = {c: [r for r in rows if r["class"] == c] for c in CLASSES}
    similarity = ("f_lead", "f_bass", "f_lead_bass", "r_in_lead", "r_in_bass", "r_in_either", "lead_exact",
                  "bass_exact", "lead_contour", "bass_contour")
    feature_keys = [k for k in (rows[0] if rows else {})
                    if k[:2] in ("l_", "b_", "r_") and k not in ("r_pattern",) and not k.startswith("r_in_")]
    chord_sizes, lanes = Counter(), Counter()
    for s in summaries:
        chord_sizes.update(s["chord_sizes"])
        lanes.update(s["lanes"])

    follow = [m for m in matched if m[0] == "follows_bass"]
    single = [m for m in follow if len(m[1]) == 1]
    own = by["own"]
    by_section = defaultdict(Counter)
    for r in playing:
        by_section[r["section"]][r["class"]] += 1
    return {
        "songs": len(results), "bars": len(rows),
        "class_share": {c: round(classes[c] / len(rows), 4) if rows else 0 for c in CLASSES},
        "class_share_playing": {c: round(classes[c] / len(playing), 4) if playing else 0 for c in CLASSES[:-1]},
        "rest_bars_held": mean(r["r_held"] for r in by["rest"]),
        "similarity_playing_bars": {k: mean(r[k] for r in playing) for k in similarity},
        "class_by_section": {s: {"bars": sum(c.values()), **shares(c)} for s, c in sorted(by_section.items())},
        "bar_features_by_class": {c: {k: mean(r[k] for r in v) for k in feature_keys} for c, v in by.items() if v},
        "rhythm_part": {
            "nps_ratio_lead": quartiles([s["nps_ratio_lead"] for s in summaries]),
            "nps_ratio_bass": quartiles([s["nps_ratio_bass"] for s in summaries]),
            "chord_share": round(1 - chord_sizes["1"] / max(sum(chord_sizes.values()), 1), 4),
            "chord_sizes": shares(chord_sizes),
            "sustain_share": mean(s["sustain_share"] for s in summaries),
            "open_share": mean(s["open_share"] for s in summaries),
            "lane_use": shares(lanes),
            "identical_to_lead_songs": sum(s["identical_to_lead"] for s in summaries),
            "identical_to_bass_songs": sum(s["identical_to_bass"] for s in summaries),
        },
        "switching": switching([d["rows"] for d in results]),
        "bass_following": {
            "matched_notes": len(follow),
            "lane_shift_rhythm_minus_bass": shares(Counter(m[3] for m in follow if m[3] is not None)),
            "open_bass_becomes": shares(Counter(m[2] for m in follow if m[1] == "P"), 10),
            "single_bass_becomes_chord": mean(len(m[2]) > 1 for m in single),
            "chord_shapes_from_single_bass": shares(Counter(f"{m[1]}>{m[2]}" for m in single if len(m[2]) > 1), 20),
            "shape_map": shares(Counter(f"{m[1]}>{m[2]}" for m in follow), 30),
        },
        "own_bars": {
            "bars": len(own),
            "kinds": shares(Counter(r["own_pattern"] for r in own)),
            "onset_patterns_16ths": shares(Counter(r["r_pattern"] for r in own), 20),
            "notes_per_bar": quartiles([r["r_n"] for r in own]),
            **{k: mean(r[f"r_{k}"] for r in own) for k in ("chord", "sustain", "on_beat", "on_8th", "on_16th")},
        },
    }


def report(stats: dict) -> None:
    for style, diffs in stats.items():
        for diff in reversed(DIFFICULTIES):
            a = diffs.get(diff)
            if not a:
                continue
            part = a["rhythm_part"]
            pct = lambda d: " ".join(f"{k}={v:.1%}" for k, v in d.items() if isinstance(v, float))
            print(f"\n== {style} {diff}: {a['songs']} songs, {a['bars']} bars")
            print("  bars (all):     " + pct(a["class_share"]))
            print("  bars (playing): " + pct(a["class_share_playing"]))
            print(f"  nps vs lead {part['nps_ratio_lead']['median']}  vs bass {part['nps_ratio_bass']['median']}  "
                  f"chords {part['chord_share']}  sustains {part['sustain_share']}  open {part['open_share']}")
            if diff != "expert":
                continue
            sw, bf, own = a["switching"], a["bass_following"], a["own_bars"]
            print("  similarity: " + json.dumps(a["similarity_playing_bars"]))
            print("  rhythm chord sizes: " + json.dumps(part["chord_sizes"]) + "  lanes: "
                  + json.dumps(part["lane_use"]))
            print(f"  whole part identical to lead in {part['identical_to_lead_songs']} songs, to bass in "
                  f"{part['identical_to_bass_songs']}")
            print("  run length (bars): " + " ".join(f"{c}={v['mean']}" for c, v in sw["run_bars"].items()))
            print(f"  switch rate {sw['switch_rate']}; at section starts {sw['switch_rate_at_section_start']} vs "
                  f"inside {sw['switch_rate_inside_section']}; {sw['switches_at_section_start']} of switches are "
                  f"at a section start (all bar steps: {sw['all_bar_steps_at_section_start']})")
            print("  class by section: " + json.dumps(a["class_by_section"]))
            print("  following bass, lane shift: " + json.dumps(bf["lane_shift_rhythm_minus_bass"]))
            print(f"  single bass note -> chord {bf['single_bass_becomes_chord']}: "
                  + json.dumps(dict(list(bf["chord_shapes_from_single_bass"].items())[:8])))
            print("  open bass note -> " + json.dumps(bf["open_bass_becomes"]))
            print(f"  own bars: {json.dumps(own['kinds'])}; chords {own['chord']} sustains {own['sustain']} "
                  f"on beat {own['on_beat']}")
            print("  own onset patterns: " + json.dumps(dict(list(own["onset_patterns_16ths"].items())[:8])))


# ---------------------------------------------------------------- run

def run(data: Path, json_path: Path, bars_path: Path, workers: int, stats_splits: tuple = ("train",),
        **opts) -> dict:
    songs = discover(data)
    print(f"{len(songs)} candidate charts under {data}", flush=True)
    jobs = [(s, opts) for s in songs]
    if workers > 1:
        with multiprocessing.get_context("spawn").Pool(workers) as pool:
            results = pool.map(process, jobs, chunksize=2)
    else:
        results = [process(j) for j in jobs]

    json_path.parent.mkdir(parents=True, exist_ok=True)
    bars_path.parent.mkdir(parents=True, exist_ok=True)
    skipped, used, listing, counted = Counter(), defaultdict(Counter), [], defaultdict(list)
    with open(bars_path, "w", encoding="utf-8", newline="\n") as out:
        for result in results:
            song = result["song"]
            if result["error"]:
                skipped["failed to parse"] += 1
                print("skipped", song["key"], song["name"], result["error"], file=sys.stderr, flush=True)
                continue
            skipped.update(f"{d}: {why}" for d, why in result["skipped"].items())
            if not result["diffs"]:
                continue
            listing.append({**{k: song[k] for k in ("key", "name", "artist", "style", "split", "source")},
                            "diffs": {d: v["summary"] for d, v in result["diffs"].items()}})
            for diff, value in result["diffs"].items():
                used[diff][song["split"]] += 1
                head = {"song": song["key"], "style": song["style"], "split": song["split"], "diff": diff}
                for row in value["rows"]:
                    out.write(json.dumps(head | row, separators=(",", ":")) + "\n")
                if song["split"] in stats_splits:
                    counted[(song["style"], diff)].append(value)
                    counted[("all", diff)].append(value)

    stats = {}
    for style in ("harmonix", "neversoft", "all"):
        found = {d: aggregate(counted[(style, d)]) for d in DIFFICULTIES if counted.get((style, d))}
        if found:
            stats[style] = found
    result = {"meta": {"follow": opts.get("follow", FOLLOW), "margin": opts.get("margin", MARGIN),
                       "tol_beats": opts.get("tol_beats", TOL_BEATS), "min_notes": MIN_NOTES,
                       "stats_splits": list(stats_splits), "data": str(data)},
              "counts": {"candidates": len(songs), "used": {d: dict(c) for d, c in used.items()},
                         "skipped": dict(skipped)},
              "songs": listing, "stats": stats}
    json_path.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print("used (difficulty -> split -> songs): " + json.dumps(result["counts"]["used"]))
    print("skipped: " + json.dumps(result["counts"]["skipped"]))
    report(stats)
    print(f"\nwrote {json_path} and {bars_path}", flush=True)
    return result


def main(argv: list | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", type=Path, required=True, help="aggregate statistics")
    ap.add_argument("--bars", type=Path, help="per-bar table, JSON lines (default: bars.jsonl next to --json)")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 2))
    ap.add_argument("--stats-splits", nargs="+", default=["train"], choices=SPLITS)
    ap.add_argument("--follow", type=float, default=FOLLOW)
    ap.add_argument("--margin", type=float, default=MARGIN)
    ap.add_argument("--tol", type=float, default=TOL_BEATS, help="onset tolerance in beats")
    a = ap.parse_args(argv)
    return run(G.DATA, a.json, a.bars or a.json.with_name("bars.jsonl"), a.workers, tuple(a.stats_splits),
               follow=a.follow, margin=a.margin, tol_beats=a.tol)


if __name__ == "__main__":
    main()
