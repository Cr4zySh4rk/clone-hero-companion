"""The rhythm guitar: a weave of the best parts of the lead guitar and the bass.

Official rhythm parts play the lead's rhythm in some bars, the bass's in others, and something of their own
in a few (scripts/autochart/rhythm_analysis.py; GENERATOR_NOTES.md, "Rhythm guitar"). So, bar by bar:

1. measure the lead and the bass (:func:`song_bars`, the same measurements the training table holds);
2. a small logistic regression (``models/rhythm_weave.json``) gives P(lead), P(bass), P(own);
3. :func:`decode` smooths that over the song: switching is cheaper where a section or phrase starts, and a
   part is kept for at least two bars;
4. the chosen bars are rendered (the lead as it is, the bass moved under the hand with power chords, or held
   chords / strums), dense bars are thinned, and the hand is kept in place where the source changes;
5. the usual grammar leaves no overlap and no sustain that reaches the next note.

One part, one note at a time: lead and bass are never stacked. No numpy needed up to step 5.
"""
from __future__ import annotations

import bisect
import json
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from . import grammar
from .chartio import DIFFICULTIES, OPEN, Note

MODEL_PATH = Path(__file__).parent / "models" / "rhythm_weave.json"
STYLE = "hybrid"
STATES = ("lead", "bass", "own")
LANES = "GRYBO"
TOL_BEATS = 1 / 16
UNAVAILABLE = -30.0        # log probability of a part that has nothing to play in a bar
SECTIONS = (("solo", r"solo"), ("prechorus", r"pre[ -]?chorus"), ("chorus", r"chorus|refrain"),
            ("verse", r"verse"), ("intro", r"intro"), ("outro", r"outro|ending|^end"),
            ("bridge", r"bridge"), ("breakdown", r"break"), ("riff", r"riff|interlude|jam"))
_BAR_KEYS = ("nps", "chord", "sustain", "fast_share", "fret_move", "lanes", "on_beat", "same_run")


# ---------------------------------------------------------------- measuring (shared with rhythm_analysis.py)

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


def f1(matched: int, a: int, b: int) -> float:
    return 2 * matched / (a + b) if a + b else 0.0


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


def solo_like(row: dict) -> bool:
    return bool(row["l_nps"] >= 4 and row["l_chord"] <= 0.2 and row["l_lanes"] >= 4)


def song_bars(lead: list, bass: list, chart) -> list:
    """One dict per bar: the fields of rhythm_analysis.py's bar table that do not involve a rhythm part, plus
    "tick", "end" and the note indices "li" / "bi"."""
    if not lead and not bass:
        return []
    res = chart.resolution
    tol = res * TOL_BEATS
    ticks = [n.tick for p in (lead, bass) for n in p]
    first, last = min(ticks), max(ticks)
    edges = bar_edges(chart, max(0, first + int(tol)), last + int(tol))
    nbars = len(edges) - 1
    bar_of = lambda tick: min(nbars - 1, max(0, bisect.bisect_right(edges, tick + tol) - 1))
    in_bar = [[[] for _ in range(nbars)] for _p in (0, 1)]
    for p, notes in enumerate((lead, bass)):
        for i, n in enumerate(notes):
            in_bar[p][bar_of(n.tick)].append(i)
    tm = chart.tempo_map()
    t0, t1 = tm.seconds(first), tm.seconds(last)
    both = dict(match(lead, bass, tol))
    sections = sorted(chart.sections)
    starts = [t for t, _n in sections]
    rows = []
    for k in range(nbars):
        a, b = edges[k], edges[k + 1]
        half = (b - a) / 2
        seconds = tm.seconds(b) - tm.seconds(a)
        s = bisect.bisect_right(starts, a + half) - 1
        li, bi = in_bar[0][k], in_bar[1][k]
        row = {"bar": k, "tick": a, "end": b, "seconds": seconds, "li": li, "bi": bi,
               "pos": min(1.0, max(0.0, (tm.seconds(a) - t0) / max(t1 - t0, 1e-6))),
               "section": section_label(sections[s][1]) if s >= 0 else "none",
               "section_start": bool(s >= 0 and starts[s] > a - half), "has_sections": bool(sections)}
        for prefix, notes, idx in (("l", lead, li), ("b", bass, bi)):
            row.update({f"{prefix}_{key}": v for key, v in features(notes, idx, seconds, a, res, tol).items()})
        row["f_lead_bass"] = f1(sum(i in both for i in li), len(li), len(bi))
        row["l_solo_like"] = solo_like(row)
        rows.append(row)
    if not sections:
        for k in phrase_starts(rows):
            rows[k]["section_start"] = True
    return rows


