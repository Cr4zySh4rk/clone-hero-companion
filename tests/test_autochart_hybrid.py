"""The hybrid style: Harmonix charting with Neversoft sustains, and the rules that keep it clean."""
from unittest import mock

import numpy as np
import unittest

from chcompanion.autochart import beats, conventions, generate, grammar, hybridbass, pitched, service
from chcompanion.autochart.chartio import OPEN, Chart, Note
from chcompanion.autochart.conventions import SUSTAIN_KEYS, convention, style_for

RES = 192
BEAT = RES
GAP = RES // 64            # Neversoft sustains (neversoft, hybrid)
ROCK_GAP = RES // 8       # Harmonix sustains



def cases(names, values):
    """Parameters for a check: run once per value (as a unittest subTest)."""
    def mark(fn):
        fn.cases = [(names, v) for v in values]
        return fn
    return mark

def check_resolver():
    assert style_for("notes", "hybrid") == "harmonix"
    assert style_for("sustain", "hybrid") == "neversoft"
    for style in ("harmonix", "neversoft"):
        assert style_for("notes", style) == style_for("sustain", style) == style
    with unittest.TestCase().assertRaises(ValueError):
        style_for("drums", "hybrid")
    assert generate.STYLES == service.STYLES == conventions.STYLES == ("harmonix", "neversoft", "hybrid")


@cases("instrument", ("guitar", "bass", "drums"))
def check_hybrid_conventions_are_harmonix_but_for_sustains(instrument):
    hybrid, rock, hero = (convention(s, instrument) for s in ("hybrid", "harmonix", "neversoft"))
    assert set(hybrid) == set(rock)
    for key, value in hybrid.items():
        assert value == (hero if key in SUSTAIN_KEYS else rock)[key], key


# ---------------------------------------------------------------- grammar

def clean(notes, style="hybrid", instrument="guitar", difficulty="expert"):
    out = grammar.clean(notes, instrument, difficulty, style, RES)
    assert not grammar.violations(out, instrument, difficulty, style, RES)
    return out


def check_a_sustain_ends_before_the_next_note_on_any_lane():
    notes = [Note(0, 3 * BEAT, (0,)), Note(2 * BEAT, 0, (3,))]
    found = grammar.violations(notes, "guitar", "expert", "hybrid", RES)
    assert found["sustain_overlap"] == 1
    assert clean(notes)[0].length == 2 * BEAT - GAP


def check_release_gap_is_never_zero():
    notes = [Note(0, BEAT, (0,)), Note(BEAT, 0, (1,))]                  # touching
    for style, gap in (("harmonix", ROCK_GAP), ("neversoft", GAP), ("hybrid", GAP)):
        assert grammar.release_gap(style, RES) == gap
        assert grammar.violations(notes, "guitar", "expert", style, RES)["release_gap"] == 1
        assert clean(notes, style)[0].length == BEAT - gap
    assert GAP == 3 and grammar.release_gap("hybrid", 32) == 1


