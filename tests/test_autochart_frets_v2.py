"""Lead guitar fret model v2: feature contract, export, fallback to v1, the contour metric and the A/B rules."""
import os
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

try:
    import numpy as np
except ImportError:                                      # pragma: no cover
    np = None
try:
    import onnx  # noqa: F401
    import onnxruntime  # noqa: F401
    import torch
except ImportError:                                      # pragma: no cover
    torch = None

ROOT = Path(__file__).resolve().parents[1]
if np is not None:
    for extra in (ROOT / "scripts" / "autochart", ROOT / "scripts" / "autochart" / "winkit"):
        sys.path.insert(0, str(extra))
    import ab_frets_v2 as AB
    import corpus as C
    import fret_diagnostics as FD
    import train_frets_v2 as T
    from chcompanion.autochart import features as F, fretv2 as V2, net, pitched as P
    from chcompanion.autochart.chartio import Note


def song(n=40, seed=0):
    """(base features, ticks, times, chord, audio) of a tiny made-up riff."""
    rng = np.random.default_rng(seed)
    times = 0.2 + 0.25 * np.arange(n)
    ticks = 96 * np.arange(n)
    chord = np.arange(n) % 7 == 0
    audio = (0.1 * rng.standard_normal(int((times[-1] + 1) * F.SR))).astype(np.float32)
    pitch = P.pitches(audio, times, "guitar")
    base = P.fret_features(pitch, ticks, chord, np.zeros(n, bool), False)
    return base, ticks, times, chord, audio


@unittest.skipIf(np is None, "needs numpy")
class Features(unittest.TestCase):
    def test_shape_contract(self):
        base, ticks, times, chord, audio = song()
        self.assertEqual(base.shape[1], V2.BASE_DIM)
        x = V2.features(base, ticks, times, chord, V2.semi_of(audio))
        self.assertEqual(x.shape, (len(ticks), V2.DIM))
        self.assertTrue(np.isfinite(x).all())
        with self.assertRaises(ValueError):
            V2.features(base[:, :-1], ticks, times, chord, V2.semi_of(audio))

    def test_training_reads_the_same_spectra_as_inference(self):
        """The cache holds corpus.quantise(semitones)[::2]; semi_of must give the same numbers."""
        audio = song()[4]
        cached = C.quantise(F.semitones(audio, F.loudness(audio)))[::2]
        np.testing.assert_allclose(V2.semi_of(audio), C.dequantise(cached), atol=1e-6)

    def test_training_example_equals_inference_features(self):
        base, ticks, times, chord, audio = song()
        semi = V2.semi_of(audio)
        root = np.zeros(len(ticks), np.int8)
        made = T.example(base.astype(np.float16), ticks, times, chord, semi, root, root - 1)
        x = V2.features(base.astype(np.float16).astype(np.float32), ticks, times, chord, semi)
        np.testing.assert_allclose(np.concatenate([m[0] for m in made]), x, atol=2e-2)

    def test_phrases_cover_every_note_once(self):
        ticks = np.concatenate([96 * np.arange(300), 96 * 300 + 2000 + 96 * np.arange(10)])
        parts = V2.phrases(ticks)
        self.assertEqual([i for a, b in parts for i in range(a, b)], list(range(len(ticks))))
        self.assertTrue(all(b - a <= V2.PHRASE_MAX for a, b in parts))
        self.assertEqual(V2.phrases(np.zeros(0)), [])

    def test_repeated_bar_is_seen(self):
        ticks = np.concatenate([np.arange(8) * 96, 768 + np.arange(8) * 96])
        midi = np.tile([52.0, 55, 57, 55, 52, 55, 57, 59], 2)
        unit = np.eye(16, dtype=np.float32)
        rep = V2._repetition(ticks, midi, unit)
        self.assertEqual(rep[:8, 0].max(), 0)
        np.testing.assert_allclose(rep[8:, 0], 1)


@unittest.skipIf(np is None, "needs numpy")
class Fallback(unittest.TestCase):
    def test_v1_when_v2_is_absent_or_off(self):
        base, ticks, times, chord, audio = song(12)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"CHC_AUTOCHART_NETS": tmp}):
            for flag in ("1", "0"):
                with mock.patch.dict(os.environ, {"CHC_AUTOCHART_FRETS_V2": flag}):
                    self.assertFalse(V2.enabled())
            ev = {"ticks": ticks, "length": np.zeros(len(ticks), int), "chord": chord,
                  "open": np.zeros(len(ticks), bool), "time": times}
            with mock.patch.object(V2, "probabilities", side_effect=AssertionError("v2 used")):
                self.assertEqual(len(P.notes_from_events("guitar", audio, ev)), len(ticks))