def phrase_starts(rows: list) -> list:
    """Bars that start a phrase, for charts without sections: where what lead and bass play changes (two bars
    against the two before, at least four bars apart), and at the latest every eight bars."""
    v = [(r["l_nps"], r["b_nps"], 4 * r["l_chord"], 4 * r["l_sustain"]) for r in rows]

    def change(k):
        if k < 1:
            return 0.0
        before, after = v[max(0, k - 2):k], v[k:k + 2]
        mean = lambda part, i: sum(x[i] for x in part) / len(part)
        return math.sqrt(sum((mean(after, i) - mean(before, i)) ** 2 for i in range(4)))

    out, last = [0] if rows else [], 0
    for k in range(1, len(rows)):
        since = k - last
        c = change(k)
        peak = c >= 2.0 and c >= change(k - 1) and (k + 1 >= len(rows) or c >= change(k + 1))
        if (peak and since >= 4) or since >= 8:
            out.append(k)
            last = k
    return out


# ---------------------------------------------------------------- the selector

FEATURES = tuple(f"{p}_{k}" for p in "lb" for k in _BAR_KEYS) + (
    "l_solo_like", "f_lead_bass", "nps_diff", "l_empty", "b_empty", "l_sparse", "pos",
    *(f"sec_{name}" for name, _p in SECTIONS))


def vector(row: dict) -> list:
    """The selector's inputs, from a row of :func:`song_bars` or of the training table."""
    extra = {"l_solo_like": float(row["l_solo_like"]), "nps_diff": row["l_nps"] - row["b_nps"],
             "l_empty": float(not row["l_n"]), "b_empty": float(not row["b_n"]), "l_sparse": float(row["l_n"] <= 2)}
    out = []
    for name in FEATURES:
        if name.startswith("sec_"):
            out.append(float(row["section"] == name[4:]))
        else:
            out.append(float(extra[name] if name in extra else row[name]))
    return out


@lru_cache(maxsize=4)
def load_params(path: str = str(MODEL_PATH)) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def probabilities(row: dict, params: dict) -> list:
    """[P(lead), P(bass), P(own)] of one bar."""
    x = dict(zip(FEATURES, vector(row)))
    mean, std = params.get("mean") or {}, params.get("std") or {}
    scores = []
    for state in STATES:
        w = params["weights"][state]
        scores.append(w.get("bias", 0.0) + sum(v * (x[k] - mean.get(k, 0.0)) / (std.get(k) or 1.0)
                                               for k, v in w.items() if k != "bias" and k in x))
    top = max(scores)
    e = [math.exp(s - top) for s in scores]
    return [v / sum(e) for v in e]


def emissions(row: dict, params: dict) -> list:
    """Log probabilities for :func:`decode`, with the parts that cannot play this bar ruled out."""
    r = params["render"]
    own = (row["l_n"] + row["b_n"] > 0) and (row["l_nps"] <= r["own_max_nps"] or row["l_sustain"] >= 0.5)
    ok = (row["l_n"] > 0, row["b_n"] > 0, own)
    return [math.log(max(p, 1e-4)) if fine else UNAVAILABLE for p, fine in zip(probabilities(row, params), ok)]


