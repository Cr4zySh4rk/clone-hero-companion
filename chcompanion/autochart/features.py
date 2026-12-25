"""Audio features shared by the chart generator: log-mel and semitone spectrograms at 100 frames/s.

Pure numpy, used identically at training and inference time. Audio is a float array at 44.1 kHz,
mono ``(n,)`` or stereo ``(2, n)`` (downmixed here).
"""
from __future__ import annotations

from functools import lru_cache

import numpy as np

SR = 44100
HOP = 441                        # 10 ms
FPS = SR / HOP
N_MELS = 80
SEMI_LO, SEMI_HI = 28, 101       # MIDI notes E1 .. E7
N_SEMI = SEMI_HI - SEMI_LO
FLOOR = 1e-6                     # power floor relative to the stem's own loudness


def mono(audio: np.ndarray) -> np.ndarray:
    a = np.asarray(audio, np.float32)
    return a.mean(axis=0) if a.ndim == 2 else a


def loudness(x: np.ndarray) -> float:
    """95th percentile of 50 ms RMS: the level a stem is normalised by (never below -54 dBFS)."""
    n = len(x) // 2205
    if not n:
        return 2e-3
    rms = np.sqrt(np.mean(x[:n * 2205].reshape(n, 2205).astype(np.float64) ** 2, axis=1))
    return float(max(np.percentile(rms, 95), 2e-3))


def n_frames(samples: int) -> int:
    return samples // HOP + 1


def stft_mag(x: np.ndarray, n_fft: int, bank: np.ndarray, chunk: int = 2000) -> np.ndarray:
    """|STFT|^2 of frames centred every HOP samples, projected on ``bank`` (bands, bins)."""
    x = np.pad(x, (n_fft // 2, n_fft // 2 + HOP))
    total = n_frames(len(x) - n_fft - HOP)
    win = np.hanning(n_fft).astype(np.float32)
    norm = 4.0 / win.sum() ** 2
    out = np.zeros((total, len(bank)), np.float32)
    view = np.lib.stride_tricks.sliding_window_view(x, n_fft)[::HOP]
    used = np.flatnonzero(bank.any(axis=0))
    top = int(used[-1]) + 1 if len(used) else 1
    for a in range(0, total, chunk):
        spec = np.fft.rfft(view[a:min(a + chunk, total)] * win, axis=1)[:, :top]
        power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32) * norm
        out[a:a + len(power)] = power @ bank[:, :top].T
    return out


def _mel(f):
    return 2595 * np.log10(1 + f / 700)


@lru_cache(maxsize=4)
def mel_bank(n_fft: int = 2048, bands: int = N_MELS, lo: float = 30.0, hi: float = 16000.0) -> np.ndarray:
    freqs = np.arange(n_fft // 2 + 1) * SR / n_fft
    pts = 700 * (10 ** (np.linspace(_mel(lo), _mel(hi), bands + 2) / 2595) - 1)
    bank = np.zeros((bands, len(freqs)), np.float32)
    for i in range(bands):
        a, b, c = pts[i], pts[i + 1], pts[i + 2]
        tri = np.clip(np.minimum((freqs - a) / max(b - a, 1e-9), (c - freqs) / max(c - b, 1e-9)), 0, None)
        if not tri.any():            # narrower than one bin (lowest bands)
            tri[int(round(b * n_fft / SR))] = 1.0
        bank[i] = tri
    return bank


def midi_hz(m):
    return 440.0 * 2 ** ((np.asarray(m, float) - 69) / 12)


@lru_cache(maxsize=4)
def semi_bank(n_fft: int = 4096) -> np.ndarray:
    """One triangular filter per semitone (falls back to interpolation between bins when narrow)."""
    freqs = np.arange(n_fft // 2 + 1) * SR / n_fft
    step = SR / n_fft
    bank = np.zeros((N_SEMI, len(freqs)), np.float32)
    for i in range(N_SEMI):
        f = midi_hz(SEMI_LO + i)
        half = max(f * (2 ** (1 / 12) - 1), step)
        bank[i] = np.clip(1 - np.abs(freqs - f) / half, 0, None)
        bank[i] /= max(bank[i].sum(), 1e-9)
    return bank


def _log(p: np.ndarray, level: float) -> np.ndarray:
    return np.log10(p / (level * level) + FLOOR).astype(np.float32)


def logmel(x: np.ndarray, level: float | None = None) -> np.ndarray:
    """(frames, N_MELS)."""
    x = mono(x)
    return _log(stft_mag(x, 2048, mel_bank()), level or loudness(x))


def semitones(x: np.ndarray, level: float | None = None) -> np.ndarray:
    """(frames, N_SEMI)."""
    x = mono(x)
    return _log(stft_mag(x, 4096, semi_bank()), level or loudness(x))


def beat_features(beats: np.ndarray, downbeat: int, frames: int, beats_per_bar: int = 4) -> np.ndarray:
    """(frames, 8): where each frame sits in the beat and the bar.

    ``beats`` are beat times in seconds; ``beats[downbeat]`` starts a bar. ``downbeat`` < 0 means unknown.
    """
    t = np.arange(frames) / FPS
    b = np.asarray(beats, float)
    if len(b) < 2:
        b = np.arange(0, frames / FPS + 1, 0.5)
    idx = np.interp(t, b, np.arange(len(b)))
    before, after = t < b[0], t > b[-1]
    idx[before] = (t[before] - b[0]) / (b[1] - b[0])
    idx[after] = len(b) - 1 + (t[after] - b[-1]) / (b[-1] - b[-2])
    out = np.zeros((frames, 8), np.float32)
    w = 2 * np.pi * idx
    for i, v in enumerate((np.cos(w), np.sin(w), np.cos(2 * w), np.sin(2 * w), np.cos(3 * w), np.cos(4 * w))):
        out[:, i] = v
    if downbeat >= 0:
        bar = 2 * np.pi * (idx - downbeat) / beats_per_bar
        out[:, 6], out[:, 7] = np.cos(bar), np.sin(bar)
    return out
