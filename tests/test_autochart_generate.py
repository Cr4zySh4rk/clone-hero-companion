"""The chart generator on synthetic signals: beats, grid snapping, pitch, frets, drums, the pipeline.

No song data is needed. Tests that check the plain DSP hide the trained models.
"""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

try:
    import numpy as np
except ImportError:                                      # pragma: no cover
    np = None

if np is not None:
    from chcompanion.autochart import beats, chartio, drums, features as F, generate, grid, guitarsplit, net, pitched, separate
    from chcompanion.autochart.chartio import Chart, Note
    from chcompanion import cancel as cancel_mod

SR = 44100


def clicks(times, seconds, freq=1000.0, level=0.8):
    x = np.zeros(int(seconds * SR), np.float32)
    n = int(0.03 * SR)
    burst = level * np.sin(2 * np.pi * freq * np.arange(n) / SR) * np.exp(-np.arange(n) / (0.006 * SR))
    for t in times:
        a = int(t * SR)
        x[a:a + n] += burst[:len(x) - a].astype(np.float32)
    return x


def tone(midi, seconds, harmonics=4):
    t = np.arange(int(seconds * SR)) / SR
    f = 440 * 2 ** ((midi - 69) / 12)
    x = sum(np.sin(2 * np.pi * f * h * t) / h for h in range(1, harmonics + 1))
    env = np.minimum(1, t / 0.005) * np.minimum(1, (seconds - t) / 0.02)
    return (0.3 * x * env).astype(np.float32)


