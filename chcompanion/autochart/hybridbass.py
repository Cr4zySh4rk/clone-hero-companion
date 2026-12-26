"""What the hybrid bass takes from Neversoft besides sustains: a bit more fret movement and a few opens.

Which notes there are, when, and how many stays Harmonix's. Official Neversoft bass changes fret about
as often as Harmonix bass or a little more, in smaller jumps, and plays 10-14% of Expert notes open; the
open notes are most of what makes it feel busier under the hand. So:

* fret decoding gets a bonus (``STEP_BONUS``) for moving a fret or two the way the pitch moves;
* ``place_opens`` turns some low, unhurried notes into open notes (a lane is replaced, nothing is added).
"""
from __future__ import annotations

import numpy as np

from .chartio import OPEN, Note
from .conventions import HYBRID_BASS_OPEN

STEP_BONUS = 2.5            # added log-probability of a one- or two-fret move with the pitch (tuned on dev)
# share of a part's notes that may become open: a third to a half of the official Neversoft share
OPEN_SHARE = {"expert": 0.06, "hard": 0.05, "medium": 0.01, "easy": 0.0}
OPEN_LOW_PERCENTILE = 30    # only notes this low in the song (or half a semitone above)
OPEN_CALM = 0.5             # beats to the notes around: never in a fast run, never a quick open-fret switch


def step_prior(midi: np.ndarray, bonus: float = STEP_BONUS) -> np.ndarray:
    """(notes, prev fret, fret) like ``pitched.motion_prior``: a bonus for moving one or two frets the
    way the pitch goes. Repeated pitches get none, so repeated notes stay put."""
    n = len(midi)
    step = np.arange(6)[None, :] - np.arange(6)[:, None]
    step[5, :] = step[:, 5] = 0
    out = np.zeros((n, 6, 6))
    for i in range(1, n):
        dp = midi[i] - midi[i - 1]
        if abs(dp) >= 0.5:
            out[i] = bonus * ((np.sign(step) == np.sign(dp)) & (np.abs(step) <= 2))
    return out


def place_opens(notes: list, midi: dict, difficulty: str, resolution: int,
                enabled: bool = HYBRID_BASS_OPEN) -> list:
    """``notes`` with some low notes replaced by open notes. ``midi``: tick -> pitch of the Expert note.

    Whole runs of one repeated fret are converted, lowest pitch first, and only when every note of the
    run is low and a single note, and it and its neighbours are at least ``OPEN_CALM`` beats apart."""
    share = OPEN_SHARE[difficulty] if enabled else 0.0
    allowed = int(share * len(notes))
    if not allowed or not midi:
        return list(notes)
    low = np.percentile(list(midi.values()), OPEN_LOW_PERCENTILE) + 0.5
    calm = OPEN_CALM * resolution - 1
    runs, i = [], 0
    while i < len(notes):
        j = i + 1
        while j < len(notes) and notes[j].lanes == notes[i].lanes:
            j += 1
        run = notes[i:j]
        around = notes[max(i - 1, 0):j + 1]
        if len(notes[i].lanes) == 1 and notes[i].lanes[0] != OPEN \
                and all(midi.get(n.tick, np.inf) <= low for n in run) \
                and all(b.tick - a.tick >= calm for a, b in zip(around, around[1:])):
            pitch = float(np.mean([midi[n.tick] for n in run]))
            held = sum(n.length for n in run) / len(run)
            runs.append((pitch, -held, i, j))
        i = j
    out = list(notes)
    for _pitch, _held, i, j in sorted(runs):
        if j - i > allowed:
            continue
        allowed -= j - i
        for k in range(i, j):
            n = out[k]
            out[k] = Note(n.tick, n.length, (OPEN,), n.flags - {"hopo", "tap"})
        if j < len(out):            # the note after an open is strummed too
            n = out[j]
            out[j] = Note(n.tick, n.length, n.lanes, n.flags - {"hopo", "tap"})
    return out
