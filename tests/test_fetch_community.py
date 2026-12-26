import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "autochart"))
import fetch_community as C                                      # noqa: E402
from chcompanion.autochart import chartio                        # noqa: E402

NONE = (set(), set())


def row(i, source="rhythmverse", avg=4.8, votes=50, downloads=2000, thanks=50, **kw):
    base = {"source": source, "id": f"{source[:2]}:{i}", "md5": None, "artist": f"Artist {i}", "name": f"Song {i}",
            "album": "", "charter": "Good Charter", "length": 200.0, "diffs": {"guitar": 3},
            "levels": {"guitar": ["expert"]}, "has_stems": None, "avg_rating": avg, "votes": votes,
            "thanks": thanks, "downloads": downloads, "uploaded": "", "pack": "", "gamesource": "original",
            "phrase": "", "url": "u", "page": "p"}
    if source == "encore":
        base.update(avg_rating=None, votes=None, thanks=None, downloads=None, md5=f"{i:032x}")
    return {**base, **kw}


def cfg(**kw):
    return {**C.CONFIG, "min_charter_charts": 1, "min_downloads_percentile": 0, **kw}


def ids(result):
    return [r["id"] for r in result["selected"]]


class Filters(unittest.TestCase):
    def test_official(self):
        for text in ("Harmonix", "HMX", "Neversoft", "Rock Band 3 DLC", "Guitar Hero III", "RBN", "rb3"):
            self.assertTrue(C.is_official(row(1, charter=text), C.CONFIG), text)
        self.assertFalse(C.is_official(row(1, charter="Herbert"), C.CONFIG))

    def test_machine_made(self):
        for kw in ({"charter": "AutoChart"}, {"charter": "AI"}, {"charter": "Clone Hero Companion"},
                   {"pack": "Onyx conversions"}, {"phrase": "auto-generated chart"}):
            self.assertTrue(C.is_auto(row(1, **kw), C.CONFIG), kw)
        for kw in ({"charter": "Kai"}, {"name": "Autobahn"}, {"name": "Automatic"}, {"charter": "Aiden"}):
            self.assertFalse(C.is_auto(row(1, **kw), C.CONFIG), kw)

    def test_hard_bar(self):
        self.assertEqual((C.CONFIG["min_votes"], C.CONFIG["min_avg_rating"]), (20, 4.5))
        rows = [row(1, avg=5.0, votes=1), row(2, avg=4.6, votes=20), row(3, avg=4.5, votes=500),
                row(4, avg=4.9, votes=19), row(5, avg=None, votes=None, thanks=900), row(6, downloads=50)]
        got = C.select(rows, *NONE, cfg())
        self.assertEqual(ids(got), ["rh:2"])
        self.assertEqual(got["summary"]["removed"]["below_the_bar"], 5)

    def test_thanks_stand_in_is_opt_in(self):
        rows = [row(1, avg=None, votes=None, thanks=20), row(2, avg=None, votes=None, thanks=19)]
        self.assertEqual(ids(C.select(rows, *NONE, cfg())), [])
        self.assertEqual(ids(C.select(rows, *NONE, cfg(liked_by="thanks"))), ["rh:1"])

    def test_ranking_prefers_evidence(self):
        self.assertGreater(C.wilson(90, 100), C.wilson(1, 1))
        got = C.select([row(1, votes=20), row(2, votes=400)], *NONE, cfg())
        self.assertEqual(ids(got), ["rh:2", "rh:1"])

    def test_download_percentile(self):
        rows = [row(i, downloads=d) for i, d in enumerate((100, 200, 300, 400))]
        self.assertEqual(C.download_bar(rows, cfg(min_downloads_percentile=50)), 300)

    def test_encore_needs_evidence(self):
        liked = [row(i, charter="Star") for i in range(5)]
        weak = [row(30 + i, charter="Meh", avg=4.0) for i in range(5)]
        rows = liked + weak + [row(10, "encore", charter="Star"), row(11, "encore", charter="Meh"),
                               row(12, "encore", charter="Solo", artist="Artist 20", name="Song 20"),
                               row(20, charter="Solo")]
        got = C.select(rows, *NONE, cfg(), target=100)
        self.assertIn("en:10", ids(got))                                # vouched-for charter
        self.assertNotIn("en:11", ids(got))                             # charts under the bar don't vouch
        self.assertEqual(len({"en:12", "rh:20"} & set(ids(got))), 1)    # same chart on both: kept once
        self.assertEqual(got["summary"]["removed"]["no_like_evidence"], 1)
        only = C.select([row(1, "encore")], *NONE, cfg(trusted_charters=["good charter"]))
        self.assertEqual(ids(only), ["en:1"])

    def test_established_charter(self):
        got = C.select([row(1)], *NONE, cfg(min_charter_charts=10))
        self.assertEqual(got["summary"]["removed"]["charter_not_established"], 1)

    def test_test_songs_excluded(self):
        keys = {C.song_key("The Band", "Tune")}
        rows = [row(1, artist="Band", name="Tune (Live)"), row(2, "encore", artist="the band", name="TUNE"), row(3)]
        got = C.select(rows, set(), keys, cfg(trusted_charters=["Good Charter"]))
        self.assertEqual(ids(got), ["rh:3"])

    def test_missing_test_list_aborts(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(SystemExit):
            C.test_and_official(Path(d))

    def test_length_and_expert(self):
        got = C.select([row(1, length=30), row(2, length=900), row(3, levels={"guitar": ["easy"]})], *NONE, cfg())
        self.assertEqual(ids(got), [])

    def test_dedupe_quota_and_reserve(self):
        both = {"guitar": ["expert"], "rhythm": ["expert"]}
        rows = [row(1, votes=300), row(2, votes=200), row(3, votes=20, levels=both),
                row(4, votes=400, artist="Artist 3", name="Song 3")]
        got = C.select(rows, *NONE, cfg(), target=2, rhythm_quota=1)
        self.assertEqual(ids(got), ["rh:3", "rh:1"])
        self.assertEqual([r["id"] for r in got["reserve"]], ["rh:2"])
        self.assertEqual(got["summary"]["removed"]["duplicates"], 1)


class Fetching(unittest.TestCase):
    def test_enumerate_resumes_and_limits(self):
        calls = []

        def page(n):
            calls.append(n)
            return ([{"id": f"x{n}"}], 249) if n < 4 else ([], 0)     # a short page is not the end

        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(len(C.enumerate_source("encore", page, Path(d), max_pages=1)), 1)
            self.assertEqual(len(C.enumerate_source("encore", page, Path(d))), 3)
            self.assertEqual(calls, [1, 2, 3, 4])
            C.enumerate_source("encore", page, Path(d))
            self.assertEqual(calls, [1, 2, 3, 4, 3, 4])      # only the last page and what follows

    def test_robots(self):
        with mock.patch.object(C, "urlopen", lambda *a, **k: io.BytesIO(b"User-agent: *\nDisallow: /\n")):
            self.assertFalse(C.rhythmverse_ok(False))
            self.assertTrue(C.rhythmverse_ok(True))

    def test_download_replaces_failures_and_stops_at_target(self):
        def fetch(r, out):
            if r["id"] == "rh:1":
                raise IOError("gone")
            d = out / C.dir_name(r)
            d.mkdir()
            (d / "source.json").write_text("{}")
            return d

        with tempfile.TemporaryDirectory() as d:
            got = C.download([row(i) for i in range(1, 6)], Path(d), 2, workers=1, keep_free_gb=0, fetch=fetch)
            self.assertEqual((got["downloaded"], list(got["failed"])), (2, ["rh:1"]))
            self.assertFalse((Path(d) / "rh_4").exists())


class Check(unittest.TestCase):
    notes = [chartio.Note(192 * i, 0, (i % 5,)) for i in range(40)]

    def song(self, root, notes, rhythm=False, **ini):
        d = Path(root) / "s"
        d.mkdir()
        chartio.write_chart(d / "notes.chart", chartio.Chart(192, [(0, 120.0)], [(0, 4, 4)], [],
                                                             {("guitar", "expert"): notes}))
        if rhythm:
            text = (d / "notes.chart").read_bytes().decode()
            body = text[text.index("[ExpertSingle]"):].replace("ExpertSingle", "ExpertDoubleRhythm")
            (d / "notes.chart").write_bytes((text + body).encode())
        (d / "song.ini").write_text(C._ini_text({"artist": "A", "name": "N", "charter": "Someone", **ini}))
        (d / "song.ogg").write_bytes(b"x")
        (d / "source.json").write_text(json.dumps(row(1, length=60.0)))
        return d

    def run_check(self, notes, seconds=60.0, excluded=NONE, **kw):
        with tempfile.TemporaryDirectory() as root:
            return C.check_song(self.song(root, notes, **kw), C.CONFIG, excluded, lambda p: seconds)

    def test_good_chart_with_rhythm(self):
        got, _info = self.run_check(self.notes, rhythm=True)
        self.assertEqual(got["use_for"], ["timing", "rhythm"])
        self.assertIsNone(got["timing_ok"])
        self.assertEqual(got["violations"], {"guitar": 0.0, "rhythm": 0.0})

    def test_rejects(self):
        crowded = [chartio.Note(8 * i, 0, (i % 5,)) for i in range(400)]
        self.assertEqual(self.run_check(crowded)[1]["reason"], "violations")
        self.assertEqual(self.run_check(self.notes, seconds=5.0)[1]["reason"], "length_mismatch")
        self.assertEqual(self.run_check(self.notes, seconds=90.0)[1]["reason"], "length_mismatch")
        self.assertEqual(self.run_check(self.notes, charter="Harmonix")[1]["reason"], "official")
        hidden = (set(), {C.song_key("A", "N")})
        self.assertEqual(self.run_check(self.notes, excluded=hidden)[1]["reason"], "test_or_official_song")


if __name__ == "__main__":
    unittest.main()
