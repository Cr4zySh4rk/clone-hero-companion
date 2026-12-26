"""Make Hard/Medium/Easy from an Expert part, learned from official Harmonix/Neversoft charts.

Per instrument (weights in ``models/reducer.json``, trained by
``scripts/autochart/train_reducer.py``; only numpy is needed here):

1. ``keep`` (and/or ``keep_ns``, trained on Neversoft charts only; the parameters say which to
   average for a style): boosted trees giving the probability that each Expert note survives at a difficulty,
   evened out over identical bars; then an exact search for the best set of notes under the
   minimum spacing seen in the data.
2. guitar/bass: which frets each kept note gets, from ``rank`` (scores whole fret shapes against
   the Expert shape and the previous output) plus ``root`` (which fret is lowest), decoded
   over the whole part. drums: ``dlane`` (which pads/kick survive or move).

Without the model file, :func:`baseline_reduce` (plain rules) is used.
"""
from __future__ import annotations

import base64
import bisect
import json
import zlib
from functools import lru_cache
from pathlib import Path

import numpy as np

from .chartio import DIFFICULTIES, KICK, OPEN, Chart, Note
from .conventions import STYLES as ALL_STYLES, style_for

MODEL_PATH = Path(__file__).parent / "models" / "reducer.json"
STYLES = ("harmonix", "neversoft")      # the official styles the models know ("hybrid" resolves to one)
LOWER = ("easy", "medium", "hard")
FIVE_FRET = ("guitar", "bass")
SIZE_WEIGHT = 1.0
PRUNE = 8            # fret shapes of each size searched per note
ROOT_WEIGHT = 1.5    # how much the lowest-fret model counts next to the shape model


# ---------------------------------------------------------------- features

