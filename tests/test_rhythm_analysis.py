"""The bar-by-bar study of official rhythm guitar parts, on tiny synthetic charts."""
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
    import rhythm_analysis as R
    from chcompanion.autochart.chartio import Chart, Note

BAR = 768       # 4/4 at resolution 192


def parts():
    """8 bars, alternating: rhythm = bass in the even ones, = lead in the odd ones."""
    lead, bass, rhythm = [], [], []
    for bar in range(8):
        start = bar * BAR
        lead_bar = [Note(start + i * 96, 0, (i % 5,)) for i in range(8)]
        bass_bar = [Note(start + i * 192 + 48, 0, (i % 3,)) for i in range(4)]
        lead += lead_bar
        bass += bass_bar
        rhythm += lead_bar if bar % 2 else bass_bar
    return lead, bass, rhythm


def dot_chart():
    lines = ["[Song]", "{", "  Resolution = 192", "}", "[SyncTrack]", "{", "  0 = TS 4", "  0 = B 120000", "}",
             "[Events]", "{", '  0 = E "section Verse 1"', f'  {4 * BAR} = E "section Chorus 1"', "}"]
    for name, notes in zip(("ExpertSingle", "ExpertDoubleBass", "ExpertDoubleRhythm"), parts()):
        lines += [f"[{name}]", "{", *(f"  {n.tick} = N {n.lanes[0]} 0" for n in notes), "}"]
    return "\r\n".join(lines) + "\r\n"


@unittest.skipIf(np is None, "numpy not installed")
class RhythmAnalysisTests(unittest.TestCase):
    def test_bars_are_classified(self):
        chart = Chart(192, [(0, 120.0)], [(0, 4, 4)])
        rows, matched = R.analyse(chart, *parts())
        self.assertEqual([r["class"] for r in rows], ["follows_bass", "follows_lead"] * 4)
        self.assertEqual((rows[0]["bass_exact"], rows[1]["lead_exact"], rows[0]["f_lead"]), (1.0, 1.0, 0.0))
        self.assertEqual({m[3] for m in matched}, {0})

    def test_rest_both_and_own(self):
        self.assertEqual(R.classify(0, 0, 0), "rest")
        self.assertEqual(R.classify(4, 0.9, 0.85), "both")
        self.assertEqual(R.classify(4, 0.75, 1.0), "follows_bass")
        self.assertEqual(R.classify(4, 0.5, 0.6), "own")

    def test_whole_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            md5 = "a" * 32
            folder = data / "official" / "charts" / md5
            folder.mkdir(parents=True)
            (folder / "notes.chart").write_text(dot_chart(), encoding="utf-8", newline="")
            (data / "official" / "manifest.json").write_text(json.dumps(
                [{"md5": md5, "style": "neversoft", "name": "Synthetic", "artist": "Test",
                  "levels": {"rhythm": ["expert"]}}]))
            for split in ("rhythm", "dev", "final"):
                (data / "external" / split).mkdir(parents=True)
            with mock.patch.object(R.G, "DATA", data):
                result = R.main(["--json", str(data / "out" / "a.json"), "--workers", "1"])
            self.assertEqual(result["counts"]["used"], {"expert": {"train": 1}})
            stats = result["stats"]["neversoft"]["expert"]
            self.assertEqual(stats["class_share"]["follows_bass"], 0.5)
            self.assertEqual(set(stats["class_by_section"]), {"verse", "chorus"})
            rows = (data / "out" / "bars.jsonl").read_text().splitlines()
            self.assertEqual(len(rows), 8)


if __name__ == "__main__":
    unittest.main()
