"""Peaks in activation curves, and snapping them to musical positions on a beat grid."""
from __future__ import annotations

import numpy as np

from . import features as F
from .beats import TICKS_PER_BEAT, BeatGrid

# subdivisions of a beat and what choosing each costs: officials write mostly 8ths and 16ths
GRIDS = ((4, 0.0), (3, 0.35), (6, 0.9), (8, 0.9))
SIGMA = 0.07                      # tolerated timing error, beats


def beat_position(times: np.ndarray, beats: np.ndarray) -> np.ndarray:
    """Seconds -> position in beats (0 = beats[0]), extrapolating at both ends."""
    t = np.asarray(times, float)
    b = np.asarray(beats, float)
    pos = np.interp(t, b, np.arange(len(b)))
    pos = np.where(t < b[0], (t - b[0]) / (b[1] - b[0]), pos)
    return np.where(t > b[-1], len(b) - 1 + (t - b[-1]) / (b[-1] - b[-2]), pos)


def pick_peaks(curve: np.ndarray, threshold: float, spacing: int = 4) -> np.ndarray:
    """Frames that are the maximum within +-spacing and reach ``threshold``."""
    if not len(curve):
        return np.zeros(0, int)
    pad = np.pad(curve, spacing, constant_values=-1)
    top = np.lib.stride_tricks.sliding_window_view(pad, 2 * spacing + 1).max(axis=1)
    idx = np.flatnonzero((curve >= threshold) & (curve >= top))
    keep = []
    for i in idx:
        if not keep or i - keep[-1] > spacing:
            keep.append(int(i))
    return np.array(keep, int)


def fine_time(curve: np.ndarray, frames: np.ndarray) -> np.ndarray:
    """Peak times in seconds with parabolic sub-frame refinement."""
    t = frames.astype(float)
    for k, f in enumerate(frames):
        if 0 < f < len(curve) - 1:
            a, b, c = curve[f - 1], curve[f], curve[f + 1]
            d = a - 2 * b + c
            if d < 0:
                t[k] += np.clip(0.5 * (a - c) / d, -0.5, 0.5)
    return t / F.FPS


def snap(times: np.ndarray, strength: np.ndarray, grid: BeatGrid) -> np.ndarray:
    """Chart ticks for onset times. One subdivision is chosen per beat; peaks may share a tick."""
    if not len(times):
        return np.zeros(0, np.int64)
    pos = beat_position(times, grid.beats)
    beat = np.floor(pos + 1 / 12).astype(int)
    out = np.zeros(len(pos))
    for b in np.unique(beat):
        sel = np.flatnonzero(beat == b)
        frac, w = pos[sel] - b, strength[sel]
        best = None
        for div, cost in GRIDS:
            q = np.round(frac * div) / div
            total = cost + float(np.sum(w * ((frac - q) / SIGMA) ** 2 / 2))
            total += 2.0 * (len(q) - len(np.unique(q)))       # two hits must not merge
            if best is None or total < best[0]:
                best = (total, q)
        out[sel] = b + best[1]
    first = grid.first_tick if grid.first_tick is not None else grid.tempo_map()[1]
    return np.maximum(np.round(out * TICKS_PER_BEAT).astype(np.int64) + first, 0)


def repeat_smooth(prob: np.ndarray, mel: np.ndarray, grid: BeatGrid, amount: float,
                  similarity: float = 0.85, neighbours: int = 4) -> np.ndarray:
    """Blend each bar's probabilities with those of the bars that sound like it.

    Official charts write a repeated riff or beat the same way every time; the networks see each
    occurrence on its own.
    """
    if amount <= 0 or not len(prob):
        return prob
    bpb = grid.beats_per_bar
    frames = np.arange(len(prob))
    pos = beat_position(frames / F.FPS, grid.beats)
    bar = np.floor((pos - grid.downbeat) / bpb).astype(int)
    bars = np.unique(bar)
    if len(bars) < 3:
        return prob
    steps = 24 * bpb                                     # positions per bar
    at = grid.downbeat + bars[:, None] * bpb + np.arange(steps)[None, :] / 24
    when = np.interp(at, pos, frames)                    # (bars, steps) frame numbers
    rows = np.clip(np.round(when).astype(int), 0, len(mel) - 1)
    desc = mel[rows, ::2].reshape(len(bars), -1).astype(np.float32)
    desc -= desc.mean(axis=0)
    desc /= np.linalg.norm(desc, axis=1, keepdims=True) + 1e-9
    sim = desc @ desc.T
    np.fill_diagonal(sim, -1)
    out = prob.copy()
    for i, b in enumerate(bars):
        order = np.argsort(sim[i])[::-1][:neighbours]
        order = order[sim[i, order] >= similarity]
        if not len(order):
            continue
        sel = np.flatnonzero(bar == b)
        phase = pos[sel] - grid.downbeat - b * bpb
        others = np.zeros((len(order), len(sel), prob.shape[1]))
        for k, j in enumerate(order):
            t = np.interp(grid.downbeat + bars[j] * bpb + phase, pos, frames)
            lo = np.clip(t.astype(int), 0, len(prob) - 1)
            hi = np.minimum(lo + 1, len(prob) - 1)
            f = (t - lo)[:, None]
            others[k] = prob[lo] * (1 - f) + prob[hi] * f
        out[sel] = (1 - amount) * prob[sel] + amount * others.mean(axis=0)
    return out