class Context:
    """Per-note measurements of one Expert part (shared by every model)."""

    def __init__(self, notes: list, instrument: str, chart: Chart):
        self.notes = sorted(notes, key=lambda n: n.tick)
        self.instrument = instrument
        self.res = chart.resolution
        n = len(self.notes)
        self.ticks = [x.tick for x in self.notes]
        self.tickset = {x.tick: i for i, x in enumerate(self.notes)}
        self.beats = np.array([t / self.res for t in self.ticks], dtype=float)
        tm = chart.tempo_map()
        self.secs = np.array([tm.seconds(t) for t in self.ticks], dtype=float)
        self.bar_pos, self.bar_len, self.bar_index = self._bars(chart)
        self.base = self._features() if n else np.zeros((0, 1), np.float32)

    def _bars(self, chart):
        sigs = sorted(chart.timesigs) or [(0, 4, 4)]
        if sigs[0][0] > 0:
            sigs.insert(0, (0, 4, 4))
        starts, lens, index = [s[0] for s in sigs], [], []
        total = 0
        for i, (t, num, den) in enumerate(sigs):
            length = max(1.0, chart.resolution * 4 * num / max(den, 1))
            lens.append(length)
            index.append(total)
            if i + 1 < len(sigs):
                total += int(np.ceil((sigs[i + 1][0] - t) / length))
        pos, blen, bidx = [], [], []
        for t in self.ticks:
            i = max(0, bisect.bisect_right(starts, t) - 1)
            bars, rest = divmod(t - starts[i], lens[i])
            pos.append(rest / self.res)
            blen.append(lens[i] / self.res)
            bidx.append(index[i] + int(bars))
        return np.array(pos), np.array(blen), np.array(bidx)

    def near(self, i: int, beats: float) -> int:
        """Index of the Expert note ``beats`` away from note i, or -1."""
        target = self.ticks[i] + beats * self.res
        j = bisect.bisect_left(self.ticks, target - self.res / 24)
        return j if j < len(self.ticks) and self.ticks[j] <= target + self.res / 24 else -1

    def _features(self) -> np.ndarray:
        notes, b, s = self.notes, self.beats, self.secs
        n = len(notes)
        drums = self.instrument == "drums"
        frac = b - np.floor(b)

        def cls(f):  # metric strength of a position inside the beat
            for k, v in ((1, 0), (2, 1), (4, 2), (3, 3), (6, 4), (8, 5)):
                if abs(f * k - round(f * k)) < 0.02 * k:
                    return v
            return 6

        pos = np.array([cls(f) for f in frac])
        size = np.array([len(x.lanes) for x in notes])
        mask = np.array([sum(1 << (5 if l == OPEN else l) for l in x.lanes) for x in notes])
        low = np.array([min(x.lanes) if x.lanes else 0 for x in notes])
        high = np.array([max(x.lanes) if x.lanes else 0 for x in notes])
        length = np.array([x.length / self.res for x in notes])
        cols = [self.bar_pos, self.bar_pos - np.floor(self.bar_len / 2), frac, pos,
                (self.bar_pos < 0.02).astype(float), self.bar_len, self.bar_index % 2, self.bar_index % 4,
                size, mask, low, high, length,
                np.array([sum(1 for f in x.flags if f.startswith("cym")) for x in notes]),
                np.array([1.0 if x.flags & {"hopo", "tap", "double"} else 0.0 for x in notes])]
        # neighbours
        for off in (-4, -3, -2, -1, 1, 2, 3, 4):
            j = np.clip(np.arange(n) + off, 0, n - 1)
            valid = (np.arange(n) + off >= 0) & (np.arange(n) + off < n)
            db = np.where(valid, np.abs(b[j] - b), 64.0)
            cols.append(np.minimum(db, 64))
            if abs(off) <= 2:
                cols += [np.where(valid, pos[j], -1), np.where(valid, mask[j], -1),
                         np.where(valid, length[j], -1)]
            if abs(off) == 1:
                cols.append(np.where(valid, np.minimum(np.abs(s[j] - s), 30), 30))
                cols.append(np.where(valid, low[j] - low, 0))
        # density
        for w in (1.0, 2.0, 4.0, 16.0):
            lo = np.searchsorted(b, b - w - 1e-6)
            hi = np.searchsorted(b, b + w + 1e-6)
            cols.append(hi - lo)
        for w in (1.0, 4.0):
            cols.append(np.searchsorted(s, s + w) - np.searchsorted(s, s - w))
        # what else is on the grid around the note
        for off in (-4, -2, -1.5, -1, -0.75, -0.5, -0.25, 0.25, 0.5, 0.75, 1, 1.5, 2, 4):
            col = np.zeros(n)
            for i in range(n):
                j = self.near(i, off)
                col[i] = 0 if j < 0 else (2 if mask[j] == mask[i] else 1)
            cols.append(col)
        for sign in (-1, 1):
            col = np.zeros(n)
            for i in range(n):
                j = self.near(i, sign * self.bar_len[i])
                col[i] = -1 if j < 0 else mask[j]
            cols.append(col)
        # tempo and song-wide character
        spb = np.ones(n) * 0.5
        if n > 1:
            db = np.diff(b)
            d = np.where(db > 0, np.diff(s) / np.maximum(db, 1e-6), 0.5)
            spb[:-1], spb[-1] = d, d[-1]
        span_b, span_s = max(b[-1] - b[0], 1.0), max(s[-1] - s[0], 1.0)
        cols += [spb, np.full(n, n / span_b), np.full(n, n / span_s), np.full(n, float(np.mean(pos >= 2))),
                 np.full(n, float(np.mean(size > 1))), np.full(n, float(np.mean(pos == 1)))]
        if drums:
            for lane in range(5):
                has = np.array([lane in x.lanes for x in notes])
                cols.append(has.astype(float))
                cols.append(np.array([f"cym{lane}" in x.flags for x in notes], float))
                where = np.flatnonzero(has)
                prev, nxt = np.full(n, 16.0), np.full(n, 16.0)
                if len(where):
                    for i in range(n):
                        k = bisect.bisect_left(where, i)
                        if k:
                            prev[i] = min(16.0, b[i] - b[where[k - 1]])
                        k = bisect.bisect_right(where, i)
                        if k < len(where):
                            nxt[i] = min(16.0, b[where[k]] - b[i])
                cols += [prev, nxt]
        return np.column_stack(cols).astype(np.float32)


