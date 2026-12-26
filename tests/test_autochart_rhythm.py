"""The rhythm-guitar part (rhythm.py, its training and evaluation) and the older rhythm experiment, on synthetic
notes and signals."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import numpy as np
except ImportError:                                      # pragma: no cover
    np = None

if np is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "autochart"))
    import eval_rhythm
    import rhythm_analysis
    import train_rhythm
    import train_rhythm_weave
    from chcompanion.autochart import chartio, features as F, generate, grammar, pitched, rhythm
    from chcompanion.autochart.chartio import OPEN, Note

SR = 44100


def tone(midi, seconds=2.0):
    t = np.arange(int(seconds * SR)) / SR
    return (0.3 * np.sin(2 * np.pi * 440 * 2 ** ((midi - 69) / 12) * t)).astype(np.float32)


BAR = 768       # 4/4 at resolution 192


def riff_solo_riff():
    """Lead and bass over 12 bars: four where they play the same riff, four with a fast lead solo over a steady
    bass groove (with open notes, far down the neck), four with the lead high on the neck."""
    lead, bass = [], []
    for bar in range(12):
        s = bar * BAR
        if bar < 4:
            lead += [Note(s + i * 96, 0, (i % 3, i % 3 + 1) if i % 2 == 0 else (i % 3,)) for i in range(8)]
            bass += [Note(s + i * 96, 0, (i % 3,)) for i in range(8)]
        elif bar < 8:
            lead += [Note(s + i * 48, 0, (i * 2 % 5,)) for i in range(16)]
            bass += [Note(s + i * 96, 0, (OPEN,) if i % 4 == 0 else (i % 2,)) for i in range(8)]
        else:
            lead += [Note(s + i * 96, 60, (4,) if i % 2 else (3,)) for i in range(8)]
            bass += [Note(s, 0, (0,))]
    return chartio.Chart(192, [(0, 120.0)], [(0, 4, 4)]), lead, bass


def in_bar(notes, bar):
    return [n for n in notes if bar * BAR <= n.tick < (bar + 1) * BAR]


@unittest.skipIf(np is None, "numpy not installed")
class WeaveTests(unittest.TestCase):
    def woven(self):
        chart, lead, bass = riff_solo_riff()
        info = []
        out = rhythm.weave(lead, bass, chart, info=info)
        return chart, lead, bass, out, [state for _row, state in info]

    def test_solo_bars_take_the_bass_groove(self):
        _chart, _lead, bass, out, states = self.woven()
        self.assertEqual(states, ["lead"] * 4 + ["bass"] * 4 + ["lead"] * 4)
        self.assertEqual([n.tick for n in in_bar(out, 5)], [n.tick for n in in_bar(bass, 5)])
        self.assertTrue(any(len(n.lanes) == 2 for n in in_bar(out, 5)))        # power chords
        self.assertLess(sum(len(n.lanes) == 2 for n in in_bar(out, 5)), 5)     # but not all chords
        self.assertFalse(any(OPEN in n.lanes for n in out))

    def test_seams_do_not_overlap_and_the_hand_stays(self):
        _chart, _lead, _bass, out, states = self.woven()
        self.assertTrue(all(a.tick + a.length < b.tick for a, b in zip(out, out[1:])))
        seams = [k for k in range(1, len(states)) if states[k] != states[k - 1]]
        self.assertEqual(seams, [4, 8])
        for k in seams:
            self.assertLessEqual(abs(in_bar(out, k)[0].lanes[0] - in_bar(out, k - 1)[-1].lanes[0]), 2)

    def test_grammar_is_clean_and_a_held_note_ends_before_the_next(self):
        chart = chartio.Chart(192, [(0, 120.0)], [(0, 4, 4)])
        lead = [Note(0, 4 * BAR, (0, 1)), *(Note(2 * BAR + i * 96, 200, (i % 5,)) for i in range(16))]
        for notes in (rhythm.weave(lead, [], chart), rhythm.weave(*riff_solo_riff()[1:], chart)):
            self.assertEqual(grammar.violations(notes, "guitar", "expert", "hybrid", 192), {})

    def test_density_is_capped(self):
        chart = chartio.Chart(192, [(0, 200.0)], [(0, 4, 4)])
        lead = [Note(i * 48, 0, (i * 2 % 5,)) for i in range(16 * 8)]        # 13 notes a second
        out = rhythm.weave(lead, [], chart)
        cap = rhythm.load_params()["render"]["nps_cap"]
        for bar in range(8):
            self.assertLessEqual(len(in_bar(out, bar)), cap * 1.2)           # a bar lasts 1.2 s
        ticks = [n.tick for n in out]
        self.assertLessEqual(max(b - a for a, b in zip(ticks, ticks[1:])), 192)

    def test_own_bars_strum_the_chords(self):
        chart = chartio.Chart(192, [(0, 120.0)], [(0, 4, 4)])
        lead = [Note(bar * BAR + i * 384, 0, (1, 2)) for bar in range(4) for i in range(2)]
        bass = [Note(bar * BAR + i * 192, 0, (1,)) for bar in range(4) for i in range(4)]
        rows = rhythm.song_bars(lead, bass, chart)
        notes = rhythm._own_bar(rows[0], lead, bass, 192, rhythm.load_params())
        self.assertGreaterEqual(len(notes), 2)
        self.assertTrue(all(n.lanes == (1, 2) for n in notes))

    def test_lower_difficulties(self):
        chart, lead, bass = riff_solo_riff()
        levels = rhythm.build(lead, bass, chart)
        self.assertEqual(sorted(levels), sorted(chartio.DIFFICULTIES))
        self.assertLess(len(levels["easy"]), len(levels["expert"]))
        for diff, notes in levels.items():
            self.assertFalse(any(OPEN in n.lanes for n in notes))
            self.assertEqual(grammar.violations(notes, "guitar", diff, "hybrid", 192), {}, diff)

    def test_phrases_are_found_without_sections(self):
        _chart, lead, bass = riff_solo_riff()
        rows = rhythm.song_bars(lead, bass, _chart)
        self.assertEqual([r["bar"] for r in rows if r["section_start"]], [0, 4, 8])


@unittest.skipIf(np is None, "numpy not installed")
class GenerateRhythmTests(unittest.TestCase):
    def test_generate_weaves_lead_and_bass(self):
        _chart, lead, bass = riff_solo_riff()

        def transcribe(inst, audio, grid, style, params=None):
            return lead if inst == "guitar" else bass

        stems = {"guitar": np.stack([tone(52), tone(64)]), "bass": np.stack([tone(40), tone(40)])}
        with mock.patch.object(pitched, "transcribe", transcribe):
            chart = generate.generate(stems=stems, instruments=("guitar",), split_guitar=True,
                                      difficulties=("expert", "easy"))
        self.assertEqual(sorted(chart.rhythm), ["easy", "expert"])
        self.assertEqual(sorted(chart.parts), [("guitar", "easy"), ("guitar", "expert")])     # bass: only a source
        self.assertNotEqual(chart.rhythm["expert"], chart.parts[("guitar", "expert")])
        self.assertIn("[ExpertDoubleRhythm]", generate.chart_text(chart))


@unittest.skipIf(np is None, "numpy not installed")
class TrainAndEvalTests(unittest.TestCase):
    """The PC scripts, on one tiny synthetic song."""

    def test_round_trip(self):
        chart, lead, bass = riff_solo_riff()
        official = [*(n for n in lead if not 4 * BAR <= n.tick < 8 * BAR),
                    *(n for n in bass if 4 * BAR <= n.tick < 8 * BAR)]
        official.sort(key=lambda n: n.tick)
        rows, _matched = rhythm_analysis.analyse(chart, lead, bass, official)
        with tempfile.TemporaryDirectory() as tmp:
            bars, model = Path(tmp) / "bars.jsonl", Path(tmp) / "model.json"
            bars.write_text("".join(json.dumps({"song": "a", "split": split, "diff": "expert", **row}) + "\n"
                                    for split in ("train", "rhythm-test") for row in rows), encoding="utf-8")
            made = train_rhythm_weave.main(["--bars", str(bars), "--out", str(model)])
            self.assertGreater(made["validation"]["rhythm-test"]["selector"], 0.6)
            params = rhythm.load_params(str(model))
            self.assertEqual(grammar.violations(rhythm.weave(lead, bass, chart, params), "guitar", "expert",
                                                "hybrid", 192), {})
        c = eval_rhythm.Counter()
        eval_rhythm.compare(c, chart, lead, bass, official, rhythm.weave(lead, bass, chart), "chart")
        row = eval_rhythm.summary(c, [1.0])
        self.assertGreater(row["onset_F"], 0.9)
        self.assertGreater(row["class_compatible"], 0.9)


@unittest.skipIf(np is None, "numpy not installed")
class PanFeatureTests(unittest.TestCase):
    def test_centred_sound_has_no_side(self):
        x = tone(60)
        for audio in (x, np.stack([x, x])):
            out = train_rhythm.pan_features(audio)
            self.assertEqual(out.shape, (len(F.logmel(x)), 2 * F.N_MELS))
            self.assertLessEqual(float(out[:, :F.N_MELS].max()), 0.0)          # nothing off-centre
            self.assertEqual(float(np.abs(out[:, F.N_MELS:]).max()), 0.0)      # neither side

    def test_side_and_width_follow_the_panning(self):
        low, high = tone(48), tone(84)
        out = train_rhythm.pan_features(np.stack([low, high]))
        width, balance = out[100, :F.N_MELS], out[100, F.N_MELS:]
        bands = [int(np.argmax(F.logmel(x)[100])) for x in (low, high)]
        self.assertGreater(balance[bands[0]], 0.5)          # left
        self.assertLess(balance[bands[1]], -0.5)            # right
        self.assertGreater(width[bands[0]], 0.3)

    def test_silence_is_zero(self):
        self.assertEqual(float(np.abs(train_rhythm.pan_features(np.zeros((2, SR), np.float32))).max()), 0.0)


@unittest.skipIf(np is None, "numpy not installed")
class TrainingLabelTests(unittest.TestCase):
    def test_labels_from_rhythm_notes(self):
        chart = chartio.Chart(192, [(0, 120.0)])
        y, m = train_rhythm.labels(chart, [Note(192, 0, (0, 1)), Note(384, 192, (2,))], 0.0, 200)
        self.assertEqual([i for i in range(200) if y[i, 0] == 1], [50, 100])
        self.assertEqual((y[50, 1], y[100, 1]), (1.0, 0.0))              # chord, single
        self.assertTrue(y[100:151, 2].all() and not y[40:90, 2].any())   # held
        self.assertEqual(m[75, 1], 0.0)                                  # chords are only scored at onsets


if __name__ == "__main__":
    unittest.main()
