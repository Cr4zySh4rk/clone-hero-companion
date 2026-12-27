"""Lead guitar hand position: where the hand sits in each two-bar window (models/hand_guitar.onnx).

The fret model (fretv2.py) gets the motion from note to note better than the place on the neck. This step
predicts the official place, the mean root fret of each two-bar window, from the song's own register
(official charts spread a song's range over the five frets), and pulls the fret decoder towards it. It only
re-weights fret probabilities: notes, chord flags and sustains are never touched.

``features`` is the only place the inputs are made: training (scripts/autochart/train_hand.py) and the app
both call it. The network reads the windows of a whole song and returns, per window and official style, a
distribution over BINS. The strength of the pull is in hand_guitar.json (tuned on dev by the A/B).

CHC_AUTOCHART_HAND=0 turns it off; otherwise it is used with fret v2 when the models folder has the file.
"""
from __future__ import annotations

import json
import logging
import os

import numpy as np

from . import features as F
from . import fretv2
from . import net

log = logging.getLogger(__name__)

MODEL = "hand_guitar"
TPB = fretv2.TPB
BEATS = 8                                   # two bars, the windows fret_diagnostics measures
WINDOW = BEATS * TPB
BINS = np.linspace(0.0, 4.0, 17)
HEADS = ("harmonix", "neversoft")           # one output head per official style
DIM = 41
LANE_COLS = (31, 32, 33, 34, 35)            # inputs that come from the fret model's own frets
LANE_LEVEL = (31, 33, 34)                   # ... those that are absolute places (mean, lowest, highest)
DEFAULT_PARAMS = {"strength": 1.0, "width": 0.5, "keep": 1.0, "smooth": 0.5}