def _tags(n: int, diff: str, style: str) -> np.ndarray:
    return np.tile(np.array([DIFFICULTIES.index(diff), STYLES.index(style_for("notes", style))], np.float32), (n, 1))


def keep_features(ctx: Context, diff: str, style: str) -> np.ndarray:
    return np.hstack([_tags(len(ctx.notes), diff, style), ctx.base])


def repeat_average(ctx: Context, p: np.ndarray, weight: float = 0.5) -> np.ndarray:
    """Pull each probability towards the mean for the same spot in identical Expert bars."""
    bars: dict = {}
    spot = [round(float(x) * 12) for x in ctx.bar_pos]
    for i, note in enumerate(ctx.notes):
        bars.setdefault(int(ctx.bar_index[i]), []).append((spot[i], note.lanes))
    groups: dict = {}
    for i in range(len(ctx.notes)):
        groups.setdefault((tuple(bars[int(ctx.bar_index[i])]), spot[i]), []).append(i)
    out = p.copy()
    for members in groups.values():
        out[members] = (1 - weight) * p[members] + weight * p[members].mean()
    return out


def note_features(ctx: Context, kept: list, diff: str, style: str) -> np.ndarray:
    """One row per kept Expert index."""
    idx = np.array(kept, int)
    n = len(idx)
    b = ctx.beats[idx]
    gp = np.minimum(np.diff(b, prepend=b[:1] - 16), 16)
    gn = np.minimum(np.diff(b, append=b[-1:] + 16), 16)
    return np.hstack([_tags(n, diff, style), ctx.base[idx], np.column_stack([gp, gn]).astype(np.float32)])


def lane_context(ctx: Context, kept: list, diff: str, style: str) -> np.ndarray:
    """What surrounds each kept note, for the fret models."""
    notes = ctx.notes
    low = [min(notes[i].lanes) for i in kept]
    frets = np.array([-1 if l == OPEN else l for l in low])
    b = ctx.beats[kept]
    extra = []
    for k in range(len(kept)):
        row = []
        for off in (-3, -2, -1, 1, 2, 3):
            j = k + off
            if 0 <= j < len(kept):
                row += [low[j], max(notes[kept[j]].lanes), min(16.0, abs(b[j] - b[k])), low[k] - low[j]]
            else:
                row += [-1, -1, 16.0, 0]
        for w in (4.0, 8.0, 16.0):
            lo, hi = np.searchsorted(b, b[k] - w), np.searchsorted(b, b[k] + w, side="right")
            win = frets[lo:hi]
            values = set(win.tolist())
            row += [win.min(), win.max(), win.mean(), float(np.mean(win < frets[k])),
                    len(values), sum(1 for v in values if v < frets[k])]
        row += [int(frets.min()), int(frets.max()), float(np.mean(frets < frets[k]))]
        extra.append(row)
    return np.hstack([note_features(ctx, kept, diff, style), np.array(extra, np.float32)])


def expert_fret(note: Note) -> int:
    low = min(note.lanes)
    return -1 if low == OPEN else low


def root_features(prev_out: int, prev_expert: int, expert: int) -> list:
    """Previous output fret, and where the Expert line moved since then."""
    move = 0 if prev_expert < 0 else (expert > prev_expert) - (expert < prev_expert)
    return [prev_out, prev_expert, move, expert - prev_expert if prev_expert >= 0 else 0]


def shapes(lanes: list, max_size: int) -> list:
    """Every fret shape a difficulty may use (chords span at most three frets)."""
    out = [(l,) for l in lanes]
    if max_size > 1:
        out += [(a, b) for a in lanes for b in lanes if a < b != OPEN and b - a <= 3]
    return out


def shape_features(expert: tuple, prev_out: tuple, prev_expert: int, fret: int, candidates: list) -> list:
    """One row per candidate output shape."""
    lo, hi = expert[0], expert[-1]
    move = 0 if prev_expert < 0 else (fret > prev_expert) - (fret < prev_expert)
    rows = []
    for c in candidates:
        a, b = c[0], c[-1]
        out_move = (a > prev_out[0]) - (a < prev_out[0]) if prev_out else 0
        rows.append([a, b, len(c), b - a, len(c) - len(expert), a - lo, b - hi, c == expert,
                     prev_out[0] if prev_out else -1, prev_out[-1] if prev_out else -1, move, out_move,
                     out_move == move, a - prev_out[0] if prev_out else 9, c == prev_out, prev_expert,
                     fret - prev_expert if prev_expert >= 0 else 0])
    return rows


