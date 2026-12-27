"""Bass and lead guitar: note events from a stem, then an official-style fret assignment.

1. A small network (``models/<instrument>.onnx``) marks, per 10 ms frame, chart-worthy note onsets,
   whether they are chords / open notes, and where notes are held.
2. Onsets are snapped to the beat grid; sustains follow the learned length and gap conventions.
3. The pitch of every note is measured by harmonic salience (numpy).
4. A network learned from official charts maps the pitch *contour* to frets (``fret_<instrument>.onnx``):
   frets are relative, so it sees each pitch against its neighbourhood and the previous fret.

Lead guitar uses the sequence model of fretv2.py instead when the models folder has it, and then the hand
position step of hand.py on top of it.
Without the model files, spectral flux and a rank-based fret rule are used.
"""
from __future__ import annotations

import numpy as np

from . import features as F
from . import fretv2
from . import hand
from . import net
from .beats import TICKS_PER_BEAT, BeatGrid, onset_envelope
from . import hybridbass
from .chartio import OPEN, Note
from .conventions import convention, style_for
from .density import activity_gain
from .grid import beat_position, fine_time, pick_peaks, snap

PITCH_RANGE = {"bass": (28, 62), "guitar": (40, 88)}
PITCH_FFT = {"bass": 8192, "guitar": 8192}
HARMONICS = {"bass": (8, 0.84), "guitar": (12, 0.9)}       # count, decay
FRETS = 6                    # green..orange, open
SHAPES = 4                   # chord = root and root+1 / +2 / +3, or three notes


# ---------------------------------------------------------------- pitch

