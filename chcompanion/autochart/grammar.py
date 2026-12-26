"""Playability rules, run last on every generated or reduced part.

The limits come from counting all official Harmonix/Neversoft charts:

* one note per tick;
* an open note is never chorded with frets;
* guitar/bass: at most 3 frets on Expert and Hard, 2 on Medium and Easy; widest chord (frets apart)
  4 on Expert, 3 on Hard and Medium, 2 on Easy;
* drums: at most two hand pads plus kick; cymbal flags only on yellow/blue/green lanes that are hit;
  2x kick only on Expert; Easy never has kick together with a hand;
* notes are at least ``MIN_GAP`` beats apart (the official 0.1st percentile);
* no crowding: at most ``CROWD_LIMIT`` notes start within any ``CROWD_WINDOW`` beats (the official
  Harmonix 99th percentile, for every style); the metrically weakest note goes;
* no sustain reaches the next note, whatever its lane, so none overlaps or touches a note or holds one
  inside it (a chord has one length: its lanes end together);
* where sustains are Harmonix's, a sustain ends at least ``RELEASE_GAP`` beats before the next note;
* where sustains are Neversoft's (neversoft, hybrid), only a tiny gap is left (``release_gap``), and a
  sustain ending within ``FILL_WITHIN`` beats of the next note is held right up to that gap, as the
  official charts do. Their ``sustain_min`` is judged on the length before the gap is taken off, so
  notes an 8th apart keep their sustain;
* a sustain is at least 1/8 beat long, else it becomes a plain note. Drums have none;
* star power phrases contain a note.
"""
from __future__ import annotations

import bisect
from collections import Counter

from .chartio import KICK, OPEN, Note
from .conventions import convention, style_for

# beats: (easy, medium, hard, expert)
MIN_GAP = {
    "harmonix": {"guitar": (.25, .25, .167, .083), "bass": (.5, .25, .167, .125), "drums": (.25, .25, .167, .083)},
    "neversoft": {"guitar": (.25, .22, .125, .083), "bass": (.25, .25, .167, .125), "drums": (.25, .167, .125, .083)},
}
ORDER = ("easy", "medium", "hard", "expert")
MAX_CHORD = (2, 2, 3, 3)
MAX_SPAN = (2, 3, 3, 4)
# beats between a Harmonix sustain's end and the next note (the official 5th percentile)
RELEASE_GAP = 0.125
# beats: a Neversoft sustain ending this close to the next note was meant to run up to it
FILL_WITHIN = 0.25
CROWD_WINDOW = 2          # beats
# most notes starting within CROWD_WINDOW: official Harmonix 99th percentile, (easy, medium, hard, expert)
CROWD_LIMIT = {"guitar": (3, 4, 8, 12), "bass": (3, 4, 7, 8), "drums": (4, 5, 8, 14)}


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


def _strength(tick: int, resolution: int) -> int:
    """Metric weight of a position: on the beat (3), on the 8th (2), on the 16th (1), elsewhere (0)."""
    for weight, part in ((3, 1), (2, 2), (1, 4)):
        step = resolution / part
        if abs(tick - round(tick / step) * step) <= 1:
            return weight
    return 0


def _thin(notes: list, instrument: str, d: int, resolution: int, found: Counter) -> list:
    """No more than CROWD_LIMIT notes within any window of CROWD_WINDOW beats."""
    limit = CROWD_LIMIT[instrument][d]
    span = CROWD_WINDOW * resolution - resolution // 48      # a note exactly a window later is outside
    out: list = []
    for n in notes:
        out.append(n)
        first = bisect.bisect_right(out, n.tick - span, key=lambda m: m.tick)
        if len(out) - first > limit:         # the weakest position goes, the latest of equals
            del out[min(range(first, len(out)), key=lambda i: (_strength(out[i].tick, resolution), -i))]
            found["crowded"] += 1
    return out


def _count_inside(notes: list, found: Counter):
    """Notes that start while a sustain on one of their lanes is still held."""
    ticks = [n.tick for n in notes]
    for i, n in enumerate(notes):
        for m in notes[i + 1:bisect.bisect_left(ticks, n.tick + n.length)]:
            if set(m.lanes) & set(n.lanes):
                found["note_in_sustain"] += 1


def release_gap(style: str, resolution: int) -> int:
    """Ticks left free between a sustain's end and the next note. Neversoft's own charts leave under
    1/32 beat: 3 ticks at 192."""
    if style_for("sustain", style) == "neversoft":
        return max(1, resolution // 64)
    return int(round(RELEASE_GAP * resolution))


def _run(notes: list, instrument: str, difficulty: str, style: str, resolution: int) -> tuple:
    found: Counter = Counter()
    d = ORDER.index(difficulty)
    # one tick of slack for rounding
    min_gap = MIN_GAP[style_for("notes", style)][instrument][d] * resolution - 1
    out: list = []
    for n in _merge(notes, found):
        n = _shape(n, instrument, d, found)
        if not n.lanes:
            continue
        if out and n.tick - out[-1].tick < min_gap:
            found["too_close"] += 1
            continue
        out.append(n)
    out = _thin(out, instrument, d, resolution, found)
    gap = release_gap(style, resolution)
    shortest = resolution // 8
    fill, wanted = 0, 0       # Neversoft only: how close counts as "up to the next note", the minimum length
    if instrument != "drums":
        if style_for("sustain", style) == "neversoft":
            fill = int(FILL_WITHIN * resolution)
            wanted = convention(style, instrument)["sustain_min"] * resolution
        _count_inside(sorted(_merge(notes, Counter()), key=lambda n: n.tick), found)
    for i, n in enumerate(out):
        length = n.length
        if instrument == "drums":
            if length:
                found["drum_sustain"] += 1
            length = 0
        elif length:
            room = out[i + 1].tick - n.tick if i + 1 < len(out) else None
            if room is not None:
                if length > room:
                    found["sustain_overlap"] += 1
                elif length > room - gap:
                    found["release_gap"] += 1
                length = min(length, room)
                if fill and room - length <= fill:
                    length = room
            # the style's minimum looks at the length before the gap comes off
            keep = length >= wanted
            if room is not None:
                length = min(length, room - gap)
            if not keep or length < shortest:
                if length > 0:
                    found["short_sustain"] += 1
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