def drum_lane_features(ctx: Context, kept: list, diff: str, style: str) -> np.ndarray:
    """Five rows (one per output lane) for every kept Expert index."""
    n = len(ctx.notes)
    hit = np.zeros((n, 5), np.float32)
    for i, note in enumerate(ctx.notes):
        hit[i, [l for l in note.lanes if l < 5]] = 1
    rows = note_features(ctx, kept, diff, style)
    out = np.zeros((len(kept), 5, 22), np.float32)
    for k, i in enumerate(kept):
        note = ctx.notes[i]
        hands = sum(1 for l in note.lanes if l != KICK)
        around = [ctx.near(i, off) for off in (-2, -1, -0.5, -0.25, 0.25, 0.5, 1, 2)]
        around += [ctx.near(i, sign * ctx.bar_len[i]) for sign in (-1, 1)]
        prev, nxt = kept[max(k - 1, 0)], kept[min(k + 1, len(kept) - 1)]
        for lane in range(5):
            out[k, lane, :4] = (lane, hit[i, lane], hands, f"cym{lane}" in note.flags)
            # the same pad/kick in Expert around this spot
            out[k, lane, 4:14] = [hit[j, lane] if j >= 0 else -1 for j in around]
            out[k, lane, 14:] = (hit[prev, lane], hit[nxt, lane], hit[prev, 1], hit[prev, 2],
                                 hit[nxt, 1], hit[i, 1], hit[i, 2], hit[i, 0])
    return np.hstack([out.reshape(len(kept) * 5, 22), np.repeat(rows, 5, axis=0)])


# ---------------------------------------------------------------- tree models

def pack(a: np.ndarray) -> str:
    return base64.b64encode(zlib.compress(a.tobytes(), 9)).decode("ascii")


def _unpack(s: str, dtype) -> np.ndarray:
    return np.frombuffer(zlib.decompress(base64.b64decode(s)), dtype=dtype)


class Trees:
    """Boosted regression trees; nodes are stored depth-first, so the left child is the next node."""

    def __init__(self, d: dict):
        self.feature = _unpack(d["feature"], np.int16).astype(np.int64)
        self.value = _unpack(d["value"], np.float32)   # threshold, or leaf output
        self.right = _unpack(d["right"], np.int32).astype(np.int64)
        self.roots = _unpack(d["roots"], np.int32).astype(np.int64)
        self.baseline = np.array(d["baseline"], float)
        self.classes = d.get("classes")

    def raw(self, x: np.ndarray) -> np.ndarray:
        k = len(self.baseline)
        out = np.tile(self.baseline, (len(x), 1))
        rows = np.arange(len(x))
        for t, root in enumerate(self.roots):
            node = np.full(len(x), root)
            active = rows
            while len(active):
                at = node[active]
                f = self.feature[at]
                inner = f >= 0
                active, at, f = active[inner], at[inner], f[inner]
                node[active] = np.where(x[active, f] <= self.value[at], at + 1, self.right[at])
            out[:, t % k] += self.value[node]
        return out

    def proba(self, x: np.ndarray) -> np.ndarray:
        """Binary: P(positive) per row. Multiclass: (rows, classes)."""
        raw = self.raw(x)
        if raw.shape[1] == 1:
            return 1 / (1 + np.exp(-raw[:, 0]))
        e = np.exp(raw - raw.max(axis=1, keepdims=True))
        return e / e.sum(axis=1, keepdims=True)


@lru_cache(maxsize=4)
def load_model(path: str = str(MODEL_PATH)) -> dict | None:
    p = Path(path)
    if not p.is_file():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    return {inst: {"params": d["params"], **{k: Trees(v) for k, v in d["models"].items()}}
            for inst, d in data["instruments"].items()}


# ---------------------------------------------------------------- decoding

