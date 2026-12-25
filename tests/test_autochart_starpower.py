"""Clone Hero scoring, the star power path search and phrase placement, on synthetic charts."""
import itertools
import unittest
from unittest import mock

try:
    import numpy as np

    from chcompanion.autochart import chopt, generate, starpower
    from chcompanion.autochart.chartio import Chart, Note
except ImportError:          # numpy is an optional dependency of the app
    np = None

RES = 192


def note(beat, lanes=(0,), length=0.0, flags=()):
    return Note(int(beat * RES), int(length * RES), lanes, flags)


def every_beat(count, step=1.0):
    return [note(i * step, (i % 3,)) for i in range(count)]


def phrase(first_beat, beats):
    return (int(first_beat * RES), int(beats * RES))


@unittest.skipIf(np is None, "numpy not installed")
class ScoringTests(unittest.TestCase):
    def score(self, notes, instrument="guitar", sp=()):
        return chopt.analyse(notes, RES, [(0, 4, 4)], list(sp), instrument)

    def test_multiplier_steps_every_ten_notes(self):
        self.assertEqual(self.score(every_beat(9))["base"], 9 * 50)
        self.assertEqual(self.score(every_beat(10))["base"], 9 * 50 + 100)
        self.assertEqual(self.score(every_beat(40))["base"], 50 * (9 + 10 * 2 + 10 * 3 + 11 * 4))

    def test_chords_count_per_gem_but_do_not_multiply_sustains(self):
        self.assertEqual(self.score([note(0, (0, 1))])["base"], 100)
        self.assertEqual(self.score([note(0, (0,), length=2)])["base"], 50 + 55)    # ceil(384 / 7) ticks
        self.assertEqual(self.score([note(0, (0, 1), length=2)])["base"], 100 + 55)

    def test_drum_gems_count_separately_and_cymbals_more(self):
        self.assertEqual(self.score([note(0, (0, 2), flags=("cym2",))], "drums")["base"], 50 + 65)
        hits = [note(i, (0, 1)) for i in range(5)]            # ten gems: the last one is 2x
        self.assertEqual(self.score(hits, "drums")["base"], 10 * 50 + 50)

    def test_one_phrase_cannot_activate_two_can(self):
        notes = every_beat(64)
        one = self.score(notes, sp=[phrase(0, 4)])
        self.assertEqual((one["activations"], one["optimal"]), (0, one["base"]))
        two = self.score(notes, sp=[phrase(0, 4), phrase(8, 4)])
        self.assertEqual(two["activations"], 1)
        # half a bar is 4 measures: the 17 notes from the activation on, all at 4x, doubled
        self.assertEqual(two["optimal"] - two["base"], 17 * 200)

    def test_whammy_adds_star_power(self):
        notes = [note(0, length=8), note(8)] + [note(12 + i) for i in range(20)]
        plain = self.score(notes, sp=[phrase(0, 1)])
        self.assertEqual(plain["activations"], 1)        # 1/4 + 8 beats / 30 passes half a bar
        self.assertEqual(self.score(notes, "drums", sp=[phrase(0, 1)])["activations"], 0)

    def test_search_matches_brute_force(self):
        notes = [note(i, (0, 1) if 60 <= i < 70 else (0,)) for i in range(96)]
        starts = (0, 6, 30, 36, 48)
        result = self.score(notes, sp=[phrase(b, 2) for b in starts])
        points = chopt.score_points(notes, RES, "guitar")
        ends = [b + 1 for b in starts]                    # last note of each two-beat phrase

        def run(activations):
            bar, until, total = 0.0, -1.0, 0
            for i, (beat, value) in enumerate(points):
                if beat > until and i in activations:
                    if bar < 0.5:
                        return -1
                    until, bar = beat + bar * 32, 0.0
                active = beat <= until + 1e-9
                if i in ends:
                    if active:
                        until += 8
                    else:
                        bar = min(1.0, bar + 0.25)
                if active:
                    total += value
            return total

        best = max(run(set(c)) for k in (0, 1, 2) for c in itertools.combinations(range(len(points)), k))
        self.assertEqual(result["optimal"] - result["base"], best)

    def test_meter_follows_time_signatures(self):
        meter = chopt.Meter(RES, [(0, 4, 4), (RES * 8, 3, 4)])
        self.assertAlmostEqual(meter.measure(8), 2.0)
        self.assertAlmostEqual(meter.measure(14), 4.0)
        self.assertAlmostEqual(meter.beat(4.0), 14.0)


def x_rest(beat):
    """A rest in the last beat of every other bar."""
    return beat % 8 < 7


@unittest.skipIf(np is None, "numpy not installed")
class PlacementTests(unittest.TestCase):
    def chart(self):
        return Chart(RES, [(0, 120.0)], [(0, 4, 4)])

    def song(self):
        return [note(b, (i % 4,)) for i, b in enumerate(x / 2 for x in range(800)) if x_rest(b)]

    def check(self, spans, notes):
        ticks = [n.tick for n in notes]
        self.assertGreaterEqual(len(spans), 2)
        end = -1
        for start, length in spans:
            self.assertIn(start, ticks)
            self.assertGreaterEqual(start, end)
            self.assertGreater(length, 0)
            end = start + length
            self.assertTrue(any(start <= t < end for t in ticks))

    def test_shipped_model_places_phrases(self):
        notes = self.song()
        for style in starpower.STYLES:
            for inst in starpower.INSTRUMENTS:
                with self.subTest(style=style, inst=inst):
                    spans = starpower.place(notes, self.chart(), style, inst)
                    self.check(spans, notes)
                    self.assertLessEqual(len(spans), 16)        # 400 beats: officials give one per 40-60

    def test_easier_difficulties_keep_a_note_in_every_phrase(self):
        notes = self.song()
        easy = notes[::12]
        spans = starpower.place(notes, self.chart(), "harmonix", "guitar", lower=[easy])
        for start, length in spans:
            self.assertTrue(any(start <= n.tick < start + length for n in easy))

    def test_add_star_power_falls_back_to_even_spacing(self):
        notes = self.song()
        with mock.patch.object(starpower, "place", side_effect=RuntimeError("broken")):
            with self.assertLogs(generate.log, "WARNING"):
                spans = generate.add_star_power(notes, RES, "harmonix", "guitar")
        self.assertEqual(spans, generate._spaced_star_power(notes, RES, "harmonix", "guitar"))

    def test_too_few_notes_get_none(self):
        self.assertEqual(generate.add_star_power(every_beat(10), RES, "harmonix", "bass"), [])

    def test_end_reaches_the_bar_line_when_free(self):
        notes = [note(0), note(1), note(6)]
        part = starpower.Part(notes, self.chart(), "harmonix", "guitar")
        self.assertEqual(part.end_tick(2), 4 * RES)
        self.assertEqual(part.end_tick(1), RES // 4)   # the next note comes before the bar line

    def test_evaluate_identical_charts(self):
        chart = self.chart()
        chart.parts[("guitar", "expert")] = self.song()
        chart.star_power["guitar"] = [phrase(0, 4), phrase(64, 4), phrase(128, 4)]
        row = starpower.summary(starpower.evaluate(chart, chart)["guitar"])
        self.assertAlmostEqual(row["IoU"], 1.0)
        self.assertEqual((row["count_ratio"], row["hit"], row["on_bar"]), (1.0, 1.0, 1.0))


if __name__ == "__main__":
    unittest.main()
