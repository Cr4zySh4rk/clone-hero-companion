"""Beat, downbeat and tempo-map estimation in numpy.

An activation curve (a small ONNX network trained on official charts' tempo maps when it is
available, otherwise an onset-strength envelope) is followed by a tempogram, a Viterbi path through
tempo (so drift is allowed) and a dynamic-programming beat tracker. 4/4 is assumed.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import features as F

TICKS_PER_BEAT = 192
MIN_BPM, MAX_BPM = 55.0, 215.0
PULSE = ((1, 0.5), (2, 1.0), (4, 0.7))     # comb over the autocorrelation (tuned on dev)


@dataclass
class BeatGrid:
    beats: np.ndarray            # beat times, seconds, ascending
    downbeat: int = 0            # index (0..3) of the first beat that starts a bar
    beats_per_bar: int = 4
    first_tick: int | None = None    # set when the grid comes from an existing chart (beats[0]'s tick)

    def tempo_map(self, resolution: int = TICKS_PER_BEAT) -> tuple:
        """([(tick, bpm)], tick of self.beats[0], which may be negative) such that beat i falls on a whole beat of the chart and
        every downbeat on a bar line. Audio time 0 is tick 0."""
        b = np.asarray(self.beats, float)
        bpb, down = self.beats_per_bar, self.downbeat
        period = float(np.median(np.diff(b))) if len(b) > 1 else 0.5
        dropped = 0
        while len(b) > 2 and b[0] < 0.25 * period:          # no room for a lead-in: start on a later beat
            b, down, dropped = b[1:], (down - 1) % bpb, dropped + 1
        want = max(b[0] / period, 1.0)
        lead = min((m for m in range(1, int(want) + 2 * bpb + 1) if (m + down) % bpb == 0),
                   key=lambda m: abs(np.log(m / want)))
        times = np.concatenate([[0.0], b])
        ticks = np.concatenate([[0], (lead + np.arange(len(b))) * resolution]).astype(np.int64)
        tempos, at, last = [], 0.0, None
        for i in range(len(times) - 1):
            beats = (ticks[i + 1] - ticks[i]) / resolution
            seconds = max(times[i + 1] - at, 0.05 * beats)   # from where rounding has put us
            bpm = round(60.0 * beats / seconds, 3)
            if bpm != last:
                tempos.append((int(ticks[i]), bpm))
                last = bpm
            at += beats * 60.0 / bpm
        return tempos, int(ticks[1]) - dropped * resolution   # the tick of self.beats[0]


def from_chart(chart, duration: float, delay: float = 0.0) -> BeatGrid:
    """The grid of an existing chart, so new parts line up with its other parts.

    ``delay``: seconds the chart's time runs behind the audio (song.ini delay / 1000).
    """
    tm = chart.tempo_map()
    times, k = [], 0
    while True:
        t = tm.seconds(k * chart.resolution) + delay
        times.append(t)
        k += 1
        if t > duration and k > 8 or k > 100000:
            break
    sigs = sorted(chart.timesigs)
    bpb = sigs[0][1] if sigs and sigs[0][2] <= 4 else 4
    return BeatGrid(np.array(times), 0, bpb, first_tick=0)


def onset_envelope(audio: np.ndarray) -> np.ndarray:
    """Spectral-flux onset strength per frame (the model-free activation), scaled to about 0..1."""
    mel = F.logmel(audio)
    flux = np.maximum(np.diff(mel, axis=0, prepend=mel[:1]), 0).mean(axis=1)
    k = int(F.FPS * 0.5) | 1
    flux = np.maximum(flux - np.convolve(flux, np.ones(k) / k, "same"), 0)
    top = np.percentile(flux, 99) if len(flux) else 0
    return np.clip(flux / top, 0, 1) if top > 0 else flux


def tempo_path(act: np.ndarray, fps: float = F.FPS, win: float = 8.0, step: float = 1.0,
               centre: float = 120.0, spread: float = 0.9) -> np.ndarray:
    """Beat period in frames for every frame: Viterbi through a comb-filtered autocorrelation."""
    n = len(act)
    lags = np.arange(int(fps * 60 / MAX_BPM), int(fps * 60 / MIN_BPM) + 1)
    w, hop = int(win * fps), max(int(step * fps), 1)
    starts = np.arange(0, max(n, 1), hop)
    size = 1 << int(np.ceil(np.log2(2 * w)))
    scores = np.zeros((len(starts), len(lags)))
    for i, c in enumerate(starts):
        a = max(0, min(c - w // 2, n - w))
        seg = act[a:a + w] - np.mean(act[a:a + w])
        ac = np.fft.irfft(np.abs(np.fft.rfft(seg, size)) ** 2)[:w]
        ac = np.maximum(ac, 0) / (ac[0] + 1e-9)
        for h, weight in PULSE:
            idx = np.minimum(lags * h, len(ac) - 2)
            scores[i] += weight * np.maximum(np.maximum(ac[idx - 1], ac[idx]), ac[idx + 1])
    bpm = 60 * fps / lags
    scores *= np.exp(-0.5 * (np.log2(bpm / centre) / spread) ** 2)
    scores /= scores.max(axis=1, keepdims=True) + 1e-9
    # a song has one tempo level: let the whole-song profile steady the local ones
    scores = scores + 0.8 * scores.mean(axis=0)
    emit = np.log(scores + 0.05) * 3
    jump = -((np.log2(lags[:, None] / lags[None, :])) / 0.06) ** 2 / 2
    jump = np.maximum(jump, -12)
    total, back = emit[0].copy(), []
    for e in emit[1:]:
        m = total[None, :] + jump
        back.append(np.argmax(m, axis=1))
        total = m[np.arange(len(lags)), back[-1]] + e
    path = [int(np.argmax(total))]
    for bp in reversed(back):
        path.append(int(bp[path[-1]]))
    path.reverse()
    return np.interp(np.arange(n), starts[:len(path)], lags[path].astype(float))


def track_beats(act: np.ndarray, period: np.ndarray, tightness: float = 60.0) -> np.ndarray:
    """Ellis-style dynamic programming; returns beat frame indices."""
    n = len(act)
    score, prev = act.astype(float).copy(), np.full(n, -1)
    for t in range(n):
        p = period[t]
        lo, hi = max(0, t - int(2 * p)), t - int(p / 2)
        if hi <= lo:
            continue
        lags = t - np.arange(lo, hi)
        v = score[lo:hi] - tightness * np.log(lags / p) ** 2
        k = int(np.argmax(v))
        if v[k] > 0:
            score[t] += v[k]
            prev[t] = lo + k
    tail = max(0, n - int(period[-1]) - 1)
    t = tail + int(np.argmax(score[tail:]))
    out = [t]
    while prev[t] >= 0:
        t = int(prev[t])
        out.append(t)
    return np.array(out[::-1])


def refine(frames: np.ndarray, act: np.ndarray, half: int = 3) -> np.ndarray:
    """Sub-frame peak positions, then a local straight-line fit to remove jitter (drift survives)."""
    t = frames.astype(float)
    for i, f in enumerate(frames):
        if 0 < f < len(act) - 1:
            a, b, c = act[f - 1], act[f], act[f + 1]
            d = a - 2 * b + c
            if d < 0:
                t[i] += np.clip(0.5 * (a - c) / d, -0.5, 0.5)
    weight = 0.05 + np.array([act[f] for f in frames])
    out = t.copy()
    for i in range(len(t)):
        lo, hi = max(0, i - half), min(len(t), i + half + 1)
        if hi - lo < 3:
            continue
        x, y, w = np.arange(lo, hi) - i, t[lo:hi], weight[lo:hi]
        mx, my = np.average(x, weights=w), np.average(y, weights=w)
        var = np.average((x - mx) ** 2, weights=w)
        slope = np.average((x - mx) * (y - my), weights=w) / var if var > 0 else 0.0
        fit = my - slope * mx
        out[i] = fit if abs(fit - t[i]) < 6 else t[i]
    return out / F.FPS


def downbeat_phase(beats: np.ndarray, strength: np.ndarray, beats_per_bar: int = 4) -> int:
    """Which beat (0..beats_per_bar-1) starts the bars, from a per-beat downbeat strength."""
    s = np.asarray(strength, float)
    if not len(s):
        return 0
    return int(np.argmax([s[p::beats_per_bar].mean() if len(s[p::beats_per_bar]) else 0
                          for p in range(beats_per_bar)]))


def _at(curve: np.ndarray, times: np.ndarray) -> np.ndarray:
    i = np.clip(np.round(times * F.FPS).astype(int), 0, len(curve) - 1)
    return np.max([curve[np.clip(i + d, 0, len(curve) - 1)] for d in (-3, -1, 0, 1, 3)], axis=0)


def from_activation(beat: np.ndarray, down: np.ndarray | None = None, tightness: float = 100.0,
                    duration: float | None = None, **tempo) -> BeatGrid:
    """A BeatGrid from per-frame beat (and downbeat) activations."""
    duration = duration or len(beat) / F.FPS
    if len(beat) < F.FPS * 2 or not np.any(beat > 0):
        return BeatGrid(np.arange(0.5, max(duration, 1.0), 0.5))
    period = tempo_path(beat, **tempo)
    frames = track_beats(beat, period, tightness)
    if len(frames) < 4:
        return BeatGrid(np.arange(0.5, max(duration, 1.0), 0.5))
    beats = refine(frames, beat)
    # carry the grid to both ends of the song
    first, last = beats[:8], beats[-8:]
    a, b = float(np.median(np.diff(first))), float(np.median(np.diff(last)))
    head = np.arange(beats[0] - a, 0, -a)[::-1]
    tail = np.arange(beats[-1] + b, duration, b)
    beats = np.concatenate([head, beats, tail])
    beats = beats[np.concatenate([[True], np.diff(beats) > 0.1])]
    phase = 0
    if down is not None:
        phase = downbeat_phase(beats, _at(down, beats))
    return BeatGrid(beats, phase)


def analyse(audio: np.ndarray, mel: np.ndarray | None = None, use_model: bool = True) -> BeatGrid:
    """Audio (the full mix; mono or stereo at 44.1 kHz) -> BeatGrid."""
    from . import net
    x = F.mono(audio)
    if use_model and net.available("beat"):
        prob = net.run("beat", mel=F.logmel(x) if mel is None else mel)
        return from_activation(prob[:, 0] + prob[:, 1], prob[:, 1], duration=len(x) / F.SR)
    env = onset_envelope(x)
    low = F.logmel(x)[:, :8].mean(axis=1)          # kick drum / bass: a hint for the downbeat
    rise = np.maximum(np.diff(low, prepend=low[:1]), 0)
    return from_activation(env, rise, duration=len(x) / F.SR)