def select(beats: np.ndarray, score: np.ndarray, min_gap: float) -> list:
    """Indices maximising the summed score with every two at least ``min_gap`` beats apart."""
    n = len(score)
    best, take, prev = np.zeros(n + 1), np.zeros(n, bool), np.zeros(n, int)
    before = np.searchsorted(beats, beats - min_gap + 1e-6, side="right")
    for i in range(n):
        j = min(int(before[i]), i)
        gain = best[j] + score[i]
        prev[i] = j
        take[i] = score[i] > 0 and gain > best[i]
        best[i + 1] = gain if take[i] else best[i]
    out, i = [], n - 1
    while i >= 0:
        if take[i]:
            out.append(i)
            i = prev[i] - 1
        else:
            i -= 1
    return out[::-1]


def trim_sustain(length: int, room: int, resolution: int) -> int:
    """A kept note's sustain, ``room`` ticks before the next kept note: it ends 1/8 beat early, and is
    dropped when less than 1/3 beat would be left."""
    length = min(length, room - resolution // 8)
    return length if length >= resolution // 3 else 0


def _finish(ctx: Context, kept: list, lanes: list, diff: str) -> list:
    """Notes with sustains trimmed and flags carried over from Expert."""
    out = []
    for k, (i, shape) in enumerate(zip(kept, lanes)):
        src = ctx.notes[i]
        length = src.length
        if length and k + 1 < len(kept):
            length = trim_sustain(length, ctx.ticks[kept[k + 1]] - src.tick, ctx.res)
        if ctx.instrument == "drums":
            flags = {f for f in src.flags if f.startswith("cym") and int(f[3:]) in shape}
            moved = any(f"cym{l}" in src.flags for l in src.lanes if l not in shape)
            flags |= {f"cym{l}" for l in shape if l >= 2 and l not in src.lanes and moved}
            length = 0
        else:
            flags = set()
            same_context = shape == src.lanes and (i == 0 or (k and kept[k - 1] == i - 1))
            if diff == "hard" and same_context:
                flags = set(src.flags)
        out.append(Note(src.tick, max(0, length), shape, flags))
    return out


def _params(model: dict, diff: str, style: str) -> dict:
    return model["params"][diff][style_for("notes", style)]


def predict_keep(model: dict, ctx: Context, style: str) -> dict:
    """difficulty -> keep probability per Expert note (averaged over the models chosen for it)."""
    out = {}
    for diff in LOWER:
        x = keep_features(ctx, diff, style)
        names = _params(model, diff, style).get("keep", ["keep"])
        out[diff] = repeat_average(ctx, sum(model[n].proba(x) for n in names) / len(names))
    return out


def choose_notes(model: dict, ctx: Context, prob: np.ndarray, diff: str, style: str,
                 within: set | None = None) -> list:
    """Expert indices kept at ``diff``. ``within`` limits them to ticks of a harder difficulty."""
    par = _params(model, diff, style)
    score = prob - par["threshold"]
    if within is not None:
        score = np.where([t in within for t in ctx.ticks], score, -1.0)
    return select(ctx.beats, score, par["min_gap"])


def assign_lanes(model: dict, ctx: Context, kept: list, diff: str, style: str) -> list:
    if not kept:
        return []
    par = _params(model, diff, style)
    notes = ctx.notes
    if ctx.instrument == "drums":
        prob = model["dlane"].proba(drum_lane_features(ctx, kept, diff, style)).reshape(len(kept), 5)
        out = []
        for row in prob:
            lanes = [l for l in range(5) if row[l] > 0.5 and l in par["lanes"]] or [int(row.argmax())]
            hands = sorted((l for l in lanes if l != KICK), key=lambda l: -row[l])
            lanes = [l for l in lanes if l == KICK] + hands[:2]
            if len(lanes) > par["max_size"]:
                lanes = sorted(lanes, key=lambda l: -row[l])[:par["max_size"]]
            out.append(tuple(sorted(lanes)))
        return out

    x = lane_context(ctx, kept, diff, style)
    frets = [expert_fret(notes[i]) for i in kept]
    allowed = shapes(par["lanes"], par["max_size"])
    frets_model = par.get("frets", "")     # "_ns": the Neversoft-only fret models
    root_model, rank_model = model["root" + frets_model], model["rank" + frets_model]
    roots = root_model.classes
    # root model: probability of each lowest fret, for each possible previous fret
    prevs = [-1] + par["lanes"]
    root_x = np.array([np.concatenate([x[k], root_features(p, frets[k - 1] if k else -1, frets[k])])
                       for k in range(len(kept)) for p in prevs], np.float32)
    root_p = root_model.proba(root_x).reshape(len(kept), len(prevs), len(roots))
    column = {c: i for i, c in enumerate(roots)}

    def root_score(k, prev_fret, shape):
        i = column.get(shape[0])
        return np.log(1e-4 if i is None else root_p[k, prevs.index(prev_fret), i] + 1e-4)

    # keep the few likeliest shapes per note, then search the best path through them
    options = []
    for k, i in enumerate(kept):
        mean = {c: float(np.mean([root_score(k, p, c) for p in prevs])) for c in allowed}
        ranked = sorted(allowed, key=lambda c: -mean[c])
        singles = [c for c in ranked if len(c) == 1][:PRUNE]
        pairs = [c for c in ranked if len(c) == 2][:PRUNE] if len(notes[i].lanes) > 1 else []
        options.append(singles + pairs)
    rows, sizes = [], []
    for k, i in enumerate(kept):
        for prev in ([()] if k == 0 else options[k - 1]):
            rows += shape_features(notes[i].lanes, prev, frets[k - 1] if k else -1, frets[k], options[k])
        sizes.append(((1 if k == 0 else len(options[k - 1])), len(options[k])))
    cand = np.array(rows, np.float32)
    owner = np.repeat(np.arange(len(kept)), [a * b for a, b in sizes])
    raw = np.concatenate([rank_model.raw(np.hstack([cand[a:a + 20000], x[owner[a:a + 20000]]]))[:, 0]
                          for a in range(0, len(cand), 20000)])
    at, back, score = 0, [], None
    for k, (a, b) in enumerate(sizes):
        z = raw[at:at + a * b].reshape(a, b)
        at += a * b
        top = z.max(axis=1, keepdims=True)
        z = z - top - np.log(np.exp(z - top).sum(axis=1, keepdims=True))   # softmax over shapes
        if SIZE_WEIGHT:
            # a chord's probability is spread over several shapes: judge "chord or not" by the total
            pair = np.array([len(c) > 1 for c in options[k]])
            if pair.any() and not pair.all():
                p = np.exp(z)
                for group in (pair, ~pair):
                    mass = p[:, group].sum(axis=1, keepdims=True)
                    best = p[:, group].max(axis=1, keepdims=True)
                    z[:, group] += SIZE_WEIGHT * (np.log(mass + 1e-9) - np.log(best + 1e-9))
        prev_frets = [-1] if k == 0 else [c[0] for c in options[k - 1]]
        z = z + ROOT_WEIGHT * np.array([[root_score(k, p, c) for c in options[k]] for p in prev_frets])
        if k == 0:
            score = z[0]
        else:
            total = score[:, None] + z
            back.append(total.argmax(axis=0))
            score = total.max(axis=0)
    path = [int(score.argmax())]
    for b in reversed(back):
        path.append(int(b[path[-1]]))
    path.reverse()
    return [options[k][s] for k, s in enumerate(path)]


# ---------------------------------------------------------------- rule baseline

BASELINE_GAP = {"hard": 0.25, "medium": 0.5, "easy": 1.0}


def baseline_reduce(notes: list, instrument: str, chart: Chart, diff: str, min_gap: float | None = None) -> list:
    """Plain rules: thin by metric strength to a minimum spacing, cap chords and frets."""
    ctx = Context(notes, instrument, chart)
    if not ctx.notes:
        return []
    frac = ctx.beats - np.floor(ctx.beats)
    strength = np.where(ctx.bar_pos < 0.02, 4.0, np.where(frac < 0.02, 3.0, np.where(abs(frac - 0.5) < 0.02, 2.0, 1.0)))
    kept = select(ctx.beats, strength, BASELINE_GAP[diff] if min_gap is None else min_gap)
    top = {"easy": 2, "medium": 3, "hard": 4}[diff]
    size = 1 if diff == "easy" else 2
    lanes = []
    for i in kept:
        src = ctx.notes[i].lanes
        if instrument == "drums":
            hands = [l for l in src if l != KICK][:1 if diff == "easy" else 2]
            kick = [KICK] if KICK in src and (diff == "hard" or not hands) else []
            if diff == "medium" and KICK in src and frac[i] < 0.02:
                kick = [KICK]
            lanes.append(tuple(sorted(kick + hands)))
        else:
            frets = sorted({top if l == OPEN and diff != "hard" else l if l == OPEN else min(l, top) for l in src})
            if OPEN in frets and diff != "hard":
                frets = [0]
            lanes.append(tuple(frets[:size]))
    return _finish(ctx, kept, lanes, diff)


# ---------------------------------------------------------------- public API

def reduce_all(expert_notes: list, instrument: str, chart: Chart, style: str = "harmonix",
               targets=LOWER, model_path: str | None = None, frets_from: list | None = None) -> dict:
    """difficulty -> notes for every target, each a subset (in time) of the one above it.

    ``frets_from``: the same Expert notes with other frets; which notes are kept is still decided on
    ``expert_notes``, their frets are worked out from these."""
    if instrument not in FIVE_FRET + ("drums",):
        raise ValueError(f"unknown instrument {instrument!r}")
    if style not in ALL_STYLES:
        raise ValueError(f"style must be one of {ALL_STYLES}")
    bad = [t for t in targets if t not in LOWER]
    if bad:
        raise ValueError(f"cannot reduce to {bad[0]!r}")
    model = (load_model(model_path or str(MODEL_PATH)) or {}).get(instrument)
    expert = [n for n in expert_notes if n.lanes]
    if not expert:
        return {d: [] for d in targets}
    def finish(notes, diff):
        from . import density, grammar  # late: they are built on this module's siblings
        notes = density.limit_sustains(notes, expert, instrument, diff, style)
        return grammar.clean(notes, instrument, diff, style, chart.resolution)

    if model is None:
        return {d: finish(baseline_reduce(expert, instrument, chart, d), d) for d in targets}
    ctx = Context(expert, instrument, chart)
    prob = predict_keep(model, ctx, style)
    lane_ctx = ctx if frets_from is None else Context([n for n in frets_from if n.lanes], instrument, chart)
    out, within = {}, None
    for diff in ("hard", "medium", "easy"):
        kept = choose_notes(model, ctx, prob[diff], diff, style, within)
        within = {ctx.ticks[i] for i in kept}
        if diff in targets:
            lanes = assign_lanes(model, lane_ctx, kept, diff, style)
            out[diff] = finish(_finish(lane_ctx, kept, lanes, diff), diff)
    return out


def reduce_part(expert_notes: list, instrument: str, chart: Chart, target_difficulty: str,
                style: str = "harmonix", model_path: str | None = None) -> list:
    """``chart`` supplies resolution, tempos and time signatures for ``expert_notes``."""
    return reduce_all(expert_notes, instrument, chart, style, (target_difficulty,), model_path)[target_difficulty]


def generate_missing(chart: Chart, instrument: str, style: str = "harmonix",
                     model_path: str | None = None) -> dict:
    """Fill the difficulties below the highest existing one. Existing ones are never changed.

    Adds them to ``chart.parts`` and returns {difficulty: notes} with only the new ones
    (ready for ``chartio.merge_into_mid`` / ``merge_into_chart``).
    """
    have = chart.difficulties(instrument)
    if not have:
        return {}
    source = have[-1]
    missing = [d for d in DIFFICULTIES[:DIFFICULTIES.index(source)] if d not in have]
    if not missing:
        return {}
    made = reduce_all(chart.parts[(instrument, source)], instrument, chart, style, tuple(missing), model_path)
    made = {d: notes for d, notes in made.items() if notes}
    for diff, notes in made.items():
        chart.parts[(instrument, diff)] = notes
    return made