def decode(rows: list, params: dict) -> list:
    """The part of every bar ("lead" / "bass" / "own", None where neither lead nor bass plays): Viterbi over
    the playing bars. After a rest, and where a section or phrase starts, switching is cheaper; leaving a
    part before ``min_run`` bars costs ``min_run_penalty``."""
    h = params["hmm"]
    need = max(1, int(h["min_run"]))
    playing = [k for k, r in enumerate(rows) if r["l_n"] or r["b_n"]]
    out: list = [None] * len(rows)
    if not playing:
        return out
    first = emissions(rows[playing[0]], params)
    score = {(s, 1): first[s] for s in range(3)}
    back = []
    for prev, k in zip(playing, playing[1:]):
        em = emissions(rows[k], params)
        rested = k != prev + 1
        p = h["p_switch_start"] if rows[k]["section_start"] or rested else h["p_switch_inside"]
        p = min(max(p, 1e-4), 1 - 1e-4)
        new, came = {}, {}
        for (s, age), value in score.items():
            for t in range(3):
                if t == s:
                    key, step = (t, min(age + 1, need)), math.log(1 - p)
                else:
                    key, step = (t, 1), math.log(p / 2)
                    if age < need and not rested:
                        step -= h["min_run_penalty"]
                total = value + step + em[t]
                if total > new.get(key, -math.inf):
                    new[key], came[key] = total, (s, age)
        score = new
        back.append(came)
    state = max(score, key=lambda key: score[key] - (h["min_run_penalty"] if key[1] < need else 0.0))
    for i in range(len(playing) - 1, -1, -1):
        out[playing[i]] = STATES[state[0]]
        if i:
            state = back[i - 1][state]
    return out


# ---------------------------------------------------------------- rendering

def _five(note: Note) -> Note:
    """Without opens (they become green) and flags."""
    return Note(note.tick, note.length, tuple(0 if l == OPEN else l for l in note.lanes))


def _moved(note: Note, delta: int) -> Note:
    return Note(note.tick, note.length, tuple(min(4, max(0, l + delta)) for l in note.lanes))


def _power(lane: int, gap: int = 1) -> tuple:
    a = min(max(lane, 0), 4 - gap)
    return (a, a + gap)


def _centre(notes: list) -> float:
    return sum(n.lanes[0] for n in notes) / len(notes)


def _choose_shift(notes: list, centre: float | None, previous: int | None, params: dict) -> int:
    """How far to move a bar of bass: likely in the official charts, close to where the hand is, nothing
    pushed off the neck, and the same as the bar before when that is as good."""
    shares = params["render"]["lane_shift"]
    frets = [n.lanes[0] for n in notes if OPEN not in n.lanes]
    if not frets:
        return 0

    def score(shift):
        value = math.log(max(shares.get(str(shift), 0.0), 1e-3))
        value -= 3.0 * sum(not 0 <= f + shift <= 4 for f in frets)
        if centre is not None:
            value -= abs(sum(frets) / len(frets) + shift - centre)
        return value + (1.0 if shift == previous else 0.0)

    return max((0, -1, -2, 1, 2), key=score)


def _chord_for(bass_lanes: tuple, target: int, params: dict) -> tuple:
    """The power chord an official rhythm part would put on this bass note, with the hand at ``target``."""
    key = "P" if OPEN in bass_lanes else LANES[bass_lanes[0]]
    shapes = params["render"]["shape_map"].get(key) or {}
    near = [(w, s) for s, w in shapes.items() if len(s) == 2 and abs(LANES.index(s[0]) - target) <= 1]
    if near:
        shape = max(near)[1]
        return (LANES.index(shape[0]), LANES.index(shape[1]))
    return _power(target)


def _bass_bar(notes: list, shift: int, res: int, origin: int, around: list, params: dict) -> list:
    """``notes`` of the bass as guitar notes. ``around``: the whole bass part, to find fast notes."""
    tol = res * TOL_BEATS
    out, singles = [], []
    ticks = [n.tick for n in around]
    for n in notes:
        if OPEN in n.lanes:
            lanes = (0,)
        else:
            lanes = tuple(sorted({min(4, max(0, l + shift)) for l in n.lanes}))[:2]
        out.append(Note(n.tick, n.length, lanes))
        i = bisect.bisect_left(ticks, n.tick)
        near = [abs(ticks[j] - n.tick) for j in (i - 1, i + 1) if 0 <= j < len(ticks)]
        strength = {"on_beat": 3, "on_8th": 2}.get(position(n.tick, origin, res, tol), 0)
        if len(n.lanes) == 1 and strength and all(d > res / 4 + tol for d in near):
            singles.append((-strength, -n.length, n.tick, len(out) - 1, n.lanes))
    already = sum(len(n.lanes) > 1 for n in out)
    wanted = int(round(params["render"]["chord_rate"] * len(out))) - already
    for _s, _l, _t, i, source in sorted(singles)[:max(0, wanted)]:
        note = out[i]
        out[i] = Note(note.tick, note.length, _chord_for(source, note.lanes[0], params))
    return out


