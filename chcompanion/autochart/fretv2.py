"""Lead guitar fret model v2: a small sequence network over the notes of a phrase (models/fret_guitar_v2.onnx).

v1 (pitched.fret_features + a row-wise net) sees each note on its own, with summaries of its neighbours.
v2 reads the whole phrase with a recurrent net, on the v1 features plus explicit pitch, rhythm and repetition
features. ``features`` is the only place they are made: training (scripts/autochart/train_frets_v2.py) and the
app both call it. The network's output has v1's contract, (notes, FRETS + 1 previous frets, FRETS + SHAPES),
so the Viterbi decoder, the fret weights and the motion prior on top stay as they were. Bass is not affected.

CHC_AUTOCHART_FRETS_V2=0 turns v2 off; otherwise it is used when the models folder has the file.
"""
from __future__ import annotations

import logging
import os

import numpy as np

from . import features as F
from . import net

log = logging.getLogger(__name__)

MODEL = "fret_guitar_v2"
TPB = 192                          # ticks per beat of ``ticks``
BAR = 4 * TPB                      # bars are taken as four beats
SEMI_FPS = 50                      # the training cache keeps every second frame
BASE_DIM = 162                     # pitched.fret_features (v1's 169 inputs are these and the previous fret)
MIDI_LO, MIDI_HI = 40, 88          # guitar
BINS = MIDI_HI - MIDI_LO + 1
SCALARS = 36
DIM = BASE_DIM + BINS + 12 + SCALARS
PHRASE_MIN, PHRASE_MAX = 32, 128   # notes
PHRASE_GAP = 2.0                   # beats of rest that may end a phrase


def semi_of(audio: np.ndarray) -> np.ndarray:
    """(frames at SEMI_FPS, F.N_SEMI) of a stem, rounded exactly like the training cache (corpus.quantise)."""
    x = F.mono(audio)
    s = F.semitones(x, F.loudness(x))
    return (np.clip(np.round((s + 6.0) * 32), 0, 255).astype(np.float32) / 32 - 6.0)[::2]


def phrases(ticks: np.ndarray) -> list:
    """[(start, stop)] note ranges the network reads at once: cut at a rest, or at PHRASE_MAX notes."""
    out, start = [], 0
    for i in range(1, len(ticks)):
        rest = (ticks[i] - ticks[i - 1]) >= PHRASE_GAP * TPB
        if (rest and i - start >= PHRASE_MIN) or i - start >= PHRASE_MAX:
            out.append((start, i))
            start = i
    if len(ticks):
        out.append((start, len(ticks)))
    return out


def _spectra(semi: np.ndarray, times: np.ndarray) -> np.ndarray:
    """(notes, F.N_SEMI): the mean log semitone spectrum just after each onset."""
    n, frames = len(times), len(semi)
    out = np.full((n, F.N_SEMI), -6.0, np.float32)
    for k, t in enumerate(times):
        room = times[k + 1] - t if k + 1 < n else 0.25
        a = int(np.clip((t + 0.02) * SEMI_FPS, 0, max(frames - 1, 0)))
        b = int(np.clip((t + np.clip(room, 0.06, 0.25)) * SEMI_FPS + 1, a + 1, frames))
        if frames:
            out[k] = semi[a:b].mean(axis=0)
    return out


def _salience(amp: np.ndarray) -> np.ndarray:
    """(notes, BINS): harmonic sum for each candidate fundamental MIDI_LO .. MIDI_HI."""
    out = np.zeros((len(amp), BINS), np.float32)
    for h in range(1, 7):
        shift = int(round(12 * np.log2(h)))
        lo = MIDI_LO - F.SEMI_LO + shift
        width = min(BINS, F.N_SEMI - lo)
        if width > 0:
            out[:, :width] += 0.8 ** (h - 1) * amp[:, lo:lo + width]
    return out


def _rank(p: np.ndarray, value: float) -> float:
    return float((np.sum(p < value - 0.4) + 0.5 * np.sum(np.abs(p - value) <= 0.4)) / max(len(p), 1))


def _repetition(ticks: np.ndarray, midi: np.ndarray, unit: np.ndarray, reach: int = 16) -> np.ndarray:
    """(notes, 6): how much the note's bar repeats one of the ``reach`` bars before it (riffs)."""
    n = len(ticks)
    bar = ticks // BAR
    pos = np.round((ticks % BAR) / (TPB / 4)).astype(int)
    bars = {}
    for i in range(n):
        bars.setdefault(int(bar[i]), {})[int(pos[i])] = i
    best = {}
    for b, notes in bars.items():
        found = (0.0, 0, None, 0)                       # similarity, distance, earlier bar, good matches
        good = 0
        for back in range(1, reach + 1):
            other = bars.get(b - back)
            if not other:
                continue
            shared = notes.keys() & other.keys()
            if not shared:
                continue
            rhythm = len(shared) / len(notes.keys() | other.keys())
            same = np.mean([abs(midi[notes[p]] - midi[other[p]]) < 1.0 for p in shared])
            sim = rhythm * (0.4 + 0.6 * float(same))
            good += sim > 0.6
            if sim > found[0] + 1e-9:
                found = (sim, back, other, 0)
        best[b] = (found[0], found[1], found[2], good)
    out = np.zeros((n, 6), np.float32)
    for i in range(n):
        sim, back, other, good = best[int(bar[i])]
        out[i, 0] = sim
        out[i, 1] = np.log2(1 + back) / 4
        out[i, 2] = min(good, 4) / 4
        if other and int(pos[i]) in other:
            j = other[int(pos[i])]
            out[i, 3] = 1
            out[i, 4] = np.clip(midi[i] - midi[j], -12, 12) / 12
            out[i, 5] = float(unit[i] @ unit[j])
    return out


