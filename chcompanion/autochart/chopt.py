"""Clone Hero score and best star power path of one part (an independent, simplified take on CHOpt).

Rules (sources: Clone Hero manual, https://wiki.clonehero.net/books/clone-hero-manual/page/how-to-play ;
CHOpt's engine values and https://genericmadscientist.github.io/posts/how-chopt-works ):

* 50 points per gem; pro drums cymbals 65; .chart drum accents/ghosts doubled.
* Sustains: 25 points per beat, counted as ceil(length / floor(resolution / 25)) ticks of one point.
  A chord does not multiply its sustain. Drums have no sustains.
* Multiplier 1x-4x, one step per 10 notes of an unbroken combo (the 10th note already counts 2x).
  A guitar/bass chord is one note of combo; every drum gem is its own.
* Star power doubles the multiplier. A completed phrase gives 1/4 bar; whammying a sustain that
  belongs to a phrase gives 1/30 bar per beat; the bar holds at most 1. Activation needs 1/2 bar.
  A full bar lasts 8 measures of the current time signature.

Simplifications, so results are a slightly low estimate of a real optimal path: full combo and full
whammy are assumed; no squeezes, early/late hits or early whammy (an activation starts exactly on a
note or sustain tick and ends exactly where the bar runs out, that instant included); sustain ticks are
grouped in quarter beats; whammy is banked in steps of 1/240 bar; drums may activate anywhere (real
Clone Hero only allows it at drum fills, which our chart model does not keep), so drum figures are an
upper bound. Solo bonuses are not counted (they do not depend on star power).
"""
from __future__ import annotations

import bisect
import math

UNITS = 240                       # star power bar, in DP units
PHRASE = UNITS // 4
HALF = UNITS // 2
PER_MEASURE = UNITS // 8          # drain while active
WHAMMY = UNITS // 30              # per beat
NOTE, CYMBAL, SUSTAIN_PER_BEAT = 50, 65, 25


class Meter:
    """beat <-> measure position from the time signatures."""

    def __init__(self, resolution: int, timesigs: list):
        sigs = sorted(timesigs) or [(0, 4, 4)]
        if sigs[0][0] > 0:
            sigs.insert(0, (0, 4, 4))
        self.beats, self.meas, self.lens = [], [], []
        for t, num, den in sigs:
            b = t / resolution
            m = self.meas[-1] + (b - self.beats[-1]) / self.lens[-1] if self.beats else 0.0
            self.beats.append(b)
            self.meas.append(m)
            self.lens.append(max(num * 4 / max(den, 1), 0.25))

    def measure(self, beat: float) -> float:
        i = max(0, bisect.bisect_right(self.beats, beat) - 1)
        return self.meas[i] + (beat - self.beats[i]) / self.lens[i]

    def beat(self, measure: float) -> float:
        i = max(0, bisect.bisect_right(self.meas, measure) - 1)
        return self.beats[i] + (measure - self.meas[i]) * self.lens[i]


