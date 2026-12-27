"""Lead guitar hand position: register features, the pull on the frets, export, fallback and the A/B rules."""
import json
import os
import sys
import tempfile
import unittest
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
    import ab_hand as AB
    import corpus as C
    import train_frets_v2 as T
    import train_hand as TH
    from chcompanion.autochart import features as F, fretv2 as V2, hand as H, net, pitched as P


def song(n=64, seed=0):
    """(base features, ticks, times, chord, audio) of a tiny made-up riff."""
    rng = np.random.default_rng(seed)
    times = 0.2 + 0.25 * np.arange(n)
    ticks = 96 * np.arange(n)
    chord = np.arange(n) % 7 == 0
    audio = (0.1 * rng.standard_normal(int((times[-1] + 1) * F.SR))).astype(np.float32)
    pitch = P.pitches(audio, times, "guitar")
    base = P.fret_features(pitch, ticks, chord, np.zeros(n, bool), False)
    return base, ticks, times, chord, audio


def line(midi, ticks=None, lanes=None):
    """Features of notes with these pitches (silent spectra: the pitch is what is under test)."""
    n = len(midi)
    ticks = 192 * np.arange(n) if ticks is None else ticks
    lanes = np.full(n, 2) if lanes is None else lanes
    return H.features(np.asarray(midi, float), ticks, 0.5 * np.arange(n), np.zeros(n, bool),
                      np.full((10, F.N_SEMI), -6.0, np.float32), lanes)


@unittest.skipIf(np is None, "needs numpy")
class Features(unittest.TestCase):
    def test_one_row_per_window_with_notes(self):
        ticks = np.array([0, 100, H.WINDOW, 5 * H.WINDOW + 3])
        x = line([50, 52, 54, 56], ticks)
        self.assertEqual(x.shape, (3, H.DIM))
        self.assertTrue(np.isfinite(x).all())
        self.assertEqual(H.windows(ticks)[1].tolist(), [0, 0, 1, 2])
        self.assertEqual(line([]).shape, (0, H.DIM))

    def test_register_is_relative_to_the_song(self):
        """A riff that climbs reads the same a fourth higher; only the song's own level differs."""
        midi = np.repeat([45.0, 52, 59, 64], 8)
        a, b = line(midi), line(midi + 5)
        absolute = [37]                                             # the song's median pitch
        keep = [k for k in range(H.DIM) if k not in absolute]
        np.testing.assert_allclose(a[:, keep], b[:, keep], atol=1e-5)
        self.assertTrue(np.all(np.diff(a[:, 0]) > 0))               # mean register rank rises with the riff
        self.assertGreater(b[0, 37], a[0, 37])

    def test_lane_columns_are_the_fret_models(self):
        midi = np.linspace(45, 60, 24)
        a, b = line(midi, lanes=np.full(24, 1)), line(midi, lanes=np.full(24, 3))
        same = [k for k in range(H.DIM) if k not in H.LANE_COLS and k != 40]
        np.testing.assert_allclose(a[:, same], b[:, same])
        np.testing.assert_allclose(b[:, list(H.LANE_LEVEL)] - a[:, list(H.LANE_LEVEL)], 0.5)

    def test_training_features_equal_inference_features(self):
        base, ticks, times, chord, audio = song()
        lanes = np.arange(len(ticks)) % 5
        cached = C.dequantise(C.quantise(F.semitones(audio, F.loudness(audio)))[::2])
        stored = base.astype(np.float16).astype(np.float32)
        a = H.features((stored[:, 0] + 4) * 12, ticks, times, chord, cached, lanes)
        b = H.features((base[:, 0] + 4) * 12, ticks, times, chord, V2.semi_of(audio), lanes)
        np.testing.assert_allclose(a, b, atol=2e-2)

    def test_targets(self):
        ticks = np.array([0, 96, 192, H.WINDOW, H.WINDOW + 96])
        pos, size = TH.targets(np.array([1, 2, 5, 5, 5]), ticks)
        self.assertEqual((pos.tolist(), size.tolist()), ([1.5, 2.0], [2, 0]))


