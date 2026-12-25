"""Lead / rhythm guitar from one guitar stem. Not used by the app: kept as the baseline that
scripts/autochart/eval_split.py and train_rhythm.py measure.

Two cues, both heuristic (no official data with PART RHYTHM was available for training):

* Stereo position. Rhythm guitars are usually double-tracked and panned wide, a lead sits in the
  middle. When the stem is wide enough, centre and side content are separated bin by bin.
* Role. The rhythm chart favours chords, the lead chart favours single notes.

Where the stem has no usable width (one player, or mono) both parts are transcribed from the same
audio, and in passages where one side of the split falls silent that part follows the full stem.
"""
from __future__ import annotations

import numpy as np

from . import features as F

N_FFT, HOP = 4096, 1024
MIN_WIDTH = 0.08                 # share of energy off-centre below which the stem counts as mono


def _stft(x: np.ndarray) -> np.ndarray:
    x = np.pad(x, (N_FFT, N_FFT))
    frames = np.lib.stride_tricks.sliding_window_view(x, N_FFT)[::HOP]
    return np.fft.rfft(frames * np.hanning(N_FFT), axis=1)


def _istft(spec: np.ndarray, length: int) -> np.ndarray:
    win = np.hanning(N_FFT)
    frames = np.fft.irfft(spec, N_FFT, axis=1) * win
    out = np.zeros(HOP * (len(frames) - 1) + N_FFT)
    env = np.zeros_like(out)
    for i, fr in enumerate(frames):
        out[i * HOP:i * HOP + N_FFT] += fr
        env[i * HOP:i * HOP + N_FFT] += win ** 2
    return (out / np.maximum(env, 1e-6))[N_FFT:N_FFT + length].astype(np.float32)


def _energy(x: np.ndarray) -> np.ndarray:
    n = len(x) // F.HOP
    return (x[:n * F.HOP].reshape(n, F.HOP).astype(np.float64) ** 2).mean(axis=1)


def _fill(part: np.ndarray, full: np.ndarray, floor: float = 0.06) -> np.ndarray:
    """Where ``part`` holds almost none of the sound (over about 2 s), use the full stem there."""
    k = int(2 * F.FPS)
    box = np.ones(k) / k
    a, b = np.convolve(_energy(part), box, "same"), np.convolve(_energy(full), box, "same")
    use_full = (a < floor * b).astype(float)
    use_full = np.convolve(use_full, np.ones(25) / 25, "same")          # 250 ms cross-fade
    gain = np.interp(np.arange(len(full)), np.arange(len(use_full)) * F.HOP + F.HOP / 2, use_full)
    return (part * (1 - gain) + full * gain).astype(np.float32)


def split(audio: np.ndarray) -> tuple:
    """(lead mono, rhythm mono, width). ``audio`` is the guitar stem, mono or (2, n)."""
    a = np.asarray(audio, np.float32)
    full = F.mono(a)
    if a.ndim != 2 or a.shape[0] != 2:
        return full, full, 0.0
    step = 30 * F.SR
    mid_all, side_all = np.zeros_like(full), np.zeros_like(full)
    side_energy = total = 0.0
    for start in range(0, len(full), step):          # in chunks, to keep memory flat
        lo, hi = max(0, start - N_FFT), min(len(full), start + step + N_FFT)
        left, right = _stft(a[0, lo:hi]), _stft(a[1, lo:hi])
        power = np.abs(left) ** 2 + np.abs(right) ** 2
        centre = (2 * np.abs(left * np.conj(right)) / (power + 1e-12)) * \
                 np.cos(np.clip(np.angle(left * np.conj(right)), -np.pi / 2, np.pi / 2))
        centre = np.clip(centre, 0, 1) ** 4
        mono = (left + right) / 2
        side_energy += float((power * (1 - centre)).sum())
        total += float(power.sum())
        # off-centre content is taken per channel: a hard-panned guitar would half vanish in the mid
        side = np.where(np.abs(left) >= np.abs(right), left, right) * (1 - centre)
        end = min(len(full), start + step)
        mid_all[start:end] = _istft(mono * centre, hi - lo)[start - lo:end - lo]
        side_all[start:end] = _istft(side, hi - lo)[start - lo:end - lo]
    width = side_energy / (total + 1e-12)
    if width < MIN_WIDTH or width > 1 - MIN_WIDTH:
        return full, full, float(width)
    return _fill(mid_all, full), _fill(side_all, full), float(width)


def parts(audio: np.ndarray, grid, style: str = "harmonix") -> dict:
    """{"lead": Expert notes, "rhythm": Expert notes, "width": stereo width of the stem}."""
    from . import pitched
    from .conventions import convention
    lead, rhythm, width = split(audio)
    base = convention(style, "guitar")["chord_threshold"]
    out = {"width": width}
    for name, stem, threshold in (("lead", lead, min(base * 1.6, 0.9)), ("rhythm", rhythm, base * 0.5)):
        prob = pitched.onset_frames("guitar", stem, grid)
        ev = pitched.events(prob, grid, "guitar", style, {"chord_threshold": threshold})
        out[name] = pitched.notes_from_events("guitar", stem, ev, style)
    return out