def windows(ticks: np.ndarray) -> tuple:
    """(ids of the windows that have notes, the window of each note as an index into them)."""
    ids, at = np.unique(np.asarray(ticks, np.int64) // WINDOW, return_inverse=True)
    return ids, at.reshape(-1)


def _rank(values: np.ndarray, among: np.ndarray, tie: float) -> np.ndarray:
    s = np.sort(among)
    below = np.searchsorted(s, values - tie, side="left")
    upto = np.searchsorted(s, values + tie, side="right")
    return (below + 0.5 * (upto - below)) / max(len(s), 1)


def _centroid(semi: np.ndarray, times: np.ndarray) -> np.ndarray:
    """(notes,) spectral centre of gravity, in semitone bins, just after each onset."""
    amp = np.sqrt(10.0 ** np.clip(fretv2._spectra(semi, times), -6, 3))
    return (amp * np.arange(amp.shape[1])).sum(axis=1) / (amp.sum(axis=1) + 1e-9)


def features(midi: np.ndarray, ticks: np.ndarray, times: np.ndarray, chord: np.ndarray, semi: np.ndarray,
             lanes: np.ndarray) -> np.ndarray:
    """(windows, DIM), one row per window that has notes, in order.

    ``midi``: measured pitch per note; ``ticks`` at TPB per beat; ``times`` in seconds into the stem;
    ``semi``: fretv2.semi_of(stem); ``lanes``: the root fret the fret model alone decodes (0..4, 5 open)."""
    n = len(ticks)
    if not n:
        return np.zeros((0, DIM), np.float32)
    # pitches are measured in quarter semitones; the training cache's float16 blurs that, so snap back
    midi, ticks = np.round(np.asarray(midi, float) * 4) / 4, np.asarray(ticks, np.int64)
    chord, lanes = np.asarray(chord, float), np.asarray(lanes, float)
    ids, at = windows(ticks)
    count = len(ids)
    # everything about pitch is relative to the song's own guitar
    p5, p50, p95 = np.percentile(midi, [5, 50, 95])
    span = max(p95 - p5, 1.0)
    rank = _rank(midi, midi, 0.4)
    bright = _centroid(semi, np.asarray(times, float))
    bright_rank = _rank(bright, bright, 0.25)
    move = np.diff(midi, prepend=midi[0])
    five = lanes < 5
    song_lane = float(lanes[five].mean()) if five.any() else 2.0
    members = [np.flatnonzero(at == w) for w in range(count)]
    level = np.array([midi[m].mean() for m in members])
    level_rank = _rank(level, level, 0.4)
    sums = np.array([rank[m].sum() for m in members])
    sizes = np.array([len(m) for m in members], float)

    out = np.zeros((count, DIM), np.float32)
    for w, m in enumerate(members):
        p, r = midi[m], rank[m]
        near = []
        for reach in (2, 4):                # neighbouring windows: the section the window sits in
            a, b = np.searchsorted(ids, ids[w] - reach), np.searchsorted(ids, ids[w] + reach, side="right")
            near.append(sums[a:b].sum() / sizes[a:b].sum())
        ln = lanes[m][five[m]]
        ln = ln if len(ln) else np.array([song_lane])
        norm = (p - p5) / span
        gap = np.diff(ticks[m]).mean() / TPB if len(m) > 1 else BEATS
        out[w] = [
            r.mean(), np.median(r), r.min(), r.max(), np.percentile(r, 10), np.percentile(r, 90),       # 0
            norm.mean(), norm.min(), norm.max(),                                                        # 6
            (p.mean() - p50) / 12, (np.median(p) - p50) / 12, (p.min() - p50) / 12, (p.max() - p50) / 12,
            p.std() / 6, (p.max() - p.min()) / 12, len(np.unique(np.floor(p + 0.5))) / 8,                     # 13
            float((np.abs(move[m]) >= 0.5).mean()), float(np.sign(np.round(move[m])).mean()),
            bright_rank[m].mean(), bright_rank[m].max(),                                                # 18
            np.log2(len(m) / BEATS + 0.125) / 3, chord[m].mean(), np.log2(gap + 0.125) / 3,             # 20
            near[0], near[1], r.mean() - near[0], r.mean() - near[1], level_rank[w],                    # 23
            min(len(m), 32) / 32, (ids[w] - ids[w - 1]) / 4 if w else 2.0,                              # 28
            ids[w] / max(ids[-1], 1),                                                                   # 30
            ln.mean() / 4, ln.std() / 2, ln.min() / 4, ln.max() / 4, (ln.mean() - song_lane) / 2,       # 31
            span / 24, (p50 - 64) / 24, len(np.unique(np.floor(midi + 0.5))) / 24, chord.mean(),              # 36
            song_lane / 4,                                                                              # 40
        ]
    return np.clip(out, -4, 4)


def position(prob: np.ndarray) -> tuple:
    """(median, spread) of (windows, BINS) distributions, in frets."""
    cdf = np.cumsum(prob, axis=1)
    cdf /= cdf[:, -1:] + 1e-12
    step = BINS[1] - BINS[0]
    edges = np.concatenate([[BINS[0] - step / 2], BINS + step / 2])
    median = np.array([np.interp(0.5, np.concatenate([[0.0], c]), edges) for c in cdf])
    mean = prob @ BINS / (prob.sum(axis=1) + 1e-12)
    spread = np.sqrt(np.maximum(prob @ BINS ** 2 / (prob.sum(axis=1) + 1e-12) - mean ** 2, 0))
    return np.clip(median, 0, 4), spread


def note_prior(ticks: np.ndarray, lanes: np.ndarray, mu: np.ndarray, spread: np.ndarray,
               params: dict) -> np.ndarray:
    """(notes, 5) log weight per fret.

    ``mu`` / ``spread``: per window of ``windows(ticks)``; ``lanes``: the fret model's own root frets. The
    weight is a bell around mu + keep * (the note's fret - its window's mean fret): keep 1 moves the hand and
    leaves the shape of the phrase as it was, keep 0 pulls every note to the position itself. ``smooth``
    blends the step from window to window into a ramp."""
    ids, at = windows(ticks)
    ticks, lanes = np.asarray(ticks, float), np.asarray(lanes, float)
    five = lanes < 5
    mean = np.full(len(ids), 2.0)
    for w in range(len(ids)):
        m = (at == w) & five
        if m.any():
            mean[w] = lanes[m].mean()
    centre = (ids + 0.5) * WINDOW
    target = (1 - params["smooth"]) * mu[at] + params["smooth"] * np.interp(ticks, centre, mu)
    target = np.clip(target + params["keep"] * np.where(five, lanes - mean[at], 0.0), 0, 4)
    var = params["width"] ** 2 + spread[at] ** 2
    return -params["strength"] * (np.arange(5)[None, :] - target[:, None]) ** 2 / (2 * var[:, None])


def apply(prob: np.ndarray, bonus: np.ndarray) -> np.ndarray:
    """``prob`` (notes, previous states, frets + shapes) re-weighted by ``bonus`` (notes, 5). The open fret
    keeps its share against the five together; chord shapes are not touched."""
    out = prob.copy()
    five = out[:, :, :5]
    before = five.sum(axis=2)
    five *= np.exp(bonus)[:, None, :]
    out[:, :, 5] *= five.sum(axis=2) / (before + 1e-12)
    return out


def params() -> dict:
    try:
        saved = json.loads(net.model_path(MODEL).with_suffix(".json").read_text())
        return {k: float(saved.get(k, v)) for k, v in DEFAULT_PARAMS.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return dict(DEFAULT_PARAMS)


def enabled() -> bool:
    if os.environ.get("CHC_AUTOCHART_HAND") == "0" or not net.available(MODEL):
        return False
    try:
        dim = net._session(str(net.model_path(MODEL))).get_inputs()[0].shape[-1]
    except Exception:  # noqa: BLE001 - a damaged file: the fret model alone still works
        log.warning("%s cannot be loaded; the hand position step is off", MODEL, exc_info=True)
        return False
    if dim != DIM:
        log.warning("%s takes %s features, this version makes %d; not used", MODEL, dim, DIM)
        return False
    return True


def predict(x: np.ndarray, style: str) -> tuple:
    """(position, spread) per window of one song."""
    sess = net._session(str(net.model_path(MODEL)))
    prob = sess.run(["prob"], {"x": np.ascontiguousarray(x[None], dtype=np.float32)})[0][0]
    return position(prob[:, HEADS.index(style) if style in HEADS else 0])


def reweigh(prob: np.ndarray, lanes: np.ndarray, midi: np.ndarray, ticks: np.ndarray, times: np.ndarray,
            chord: np.ndarray, audio: np.ndarray, style: str) -> np.ndarray:
    """The fret probabilities pulled towards the predicted hand position. ``lanes``: what they decode to now."""
    p = params()
    if p["strength"] <= 0 or not len(ticks):
        return prob
    x = features(midi, ticks, times, chord, fretv2.semi_of(audio), lanes)
    mu, spread = predict(x, style)
    return apply(prob, note_prior(ticks, lanes, mu, spread, p))