@unittest.skipIf(np is None, "needs numpy")
class Prior(unittest.TestCase):
    def setup_prior(self, mu, **kw):
        ticks = 192 * np.arange(16)                                 # two windows
        lanes = np.tile([0, 1, 2, 1], 4)
        params = {**H.DEFAULT_PARAMS, "strength": 8.0, "width": 0.25, "smooth": 0.0, **kw}
        prob = np.full((16, P.FRETS + 1, P.FRETS + P.SHAPES), 0.02, np.float32)
        prob[np.arange(16), :, lanes] = 0.5
        bonus = H.note_prior(ticks, lanes, np.array(mu), np.zeros(2), params)
        return prob, H.apply(prob, bonus), lanes

    def test_moves_the_hand_and_keeps_the_shape(self):
        _prob, out, lanes = self.setup_prior([3.0, 3.0])            # the window mean is 1: two frets up
        self.assertEqual(P.decode_frets(out, False).tolist(), (lanes + 2).tolist())

    def test_keep_zero_pulls_every_note_to_the_position(self):
        _prob, out, _lanes = self.setup_prior([3.0, 3.0], keep=0.0)
        self.assertEqual(set(P.decode_frets(out, False).tolist()), {3})

    def test_zero_strength_and_shapes_untouched(self):
        prob, out, _lanes = self.setup_prior([3.0, 3.0], strength=0.0)
        np.testing.assert_allclose(out, prob, rtol=1e-6)
        prob, out, _lanes = self.setup_prior([3.0, 3.0])
        np.testing.assert_array_equal(out[:, :, P.FRETS:], prob[:, :, P.FRETS:])
        # the open fret keeps its share against the five together
        np.testing.assert_allclose(out[:, :, 5] / out[:, :, :5].sum(axis=2),
                                   prob[:, :, 5] / prob[:, :, :5].sum(axis=2), rtol=1e-4)

    def test_smoothing_ramps_between_windows(self):
        ticks = 192 * np.arange(16)
        lanes = np.full(16, 2)
        params = {"strength": 1.0, "width": 1.0, "keep": 0.0, "smooth": 1.0}
        bonus = H.note_prior(ticks, lanes, np.array([0.0, 4.0]), np.zeros(2), params)
        self.assertEqual(int(bonus[0].argmax()), 0)
        self.assertEqual(int(bonus[-1].argmax()), 4)
        self.assertEqual(int(bonus[8].argmax()), 2)                 # on the border of the two windows

    def test_position_of_a_distribution(self):
        prob = np.zeros((2, len(H.BINS)))
        prob[0, 4] = 1                                              # all on 1.0
        prob[1, [0, -1]] = 0.5
        mu, spread = H.position(prob)
        self.assertAlmostEqual(mu[0], 1.0, places=6)
        self.assertAlmostEqual(spread[0], 0.0, places=4)
        self.assertGreater(spread[1], 1.9)


@unittest.skipIf(np is None, "needs numpy")
class Fallback(unittest.TestCase):
    def test_off_when_absent_or_switched_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            for flag in ("1", "0"):
                with mock.patch.dict(os.environ, {"CHC_AUTOCHART_NETS": tmp, "CHC_AUTOCHART_HAND": flag}):
                    self.assertFalse(H.enabled())
                    self.assertEqual(H.params(), H.DEFAULT_PARAMS)


@unittest.skipIf(np is None or torch is None, "needs numpy, torch, onnx and onnxruntime")
class Model(unittest.TestCase):
    def tiny(self):
        torch.manual_seed(0)
        return TH.make_net(torch.zeros(H.DIM), torch.ones(H.DIM), hidden=8).eval()

    def test_export_load_and_use_in_the_app(self):
        model = self.tiny()
        x = np.random.default_rng(0).standard_normal((1, 11, H.DIM)).astype(np.float32)
        with torch.no_grad():
            want = model(torch.from_numpy(x)).numpy()
        base, ticks, times, chord, audio = song()
        ev = {"ticks": ticks, "length": np.zeros(64, int), "chord": chord, "open": np.zeros(64, bool),
              "time": times}
        with tempfile.TemporaryDirectory() as tmp:
            torch.manual_seed(1)
            T.export(T.make_net(torch.zeros(V2.DIM), torch.ones(V2.DIM), hidden=8).eval(),
                     Path(tmp) / f"{V2.MODEL}.onnx")
            TH.export(model, Path(tmp) / f"{H.MODEL}.onnx")
            (Path(tmp) / f"{H.MODEL}.json").write_text(json.dumps({"strength": 8, "keep": 0, "width": 0.25}))
            env = {"CHC_AUTOCHART_NETS": tmp, "CHC_AUTOCHART_FRETS_V2": "1", "CHC_AUTOCHART_HAND": "1"}
            with mock.patch.dict(os.environ, env):
                self.assertTrue(H.enabled())
                self.assertEqual(H.params()["strength"], 8)
                sess = net._session(str(net.model_path(H.MODEL)))
                got = sess.run(["prob"], {"x": x})[0]
                self.assertEqual(got.shape, (1, 11, 2, len(H.BINS)))
                np.testing.assert_allclose(got, want, atol=1e-4)
                with_hand = P.notes_from_events("guitar", audio, ev, "hybrid")
                with mock.patch.dict(os.environ, {"CHC_AUTOCHART_HAND": "0"}):
                    self.assertFalse(H.enabled())
                    alone = P.notes_from_events("guitar", audio, ev, "hybrid")
                # bass never goes through it
                with mock.patch.object(H, "reweigh", side_effect=AssertionError("used on bass")):
                    P.notes_from_events("bass", audio, ev, "hybrid")
            # without fret v2 the step is not applied either
            with mock.patch.dict(os.environ, {**env, "CHC_AUTOCHART_FRETS_V2": "0"}), \
                    mock.patch.object(H, "reweigh", side_effect=AssertionError("used without v2")):
                P.notes_from_events("guitar", audio, ev, "hybrid")
        self.assertEqual([(n.tick, n.length, len(n.lanes) > 1) for n in with_hand],
                         [(n.tick, n.length, len(n.lanes) > 1) for n in alone])

    def test_a_few_steps_of_training_run(self):
        rng = np.random.default_rng(0)
        songs = [{"x": rng.standard_normal((n, H.DIM)).astype(np.float32),
                  "pos": rng.uniform(0, 4, n).astype(np.float32), "size": np.full(n, 8), "head": np.int64(k % 2),
                  "lanes": np.zeros(n)} for k, n in enumerate((5, 9, 7, 12))]
        _net, error, epoch = TH.fit(songs, songs[:2], "cpu", epochs=2, patience=2, batch=2, lr=1e-2, hidden=8)
        self.assertTrue(0 <= error <= 4 and epoch >= 1)

    def test_size_limit(self):
        model = TH.make_net(torch.zeros(H.DIM), torch.ones(H.DIM))
        with tempfile.TemporaryDirectory() as tmp:
            TH.export(model, Path(tmp) / "m.onnx")
            self.assertLess((Path(tmp) / "m.onnx").stat().st_size, 1_000_000)


