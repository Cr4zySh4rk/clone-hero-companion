"""Playability rules, run last on every generated or reduced part.

The limits come from counting all official Harmonix/Neversoft charts: each is something officials
do in (nearly) no case, so an official part should pass almost untouched.

* one note per tick;
* an open note is never chorded with frets;
* guitar/bass: at most 3 frets on Expert and Hard, 2 on Medium and Easy; widest chord (frets apart)
  4 on Expert, 3 on Hard and Medium, 2 on Easy;
* drums: at most two hand pads plus kick; cymbal flags only on yellow/blue/green lanes that are hit;
  2x kick only on Expert; Easy never has kick together with a hand;
* notes are at least ``MIN_GAP`` beats apart (the official 0.1st percentile);
* a sustain ends before the next note (by 1/8 beat for Harmonix) and is at least 1/8 beat long;
  drums have none;
* star power phrases contain a note.
"""
from __future__ import annotations

import bisect
from collections import Counter

from .chartio import KICK, OPEN, Note

# beats: (easy, medium, hard, expert)
MIN_GAP = {
    "harmonix": {"guitar": (.25, .25, .167, .083), "bass": (.5, .25, .167, .125), "drums": (.25, .25, .167, .083)},
    "neversoft": {"guitar": (.25, .22, .125, .083), "bass": (.25, .25, .167, .125), "drums": (.25, .167, .125, .083)},
}
ORDER = ("easy", "medium", "hard", "expert")
MAX_CHORD = (2, 2, 3, 3)
MAX_SPAN = (2, 3, 3, 4)
SUSTAIN_GAP = {"harmonix": 0.125, "neversoft": 0.0}


def _merge(notes: list, found: Counter) -> list:
    by = {}
    for n in sorted(notes, key=lambda n: n.tick):
        o = by.get(n.tick)
        if o:
            found["duplicate_tick"] += 1
            n = Note(n.tick, max(n.length, o.length), n.lanes + o.lanes, n.flags | o.flags)
        by[n.tick] = n
    return list(by.values())


def _shape(n: Note, instrument: str, d: int, found: Counter) -> Note:
    lanes, flags = list(n.lanes), set(n.flags)
    if instrument == "drums":
        hands = [l for l in lanes if l != KICK]
        if len(hands) > 2:
            found["three_hands"] += 1
            hands = hands[:2]
        kick = KICK in lanes
        if d == 0 and kick and hands:
            found["easy_kick_with_hand"] += 1
            kick = False
        lanes = ([KICK] if kick else []) + hands
        bad = {f for f in flags if f.startswith("cym") and (int(f[3:]) not in lanes or int(f[3:]) < 2)}
        if "double" in flags and (d != 3 or not kick):
            bad.add("double")
        found["bad_flag"] += len(bad)
        return Note(n.tick, n.length, lanes, flags - bad)
    if OPEN in lanes and len(lanes) > 1:
        found["open_chord"] += 1
        lanes = [l for l in lanes if l != OPEN]
    if len(lanes) > 1 and lanes[-1] - lanes[0] > MAX_SPAN[d]:
        found["chord_span"] += 1
        lanes = [l for l in lanes if l - lanes[0] <= MAX_SPAN[d]]
    if len(lanes) > MAX_CHORD[d]:
        found["chord_size"] += 1
        lanes = lanes[:MAX_CHORD[d]]
    return Note(n.tick, n.length, lanes, flags)


def _run(notes: list, instrument: str, difficulty: str, style: str, resolution: int) -> tuple:
    found: Counter = Counter()
    d = ORDER.index(difficulty)
    # one tick of slack for rounding
    min_gap = MIN_GAP[style][instrument][d] * resolution - 1
    out: list = []
    for n in _merge(notes, found):
        n = _shape(n, instrument, d, found)
        if not n.lanes:
            continue
        if out and n.tick - out[-1].tick < min_gap:
            found["too_close"] += 1
            continue
        out.append(n)
    gap = int(round(SUSTAIN_GAP[style] * resolution))
    for i, n in enumerate(out):
        length = n.length
        if instrument == "drums":
            if length:
                found["drum_sustain"] += 1
            length = 0
        elif length:
            if i + 1 < len(out):
                room = out[i + 1].tick - n.tick
                if length > room:
                    found["sustain_overlap"] += 1
                length = min(length, room - gap)
            if length < resolution // 8:
                length = 0
        if length != n.length:
            out[i] = Note(n.tick, max(0, length), n.lanes, n.flags)
    return out, found


def clean(notes: list, instrument: str, difficulty: str, style: str = "harmonix", resolution: int = 192) -> list:
    """The part with every rule enforced."""
    return _run(notes, instrument, difficulty, style, resolution)[0]


def violations(notes: list, instrument: str, difficulty: str, style: str = "harmonix",
               resolution: int = 192) -> Counter:
    """Rule -> how often the part breaks it."""
    return +_run(notes, instrument, difficulty, style, resolution)[1]


def clean_star_power(phrases: list, notes: list) -> list:
    """[(tick, length)] without the phrases that contain no note."""
    ticks = sorted(n.tick for n in notes)
    return [(t, l) for t, l in phrases
            if bisect.bisect_left(ticks, t + max(l, 1)) > bisect.bisect_left(ticks, t)]
