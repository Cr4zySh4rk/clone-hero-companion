"""Star power phrase placement learned from official Harmonix/Neversoft charts, and its evaluation.

Model (``models/starpower.json``, written by ``scripts/autochart/train_starpower.py``): boosted trees
scoring every candidate span of consecutive Expert notes as "an official phrase would be exactly this"
(where it sits in the bar, rests around it, sustains, length, song section, repeated bars, phrases of
other instruments), plus per style and instrument how many beats of song go with one phrase. A search
then picks that many spans, preferring high scores and even spacing. numpy only.

Star power is stored once per instrument, so every difficulty shares the Expert spans (as official
charts do).
"""
from __future__ import annotations

import atexit
import bisect
import json
from collections import Counter
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import chopt
from .chartio import Chart
from .conventions import style_for

MODEL_PATH = Path(__file__).parent / "models" / "starpower.json"
STYLES = ("harmonix", "neversoft")
INSTRUMENTS = ("guitar", "bass", "drums")
SECTION_KINDS = ("intro", "verse", "prechorus", "chorus", "bridge", "solo", "outro", "other")
MIN_NOTES_IN_SONG = 24


def section_kind(name: str) -> int:
    name = name.lower().replace("-", "").replace(" ", "").replace("_", "")
    for key, kind in (("prechorus", "prechorus"), ("postchorus", "other"), ("chorus", "chorus"),
                      ("hook", "chorus"), ("verse", "verse"), ("solo", "solo"), ("bridge", "bridge"),
                      ("intro", "intro"), ("outro", "outro"), ("ending", "outro")):
        if key in name:
            return SECTION_KINDS.index(kind)
    return SECTION_KINDS.index("other")


