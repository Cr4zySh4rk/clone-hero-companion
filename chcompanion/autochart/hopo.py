"""Forced HOPO / forced strum / tap notes for guitar and bass, learned from official charts.

Clone Hero makes a note a HOPO by itself ("natural") when it is a single note, at most about a
1/12 gap after the previous one and not a fret of that note. Officials override that often, above
all on the lower difficulties. Two small tree models (``models/hopo.json``, trained by
``scripts/autochart/train_hopo.py``; only numpy is needed here) predict from the note context alone
(spacing, fret motion, chords, position, tempo) whether a note should be a HOPO and, for Neversoft,
whether it belongs to a tap passage. Without the model file, parts are returned unchanged.

``apply`` writes a "hopo" / "strum" flag only where the model is confident enough (``FLIP_MARGIN``)
that the natural state is wrong. Tap prediction was too imprecise (precision at most 0.5), so the
shipped model has no tap part.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import numpy as np

from .chartio import DIFFICULTIES, OPEN, Chart, Note, natural_hopos
from .conventions import style_for
from .reduce import Trees

MODEL_PATH = Path(__file__).parent / "models" / "hopo.json"
STYLES = ("harmonix", "neversoft")
# how far the model must be from the natural state before it overrides it (chosen on dev: it helps on
# Harmonix; on Neversoft any override agreed less with the official charts than the natural rule)
FLIP_MARGIN = {"harmonix": 0.65, "neversoft": 1.01}
TAP_RUN = 4          # taps are only written as passages of at least this many notes


def threshold(resolution: int) -> int:
    """Clone Hero's default natural HOPO gap, as used by the charts this package writes."""
    return 65 * resolution // 192


def states(notes: list, thresh: int) -> list:
    """Whether each note ends up a HOPO (forced flags over the natural rule)."""
    return [True if "hopo" in n.flags else False if "strum" in n.flags else nat
            for n, nat in zip(notes, natural_hopos(notes, thresh))]


def features(notes: list, instrument: str, difficulty: str, style: str, chart: Chart) -> np.ndarray:
    """(notes, D) context features of one tick-sorted part."""
    style = style_for("notes", style)
    n = len(notes)
    res = chart.resolution
    tm = chart.tempo_map()
    beats = np.array([x.tick / res for x in notes], float)
    secs = np.array([tm.seconds(x.tick) for x in notes], float)
    low = np.array([-1 if min(x.lanes) == OPEN else min(x.lanes) for x in notes])
    high = np.array([-1 if max(x.lanes) == OPEN else max(x.lanes) for x in notes])
    size = np.array([len(x.lanes) for x in notes])
    mask = np.array([sum(1 << (5 if l == OPEN else l) for l in x.lanes) for x in notes])
    length = np.array([x.length / res for x in notes])
    nat = np.array(natural_hopos(notes, threshold(res)), float)

    def shift(a, k, fill):
        out = np.full(n, fill, dtype=float)
        if k >= n or -k >= n:
            return out
        if k >= 0:
            out[k:] = a[:n - k]
        else:
            out[:k] = a[-k:]
        return out

    gaps = np.minimum(np.diff(beats, prepend=beats[:1] - 8), 8)
    gaps_s = np.minimum(np.diff(secs, prepend=secs[:1] - 8), 8)
    cols = [np.full(n, DIFFICULTIES.index(difficulty)), np.full(n, STYLES.index(style)),
            np.full(n, instrument == "bass"), nat, size, mask, low, high, length,
            (beats % 1.0), (beats % 4.0), gaps_s]
    for k in (-3, -2, -1, 0, 1, 2, 3):
        cols.append(shift(gaps, k, 8))
    for k in (-2, -1, 1, 2, 3):
        other = shift(mask, k, -1)
        cols += [other, shift(low, k, -2) - low, shift(size, k, 0), (other == mask).astype(float)]
        if abs(k) == 1:
            cols += [shift(length, k, 0), shift(nat, k, 0),
                     np.array([float(o >= 0 and (int(o) & int(m)) != 0) for o, m in zip(other, mask)])]
    # how long the run of closely spaced notes is, before and after
    close = gaps <= 0.35
    before, after = np.zeros(n), np.zeros(n)
    for i in range(1, n):
        before[i] = before[i - 1] + 1 if close[i] else 0
    for i in range(n - 2, -1, -1):
        after[i] = after[i + 1] + 1 if close[i + 1] else 0
    cols += [np.minimum(before, 32), np.minimum(after, 32)]
    for w in (2.0, 8.0):
        cols.append(np.searchsorted(secs, secs + w / 2) - np.searchsorted(secs, secs - w / 2))
    cols.append(np.full(n, n / max(secs[-1] - secs[0], 1.0) if n else 0.0))
    cols.append(np.full(n, float(np.mean(size > 1)) if n else 0.0))
    return np.column_stack(cols).astype(np.float32)


@lru_cache(maxsize=2)
def load_model(path: str = str(MODEL_PATH)) -> dict | None:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return {"hopo": Trees(data["hopo"]), "tap": Trees(data["tap"]) if data.get("tap") else None,
            "tap_threshold": data.get("tap_threshold", 2.0)}


def decide(notes: list, resolution: int, prob: np.ndarray, tap: np.ndarray, margin: float = 0.5) -> list:
    """Flags from per-note HOPO probabilities and tap choices."""
    tap = np.array(tap, bool) & np.array([len(n.lanes) == 1 and OPEN not in n.lanes for n in notes])
    i = 0
    while i < len(tap):          # drop passages that are too short
        j = i
        while j < len(tap) and tap[j]:
            j += 1
        if j - i < TAP_RUN:
            tap[i:j] = False
        i = j + 1
    nat = natural_hopos(notes, threshold(resolution))
    out = []
    for i, note in enumerate(notes):
        flags = set(note.flags) - {"hopo", "strum", "tap"}
        # a HOPO needs a note before it, and cannot repeat that note
        flip = abs(float(prob[i]) - float(nat[i])) > margin
        want = bool(nat[i] != flip) and i > 0 and note.lanes != notes[i - 1].lanes
        if tap[i]:
            flags.add("tap")
        elif want != nat[i]:
            flags.add("hopo" if want else "strum")
        out.append(Note(note.tick, note.length, note.lanes, flags))
    return out


def apply(notes: list, chart: Chart, instrument: str, difficulty: str, style: str = "harmonix",
          model_path: str | None = None) -> list:
    """The part with "hopo" / "strum" / "tap" flags set the way officials would."""
    style = style_for("notes", style)
    model = load_model(model_path or str(MODEL_PATH))
    if instrument not in ("guitar", "bass") or not notes or model is None:
        return list(notes)
    notes = [Note(n.tick, n.length, n.lanes, n.flags - {"hopo", "strum", "tap"}) for n in notes]
    x = features(notes, instrument, difficulty, style, chart)
    tap = np.zeros(len(notes), bool)
    if model["tap"] is not None and style == "neversoft":
        tap = model["tap"].proba(x) >= model["tap_threshold"]
    return decide(notes, chart.resolution, model["hopo"].proba(x), tap, FLIP_MARGIN.get(style, 0.5))