def features(base: np.ndarray, ticks: np.ndarray, times: np.ndarray, chord: np.ndarray,
             semi: np.ndarray) -> np.ndarray:
    """(notes, DIM).

    ``base``: pitched.fret_features of the notes (its column 0 is the measured pitch); ``ticks`` at TPB per
    beat; ``times`` in seconds into the stem; ``chord`` flags; ``semi``: semi_of(stem)."""
    n = len(ticks)
    if base.shape != (n, BASE_DIM):
        raise ValueError(f"base features are {base.shape}, expected {(n, BASE_DIM)}")
    if not n:
        return np.zeros((0, DIM), np.float32)
    ticks = np.asarray(ticks, np.int64)
    chord = np.asarray(chord, float)
    midi = (base[:, 0].astype(float) + 4) * 12
    spec = _spectra(semi, np.asarray(times, float))
    guitar = spec[:, MIDI_LO - F.SEMI_LO:MIDI_LO - F.SEMI_LO + BINS]
    shape = np.clip((guitar - guitar.max(axis=1, keepdims=True)) / 2 + 1, 0, 1)      # the top 20 dB
    amp = np.sqrt(10.0 ** np.clip(spec, -6, 3))
    sal = _salience(amp)
    order = np.argsort(-sal, axis=1, kind="stable")
    first, second = order[:, 0], order[:, 1]
    rows = np.arange(n)
    strength = sal[rows, second] / (sal[rows, first] + 1e-9)
    chroma = np.zeros((n, 12), np.float32)
    for k in range(MIDI_LO - F.SEMI_LO, F.N_SEMI):
        chroma[:, (F.SEMI_LO + k) % 12] += amp[:, k]
    chroma /= chroma.max(axis=1, keepdims=True) + 1e-9
    centred = shape - shape.mean(axis=1, keepdims=True)
    unit = centred / (np.linalg.norm(centred, axis=1, keepdims=True) + 1e-9)

    prev, nxt = np.maximum(rows - 1, 0), np.minimum(rows + 1, n - 1)
    dp, dn = np.clip(midi - midi[prev], -12, 12), np.clip(midi[nxt] - midi, -12, 12)
    sign = lambda d: np.where(np.abs(d) < 0.5, 0.0, np.sign(d))
    beats = ticks / TPB
    gap_prev = np.where(rows > 0, beats - beats[prev], 8.0)
    gap_next = np.where(rows < n - 1, beats[nxt] - beats, 8.0)
    ioi = lambda g: np.log2(np.clip(g, 0.0625, 8)) / 3

    median, low, high, rank_phrase, rank_bar, rank_recent, place = (np.zeros(n) for _ in range(7))
    for a, b in phrases(ticks):
        p = midi[a:b]
        for i in range(a, b):
            median[i], low[i], high[i] = midi[i] - np.median(p), midi[i] - p.min(), p.max() - midi[i]
            rank_phrase[i] = _rank(p, midi[i])
            place[i] = (i - a) / PHRASE_MAX
    bar = ticks // BAR
    for i in range(n):
        same = midi[np.searchsorted(bar, bar[i]):np.searchsorted(bar, bar[i], side="right")]
        rank_bar[i] = _rank(same, midi[i])
        rank_recent[i] = _rank(midi[max(0, i - 16):i + 1], midi[i])

    turn = 2 * np.pi * beats
    on = lambda step: (np.abs(beats / step - np.round(beats / step)) < 0.02).astype(float)
    scalars = np.stack([
        (midi - 64) / 24, (MIDI_LO + first - 64) / 24, np.clip(MIDI_LO + first - midi, -24, 24) / 12,
        np.clip(second.astype(float) - first, -24, 24) / 12, strength,
        dp / 12, dn / 12, sign(dp), sign(dn),
        np.clip(median, -24, 24) / 12, np.clip(low, 0, 24) / 12, np.clip(high, 0, 24) / 12,
        rank_phrase, rank_bar, rank_recent,
        ioi(gap_prev), ioi(gap_next),
        np.sin(turn), np.cos(turn), np.sin(turn / 4), np.cos(turn / 4), on(1.0), on(0.5), on(1 / 3),
        chord, chord[prev], chord[nxt],
        (unit * unit[prev]).sum(axis=1), (unit * unit[nxt]).sum(axis=1), place,
    ], axis=1)
    extra = np.hstack([shape, chroma, scalars, _repetition(ticks, midi, unit)])
    return np.hstack([base, extra]).astype(np.float32)


def enabled() -> bool:
    if os.environ.get("CHC_AUTOCHART_FRETS_V2") == "0" or not net.available(MODEL):
        return False
    try:
        dim = net._session(str(net.model_path(MODEL))).get_inputs()[0].shape[-1]
    except Exception:  # noqa: BLE001 - a damaged file: v1 still works
        log.warning("%s cannot be loaded; using the v1 fret network", MODEL, exc_info=True)
        return False
    if dim != DIM:
        log.warning("%s takes %s features, this version makes %d; using v1", MODEL, dim, DIM)
        return False
    return True


def probabilities(base: np.ndarray, ticks: np.ndarray, times: np.ndarray, chord: np.ndarray,
                  audio: np.ndarray) -> np.ndarray:
    """(notes, previous states, FRETS + SHAPES), as pitched.fret_probabilities gives it."""
    x = features(base, ticks, times, chord, semi_of(audio))
    sess = net._session(str(net.model_path(MODEL)))
    return np.concatenate([sess.run(["prob"], {"x": np.ascontiguousarray(x[a:b][None])})[0][0]
                           for a, b in phrases(np.asarray(ticks))])