@unittest.skipIf(np is None, "numpy not installed")
class NoModels(unittest.TestCase):
    def setUp(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        self.dir = Path(empty.name)
        env = mock.patch.dict(os.environ, {"CHC_AUTOCHART_NETS": empty.name,
                                           "CHC_AUTOCHART_CONVENTIONS": str(self.dir / "none.json")})
        env.start()
        self.addCleanup(env.stop)


class BeatTests(NoModels):
    def test_click_track_tempo_and_positions(self):
        for bpm in (90, 128):
            want = np.arange(0.5, 29.5, 60 / bpm)
            got = beats.analyse(clicks(want, 30), use_model=False).beats
            hits = sum(np.min(np.abs(got - t)) < 0.07 for t in want)
            self.assertGreater(hits / len(want), 0.95, bpm)
            self.assertAlmostEqual(60 / np.median(np.diff(got)), bpm, delta=1.5)

    def test_tempo_map_puts_beats_on_whole_beats_and_downbeats_on_bars(self):
        g = beats.BeatGrid(np.arange(1.23, 20, 0.51), downbeat=2)
        tempos, first = g.tempo_map()
        chart = Chart(192, tempos)
        self.assertEqual(first % 192, 0)
        self.assertEqual((first + 2 * 192) % (4 * 192), 0)
        for i, t in enumerate(g.beats):
            self.assertAlmostEqual(chart.seconds(first + i * 192), t, delta=0.003)

    def test_tempo_map_with_a_beat_at_time_zero(self):
        g = beats.BeatGrid(np.arange(0.01, 20, 0.5), downbeat=0)
        tempos, first = g.tempo_map()
        chart = Chart(192, tempos)
        for i in range(4, len(g.beats)):
            self.assertAlmostEqual(chart.seconds(first + i * 192), g.beats[i], delta=0.003)

    def test_activation_with_drift_is_followed(self):
        times, t, p = [], 0.4, 0.5
        while t < 59:
            times.append(t)
            t += p
            p *= 1.0015
        act = np.zeros(6000)
        act[(np.array(times) * F.FPS).astype(int)] = 1
        got = beats.from_activation(act).beats
        self.assertGreater(sum(np.min(np.abs(got - t)) < 0.07 for t in times) / len(times), 0.95)

    def test_existing_chart_grid(self):
        chart = Chart(480, [(0, 120.0), (1920, 100.0)], [(0, 4, 4)])
        g = beats.from_chart(chart, 10.0, delay=0.1)
        self.assertEqual(g.first_tick, 0)
        self.assertAlmostEqual(g.beats[0], 0.1)
        self.assertAlmostEqual(g.beats[5], 0.1 + 2.0 + 0.6)


class GridTests(NoModels):
    def test_straight_and_triplet_beats(self):
        g = beats.BeatGrid(np.arange(0.5, 20, 0.5))
        straight = np.array([1.0, 1.127, 1.249, 1.376])
        triplet = np.array([2.0, 2.167, 2.335])
        times = np.concatenate([straight, triplet])
        ticks = grid.snap(times, np.ones(len(times)), g)
        rel = ticks - ticks[0]
        self.assertEqual(list(rel[:4]), [0, 48, 96, 144])
        self.assertEqual(list(rel[4:]), [384, 448, 512])

    def test_peak_picking_keeps_one_per_hit(self):
        curve = np.zeros(100)
        curve[[10, 11, 50]] = (0.9, 0.8, 0.7)
        self.assertEqual(list(grid.pick_peaks(curve, 0.5)), [10, 50])


class PitchTests(NoModels):
    def test_bass_and_guitar_pitches(self):
        for inst, notes in (("bass", [28, 33, 40, 45]), ("guitar", [45, 57, 64, 69])):
            x = np.concatenate([tone(m, 0.4) for m in notes])
            got = pitched.pitches(x, np.arange(len(notes)) * 0.4, inst)["midi"]
            np.testing.assert_allclose(got, notes, atol=0.6, err_msg=inst)

    def test_fallback_frets_follow_pitch(self):
        frets = pitched.fallback_frets(np.array([40, 42, 44, 45, 47, 45, 44, 42, 40.0]))
        self.assertEqual(list(np.sign(np.diff(frets))), [1, 1, 1, 1, -1, -1, -1, -1])

    def test_chord_shapes_stay_on_the_neck(self):
        for root in range(6):
            for shape in range(4):
                lanes = pitched.chord_lanes(root, shape)
                self.assertTrue(all(0 <= l <= 4 for l in lanes), (root, shape, lanes))
                self.assertGreater(len(lanes), 1)

    def test_events_make_sustains_and_chords(self):
        g = beats.BeatGrid(np.arange(0.0, 20, 0.5))
        prob = np.zeros((1000, 4), np.float32)
        for f in (100, 300, 325):
            prob[f, 0] = 0.9
        prob[299:302, 1] = 0.9
        prob[100:260, 2] = 0.9
        ev = pitched.events(prob, g, "guitar", "harmonix")
        self.assertEqual(len(ev["ticks"]), 3)
        self.assertEqual(list(ev["chord"]), [False, True, False])
        self.assertGreater(ev["length"][0], 2 * 192)
        self.assertEqual(list(ev["length"][1:]), [0, 0])


class DrumTests(NoModels):
    def test_decode_pads_cymbals_and_two_hands(self):
        g = beats.BeatGrid(np.arange(0.0, 10, 0.5))
        prob = np.zeros((500, 8), np.float32)
        prob[50, 0] = prob[50, 3] = 0.9                       # kick + yellow cymbal
        prob[100, 1] = 0.9
        prob[100, 3] = prob[100, 5] = 0.8                     # three hands: only two survive
        notes = drums.decode(prob, g)
        self.assertEqual(notes[0].lanes, (0, 2))
        self.assertEqual(notes[0].flags, frozenset({"cym2"}))
        self.assertEqual(len(notes[1].lanes), 2)
        self.assertIn(1, notes[1].lanes)

    def test_model_free_transcription_finds_hits(self):
        times = np.arange(1.0, 9.0, 0.5)
        x = clicks(times, 10, freq=60)
        g = beats.BeatGrid(np.arange(0.0, 11, 0.5))
        notes = drums.transcribe(x, g)
        self.assertGreaterEqual(len(notes), len(times) - 2)
        self.assertTrue(all(0 in n.lanes for n in notes))


class SplitTests(NoModels):
    def test_panned_guitars_are_separated(self):
        lead, rhythm = tone(69, 3.0), tone(52, 3.0)
        stereo = np.stack([lead + rhythm, lead + 0.1 * rhythm])
        a, b, width = guitarsplit.split(stereo)
        self.assertGreater(width, guitarsplit.MIN_WIDTH)

        def power(x, midi):
            f = 440 * 2 ** ((midi - 69) / 12)
            return abs(np.sum(x * np.exp(-2j * np.pi * f * np.arange(len(x)) / SR)))

        self.assertGreater(power(a, 69) / power(a, 52), 2 * power(b, 69) / power(b, 52))

    def test_mono_goes_to_both(self):
        x = tone(60, 1.0)
        a, b, width = guitarsplit.split(np.stack([x, x]))
        self.assertLess(width, 0.01)
        np.testing.assert_array_equal(a, b)


class PipelineTests(NoModels):
    def stems(self):
        times = np.arange(0.5, 15.5, 0.5)
        bass = np.concatenate([np.zeros(SR // 2, np.float32)] +
                              [tone(33 + (i % 4) * 2, 0.5) for i in range(30)])
        return {"drums": clicks(times, 16, freq=60), "bass": bass, "other": bass.copy()}

    def test_stems_to_chart_file(self):
        seen = []
        chart = generate.generate(stems=self.stems(), split_guitar=True,
                                  progress=lambda f, m: seen.append(f))
        for inst in chartio.INSTRUMENTS:
            self.assertTrue(chart.parts.get((inst, "expert")), inst)
            self.assertLessEqual(len(chart.parts.get((inst, "easy"), [])), len(chart.parts[(inst, "expert")]))
        self.assertEqual(seen[-1], 1.0)
        self.assertEqual(seen, sorted(seen))
        path = self.dir / "notes.chart"
        generate.write(path, chart, {"Name": "x"})
        back = chartio.read_chart(path)
        self.assertEqual(len(back.parts[("bass", "expert")]), len(chart.parts[("bass", "expert")]))
        self.assertIn("[ExpertDoubleRhythm]", path.read_text())

    def test_timeline_of_an_existing_chart_is_kept(self):
        old = Chart(480, [(0, 120.0)], [(0, 4, 4)], parts={("guitar", "expert"): [Note(480, 0, (0,))]})
        chart = generate.generate(stems=self.stems(), instruments=("drums",), timeline=old)
        self.assertEqual(chart.resolution, 480)
        self.assertEqual(chart.tempos, old.tempos)
        ticks = [n.tick for n in chart.parts[("drums", "expert")]]
        self.assertTrue(all(t % 120 == 0 for t in ticks), ticks[:8])

    def test_guitar_stem_choice(self):
        x = {n: np.full((2, SR), i / 10, np.float32) for i, n in enumerate(separate.SOURCES_6, 1)}
        used = []

        def transcribe(inst, audio, grid, style, params=None):
            used.append(float(audio[0, 0]))
            return []

        four = {n: x[n] for n in separate.SOURCES}
        with mock.patch.object(pitched, "transcribe", transcribe):
            for out, want in ((x, "guitar"), (four, "other")):
                with mock.patch.object(separate, "separate", lambda *a, **k: out):      # separated
                    generate.generate(audio=x["drums"], instruments=("guitar",))
                self.assertEqual(used.pop(), float(x[want][0, 0]), want)
            for given, want in ((x, "guitar"), (dict(reversed(x.items())), "guitar"), (four, "other")):
                generate.generate(stems=given, instruments=("guitar",))                 # given as stems
                self.assertEqual(used.pop(), float(x[want][0, 0]), want)

    def test_stem_folders(self):
        for name in ("drums_1.flac", "drums_2.m4a", "rhythm.ogg", "guitar.opus", "song.ogg", "notes.chart"):
            (self.dir / name).write_bytes(b"")
        got = {k: [p.name for p in v] for k, v in generate.stems_from_folder(self.dir).items()}
        self.assertEqual(got, {"drums": ["drums_1.flac", "drums_2.m4a"], "bass": ["rhythm.ogg"],
                               "guitar": ["guitar.opus"]})

    def test_cancel(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(cancel_mod.Cancelled):
            generate.generate(stems=self.stems(), cancel=event)

    def test_star_power_phrases(self):
        notes = [Note(i * 192, 0, (i % 5,)) for i in range(400)]
        phrases = generate.add_star_power(notes, 192, "harmonix", "guitar")
        self.assertGreaterEqual(len(phrases), 3)
        ticks = {n.tick for n in notes}
        end = 0
        for start, length in phrases:
            self.assertIn(start, ticks)
            self.assertGreaterEqual(start, end)
            end = start + length


@unittest.skipIf(np is None, "numpy not installed")
class ShippedModelTests(unittest.TestCase):
    """The exported networks load and answer with the shapes the code expects."""

    def test_networks(self):
        frames = 400
        for name, outputs, inputs in (("beat", 2, ("mel",)), ("drums", 8, ("mel", "beat")),
                                      ("bass", 4, ("mel", "semi", "beat")), ("guitar", 4, ("mel", "semi", "beat"))):
            if not net.available(name):
                continue
            sizes = {"mel": F.N_MELS, "semi": F.N_SEMI, "beat": 8}
            prob = net.run(name, **{k: np.zeros((frames, sizes[k]), np.float32) for k in inputs})
            self.assertEqual(prob.shape, (frames, outputs), name)


if __name__ == "__main__":
    unittest.main()