@cases("style", ("neversoft", "hybrid"))
def check_neversoft_sustains_run_up_to_the_next_note(style):
    for length in (2 * BEAT - BEAT // 4, 2 * BEAT - GAP - 1, 2 * BEAT - GAP, 2 * BEAT, 3 * BEAT):
        out = clean([Note(0, length, (0,)), Note(2 * BEAT, 0, (1,))], style)
        assert out[0].length == 2 * BEAT - GAP, length                  # neither touching nor overlapping
        assert clean(out, style) == out
    early = 2 * BEAT - BEAT // 4 - 1                                    # ends earlier: left as it is
    assert clean([Note(0, early, (0,)), Note(2 * BEAT, 0, (1,))], style)[0].length == early
    assert clean([Note(0, BEAT, (0,))], style)[0].length == BEAT        # no next note


@cases("style", ("neversoft", "hybrid"))
def check_sustains_an_8th_apart_are_kept(style):
    notes = [Note(i * BEAT // 2, BEAT // 2, (i % 3,)) for i in range(8)]
    out = clean(notes, style)
    assert [n.length for n in out[:-1]] == [BEAT // 2 - GAP] * 7
    assert clean(out, style) == out                                     # cleaning again keeps them
    fast = clean([Note(0, BEAT // 4, (0,)), Note(BEAT // 4, 0, (1,))], style)
    assert fast[0].length == 0                                          # a 16th is under sustain_min


def check_harmonix_sustains_are_as_before():
    notes = [Note(0, 2 * BEAT - BEAT // 4, (0,)), Note(2 * BEAT, BEAT, (1,)), Note(3 * BEAT, BEAT // 2, (2,)),
             Note(3 * BEAT + BEAT // 2, 0, (3,))]
    out = clean(notes, "harmonix")                                      # no filling, 1/8 beat gap
    assert [n.length for n in out] == [2 * BEAT - BEAT // 4, BEAT - ROCK_GAP, BEAT // 2 - ROCK_GAP, 0]


def check_no_note_inside_a_sustain_on_its_lane():
    notes = [Note(0, 4 * BEAT, (1, 2)), Note(BEAT, 0, (3,)), Note(2 * BEAT, 0, (2,))]
    assert grammar.violations(notes, "guitar", "expert", "hybrid", RES)["note_in_sustain"] == 1
    out = clean(notes)
    assert out[0].lanes == (1, 2) and out[0].length == BEAT - GAP        # both lanes end together
    assert len(out) == 3


def check_too_short_becomes_a_plain_note():
    notes = [Note(0, BEAT // 6, (0,)), Note(BEAT // 6, 0, (1,))]
    assert BEAT // 6 - GAP > BEAT // 8 > BEAT // 6 - ROCK_GAP          # Harmonix: under 1/8 beat once trimmed
    for style in conventions.STYLES:
        assert clean(notes, style)[0].length == 0


@cases("instrument,difficulty", [("guitar", "expert"), ("bass", "medium"), ("drums", "easy")])
def check_crowding_is_thinned(instrument, difficulty):
    step = BEAT // 4 if instrument == "guitar" else BEAT // 2
    notes = [Note(t, 0, (1,)) for t in range(0, 8 * BEAT, step)]
    d = grammar.ORDER.index(difficulty)
    limit = grammar.CROWD_LIMIT[instrument][d]
    out = grammar.clean(notes, instrument, difficulty, "hybrid", RES)
    ticks = np.array([n.tick for n in out])
    counts = [((ticks >= t) & (ticks < t + 2 * BEAT)).sum() for t in ticks]
    assert max(counts) <= limit
    assert {n.tick for n in out} <= {n.tick for n in notes}
    assert set(range(0, 8 * BEAT, BEAT)) <= {n.tick for n in out}       # the beats are what stays


# ---------------------------------------------------------------- the whole part

def played(seed=1, count=120):
    """A part with its two lengths, as pitched.split_events gives it."""
    rng = np.random.default_rng(seed)
    ticks = np.cumsum(rng.choice([BEAT // 2, BEAT, 2 * BEAT], count))
    frets = rng.integers(0, 5, count)
    notes = [Note(int(t), 0, (int(f),)) for t, f in zip(ticks, frets)]
    notes[::5] = [Note(n.tick, 0, (1, 2)) for n in notes[::5]]
    room = np.diff(ticks, append=ticks[-1] + 4 * BEAT)
    long = [Note(n.tick, int(r), n.lanes) for n, r in zip(notes, room)]
    return notes, long


@cases("instrument", ("guitar", "bass"))
def check_hybrid_places_notes_as_harmonix_does(instrument):
    notes, long = played()
    chart = Chart(RES, [(0, 120.0)], [(0, 4, 4)])
    _n, rock = generate.build_levels(instrument, notes, notes, chart, "harmonix")
    _n, both = generate.build_levels(instrument, notes, long, chart, "hybrid")
    assert set(both) == set(rock) == {"easy", "medium", "hard", "expert"}
    for diff in rock:
        assert [(n.tick, n.lanes, n.flags) for n in both[diff]] == [(n.tick, n.lanes, n.flags) for n in rock[diff]]
        assert not grammar.violations(both[diff], instrument, diff, "hybrid", RES), diff
    assert sum(n.length > 0 for n in both["expert"]) > sum(n.length > 0 for n in rock["expert"])
    for a, b in zip(both["expert"], both["expert"][1:]):
        assert not a.length or b.tick - (a.tick + a.length) >= GAP


def check_hybrid_bass_extras_change_frets_only():
    notes, long = played(2)
    moved = [Note(n.tick, n.length, tuple((l + 1) % 5 for l in n.lanes)) for n in notes]
    extra = {"frets": moved, "midi": [30.0 + (i % 40) for i in range(len(notes))]}
    chart = Chart(RES, [(0, 120.0)], [(0, 4, 4)])
    _n, plain = generate.build_levels("bass", notes, long, chart, "hybrid")
    _n, out = generate.build_levels("bass", notes, long, chart, "hybrid", extra=extra)
    for diff in plain:
        assert [n.tick for n in out[diff]] == [n.tick for n in plain[diff]]
        assert not grammar.violations(out[diff], "bass", diff, "hybrid", RES)
    assert any(n.lanes == (OPEN,) for n in out["expert"])
    assert not any(n.lanes == (OPEN,) for n in out["easy"])


def check_opens_are_few_low_and_calm():
    notes = [Note(i * BEAT, 0, (i // 2 % 3,)) for i in range(100)]
    midi = {n.tick: 28.0 if i % 10 in (0, 1) else 45.0 for i, n in enumerate(notes)}
    out = hybridbass.place_opens(notes, midi, "expert", RES)
    opens = [n for n in out if n.lanes == (OPEN,)]
    assert 0 < len(opens) <= hybridbass.OPEN_SHARE["expert"] * len(notes)
    assert [n.tick for n in out] == [n.tick for n in notes]
    assert all(midi[n.tick] == 28.0 for n in opens)
    assert hybridbass.place_opens(notes, midi, "easy", RES) == notes
    assert hybridbass.place_opens(notes, midi, "expert", RES, enabled=False) == notes
    # not in a fast passage, never from a chord
    fast = [Note(i * BEAT // 4, 0, (0,)) for i in range(100)]
    assert hybridbass.place_opens(fast, {n.tick: 28.0 for n in fast}, "expert", RES) == fast
    chords = [Note(i * BEAT, 0, (0, 1)) for i in range(100)]
    assert hybridbass.place_opens(chords, {n.tick: 28.0 for n in chords}, "expert", RES) == chords


def check_step_prior_rewards_small_moves_with_the_pitch():
    prior = hybridbass.step_prior(np.array([30.0, 32.0, 32.0]), 1.0)
    assert prior[1, 1, 2] == 1 and prior[1, 1, 0] == 0 and prior[1, 1, 3] == 1 and prior[1, 1, 4] == 0 and prior[1, 5, 0] == 0
    assert not prior[2].any()


def check_events_hold_by_the_neversoft_rules():
    prob = np.zeros((600, 4), np.float32)
    prob[50::100, 0] = 1.0
    prob[:, 2] = 0.5          # above Neversoft's sustain threshold, below Harmonix's
    grid = beats.BeatGrid(np.arange(16) * 0.5)
    ev = {s: pitched.events(prob, grid, "guitar", s) for s in conventions.STYLES}
    assert list(ev["hybrid"]["ticks"]) == list(ev["harmonix"]["ticks"])
    assert list(ev["hybrid"]["length"]) == list(ev["neversoft"]["length"])
    assert list(ev["hybrid"]["note_length"]) == list(ev["harmonix"]["length"])
    assert ev["hybrid"]["length"].sum() > 0 == ev["harmonix"]["length"].sum()


def check_service_passes_the_style_on():
    c = mock.Mock()
    body = {"source": "youtube", "videoId": "dQw4w9WgXcQ", "artist": "A", "title": "T", "instruments": ["guitar"],
            "difficulties": ["expert"]}
    assert service._options(c, body)[0]["style"] == "hybrid"
    for style in conventions.STYLES:
        assert service._options(c, {**body, "style": style})[0]["style"] == style
    assert service._options(c, {**body, "style": "nope"})[0]["style"] == "hybrid"


class HybridTests(unittest.TestCase):
    pass


def _add(name, fn):
    def run(self):
        params = getattr(fn, "cases", None)
        if not params:
            return fn()
        for names, value in params:
            keys = [k.strip() for k in names.split(",")]
            vals = value if len(keys) > 1 else (value,)
            with self.subTest(**dict(zip(keys, vals))):
                fn(*vals)
    setattr(HybridTests, "test_" + name[len("check_"):], run)


for _name, _fn in list(globals().items()):
    if _name.startswith("check_") and callable(_fn):
        _add(_name, _fn)
