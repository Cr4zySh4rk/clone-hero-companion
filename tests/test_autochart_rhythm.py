"""The rhythm-guitar part and its training code, on synthetic signals."""
import sys
import unittest
from pathlib import Path
from unittest import mock

try:
    import numpy as np
except ImportError:                                      # pragma: no cover
    np = None

if np is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "autochart"))
    import train_rhythm
    from chcompanion.autochart import chartio, features as F, generate, pitched
    from chcompanion.autochart.chartio import Note

SR = 44100


def tone(midi, seconds=2.0):
    t = np.arange(int(seconds * SR)) / SR
    return (0.3 * np.sin(2 * np.pi * 440 * 2 ** ((midi - 69) / 12) * t)).astype(np.float32)


@unittest.skipIf(np is None, "numpy not installed")
class SplitGuitarTests(unittest.TestCase):
    def test_both_parts_are_the_transcription(self):
        def transcribe(inst, audio, grid, style, params=None):
            return [Note(0, 0, (0,)), Note(192, 0, (1, 2))]

        stems = {"guitar": np.stack([tone(52), tone(64)])}
        with mock.patch.object(pitched, "transcribe", transcribe):
            chart = generate.generate(stems=stems, instruments=("guitar",), difficulties=("expert",),
                                      split_guitar=True)
        self.assertEqual(chart.rhythm["expert"], chart.parts[("guitar", "expert")])
        self.assertIn("[ExpertDoubleRhythm]", generate.chart_text(chart))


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