@unittest.skipIf(np is None or torch is None, "needs numpy, torch, onnx and onnxruntime")
class Model(unittest.TestCase):
    def tiny(self):
        torch.manual_seed(0)
        return T.make_net(torch.zeros(V2.DIM), torch.ones(V2.DIM), hidden=8).eval()

    def test_export_and_load_round_trip(self):
        model = self.tiny()
        x = np.random.default_rng(0).standard_normal((1, 23, V2.DIM)).astype(np.float32)
        with torch.no_grad():
            want = model(torch.from_numpy(x)).numpy()
        with tempfile.TemporaryDirectory() as tmp:
            T.export(model, Path(tmp) / f"{V2.MODEL}.onnx")
            with mock.patch.dict(os.environ, {"CHC_AUTOCHART_NETS": tmp, "CHC_AUTOCHART_FRETS_V2": "1"}):
                self.assertTrue(V2.enabled())
                sess = net._session(str(net.model_path(V2.MODEL)))
                np.testing.assert_allclose(sess.run(["prob"], {"x": x})[0], want, atol=1e-4)
                base, ticks, times, chord, audio = song(40)
                prob = V2.probabilities(base, ticks, times, chord, audio)
                self.assertEqual(prob.shape, (40, P.FRETS + 1, P.FRETS + P.SHAPES))
                np.testing.assert_allclose(prob[:, :, :P.FRETS].sum(axis=2), 1, atol=1e-4)
                ev = {"ticks": ticks, "length": np.zeros(40, int), "chord": chord,
                      "open": np.zeros(40, bool), "time": times}
                with mock.patch.object(P, "fret_probabilities", side_effect=AssertionError("v1 used")):
                    self.assertEqual(len(P.notes_from_events("guitar", audio, ev)), 40)
            with mock.patch.dict(os.environ, {"CHC_AUTOCHART_NETS": tmp, "CHC_AUTOCHART_FRETS_V2": "0"}):
                self.assertFalse(V2.enabled())

    def test_a_few_steps_of_training_run(self):
        base, ticks, times, chord, audio = song(40)
        root = (np.arange(40) % 5).astype(np.int8)
        phrases = T.example(base, ticks, times, chord, V2.semi_of(audio), root, np.where(chord, 0, -1))
        dev = [{"x": V2.features(base, ticks, times, chord, V2.semi_of(audio)), "ticks": ticks, "chord": chord,
                "root": root, "shape": np.where(chord, 0, -1), "midi": (base[:, 0] + 4) * 12}]
        _net, acc, epoch = T.fit(phrases, dev, "cpu", epochs=2, patience=2, batch=4, lr=1e-2, hidden=8)
        self.assertTrue(0 <= acc <= 1 and epoch >= 1)


def notes(frets, step=96):
    return [Note(i * step, 0, f if isinstance(f, tuple) else (f,)) for i, f in enumerate(frets)]


@unittest.skipIf(np is None, "needs numpy")
class Contour(unittest.TestCase):
    def metrics(self, ref, gen):
        c = Counter()
        FD.count(c, notes(ref), notes(gen), [(i, i) for i in range(len(ref))], 192)
        return FD.metrics(c)

    def test_shifted_hand_keeps_the_contour(self):
        m = self.metrics([0, 1, 2, 1, 0, 0, 1, 2], [2, 3, 4, 3, 2, 2, 3, 4])
        self.assertEqual((m["exact"], m["contour"], m["interval"]), (0, 1, 1))
        self.assertEqual((m["hand_error"], m["hand_bias"], m["shift_gain"]), (2, 2, 1))
        self.assertEqual(m["off"]["+2"], 1)
        self.assertEqual(m["misses"]["position"], round(7 / 8, 4))

    def test_wrong_direction(self):
        m = self.metrics([0, 1, 2, 3], [3, 2, 1, 0])
        self.assertEqual((m["contour"], m["contour_moving"]), (0, 0))
        self.assertEqual(m["misses"]["direction"], 0.75)

    def test_chord_shapes_and_gaps_in_matching(self):
        m = self.metrics([(0, 1), (0, 2), 3], [(0, 1), (0, 1), 3])
        self.assertEqual((m["chord_shape"], m["misses"]["chord"]), (0.5, 1))
        c = Counter()
        FD.count(c, notes([0, 1, 2]), notes([0, 2]), [(0, 0), (2, 1)], 192)
        self.assertEqual(c["contour_n"], 0)              # not neighbours in the official part

    def test_sections(self):
        self.assertEqual([FD.section_kind(n) for n in ("Verse 2", "Pre-Chorus", "Guitar Solo", "Riff A")],
                         ["verse", "prechorus", "solo", "other"])


@unittest.skipIf(np is None, "needs numpy")
class Verdict(unittest.TestCase):
    def arm(self, lanes=.23, contour=.55, shape=.5, hand=.9, broken=0, **style):
        row = {"lanes": lanes, "F": .82, "nps": 1.0, "chord": .2, "change": .6, "big": .2, "frets_2bar": 3.0}
        row.update(style)
        styles = {"parts": {AB.KEY: row}, "violations": {"hybrid guitar expert out": {"notes": 9, "crowded": broken},
                                                         "hybrid guitar expert raw": {"crowded": 5}}}
        diag = {"modes": {"full": {"expert": {"chord_shape": shape, "contour": contour, "hand_error": hand}}}}
        return styles, diag

    def judge(self, **kw):
        return AB.judge(self.arm(), self.arm(**kw))

    def test_rules(self):
        self.assertEqual(self.judge(lanes=.241)["verdict"], "pass")
        self.assertEqual(self.judge(contour=.571)["verdict"], "pass")
        self.assertEqual(self.judge(lanes=.235, contour=.56)["verdict"], "no accuracy gain")
        for worse in ({"contour": .54}, {"shape": .49}, {"hand": .91}):
            self.assertEqual(self.judge(lanes=.25, **worse)["verdict"], "no accuracy gain", worse)
        self.assertEqual(self.judge(lanes=.25, broken=1)["verdict"], "reject")
        for over in ({"nps": 1.25}, {"chord": .25}, {"change": .75}, {"big": .26}):
            self.assertEqual(self.judge(lanes=.25, **over)["verdict"], "reject", over)
        drift = self.judge(lanes=.25, frets_2bar=3.8, big=.15)
        self.assertEqual((drift["verdict"], drift["adopt"]), ("accepted with drift", True))

    def test_missing_result_is_not_judged(self):
        with self.assertRaises(ValueError):
            AB.judge(self.arm(), ({"parts": {}, "violations": {}}, self.arm()[1]))


if __name__ == "__main__":
    unittest.main()