def score_points(notes: list, resolution: int, instrument: str) -> list:
    """[(beat, points with multiplier)] sorted by beat: one per note, plus sustain ticks."""
    drums = instrument == "drums"
    gap = max(resolution // 25, 1)
    combo, out = 0, []
    for n in sorted(notes, key=lambda x: x.tick):
        beat = n.tick / resolution
        if drums:
            for lane in n.lanes:
                combo += 1
                value = CYMBAL if f"cym{lane}" in n.flags else NOTE
                if f"accent{lane}" in n.flags or f"ghost{lane}" in n.flags:
                    value *= 2
                out.append((beat, value * min(combo // 10 + 1, 4)))
            continue
        combo += 1
        mult = min(combo // 10 + 1, 4)
        out.append((beat, NOTE * len(n.lanes) * mult))
        if n.length > 0:
            ticks = math.ceil(n.length / gap)
            length = n.length / resolution
            parts = max(1, math.ceil(length * 4))
            done = 0
            for k in range(1, parts + 1):
                upto = ticks * k // parts
                if upto > done:
                    out.append((beat + length * k / parts, (upto - done) * mult))
                done = upto
    out.sort(key=lambda p: p[0])
    return out


def _whammy_spans(notes: list, resolution: int, phrases: list) -> list:
    """Merged [(beat, beat)] where a phrase sustain can be whammied."""
    spans = []
    starts = [a for a, _l in phrases]
    for n in sorted(notes, key=lambda x: x.tick):
        i = bisect.bisect_right(starts, n.tick) - 1
        if n.length > 0 and i >= 0 and n.tick < phrases[i][0] + phrases[i][1]:
            a, b = n.tick / resolution, (n.tick + n.length) / resolution
            if spans and a <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], b))
            else:
                spans.append((a, b))
    return spans


class _Path:
    def __init__(self, notes, resolution, timesigs, phrases, instrument):
        points = score_points(notes, resolution, instrument)
        self.beat = [p[0] for p in points]
        self.total = [0]
        for _b, v in points:
            self.total.append(self.total[-1] + v)
        self.meter = Meter(resolution, timesigs)
        self.meas = [self.meter.measure(b) for b in self.beat]
        # the point (last note of each phrase) that hands out the quarter bar
        phrases = sorted(phrases)
        ticks = sorted(n.tick for n in notes)
        self.grant = [0] * len(points)
        for start, length in phrases:
            i = bisect.bisect_left(ticks, start + max(length, 1)) - 1
            if i >= 0 and ticks[i] >= start:
                at = bisect.bisect_left(self.beat, ticks[i] / resolution - 1e-9)
                if at < len(points):
                    self.grant[at] += PHRASE
        self.grant_at = [i for i, g in enumerate(self.grant) if g]
        self.whammy = [] if instrument == "drums" else _whammy_spans(notes, resolution, phrases)
        self.wstart = [a for a, _b in self.whammy]
        self.wtotal = [0.0]
        for a, b in self.whammy:
            self.wtotal.append(self.wtotal[-1] + b - a)

    def whammied(self, beat: float) -> float:
        """Whammy beats available before ``beat``."""
        i = bisect.bisect_right(self.wstart, beat)
        if not i:
            return 0.0
        a, b = self.whammy[i - 1]
        return self.wtotal[i - 1] + min(beat, b) - a

    def whammy_units(self, i: int, j: int) -> int:
        """Units whammied between point i and point j (rounded so that the sum telescopes)."""
        return int(self.whammied(self.beat[j]) * WHAMMY) - int(self.whammied(self.beat[i]) * WHAMMY)

    def activate(self, i: int, sp: float) -> tuple:
        """Activate on point i with ``sp`` units: (first point not covered, measures the bar lasted)."""
        meter, n = self.meter, len(self.beat)
        now_b, now_m, left = self.beat[i], self.meas[i], float(sp)
        g = bisect.bisect_left(self.grant_at, i)
        w = max(0, bisect.bisect_right(self.wstart, now_b) - 1)
        while True:
            while w < len(self.whammy) and self.whammy[w][1] <= now_b:
                w += 1
            next_grant = self.beat[self.grant_at[g]] if g < len(self.grant_at) else math.inf
            inside = w < len(self.whammy) and self.whammy[w][0] <= now_b
            next_edge = (self.whammy[w][1] if inside else self.whammy[w][0]) if w < len(self.whammy) else math.inf
            stop = min(next_grant, next_edge)
            stop_m = meter.measure(stop) if stop < math.inf else math.inf
            gain = (stop - now_b) * WHAMMY if inside else 0.0
            drain = (stop_m - now_m) * PER_MEASURE if stop < math.inf else math.inf
            if not inside and left < drain - 1e-9 or stop == math.inf:
                end_m = now_m + left / PER_MEASURE
                break
            if inside and left + gain - drain <= 0:     # 3/4 and the like can drain faster than whammy fills
                end_m = now_m + (stop_m - now_m) * left / (drain - gain)
                break
            left = min(float(UNITS), left + gain - drain)
            now_b, now_m = stop, stop_m
            while g < len(self.grant_at) and self.beat[self.grant_at[g]] <= now_b:
                left = min(float(UNITS), left + self.grant[self.grant_at[g]])
                g += 1
        j = i
        while j < n and self.meas[j] <= end_m + 1e-6:
            j += 1
        return max(j, i + 1), end_m - self.meas[i]

    def best(self) -> tuple:
        """(bonus, [(first point, end point, bars used)]) of the highest scoring activations."""
        n = len(self.beat)
        states = [dict() for _ in range(n + 1)]     # units -> (bonus, previous state, activation)
        states[0][0] = (0, None, None)

        def offer(at, sp, value, prev, act):
            old = states[at].get(sp)
            if old is None or value > old[0]:
                states[at][sp] = (value, prev, act)

        for i in range(n):
            for sp, (value, _p, _a) in states[i].items():
                gained = min(UNITS, sp + self.grant[i])
                if i + 1 < n:
                    gained = min(UNITS, gained + self.whammy_units(i, i + 1))
                offer(i + 1, gained, value, (i, sp), None)
                if sp >= HALF:
                    j, measures = self.activate(i, sp)
                    after = self.whammy_units(j - 1, j) if j < n else 0   # held on after it ran out
                    offer(j, min(UNITS, after), value + self.total[j] - self.total[i], (i, sp),
                          (i, j, measures / 8))
        sp, (value, _p, _a) = max(states[n].items(), key=lambda kv: kv[1][0])
        path, at = [], (n, sp)
        while at is not None:
            _v, prev, act = states[at[0]][at[1]]
            if act:
                path.append(act)
            at = prev
        return value, path[::-1]


def analyse(notes: list, resolution: int, timesigs: list, star_power: list, instrument: str) -> dict:
    """base (full combo, no star power), optimal, sp_gain (share added), activations, avg_bars, path
    as [(start beat, last covered beat, bars of star power used)], phrases."""
    notes = [n for n in notes if n.lanes]
    if not notes:
        return {"base": 0, "optimal": 0, "sp_gain": 0.0, "activations": 0, "avg_bars": 0.0,
                "path": [], "phrases": 0}
    p = _Path(notes, resolution, timesigs, list(star_power), instrument)
    bonus, path = p.best()
    base = p.total[-1]
    return {"base": base, "optimal": base + bonus, "sp_gain": bonus / max(base, 1),
            "activations": len(path), "avg_bars": sum(a[2] for a in path) / max(len(path), 1),
            "path": [(p.beat[i], p.beat[j - 1], bars) for i, j, bars in path],
            "phrases": len(p.grant_at)}


def analyse_chart(chart, instrument: str, difficulty: str = "expert") -> dict:
    return analyse(chart.parts.get((instrument, difficulty), []), chart.resolution, chart.timesigs,
                   chart.star_power.get(instrument, []), instrument)
