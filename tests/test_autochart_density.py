"""Density metrics, HOPO/tap flags and grammar rules on small made-up parts."""
import numpy as np

from chcompanion.autochart import chartio, density, grammar, hopo
from chcompanion.autochart.chartio import OPEN, Chart, Note

RES = 192
BAR = 4 * RES


def chart(**kw):
    return Chart(RES, tempos=[(0, 120.0)], timesigs=[(0, 4, 4)], **kw)


def every(step, start, end, lanes=(0,)):
    return [Note(t, 0, lanes) for t in range(start, end, step)]


def test_steady_part_has_no_variation():
    m = density.metrics(every(RES, 0, 8 * BAR), chart())
    assert abs(m["nps"] - 2.0) < 0.1
    assert m["cov"] == 0 and m["vps"] == 0


def test_alternating_density():
    notes = []
    for i in range(4):       # windows of two bars at 4 s: 8 notes, then 16
        notes += every(RES if i % 2 == 0 else RES // 2, 2 * i * BAR, 2 * (i + 1) * BAR)
    nps, dur, _ = density.curve(notes, chart())
    assert list(nps) == [2, 4, 2, 4] and list(dur) == [4] * 4
    m = density.metrics(notes, chart())
    assert abs(m["cov"] - 1 / 3) < 1e-9
    assert abs(m["vps"] - 6 / 16) < 1e-9
    assert m["peak_nps"] == 4


def test_section_contrast():
    c = chart(sections=[(0, "Verse 1"), (2 * BAR, "Chorus 1"), (4 * BAR, "Verse 2")])
    notes = every(RES, 0, 2 * BAR) + every(RES // 2, 2 * BAR, 4 * BAR) + every(RES, 4 * BAR, 6 * BAR)
    s = density.sections(notes, c)
    assert s["contrast"] > 0 and 1.8 < s["chorus_verse"] < 2.2


def test_compare_with_itself():
    notes = every(RES, 0, 4 * BAR) + every(RES // 2, 4 * BAR, 6 * BAR)
    r = density.compare(notes, chart(), notes, chart())
    assert abs(r["nps_ratio"] - 1) < 1e-9 and r["cov_abs"] < 1e-9 and r["nps_corr"] > 0.99


def test_sustain_limit_keeps_the_longest():
    expert = [Note(i * RES, RES // 2 if i % 4 == 0 else 0, (0,)) for i in range(40)]
    easy = [Note(i * BAR, RES + i, (0,)) for i in range(20)]
    out = density.limit_sustains(easy, expert, "bass", "easy", "harmonix")
    held = [n.tick for n in out if n.length]
    assert len(held) == round(20 * 0.25 * 0.0284 / 0.1153)
    assert held == [n.tick for n in easy[-len(held):]]


def test_grammar_rules():
    notes = [Note(0, 2 * RES, (0,)), Note(RES, 0, (OPEN, 1)), Note(2 * RES, 0, (0, 1, 2, 3)),
             Note(3 * RES, 0, (0, 4)), Note(3 * RES + 4, 0, (1,))]
    found = grammar.violations(notes, "guitar", "hard", "harmonix", RES)
    assert found["sustain_overlap"] == 1 and found["open_chord"] == 1 and found["too_close"] == 1
    assert found["chord_size"] == 1 and found["chord_span"] == 1
    out = grammar.clean(notes, "guitar", "hard", "harmonix", RES)
    assert out[0].length == RES - RES // 8 and out[1].lanes == (1,)
    assert not grammar.violations(out, "guitar", "hard", "harmonix", RES)


def test_grammar_drums():
    notes = [Note(0, 0, (0, 1), {"cym3", "double"}), Note(BAR, 0, (1, 2, 3))]
    out = grammar.clean(notes, "drums", "easy", "harmonix", RES)
    assert out[0].lanes == (1,) and not out[0].flags
    assert out[1].lanes == (1, 2)
    assert not grammar.violations(out, "drums", "easy", "harmonix", RES)


def test_empty_star_power_dropped():
    assert grammar.clean_star_power([(0, RES), (BAR, RES)], [Note(0, 0, (0,))]) == [(0, RES)]


def test_hopo_flags_and_round_trip():
    s = RES // 4
    notes = [Note(0, 0, (0,)), Note(s, 0, (1,)), Note(RES * 2, 0, (2,)), Note(RES * 2 + s, 0, (2,))]
    out = hopo.decide(notes, RES, np.array([0.9, 0.1, 0.9, 0.9]), np.zeros(4, bool))
    # first note and repeated note never become HOPOs
    assert hopo.states(out, hopo.threshold(RES)) == [False, False, True, False]
    assert out[1].flags == {"strum"} and out[2].flags == {"hopo"} and not out[3].flags
    c = chart()
    c.parts[("guitar", "expert")] = out
    back = chartio.read_dot_chart(chartio.chart_text(c)).parts[("guitar", "expert")]
    assert hopo.states(back, hopo.threshold(RES)) == [False, False, True, False]


def test_tap_needs_a_passage():
    notes = [Note(i * RES // 4, 0, (i % 3,)) for i in range(8)]
    tap = np.array([1, 1, 0, 1, 1, 1, 1, 0], bool)
    out = hopo.decide(notes, RES, np.zeros(8), tap)
    assert [("tap" in n.flags) for n in out] == [False] * 3 + [True] * 4 + [False]


def test_hard_sustains_are_left_alone():
    expert = [Note(i * RES, 0, (0,)) for i in range(40)]
    hard = [Note(i * BAR, RES, (0,)) for i in range(20)]
    assert density.limit_sustains(hard, expert, "bass", "hard", "harmonix") == hard


def test_hopo_override_needs_the_margin():
    notes = [Note(0, 0, (0,)), Note(RES // 4, 0, (1,))]      # the second is a natural HOPO
    prob, no_tap = np.array([0.0, 0.4]), np.zeros(2, bool)
    assert hopo.decide(notes, RES, prob, no_tap, margin=0.65)[1].flags == frozenset()
    assert hopo.decide(notes, RES, prob, no_tap, margin=0.5)[1].flags == {"strum"}


def test_activity_gain():
    curve = np.zeros(3200)
    beats = np.arange(3200) / 50                             # 64 beats
    curve[10:1600:200] = 1.0                                 # sparse half
    curve[1610:3200:25] = 1.0                                # busy half
    assert np.all(density.activity_gain(curve, 0.5, beats, 0.0) == 1)
    gain = density.activity_gain(curve, 0.5, beats, 0.3)
    assert gain[2400] > 1 > gain[800]
    flat = density.activity_gain(curve, 0.5, beats, -0.3)
    assert flat[2400] < 1 < flat[800]
    assert gain.min() >= density.GAIN_LIMITS[0] and gain.max() <= density.GAIN_LIMITS[1]


def test_only_separated_stems_are_shaped(monkeypatch):
    from chcompanion.autochart import beats, drums, generate, pitched, separate
    seen = {}

    def transcribe(inst, audio, grid, style, params=None):
        seen[inst] = params
        return []

    silence = np.zeros((2, 44100 * 4), np.float32)
    monkeypatch.setattr(pitched, "transcribe", transcribe)
    monkeypatch.setattr(drums, "transcribe", lambda *a: [])
    monkeypatch.setattr(beats, "analyse", lambda mix: beats.BeatGrid(np.arange(8) * 0.5))
    monkeypatch.setattr(separate, "separate", lambda mix, *a, **k: {"bass": mix, "other": mix, "drums": mix})
    generate.generate(audio=silence, stems={"guitar": silence}, instruments=("guitar", "bass"))
    assert seen["guitar"] is None
    assert seen["bass"] == {"shape_beta": density.SEPARATED_BETA["bass"]}
