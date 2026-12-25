"""Drums: a drum stem -> Expert pro-drums notes (kick, snare, three toms, three cymbals).

``models/drums.onnx`` (trained on official charts) marks hits per pad class every 10 ms, knowing where
each frame sits in the bar, so it learns both the sounds and what charters write (which ghost notes
are skipped, hi-hat vs ride vs crash lanes). Hits are snapped to the beat grid and limited to two
hands. Without the model a three-band onset detector gives a rough kick/snare/hi-hat chart.
"""
from __future__ import annotations

import numpy as np

from . import features as F
from . import net
from .beats import BeatGrid
from .chartio import KICK, Note
from .conventions import convention
from .density import activity_gain
from .grid import beat_position, fine_time, pick_peaks, repeat_smooth, snap

REPEAT = (0.3, 0.6)          # blend with similar bars: amount, minimum similarity (tuned on dev)

# class order of the network's outputs: (lane, cymbal)
CLASSES = ((0, False), (1, False), (2, False), (2, True), (3, False), (3, True), (4, False), (4, True))
NAMES = ("kick", "snare", "yellow_tom", "yellow_cym", "blue_tom", "blue_cym", "green_tom", "green_cym")


def activations(audio: np.ndarray, grid: BeatGrid, mel: np.ndarray | None = None) -> np.ndarray:
    """(frames, 8) hit probabilities."""
    x = F.mono(audio)
    mel = F.logmel(x) if mel is None else mel
    if net.available("drums"):
        prob = net.run("drums", mel=mel, beat=F.beat_features(grid.beats, grid.downbeat, len(mel)))
        return repeat_smooth(prob, mel[:len(prob)], grid, REPEAT[0], REPEAT[1])
    return _band_onsets(mel)


def _band_onsets(mel: np.ndarray) -> np.ndarray:
    """Model-free: rises in the low (kick), mid (snare) and top (hi-hat) bands."""
    out = np.zeros((len(mel), 8), np.float32)
    rise = np.maximum(np.diff(mel, axis=0, prepend=mel[:1]), 0)
    for col, lo, hi, floor in ((0, 0, 12, -1.0), (1, 22, 50, -2.0), (3, 62, 80, -3.0)):
        band = rise[:, lo:hi].mean(axis=1) * (mel[:, lo:hi].max(axis=1) > floor)
        top = np.percentile(band, 99.5) if len(band) else 0
        if top > 0:
            out[:, col] = np.clip(band / top, 0, 1)
    return out


def thresholds(style: str, params: dict | None = None) -> np.ndarray:
    c = {**convention(style, "drums"), **(params or {})}
    base = c.get("class_thresholds") or [c["onset_threshold"]] * 8
    return np.clip(np.array(base, float) * c.get("scale", 1.0), 0.02, 0.98)


def decode(prob: np.ndarray, grid: BeatGrid, style: str = "harmonix", params: dict | None = None) -> list:
    """Hit probabilities -> notes."""
    thr = thresholds(style, params)
    rel = prob / thr
    curve = rel.max(axis=1)
    beta = {**convention(style, "drums"), **(params or {})}["shape_beta"]
    if beta and len(grid.beats) > 1:
        frame_beats = beat_position(np.arange(len(curve)) / F.FPS, grid.beats)
        curve = curve * activity_gain(curve, 1.0, frame_beats, beta, beats_per_bar=grid.beats_per_bar)
    peaks = pick_peaks(curve, 1.0, 3)
    if not len(peaks):
        return []
    near = np.stack([prob[max(0, f - 2):f + 3].max(axis=0) for f in peaks])
    times = fine_time(curve, peaks)
    ticks = snap(times, np.minimum(near.max(axis=1), 1.0), grid)
    hits = {}
    for t, p in zip(ticks, near):
        hits[int(t)] = np.maximum(hits.get(int(t), 0), p)
    out = []
    for t in sorted(hits):
        p = hits[t] / thr
        lanes, flags = {}, set()
        for c, (lane, cym) in enumerate(CLASSES):
            if p[c] >= 1.0 and p[c] > lanes.get(lane, (0, False))[0]:
                lanes[lane] = (p[c], cym)
        hands = sorted((l for l in lanes if l != KICK), key=lambda l: -lanes[l][0])[:2]
        use = hands + ([KICK] if KICK in lanes else [])
        if not use:
            continue
        flags.update(f"cym{l}" for l in hands if lanes[l][1])
        out.append(Note(t, 0, tuple(use), flags))
    return out


def transcribe(audio: np.ndarray, grid: BeatGrid, style: str = "harmonix", prob: np.ndarray | None = None) -> list:
    """Expert drum notes from a drum stem."""
    prob = activations(audio, grid) if prob is None else prob
    return decode(prob, grid, style)