@unittest.skipIf(np is None, "needs numpy")
class Tuning(unittest.TestCase):
    def result(self, exact=.30, root=.37, contour=.55, shape=.5, hand=.6, **style):
        row = {"chord": .2, "change": .6, "big": .2, "frets_2bar": 3.0}
        row.update(style)
        return {"exact": exact, "root": root, "contour": contour, "chord_shape": shape, "hand_error": hand}, row

    def test_guard(self):
        base = self.result()
        self.assertTrue(AB.allowed(base, self.result(change=.65, big=.19)))
        for bad in ({"chord": .23}, {"change": .67}, {"big": .17}, {"frets_2bar": 2.6}, {"contour": .54},
                    {"hand": .61}):
            self.assertFalse(AB.allowed(base, self.result(**bad)), bad)

    def test_pick_keeps_zero_without_an_allowed_gain(self):
        base = self.result()
        tried = [({"strength": 8}, self.result(root=.50, change=.8)), ({"strength": 1}, self.result(root=.36))]
        self.assertEqual(AB.pick(base, tried)[0]["strength"], 0.0)
        tried.append(({"strength": 2}, self.result(root=.38, hand=.5)))
        self.assertEqual(AB.pick(base, tried)[0]["strength"], 2)


@unittest.skipIf(np is None, "needs numpy")
class Verdict(unittest.TestCase):
    def arm(self, exact=.23, root=.33, contour=.55, shape=.5, hand=.9, broken=0, f=.82, **style):
        row = {"F": f, "nps": 1.0, "chord": .2, "change": .6, "big": .2, "frets_2bar": 3.0}
        row.update(style)
        styles = {"parts": {AB.KEY: row}, "violations": {"hybrid guitar expert out": {"notes": 9, "crowded": broken},
                                                         "hybrid guitar expert raw": {"crowded": 5}}}
        diag = {"modes": {"full": {"expert": {"exact": exact, "root": root, "contour": contour,
                                              "chord_shape": shape, "hand_error": hand}}}}
        return styles, diag

    def judge(self, **kw):
        return AB.judge(self.arm(), self.arm(**kw))

    def test_any_of_the_three_gains_adopts(self):
        for better in ({"exact": .241}, {"root": .351}, {"hand": .84}):
            self.assertEqual(self.judge(**better)["verdict"], "pass", better)
        self.assertEqual(self.judge(exact=.235, root=.34, hand=.87)["verdict"], "no accuracy gain")

    def test_nothing_may_fall(self):
        for worse in ({"exact": .22}, {"root": .32}, {"contour": .54}, {"shape": .49}, {"hand": .91}, {"f": .81}):
            self.assertFalse(self.judge(**{"hand": .8, **worse})["adopt"], worse)

    def test_style_rules(self):
        self.assertEqual(self.judge(hand=.8, broken=1)["verdict"], "reject")
        for over in ({"nps": 1.25}, {"chord": .25}, {"change": .75}, {"big": .26}):
            self.assertEqual(self.judge(hand=.8, **over)["verdict"], "reject", over)
        drift = self.judge(hand=.8, frets_2bar=3.8, big=.15)
        self.assertEqual((drift["verdict"], drift["adopt"]), ("accepted with drift", True))

    def test_missing_result_is_not_judged(self):
        with self.assertRaises(ValueError):
            AB.judge(self.arm(), ({"parts": {}, "violations": {}}, self.arm()[1]))


if __name__ == "__main__":
    unittest.main()