def pitches(audio: np.ndarray, times: np.ndarray, instrument: str) -> dict:
    """Per note: midi pitch (float), confidence, brightness and level, from the audio after its onset."""
    x = F.mono(audio)
    lo, hi = PITCH_RANGE[instrument]
    n_fft = PITCH_FFT[instrument]
    cand = np.arange(lo, hi + 0.01, 0.25)
    f0 = F.midi_hz(cand)
    count, decay = HARMONICS[instrument]
    harmonics = np.arange(1, count + 1)
    weight = decay ** (harmonics - 1)
    pos = f0[:, None] * harmonics[None, :] * n_fft / F.SR
    half = f0[:, None] * (harmonics[None, :] - 0.5) * n_fft / F.SR
    n = len(times)
    out = {k: np.zeros(n) for k in ("midi", "conf", "bright", "level")}
    freqs = np.arange(n_fft // 2 + 1)
    # half-semitone spectrum of each note: sliding one over the next shows how far the pitch moved
    steps = F.midi_hz(np.arange(lo, hi + 13, 0.5)) * n_fft / F.SR
    out["spec"] = np.zeros((n, len(steps)), np.float32)
    for k, t in enumerate(times):
        a = max(int((t + 0.012) * F.SR), 0)
        room = (times[k + 1] - t) if k + 1 < n else 1.0
        length = int(np.clip(room, 0.06, n_fft / F.SR) * F.SR)
        seg = x[a:a + length]
        if len(seg) < 64:
            out["midi"][k] = out["midi"][k - 1] if k else (lo + hi) / 2
            continue
        mag = np.abs(np.fft.rfft(seg * np.hanning(len(seg)), n_fft))
        amp = np.sqrt(mag)
        v = np.interp(steps, freqs, amp)
        v -= v.mean()
        out["spec"][k] = v / (np.linalg.norm(v) + 1e-9)
        amp -= np.median(amp[:2000 if n_fft > 4096 else 1000])
        amp = np.maximum(amp, 0)
        on = np.interp(pos, freqs, amp, right=0.0)
        off = np.interp(half, freqs, amp, right=0.0)
        sal = (on * weight).sum(axis=1) - 0.5 * (off * weight).sum(axis=1)
        best = int(np.argmax(sal))
        out["midi"][k] = cand[best]
        out["conf"][k] = sal[best] / (amp.sum() + 1e-9) * 30
        out["bright"][k] = np.log2(1 + (mag * freqs).sum() / (mag.sum() + 1e-9))
        out["level"][k] = np.log10(np.sqrt(np.mean(seg ** 2)) + 1e-5)
    return out


# ---------------------------------------------------------------- fret features

def spectral_shifts(spec: np.ndarray, offset: int, reach: int = 14) -> np.ndarray:
    """(notes, 2 * reach + 1): correlation of each note's spectrum with that of note ``i + offset``
    moved by -reach .. +reach half semitones."""
    n = len(spec)
    other = spec[np.clip(np.arange(n) + offset, 0, max(n - 1, 0))]
    out = np.zeros((n, 2 * reach + 1), np.float32)
    for k, s in enumerate(range(-reach, reach + 1)):
        a = spec[:, max(0, -s):spec.shape[1] - max(0, s)]
        b = other[:, max(0, s):spec.shape[1] - max(0, -s)]
        out[:, k] = (a * b).sum(axis=1)
    return out


def fret_features(pitch: dict, ticks: np.ndarray, chord: np.ndarray, sustain: np.ndarray,
                  neversoft: bool) -> np.ndarray:
    """(notes, D) context features of the pitch contour (the previous fret is appended separately)."""
    p = pitch["midi"].astype(float)
    n = len(p)
    beats = np.asarray(ticks, float) / TICKS_PER_BEAT
    cols = [p / 12 - 4, np.full(n, (p - np.median(p)).std() / 6 if n else 0),
            np.full(n, float(np.mean(p < 45))) if n else p]
    for w in (2, 4, 8, 16, 32, n):
        rel, rank, top, bottom, distinct = (np.zeros(n) for _ in range(5))
        for i in range(n):
            s = p[max(0, i - w):i + w + 1]
            rel[i] = p[i] - np.median(s)
            rank[i] = (np.sum(s < p[i] - 0.4) + 0.5 * np.sum(np.abs(s - p[i]) <= 0.4)) / len(s)
            top[i], bottom[i] = s.max() - p[i], p[i] - s.min()
            distinct[i] = len(np.unique(np.round(s)))
        cols += [np.clip(rel, -24, 24) / 6, rank, np.clip(top, 0, 24) / 6, np.clip(bottom, 0, 24) / 6,
                 np.minimum(distinct, 16) / 6]
    for off in (-4, -3, -2, -1, 1, 2, 3, 4):
        j = np.clip(np.arange(n) + off, 0, max(n - 1, 0))
        dp = np.clip(p[j] - p, -12, 12)
        cols += [dp / 5, np.where(np.abs(dp) < 0.5, 0.0, np.sign(dp)), (np.abs(dp) < 0.5).astype(float),
                 np.clip(np.abs(beats[j] - beats), 0, 8) / 2]
        if abs(off) == 1:
            cols.append(chord[j].astype(float))
    cols += [chord.astype(float), sustain.astype(float), beats % 1.0, np.full(n, float(neversoft)),
             np.full(n, float(np.mean(chord)) if n else 0.0), pitch["conf"], pitch["bright"] / 5,
             pitch["level"] / 2]
    shifts = [spectral_shifts(pitch["spec"], off) * 2 for off in (-2, -1, 1)]
    return np.hstack([np.stack(cols, axis=1)] + shifts).astype(np.float32)


def previous_onehot(prev: int) -> np.ndarray:
    """prev: -1 none, 0..4 fret, 5 open."""
    v = np.zeros(FRETS + 1, np.float32)
    v[prev + 1] = 1
    return v


def fret_probabilities(instrument: str, feats: np.ndarray) -> np.ndarray:
    """(notes, FRETS + 1 previous states, FRETS + SHAPES): fret and chord-shape distributions."""
    n = len(feats)
    prevs = np.eye(FRETS + 1, dtype=np.float32)
    x = np.concatenate([np.repeat(feats[:, None, :], FRETS + 1, 1),
                        np.broadcast_to(prevs, (n, FRETS + 1, FRETS + 1))], axis=2)
    prob = net.run_rows(f"fret_{instrument}", x.reshape(n * (FRETS + 1), -1))
    return prob.reshape(n, FRETS + 1, -1)


def decode_frets(prob: np.ndarray, allow_open: bool, motion_bonus: np.ndarray | None = None) -> np.ndarray:
    """Most probable fret sequence (Viterbi). prob: (notes, FRETS + 1, FRETS)."""
    n = len(prob)
    if not n:
        return np.zeros(0, int)
    logp = np.log(prob[:, :, :FRETS] + 1e-6)
    if not allow_open:
        logp[:, :, 5] = -30
    score = logp[0, 0].copy()
    back = np.zeros((n, FRETS), int)
    for i in range(1, n):
        total = score[:, None] + logp[i, 1:]
        if motion_bonus is not None:
            total = total + motion_bonus[i]
        back[i] = np.argmax(total, axis=0)
        score = total[back[i], np.arange(FRETS)]
    path = np.zeros(n, int)
    path[-1] = int(np.argmax(score))
    for i in range(n - 1, 0, -1):
        path[i - 1] = back[i, path[i]]
    return path


def motion_prior(midi: np.ndarray, weight: float) -> np.ndarray:
    """(notes, prev fret, fret) bonus for moving the way the pitch moves."""
    n = len(midi)
    out = np.zeros((n, FRETS, FRETS))
    move = np.sign(np.arange(FRETS)[None, :] - np.arange(FRETS)[:, None])
    move[5, :] = move[:, 5] = 0
    for i in range(1, n):
        dp = midi[i] - midi[i - 1]
        want = 0 if abs(dp) < 0.5 else np.sign(dp)
        out[i] = weight * (move == want)
    out[:, 5, :] = out[:, :, 5] = 0
    return out


def fallback_frets(midi: np.ndarray) -> np.ndarray:
    """Rank of each pitch among the distinct pitches around it, spread over the frets."""
    out = np.zeros(len(midi), int)
    for i, p in enumerate(midi):
        s = np.unique(np.round(midi[max(0, i - 8):i + 9]))
        k = int(np.searchsorted(s, np.round(p)))
        out[i] = k if len(s) <= 5 else int(round(k * 4 / (len(s) - 1)))
    return np.clip(out, 0, 4)


def chord_lanes(root: int, shape: int) -> tuple:
    if root == 5:
        root = 0
    if shape == 3:
        a = min(root, 2)
        return (a, a + 1, a + 2)
    gap = shape + 1
    a = min(root, 4 - gap)
    return (a, a + gap)


# ---------------------------------------------------------------- events

def onset_frames(instrument: str, audio: np.ndarray, beats: BeatGrid, mel=None, semi=None) -> np.ndarray:
    """(frames, 4): onset, chord, sustain and open probabilities."""
    x = F.mono(audio)
    level = F.loudness(x)
    mel = F.logmel(x, level) if mel is None else mel
    if net.available(instrument):
        semi = F.semitones(x, level) if semi is None else semi
        bf = F.beat_features(beats.beats, beats.downbeat, len(mel))
        return net.run(instrument, mel=mel, semi=semi, beat=bf)
    env = onset_envelope(x)
    loud = (mel.max(axis=1) > -1.5).astype(np.float32)
    n = min(len(env), len(loud))
    out = np.zeros((n, 4), np.float32)
    out[:, 0], out[:, 2] = env[:n] * loud[:n], loud[:n]
    return out


def events(prob: np.ndarray, grid: BeatGrid, instrument: str, style: str, params: dict | None = None) -> dict:
    """Ticks, sustain lengths and chord/open decisions from the frame probabilities."""
    c = {**convention(style, instrument), **(params or {})}
    curve = prob[:, 0]
    gain = activity_gain(curve, c["onset_threshold"], beat_position(np.arange(len(curve)) / F.FPS, grid.beats),
                         c["shape_beta"], beats_per_bar=grid.beats_per_bar)
    peaks = pick_peaks(curve * gain, c["onset_threshold"], c.get("spacing", 3))
    if not len(peaks):
        e = np.zeros(0)
        return {"ticks": e.astype(np.int64), "length": e.astype(np.int64), "chord": e.astype(bool),
                "open": e.astype(bool), "time": e, "note_length": e.astype(np.int64)}
    times = fine_time(curve, peaks)
    ticks = snap(times, curve[peaks], grid)
    order = np.lexsort((-curve[peaks], ticks))
    keep = [order[0]] if len(order) else []
    for i in order[1:]:
        if ticks[i] != ticks[keep[-1]]:
            keep.append(i)
    keep = np.array(keep)
    ticks, peaks, times = ticks[keep], peaks[keep], times[keep]

    def around(col, f):
        return float(prob[max(0, f - 1):f + 2, col].mean())

    chord = np.array([around(1, f) >= c["chord_threshold"] for f in peaks])
    opened = np.array([around(3, f) >= c["open_threshold"] for f in peaks])
    # sustains. "note_length" is what the style the notes follow would hold (the fret models take it as
    # input); it differs from "length" for hybrid only
    pos = beat_position(times, grid.beats)
    length = _sustains(prob, grid, peaks, ticks, pos, c)
    notes_style = style_for("notes", style)
    note_length = length if notes_style == style else _sustains(
        prob, grid, peaks, ticks, pos, {**convention(notes_style, instrument), **(params or {})})
    return {"ticks": ticks, "length": length, "note_length": note_length, "chord": chord, "open": opened,
            "time": times}


def _sustains(prob: np.ndarray, grid: BeatGrid, peaks: np.ndarray, ticks: np.ndarray, pos: np.ndarray,
              c: dict) -> np.ndarray:
    """Ticks each note is held (0: not a sustain) under the convention ``c``: how long it keeps sounding."""
    length = np.zeros(len(ticks), np.int64)
    gap = int(round(c["sustain_gap"] * TICKS_PER_BEAT))
    for k, f in enumerate(peaks):
        stop = peaks[k + 1] if k + 1 < len(peaks) else len(prob)
        j, miss = f + 2, 0
        while j < stop and miss < 4:
            miss = miss + 1 if prob[j, 2] < c["sustain_threshold"] else 0
            j += 1
        held = float(beat_position(np.array([(j - miss) / F.FPS]), grid.beats)[0] - pos[k])
        room = (ticks[k + 1] - ticks[k]) / TICKS_PER_BEAT if k + 1 < len(ticks) else 1e9
        if j >= stop:
            held = min(room, 1e9) if k + 1 < len(ticks) else held
        ln = int(round(min(held, room) * 4)) * TICKS_PER_BEAT // 4       # to a 16th
        ln = min(ln, int(room * TICKS_PER_BEAT) - gap)
        if ln >= c["sustain_min"] * TICKS_PER_BEAT:
            length[k] = ln
    return length


def notes_from_events(instrument: str, audio: np.ndarray, ev: dict, style: str = "harmonix",
                      pitch: dict | None = None, step_bonus: float = 0.0) -> list:
    """Give events their frets. ``pitch`` is ``pitches`` of the events if already measured; ``step_bonus``
    favours one-fret steps with the pitch (hybrid bass)."""
    ticks, chord = ev["ticks"], ev["chord"]
    if not len(ticks):
        return []
    pitch = pitches(audio, ev["time"], instrument) if pitch is None else pitch
    style = style_for("notes", style)
    never = style == "neversoft"
    c = convention(style, instrument)
    shapes = None
    v2 = instrument == "guitar" and fretv2.enabled()
    if v2 or net.available(f"fret_{instrument}"):
        base = fret_features(pitch, ticks, chord, ev["length"] > 0, never)
        prob = fretv2.probabilities(base, ticks, ev["time"], chord, audio) if v2 \
            else fret_probabilities(instrument, base)
        # the most probable sequence hugs the middle of the neck; charters use the ends more
        prob[:, :, :5] *= np.array(c["fret_bias"], np.float32)
        allow_open = bool(c["allow_open"])
        if allow_open:
            # Neversoft bass writes the lowest notes of the song (the open string) as open notes
            midi = pitch["midi"]
            low = (midi <= np.percentile(midi, c["open_percentile"]) + 0.5) & ~chord
            prob = prob.copy()
            prob[low, :, :FRETS] = 1e-6
            prob[low, :, 5] = 1.0
            prob[~low, :, 5] *= np.where(ev["open"][~low], 4.0, 0.3)[:, None]
        prior = motion_prior(pitch["midi"], c["motion_weight"])
        if step_bonus:
            prior = prior + hybridbass.step_prior(pitch["midi"], step_bonus)
        frets = decode_frets(prob, allow_open, prior)
        if v2 and hand.enabled():
            # pull the decoder to where the hand should sit in each two-bar window, and decode again
            prob = hand.reweigh(prob, frets, pitch["midi"], ticks, ev["time"], chord, audio, style)
            frets = decode_frets(prob, allow_open, prior)
        prevs = np.concatenate([[0], frets[:-1] + 1])
        shapes = prob[np.arange(len(frets)), prevs, FRETS:]
    else:
        frets = fallback_frets(pitch["midi"])
    out = []
    for i, (t, ln) in enumerate(zip(ticks, ev["length"])):
        f = int(frets[i])
        if chord[i]:
            shape = int(np.argmax(shapes[i] * np.array(c["shape_bias"]))) if shapes is not None else 0
            lanes = chord_lanes(f, shape)
        else:
            lanes = (OPEN if f == 5 else f,)
        out.append(Note(int(t), int(ln), lanes))
    return out


def split_events(instrument: str, audio: np.ndarray, ev: dict, style: str) -> tuple:
    """(notes held as the note style holds them, the same notes held as ``style``'s sustain style does,
    extra).

    The first two are equal unless the style takes notes and sustains from different official styles.
    ``extra`` is None except for hybrid bass: {"frets": the notes with its livelier frets, "midi": the
    pitch of each}."""
    pitch = pitches(audio, ev["time"], instrument) if len(ev["ticks"]) else None
    held = {**ev, "length": ev.get("note_length", ev["length"])}
    notes = notes_from_events(instrument, audio, held, style, pitch)
    sustained = [Note(n.tick, int(ln), n.lanes, n.flags) for n, ln in zip(notes, ev["length"])]
    extra = None
    if instrument == "bass" and style == "hybrid" and notes:
        extra = {"frets": notes_from_events(instrument, audio, held, style, pitch, hybridbass.STEP_BONUS),
                 "midi": [float(m) for m in pitch["midi"]]}
    return notes, sustained, extra


def transcribe(instrument: str, audio: np.ndarray, grid: BeatGrid, style: str = "harmonix",
               prob: np.ndarray | None = None, params: dict | None = None) -> list:
    """Expert notes of ``instrument`` ("bass" or "guitar") from its stem."""
    notes, sustained, extra = transcribe_split(instrument, audio, grid, style, prob, params)
    if extra:       # hybrid bass: its own frets, with the sustains
        return [Note(n.tick, s.length, n.lanes, n.flags) for n, s in zip(extra["frets"], sustained)]
    return sustained


def transcribe_split(instrument: str, audio: np.ndarray, grid: BeatGrid, style: str = "harmonix",
                     prob: np.ndarray | None = None, params: dict | None = None) -> tuple:
    """``split_events`` of the stem: (notes in the note style, notes with the style's sustains, extra)."""
    if instrument not in PITCH_RANGE:
        raise ValueError(f"not a five-fret instrument: {instrument!r}")
    prob = onset_frames(instrument, audio, grid) if prob is None else prob
    return split_events(instrument, audio, events(prob, grid, instrument, style, params), style)