class Part:
    """Per-note measurements of one Expert part, and the features of candidate spans."""

    def __init__(self, notes: list, chart: Chart, style: str, instrument: str, others: list = ()):
        notes = sorted((n for n in notes if n.lanes), key=lambda n: n.tick)
        res = self.res = chart.resolution
        self.notes, n = notes, len(notes)
        self.style, self.instrument = style, instrument
        ticks = self.ticks = np.array([x.tick for x in notes], np.int64)
        length = np.array([x.length for x in notes], float)
        beat = self.beat = ticks / res
        self.sustain = length / res
        tm = chart.tempo_map()
        secs = np.array([tm.seconds(int(t)) for t in ticks], float)
        self.meter = chopt.Meter(res, chart.timesigs)
        meas = np.array([self.meter.measure(b) for b in beat])
        bar = self.bar = np.floor(meas + 1e-6).astype(int)
        barlen = np.array([self.meter.lens[max(0, bisect.bisect_right(self.meter.beats, b) - 1)] for b in beat])
        inbar = np.maximum(meas - bar, 0) * barlen
        gems = np.array([len(x.lanes) for x in notes], float)

        prev_end = np.concatenate([[-64.0], beat[:-1] + self.sustain[:-1]]) if n else beat
        gap_before = np.clip(beat - prev_end, 0, 64)
        step_next = np.clip(np.diff(beat, append=beat[-1:] + 64), 0, 64)
        gap_secs = np.clip(np.diff(secs, prepend=secs[:1] - 30), 0, 30)

        def around(lo, hi):
            return np.searchsorted(beat, beat + hi - 1e-6) - np.searchsorted(beat, beat + lo - 1e-6)

        first = np.ones(n)
        first[1:] = bar[1:] != bar[:-1]
        last = np.ones(n)
        last[:-1] = first[1:]
        # sections
        marks = sorted((t / res, section_kind(name)) for t, name in chart.sections)
        since, until, kind, sbar = (np.full(n, -1.0) for _ in range(4))
        if marks:
            at = np.array([m[0] for m in marks])
            idx = np.searchsorted(at, beat + 1e-6, side="right") - 1
            for i, k in enumerate(idx):
                if k >= 0:
                    since[i] = min(beat[i] - at[k], 64)
                    kind[i] = marks[k][1]
                    sbar[i] = int((beat[i] - at[k]) // 4) % 4
                if k + 1 < len(marks):
                    until[i] = min(at[k + 1] - beat[i], 64)
        # bars with the same rhythm and frets
        content: dict = {}
        for i, x in enumerate(notes):
            content.setdefault(int(bar[i]), []).append((round(float(inbar[i]) * 4), x.lanes))
        seen, occurrence, key_of = Counter(), {}, {}
        for b in sorted(content):
            key_of[b] = tuple(content[b])
            occurrence[b] = seen[key_of[b]]
            seen[key_of[b]] += 1
        repeats = np.array([seen[key_of[int(b)]] for b in bar], float)
        occ = np.array([occurrence[int(b)] for b in bar], float)
        # phrases other instruments already have in this bar (official parts often share them)
        other = np.full(n, -1.0)
        if others:
            marked = set()
            for start, ln in others:
                a = self.meter.measure(start / res)
                z = self.meter.measure((start + max(ln, 1) - 1) / res)
                marked.update(range(int(a + 1e-6), int(z + 1e-6) + 1))
            other = np.array([float(int(b) in marked) for b in bar])
        span = max(beat[-1] - beat[0], 1.0) if n else 1.0
        self.features = np.column_stack([
            inbar, inbar % 1, barlen, gap_before, step_next, gap_secs, self.sustain, gems,
            around(-4, 0), around(0, 4), around(-1, 0), around(0, 1), first, last, bar % 2, bar % 4, bar % 8,
            since, until, kind, sbar, (beat - beat[0]) / span if n else beat, repeats, occ, other]).astype(np.float32)
        self.span_beats = span if n else 0.0
        self.chords = np.concatenate([[0], np.cumsum(gems > 1)])
        self.held = np.concatenate([[0], np.cumsum(length > 0)])
        self.song = [STYLES.index(style_for("notes", style)), INSTRUMENTS.index(instrument), n, n / self.span_beats if n else 0,
                     60 * self.span_beats / max(secs[-1] - secs[0], 1.0) if n else 0, self.span_beats]

    # ------------------------------------------------------------ candidates

    def candidates(self, max_beats: float, max_notes: int) -> tuple:
        """(first, after-last) note index of every span within the official size limits."""
        n = len(self.notes)
        end = self.beat + self.sustain
        a_list, b_list = [], []
        for a in range(n):
            hi = min(n, a + max_notes, int(np.searchsorted(self.beat, self.beat[a] + max_beats - 1e-6)))
            for b in range(a + 1, hi + 1):
                if b - a >= 3 or end[b - 1] - self.beat[a] >= 1.0:
                    a_list.append(a)
                    b_list.append(b)
        return np.array(a_list, int), np.array(b_list, int)

    def end_tick(self, b: int) -> int:
        """Where a phrase ending with note b-1 stops: the next bar line if nothing comes before it."""
        last = self.notes[b - 1]
        end = last.tick + max(last.length, self.res // 4)
        line = int(round(self.meter.beat(int(self.meter.measure(last.tick / self.res) + 1e-6) + 1) * self.res))
        following = int(self.ticks[b]) if b < len(self.notes) else None
        if line >= end and (following is None or line <= following):
            end = line
        return end if following is None else min(end, following)

    def span_features(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        f, last = self.features, b - 1
        nxt = np.minimum(b, len(self.notes) - 1)
        beats = self.beat[last] + self.sustain[last] - self.beat[a]
        count = b - a
        inbar = f[:, 0]
        density = len(self.notes) / max(self.span_beats, 1.0)
        after = np.where(b < len(self.notes), self.beat[nxt] - self.beat[last] - self.sustain[last], 64.0)
        extra = np.column_stack([
            beats, count, self.bar[last] - self.bar[a] + 1, self.beat[last] - self.beat[a],
            count / np.maximum(beats, 0.25) / max(density, 1e-6), inbar[last] + self.sustain[last],
            np.clip(after, 0, 64), (self.held[b] - self.held[a]) / count, (self.chords[b] - self.chords[a]) / count,
            inbar[nxt], f[nxt, 12]])
        return np.hstack([np.tile(np.array(self.song, np.float32), (len(a), 1)), f[a],
                          f[last][:, (0, 4, 6, 7, 13, 17, 18, 19, 24)], extra.astype(np.float32)])


@lru_cache(maxsize=4)
def load_model(path: str = str(MODEL_PATH)) -> dict | None:
    p = Path(path)
    if not p.is_file():
        return None
    from .reduce import Trees
    data = json.loads(p.read_text(encoding="utf-8"))
    return {"trees": Trees(data["trees"]), "tables": data["tables"], "params": data["params"]}


def choose(beat_a: np.ndarray, beat_end: np.ndarray, score: np.ndarray, a: np.ndarray, b: np.ndarray,
           count: int, first: float, last: float, weight: float, min_gap: float = 2.0) -> list:
    """Indices of ``count`` non-overlapping candidates (fewer if they do not fit) maximising the summed
    score minus ``weight`` x the squared log error of each spacing against an even spread."""
    m = len(score)
    if not m or count < 1:
        return []
    period = max((last - first) / count, 8.0)

    def spacing(gap, ideal):
        return -weight * np.log(np.maximum(gap, 1.0) / ideal) ** 2

    total = score + spacing(beat_a - first + period / 2, period)
    back = []
    tail = spacing(last - beat_end + period / 2, period)
    before = beat_a[None, :] - beat_end[:, None]                      # gap from row phrase to column phrase
    allowed = (before >= min_gap) & (b[:, None] <= a[None, :])
    step = np.where(allowed, spacing(before + period / 8, period), -np.inf).astype(np.float32)
    values = [total]
    for _k in range(1, count):
        through = values[-1][:, None] + step
        prev = through.argmax(axis=0)
        value = through[prev, np.arange(m)] + score
        if not np.isfinite(value).any():
            break
        back.append(prev)
        values.append(value)
    path = [int((values[-1] + tail).argmax())]
    for prev in reversed(back):
        path.append(int(prev[path[-1]]))
    return path[::-1]


def place(notes: list, chart: Chart, style: str, instrument: str, others: list = (), lower: list = (),
          model: dict | None = None) -> list:
    """[(tick, length)] phrases for an Expert part.

    ``chart`` supplies resolution, tempos, time signatures and sections; ``others`` are the phrases other
    instruments already have; ``lower`` are note lists of easier difficulties, each of which must keep a
    note in every phrase.
    """
    model = model or load_model(str(MODEL_PATH))
    if model is None:
        raise FileNotFoundError("models/starpower.json is missing")
    part = Part(notes, chart, style, instrument, list(others))
    if len(part.notes) < MIN_NOTES_IN_SONG:
        return []
    table = model["tables"][style_for("notes", style)][instrument]
    a, b = part.candidates(table["max_beats"], table["max_notes"])
    if not len(a):
        return []
    end = np.array([part.end_tick(int(k)) for k in range(1, len(part.notes) + 1)], np.int64)[b - 1]
    start = part.ticks[a]
    for level in lower:
        ticks = np.array(sorted(n.tick for n in level), np.int64)
        if len(ticks) < MIN_NOTES_IN_SONG:
            continue
        ok = np.searchsorted(ticks, end) > np.searchsorted(ticks, start)
        a, b, start, end = a[ok], b[ok], start[ok], end[ok]
    if not len(a):
        return []
    score = model["trees"].raw(part.span_features(a, b))[:, 0]
    # the best length for every first note, then the best of those
    order = np.lexsort((-score, a))
    keep = order[np.concatenate([[True], a[order][1:] != a[order][:-1]])]
    keep = np.sort(keep[np.argsort(-score[keep], kind="stable")[:model["params"]["keep"]]])
    count = max(1, int(round(part.span_beats / table["beats_per_phrase"] * model["params"]["count_scale"])))
    if part.span_beats >= 64:
        count = max(count, 2)          # one phrase alone can never be activated

    def pick(k):
        picked = choose(start[keep] / part.res, end[keep] / part.res, score[keep], a[keep], b[keep], k,
                        float(part.beat[0]), float(part.beat[-1]), model["params"]["spacing_weight"])
        return [(int(start[keep][i]), int(end[keep][i] - start[keep][i])) for i in picked]

    spans = pick(count)
    # an official part can always activate; with a single phrase check that this one can
    if len(spans) == 1 and count < len(keep):
        if not chopt.analyse(part.notes, part.res, chart.timesigs, spans, instrument)["activations"]:
            spans = pick(count + 1)
    return spans


# ---------------------------------------------------------------- evaluation

def _seconds(chart: Chart, spans: list, delay: float) -> list:
    tm = chart.tempo_map()
    return [(tm.seconds(t) + delay, tm.seconds(t + l) + delay) for t, l in spans]


def _overlap(x: list, y: list) -> float:
    return sum(max(0.0, min(b, d) - max(a, c)) for a, b in x for c, d in y)


def evaluate(gen_chart: Chart, ref_chart: Chart, ref_delay: float = 0.0) -> dict:
    """instrument -> Counter of sums to pool over songs (see :func:`summary`), for the Expert parts
    both charts have and the official one has star power for."""
    out = {}
    for inst in INSTRUMENTS:
        gen_notes = gen_chart.parts.get((inst, "expert"))
        ref_notes = ref_chart.parts.get((inst, "expert"))
        if not gen_notes or not ref_notes or not ref_chart.star_power.get(inst):
            continue
        c = out[inst] = Counter(songs=1)
        for name, chart, notes in (("gen", gen_chart, gen_notes), ("ref", ref_chart, ref_notes)):
            spans = chart.star_power.get(inst, [])
            meter = chopt.Meter(chart.resolution, chart.timesigs)
            c[f"{name}_phrases"] += len(spans)
            for t, length in spans:
                m = meter.measure(t / chart.resolution)
                c[f"{name}_beats"] += length / chart.resolution
                c[f"{name}_bar"] += abs(m - round(m)) * 4 < 0.26      # starts on a bar line
                c[f"{name}_notes"] += sum(t <= n.tick < t + length for n in notes)
            r = chopt.analyse(notes, chart.resolution, chart.timesigs, spans, inst)
            c[f"{name}_gain"] += r["sp_gain"]
            c[f"{name}_act"] += r["activations"]
            c[f"{name}_bars"] += r["avg_bars"]
        gen = _seconds(gen_chart, gen_chart.star_power.get(inst, []), 0.0)
        ref = _seconds(ref_chart, ref_chart.star_power[inst], ref_delay)
        shared = _overlap(gen, ref)
        c["inter"] += shared
        c["union"] += sum(b - a for a, b in gen) + sum(b - a for a, b in ref) - shared
        c["hit"] += sum(_overlap([s], ref) > 0 for s in gen)
        near = [a for a, _b in ref]
        c["start_hit"] += sum(any(abs(a - x) < 0.25 for x in near) for a, _b in gen)
    return out


def summary(c: Counter) -> dict:
    songs, gen, ref = max(c["songs"], 1), max(c["gen_phrases"], 1), max(c["ref_phrases"], 1)
    return {"count_ratio": c["gen_phrases"] / ref,
            "beats": c["gen_beats"] / gen, "beats_ref": c["ref_beats"] / ref,
            "notes": c["gen_notes"] / gen, "notes_ref": c["ref_notes"] / ref,
            "on_bar": c["gen_bar"] / gen, "on_bar_ref": c["ref_bar"] / ref,
            "IoU": c["inter"] / max(c["union"], 1e-9), "hit": c["hit"] / gen, "start_hit": c["start_hit"] / gen,
            "sp_gain": c["gen_gain"] / songs, "sp_gain_ref": c["ref_gain"] / songs,
            "act_ratio": c["gen_act"] / max(c["ref_act"], 1),
            "act_bars": c["gen_bars"] / songs, "act_bars_ref": c["ref_bars"] / songs}


def eval_hook(song_data, inst: str, expert: list) -> None:
    """One call from eval_generate.py per generated Expert part: places star power on it and compares it
    with the official one. The pooled report is printed when the program ends."""
    from .generate import add_star_power
    d = song_data
    if not d.ok or not d.chart.star_power.get(inst):
        return
    grid_chart = getattr(d, "sp_chart", None)
    if grid_chart is None:
        tempos, _first = d.grid.tempo_map()
        grid_chart = d.sp_chart = Chart(192, tempos, [(0, d.grid.beats_per_bar, 4)])
    grid_chart.parts[(inst, "expert")] = expert
    spans = add_star_power(expert, 192, d.song["style"], inst, grid_chart)
    if spans:
        grid_chart.star_power[inst] = spans
    official = Chart(d.chart.resolution, d.chart.tempos, d.chart.timesigs,
                     parts={(inst, "expert"): d.chart.parts.get((inst, "expert"), [])},
                     star_power={inst: d.chart.star_power[inst]})
    delay = float(d.song["ini"].get("delay", 0) or 0) / 1000
    for name, c in evaluate(grid_chart, official, delay).items():
        if name == inst:
            if not _POOL:
                atexit.register(_report)
            _POOL.setdefault(name, Counter()).update(c)


def _report() -> None:
    for inst, c in sorted(_POOL.items()):
        print(f"sp/{inst:37}" + " ".join(f"{k}={v:.3f}" for k, v in summary(c).items()))


_POOL: dict = {}