def _own_bar(row: dict, lead: list, bass: list, res: int, params: dict) -> list:
    """Held chords where the source holds or barely plays, else a strum, both on the lead's chords or the
    bass's root."""
    tol = res * TOL_BEATS
    a, b = row["tick"], row["end"]
    here = [lead[i] for i in row["li"]]
    source = here or [bass[i] for i in row["bi"]]
    lead_ticks = [n.tick for n in lead]
    bass_ticks = [n.tick for n in bass]

    def chord(tick):
        i = bisect.bisect_right(lead_ticks, tick + tol) - 1
        if i >= 0 and len(lead[i].lanes) > 1:
            return _five(lead[i]).lanes[:2]
        j = bisect.bisect_right(bass_ticks, tick + tol) - 1
        if j < 0 and i >= 0:
            return _power(_five(lead[i]).lanes[0])
        return _power(_five((bass or lead)[max(j, 0)]).lanes[0])

    held = sum(n.length > 0 for n in source) >= len(source) / 2 or len(source) <= 2
    if not held:
        onsets = sorted({n.tick for i, part in (("li", lead), ("bi", bass)) for n in (part[k] for k in row[i])})
        slots = max(1, round((b - a) / (res / 4)))
        best = None
        for pattern, weight in params["render"]["own_patterns"].items():
            ticks = [a + i * res // 4 for i in range(slots) if pattern[i % len(pattern)] == "x"]
            ticks = [t for t in ticks if onsets[0] - res <= t <= onsets[-1] + res]
            if len(ticks) < 2 or len(ticks) > max(2, len(onsets)):
                continue
            hit = sum(any(abs(t - o) <= tol for o in onsets) for t in ticks)
            key = (f1(hit, len(ticks), len(onsets)), weight)
            if best is None or key > best[0]:
                best = (key, ticks)
        if best:
            return [Note(t, 0, chord(t)) for t in best[1]]
    out = []
    for n in source:
        if not out or n.tick - out[-1].tick >= res - tol:
            out.append(Note(n.tick, n.length, chord(n.tick)))
    return out


def thin(notes: list, row: dict, state: str, res: int, params: dict) -> list:
    """A bar above the official rhythm parts' density loses its weakest notes, never leaving a gap of more
    than a beat: above ``nps_dense`` a solo comes down to ``nps_solo``, anything else to ``nps_dense``; no bar
    stays above ``nps_cap``."""
    r = params["render"]
    seconds = max(row["seconds"], 1e-3)
    if len(notes) / seconds <= min(r["nps_dense"], r["nps_cap"]):
        return notes
    target = r["nps_solo"] if state == "lead" and row["l_solo_like"] else r["nps_dense"]
    most = max(1, int(min(target, r["nps_cap"]) * seconds))
    out = list(notes)
    tol = res * TOL_BEATS
    weight = {"on_beat": 3, "on_8th": 2, "on_16th": 1, "off_grid": 0}
    while len(out) > most:
        def cost(i):
            left = out[i - 1].tick if i else out[i].tick
            right = out[i + 1].tick if i + 1 < len(out) else out[i].tick
            return (right - left > res, weight[position(out[i].tick, row["tick"], res, tol)], right - left,
                    len(out[i].lanes), -i)
        del out[min(range(len(out)), key=cost)]
    return out


def _join(bars: list) -> None:
    """Where the source changes, the first note of the new part comes within two lanes of the last note of the
    old one: the whole new run is moved if it stays on the neck, else its first bar, else its first notes."""
    previous = None             # (state, root of the last note)
    for i, (state, notes) in enumerate(bars):
        if previous and state != previous[0]:
            first, last = notes[0].lanes[0], previous[1]
            delta = last + 2 - first if first > last + 2 else last - 2 - first if first < last - 2 else 0
            if delta:
                run = i
                while run < len(bars) and bars[run][0] == state:
                    run += 1
                for end in (run, i + 1):
                    if all(0 <= l + delta <= 4 for _s, part in bars[i:end] for n in part for l in n.lanes):
                        for k in range(i, end):
                            bars[k] = (bars[k][0], [_moved(n, delta) for n in bars[k][1]])
                        break
                else:
                    old = notes[0].lanes
                    for j, n in enumerate(notes):
                        if n.lanes != old:
                            break
                        gap = n.lanes[-1] - n.lanes[0]
                        want = n.lanes[0] + delta
                        if gap and want > 4 - gap:        # the chord cannot go that high: play its root
                            lanes = (min(4, want),) if 4 - gap < last - 2 else (4 - gap, 4)
                        else:
                            lanes = tuple(l + delta for l in n.lanes)
                        notes[j] = Note(n.tick, n.length, lanes)
            notes = bars[i][1]
        previous = (state, notes[-1].lanes[0])


def weave(lead: list, bass: list, chart, params: dict | None = None, info: list | None = None,
          style: str = STYLE) -> list:
    """The Expert rhythm part of a song from its Expert lead and bass, on ``chart``'s timeline (resolution,
    tempos, time signatures, sections if any). ``info`` receives (bar row, chosen part) of every bar; ``style``
    says whose sustain rules apply, as for any part."""
    params = params or load_params()
    lead = sorted((n for n in lead if n.lanes), key=lambda n: n.tick)
    bass = sorted((n for n in bass if n.lanes), key=lambda n: n.tick)
    res = chart.resolution
    rows = song_bars(lead, bass, chart)
    states = decode(rows, params)
    bars: list = []
    centre = shift = None
    for row, state in zip(rows, states):
        if info is not None:
            info.append((row, state))
        if state is None:
            continue
        if state == "lead":
            notes = [_five(lead[i]) for i in row["li"]]
            shift = None
        elif state == "bass":
            source = [bass[i] for i in row["bi"]]
            shift = _choose_shift(source, centre, shift, params)
            notes = _bass_bar(source, shift, res, row["tick"], bass, params)
        else:
            notes = _own_bar(row, lead, bass, res, params)
            shift = None
        notes = thin(notes, row, state, res, params)
        if not notes:
            continue
        centre = _centre(notes)
        bars.append((state, notes))
    # the grammar first, so that the hand is judged on the notes that stay; joining then only changes lanes
    kept = {n.tick: n for n in grammar.clean([n for _s, part in bars for n in part], "guitar", "expert", style, res)}
    bars = [(state, [kept[n.tick] for n in part if n.tick in kept]) for state, part in bars]
    bars = [(state, part) for state, part in bars if part]
    _join(bars)
    return [n for _s, part in bars for n in part]


def build(lead: list, bass: list, chart, difficulties=DIFFICULTIES, style: str = STYLE,
          params: dict | None = None) -> dict:
    """{difficulty: finished notes} of the rhythm guitar: the woven Expert part, reduced like a lead part."""
    from . import hopo, reduce       # they need numpy
    expert = weave(lead, bass, chart, params, style=style)
    if not expert:
        return {}
    out = {"expert": expert} if "expert" in difficulties else {}
    lower = tuple(d for d in DIFFICULTIES[:3] if d in difficulties)
    if lower:
        made = reduce.reduce_all(expert, "guitar", chart, style, lower)
        for diff, notes in made.items():
            if any(OPEN in n.lanes for n in notes):
                notes = grammar.clean([_five(n) for n in notes], "guitar", diff, style, chart.resolution)
            if notes:
                out[diff] = notes
    return {d: hopo.apply(n, chart, "guitar", d, style) for d, n in out.items()}
