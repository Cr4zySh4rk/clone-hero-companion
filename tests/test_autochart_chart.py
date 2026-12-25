"""Chart files and the difficulty reducer, on made-up songs (plus real ones when available)."""
import struct
import tempfile
import unittest
from pathlib import Path

from chcompanion.autochart import chartio
from chcompanion.autochart.chartio import OPEN, Chart, Note
from chcompanion.midi import build_track, split_chunks

try:
    from chcompanion.autochart import reduce as reducer
except ImportError:  # numpy not installed
    reducer = None

REAL = Path("/home/claude/acdata/charts")


def song(res=480) -> Chart:
    """32 bars of 4/4: eighth-note guitar/bass with chords and a rock drum beat."""
    guitar, bass, drums = [], [], []
    for i in range(256):
        tick = i * res // 2
        lane = (i // 8) % 5
        chord = (lane, (lane + 1) % 5) if i % 4 == 0 else (lane,)
        guitar.append(Note(tick, res if i % 16 == 15 else 0, chord))
        bass.append(Note(tick, 0, (i // 16 % 4,)))
        hand = 1 if i % 4 == 2 else 2
        drums.append(Note(tick, 0, (0, hand) if i % 4 in (0, 2) else (hand,), {"cym2"} if hand == 2 else set()))
    return Chart(res, [(0, 120.0)], [(0, 4, 4)], [(0, "Intro"), (res * 8, "Verse 1")],
                 {("guitar", "expert"): guitar, ("bass", "expert"): bass, ("drums", "expert"): drums},
                 {"guitar": [(res * 4, res * 4)]})


def empty_mid(res=480, extra=()) -> bytes:
    tempo = build_track("", [(0, 0, b"\xff\x51\x03" + (500000).to_bytes(3, "big"))])
    chunks = [tempo, *extra]
    return b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), res) + b"".join(chunks)


class ChartFileTests(unittest.TestCase):
    def test_chart_round_trip(self):
        chart = song(192)
        chart.parts[("guitar", "expert")][3] = Note(288, 0, (OPEN,), {"tap"})
        chart.parts[("guitar", "expert")][5] = Note(480, 0, (2,), {"hopo"})
        chart.parts[("drums", "expert")][0] = Note(0, 0, (0, 4), {"double", "cym4"})
        back = chartio.read_dot_chart(chartio.chart_text(chart, {"Name": 'A "quoted" song', "Year": 2000}))
        self.assertEqual(back.resolution, 192)
        self.assertEqual(back.tempos, [(0, 120.0)])
        self.assertEqual(back.sections, chart.sections)
        self.assertEqual(back.star_power["guitar"], chart.star_power["guitar"])
        for key, notes in chart.parts.items():
            self.assertEqual(back.parts[key], notes, key)

    def test_forced_flags_follow_the_natural_rule(self):
        notes = [Note(0, 0, (0,)), Note(48, 0, (1,), {"strum"}), Note(384, 0, (2,), {"hopo"})]
        text = chartio.chart_text(Chart(192, parts={("guitar", "expert"): notes}))
        self.assertEqual(text.count("N 5 0"), 2)
        self.assertEqual(chartio.read_dot_chart(text).parts[("guitar", "expert")], notes)

    def test_rescale_to_192(self):
        back = chartio.read_dot_chart(chartio.chart_text(song(480)))
        self.assertEqual(back.parts[("bass", "expert")][1].tick, 96)

    def test_mid_merge_new_tracks_and_keeps_others(self):
        vocals = build_track("PART VOCALS", [(0, 1, b"\x90\x3c\x64"), (240, 0, b"\x80\x3c\x00")])
        chart = song()
        chart.parts[("guitar", "expert")][3] = Note(720, 0, (OPEN,), {"tap"})
        out = chartio.merge_into_mid(empty_mid(extra=[vocals]), chart)
        self.assertEqual(split_chunks(out)[1][1], vocals)
        back = chartio.read_mid(out, {"pro_drums": "True"})
        for key, notes in chart.parts.items():
            self.assertEqual(back.parts[key], notes, key)
        self.assertEqual(back.star_power["guitar"], chart.star_power["guitar"])

    def test_mid_merge_adds_a_difficulty_without_touching_expert(self):
        base = chartio.merge_into_mid(empty_mid(), song())
        expert = chartio.read_mid(base, {"pro_drums": "True"})
        easy = Chart(480, parts={("drums", "easy"): [Note(0, 0, (0,)), Note(960, 0, (4,))],
                                 ("guitar", "easy"): [Note(0, 0, (1,))]})
        out = chartio.merge_into_mid(base, easy)
        back = chartio.read_mid(out, {"pro_drums": "True"})
        for key, notes in expert.parts.items():
            self.assertEqual(back.parts[key], notes, key)
        self.assertEqual([n.tick for n in back.parts[("drums", "easy")]], [0, 960])
        self.assertEqual(split_chunks(out)[1][2], split_chunks(base)[1][2])  # bass untouched
        # merging the same thing twice changes nothing
        self.assertEqual(chartio.merge_into_mid(out, easy), out)

    def test_mid_merge_leaves_a_non_pro_drum_chart_non_pro(self):
        events = [(0, 1, b"\x90\x62\x64"), (120, 0, b"\x80\x62\x00")]     # expert yellow, no tom markers
        base = empty_mid(extra=[build_track("PART DRUMS", events)])
        easy = Chart(480, parts={("drums", "easy"): [Note(960, 0, (3,))]})
        back = chartio.read_mid(chartio.merge_into_mid(base, easy))
        self.assertEqual(back.parts[("drums", "expert")], [Note(0, 0, (2,))])
        self.assertEqual(back.parts[("drums", "easy")], [Note(960, 0, (3,))])

    def test_five_lane_drums(self):
        def hit(tick, pitch):
            return [(tick, 1, bytes([0x90, pitch, 100])), (tick + 120, 0, bytes([0x80, pitch, 0]))]
        events = hit(0, 98) + hit(480, 99) + hit(960, 100) + hit(1440, 101) + hit(1920, 100) + hit(1920, 101)
        data = empty_mid(extra=[build_track("PART DRUMS", events)])
        expert = chartio.read_mid(data).parts[("drums", "expert")]
        self.assertEqual([(n.lanes, sorted(n.flags)) for n in expert],
                         [((2,), ["cym2"]), ((3,), []), ((4,), ["cym4"]), ((4,), []), ((3, 4), ["cym3"])])
        easy = Chart(480, parts={("drums", "easy"): [Note(n.tick, 0, n.lanes, n.flags) for n in expert]})
        back = chartio.read_mid(chartio.merge_into_mid(data, easy))
        self.assertEqual(back.parts[("drums", "easy")], expert)
        self.assertEqual(back.parts[("drums", "expert")], expert)
        text = ("[Song]\n{\n  Resolution = 192\n}\n[ExpertDrums]\n{\n  0 = N 2 0\n  96 = N 3 0\n"
                "  192 = N 4 0\n  288 = N 5 0\n}\n")
        chart = chartio.read_dot_chart(text)
        self.assertEqual([n.lanes for n in chart.parts[("drums", "expert")]], [(2,), (3,), (4,), (4,)])
        merged = chartio.merge_into_chart(text.encode(), Chart(192, parts={
            ("drums", "easy"): chart.parts[("drums", "expert")]})).decode()
        self.assertEqual(chartio.read_dot_chart(merged).parts[("drums", "easy")], chart.parts[("drums", "expert")])

    def test_disco_flip(self):
        events = [(0, 0, b"\xff\x01" + bytes([14]) + b"[mix 3 drums0d]")]
        base = empty_mid(extra=[build_track("PART DRUMS", events)])
        chart = Chart(480, parts={("drums", "expert"): [Note(0, 0, (1,)), Note(480, 0, (2,), {"cym2"})]})
        out = chartio.merge_into_mid(base, chart)
        self.assertEqual(chartio.read_mid(out, {"pro_drums": "True"}).parts[("drums", "expert")],
                         chart.parts[("drums", "expert")])

    def test_chart_merge_keeps_the_rest(self):
        original = chartio.chart_text(Chart(192, [(0, 100.0)], parts={("guitar", "expert"): [Note(0, 0, (0,))]}),
                                      {"Name": "x", "MusicStream": "song.ogg"})
        original += "[ExpertKeyboard]\r\n{\r\n  0 = N 1 0\r\n}\r\n"
        new = Chart(480, parts={("bass", "expert"): [Note(480, 0, (2,))]})
        out = chartio.merge_into_chart(original.encode(), new).decode()
        self.assertTrue(out.startswith(original))
        self.assertEqual(chartio.read_dot_chart(out).parts[("bass", "expert")], [Note(192, 0, (2,))])
        self.assertEqual(chartio.merge_into_chart(out.encode(), new).decode(), out)

    def test_tempo(self):
        chart = Chart(192, [(0, 120.0), (384, 60.0)])
        self.assertAlmostEqual(chart.seconds(576), 2.0)
        self.assertEqual(chart.ticks(2.0), 576)


@unittest.skipIf(reducer is None, "numpy not installed")
class ReducerTests(unittest.TestCase):
    def test_every_difficulty_is_a_thinner_subset(self):
        chart = song()
        for inst in chartio.INSTRUMENTS:
            expert = chart.parts[(inst, "expert")]
            for style in reducer.STYLES:
                made = reducer.reduce_all(expert, inst, chart, style)
                above = {n.tick for n in expert}
                for diff in ("hard", "medium", "easy"):
                    ticks = {n.tick for n in made[diff]}
                    self.assertTrue(ticks, (inst, diff, style))
                    self.assertLessEqual(ticks, above, (inst, diff, style))
                    above = ticks
                    for n in made[diff]:
                        self.assertTrue(n.lanes)
                        self.assertLessEqual(len(n.lanes), 2 if inst != "drums" else 3)
                # fewer gems in total (a drum chart may keep the ticks and lose the kicks)
                self.assertLess(sum(len(n.lanes) for n in made["easy"]),
                                sum(len(n.lanes) for n in expert) * 0.8, (inst, style))

    def test_frets_open_up_with_difficulty(self):
        chart = song()
        for inst in ("guitar", "bass"):
            made = reducer.reduce_all(chart.parts[(inst, "expert")], inst, chart)
            for diff, top in (("easy", 2), ("medium", 3), ("hard", 4)):
                self.assertLessEqual(max(l for n in made[diff] for l in n.lanes), top, (inst, diff))

    def test_generate_missing_never_touches_existing(self):
        chart = song()
        hard = [Note(0, 0, (4,)), Note(960, 0, (3,))]
        chart.parts[("guitar", "hard")] = list(hard)
        expert = list(chart.parts[("guitar", "expert")])
        made = reducer.generate_missing(chart, "guitar")
        self.assertEqual(sorted(made), ["easy", "medium"])
        self.assertEqual(chart.parts[("guitar", "hard")], hard)
        self.assertEqual(chart.parts[("guitar", "expert")], expert)
        self.assertEqual(reducer.generate_missing(chart, "guitar"), {})

    def test_generate_missing_from_a_lower_source(self):
        chart = song()
        chart.parts[("bass", "medium")] = chart.parts.pop(("bass", "expert"))
        self.assertEqual(list(reducer.generate_missing(chart, "bass")), ["easy"])
        self.assertNotIn(("bass", "hard"), chart.parts)

    def test_rules_without_a_model(self):
        chart = song()
        made = reducer.reduce_part(chart.parts[("guitar", "expert")], "guitar", chart, "easy",
                                   model_path=str(Path(tempfile.gettempdir()) / "no-such-model.json"))
        self.assertTrue(made)
        self.assertTrue(all(len(n.lanes) == 1 and n.lanes[0] <= 2 for n in made))

    def test_empty_and_bad_input(self):
        self.assertEqual(reducer.reduce_part([], "guitar", song(), "hard"), [])
        with self.assertRaises(ValueError):
            reducer.reduce_part([], "vocals", song(), "hard")


@unittest.skipUnless(REAL.is_dir(), "local chart data not available")
class RealChartTests(unittest.TestCase):
    def test_round_trips(self):
        mids = sorted(REAL.glob("*/notes.mid"))[::40] + sorted(REAL.glob("*/notes.chart"))[::12]
        for path in mids:
            chart = chartio.read_chart(path)
            back = chartio.read_dot_chart(chartio.chart_text(chart))
            scaled = chart.rescaled(192)
            for key, notes in scaled.parts.items():
                self.assertEqual([(n.tick, n.length, n.lanes) for n in back.parts[key]],
                                 [(n.tick, n.length, n.lanes) for n in notes], (path, key))
            data = path.read_bytes()
            merge = chartio.merge_into_mid if data[:4] == b"MThd" else chartio.merge_into_chart
            ini = chartio.read_song_ini(path.parent)
            path_out = merge(data, chart, ini)
            again = (chartio.read_mid(path_out, ini) if data[:4] == b"MThd"
                     else chartio.read_dot_chart(path_out.decode("utf-8-sig", "replace"), ini))
            self.assertEqual(again.parts, chart.parts, path)


if __name__ == "__main__":
    unittest.main()


def test_corrupt_time_signatures_are_dropped():
    from chcompanion.autochart import chartio
    c = chartio.Chart(resolution=480)
    c.timesigs = [(0, 4, 4), (7292, 120, 37778931862957161709568), (90347, 0, 2 ** 90), (9600, 3, 4)]
    chartio.sanitize_timesigs(c)
    assert c.timesigs == [(0, 4, 4), (9600, 3, 4)]
    c.timesigs = [(500, 0, 4)]
    chartio.sanitize_timesigs(c)
    assert c.timesigs == [(0, 4, 4)]
