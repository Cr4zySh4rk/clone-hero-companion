"""Extra official charts: which uploads count as official, fidelity checks, loaders and the A/B rules."""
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

ROOT = Path(__file__).resolve().parents[1]
if np is not None:
    for extra in (ROOT / "scripts" / "autochart", ROOT / "scripts" / "autochart" / "winkit"):
        sys.path.insert(0, str(extra))
    import ab_extra as AB
    import corpus as C
    import density_ref
    import fetch_official_extra as X
    import gen_data as G
    import official_extra as OX
    import train_reducer as TR

LEVELS = ("expert", "hard", "medium", "easy")


def write_chart(folder: Path, name="Song", artist="Band", charter="Harmonix", levels=LEVELS, notes=40) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["[Song]", "{", "  Resolution = 192", "}", "[SyncTrack]", "{", "  0 = TS 4", "  0 = B 120000", "}"]
    for diff in levels:
        for track in ("Single", "Drums"):
            lines += [f"[{diff.title()}{track}]", "{"]
            lines += [f"  {i * 384} = N {i % 3} 0" for i in range(notes)]
            lines.append("}")
    (folder / "notes.chart").write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    (folder / "song.ini").write_text(f"[song]\nname = {name}\nartist = {artist}\ncharter = {charter}\n",
                                     encoding="utf-8")


def upload(i, name="Song", artist="Band", charter="Harmonix", source="encore", pack="", gamesource="",
           parts=("guitar", "bass", "drums"), levels=LEVELS, album="") -> dict:
    return {"source": source, "id": f"{source}:{i}", "md5": f"{i:032x}" if source == "encore" else None,
            "artist": artist, "name": name, "album": album, "charter": charter, "pack": pack,
            "gamesource": gamesource, "url": "http://x", "length": 40.0, "levels": {p: list(levels) for p in parts}}


@unittest.skipIf(np is None, "needs numpy")
class Identify(unittest.TestCase):
    def style(self, **kw):
        return X.identify(upload(1, **kw))[1]

    def test_games_and_studios(self):
        for kw in ({"charter": "Harmonix"}, {"charter": "Harmonix Music Systems"}, {"charter": "Rock Band 3"},
                   {"charter": "", "gamesource": "rb2"}, {"charter": "", "pack": "Green Day: Rock Band"},
                   {"charter": "", "pack": "AC/DC Live: Rock Band Track Pack"}, {"charter": "", "gamesource": "gh2"},
                   {"charter": "Guitar Hero", "pack": "Guitar Hero II"},
                   {"charter": "", "pack": "Guitar Hero Encore: Rocks the 80s"}):
            self.assertEqual(self.style(**kw), "harmonix", kw)
        for kw in ({"charter": "Neversoft"}, {"charter": "", "pack": "Guitar Hero III: Legends of Rock"},
                   {"charter": "Guitar Hero", "pack": "Guitar Hero World Tour"}, {"charter": "Band Hero"},
                   {"charter": "", "gamesource": "gh5"}, {"charter": "Neversoft", "album": "Smash Hits"}):
            self.assertEqual(self.style(**kw), "neversoft", kw)

    def test_exclusions(self):
        for kw in ({"charter": "Neversoft", "pack": "Guitar Hero Smash Hits"},
                   {"charter": "", "pack": "Guitar Hero: Van Halen"}, {"charter": "", "pack": "Guitar Hero On Tour"},
                   {"charter": "", "pack": "Guitar Hero Live"}, {"charter": "", "pack": "DJ Hero"},
                   {"charter": "Harmonix", "gamesource": "rbn2"}, {"charter": "Rock Band Network"},
                   {"charter": "Harmonix, fixed by Someone"}, {"charter": "Neversoft + X"},
                   {"charter": "Guitar Hero custom"}, {"charter": "Harmonix style"},
                   {"charter": "Guitar Hero"}, {"charter": "Harmonix", "pack": "Guitar Hero III"},
                   {"charter": "", "album": "Greatest Hits"}):
            self.assertIsNone(self.style(**kw), kw)


@unittest.skipIf(np is None, "needs numpy")
class Select(unittest.TestCase):
    def test_exclusion_and_dedupe(self):
        rows = [upload(1, "Test Song"), upload(2, "Have It"),
                upload(3, "New", source="rhythmverse"), upload(4, "New", parts=("guitar",)), upload(5, "New"),
                upload(6, "Fan Thing", charter="Someone")]
        got = X.select(rows, X.keys_of("Band", "Have It"), lambda a, n, m=None: n == "Test Song")
        self.assertEqual([s["name"] for s in got["songs"]], ["New"])
        self.assertEqual([c["id"] for c in got["songs"][0]["candidates"]],
                         ["encore:5", "rhythmverse:3", "encore:4"])
        self.assertEqual(got["summary"]["removed"]["test song"], 1)
        self.assertEqual(got["summary"]["removed"]["already in the official set"], 1)

    def test_next_upload_when_one_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            song = {"candidates": [{**upload(i), "style": "harmonix"} for i in (1, 2)]}

            def fetch(r, _root):
                dest = root / "charts" / X.FC.dir_name(r)
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "song.ogg").write_bytes(b"x")
                return dest

            def check(folder, r, *_a):
                return (None, "bad") if r["id"] == "encore:1" else ({"ok": 1}, "")

            got, _size = X.get_song(song, root, {}, None, False, fetch=fetch, peers=lambda *a: None, check=check)
            self.assertEqual(got, "ok")
            first = root / "charts" / X.FC.dir_name(upload(1))
            self.assertTrue((first / "rejected.json").is_file())
            self.assertFalse((first / "song.ogg").exists())


@unittest.skipIf(np is None, "needs numpy")
class Fidelity(unittest.TestCase):
    def check(self, seconds=21.0, peers=(), p99=None, is_test=lambda *a: False, length=None, **chart):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_chart(folder, **chart)
            (folder / "song.ogg").write_bytes(b"x")
            row = {**upload(1), "game": "g", "style": "harmonix", "length": length or seconds}
            return X.check_song(folder, row, p99 or {}, is_test, list(peers), duration=lambda _p: seconds)

    def test_passes_with_the_official_row_schema(self):
        row, why = self.check(seconds=41.0)
        self.assertEqual(why, "")
        official = {"md5", "style", "artist", "name", "charter", "song_length", "diffs", "instruments", "levels",
                    "files", "charts", "stems"}
        self.assertLessEqual(official | {"game", "source", "check", "dir"}, set(row))
        self.assertEqual(row["stems"], ["song.ogg"])

    def test_rejections(self):
        for why, kw in (("missing difficulties", {"levels": ("expert",)}),
                        ("chart and audio lengths differ", {"seconds": 20.0}),
                        ("community name in the charter credit", {"charter": "Harmonix, fixed by X"}),
                        ("note count far from the song's other uploads",
                         {"peers": [{"guitar": 100}, {"guitar": 102}]}),
                        ("test song", {"is_test": lambda *a: True})):
            self.assertEqual(self.check(**{"seconds": 41.0, **kw}), (None, why), kw)
        self.assertEqual(self.check(seconds=41.0, peers=[{"guitar": 100}])[1], "")    # one other upload: no verdict
        with mock.patch.object(X, "rates_of", return_value={"guitar-expert": 0.2}):
            self.assertIn("99 %", self.check(seconds=41.0, p99={"guitar-expert": 0.1})[1])
            self.assertEqual(self.check(seconds=41.0, p99={"guitar-expert": 0.25})[1], "")


@unittest.skipIf(np is None, "needs numpy")
class Loaders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = data = Path(tmp.name)
        for split in ("dev", "final", "rhythm"):
            (data / "external" / split).mkdir(parents=True)
        dev = data / "external" / "dev" / "abc"
        write_chart(dev, name="Test Song", artist="Band")
        (dev / "meta.json").write_text(json.dumps({"md5": "abc", "style": "harmonix", "name": "Test Song",
                                                   "artist": "Band"}))
        (data / "charts").mkdir()
        (data / "official" / "charts").mkdir(parents=True)
        (data / "official" / "manifest.json").write_text("[]")
        rows = []
        for i, name in enumerate(("Extra One", "Test Song")):
            write_chart(data / "official_extra" / "charts" / f"encore-{i}", name=name, charter="Guitar Hero")
            rows.append({"id": f"encore:{i}", "dir": f"encore-{i}", "md5": f"{i:032x}", "style": "neversoft",
                         "name": name, "artist": "Band", "levels": {"guitar": list(LEVELS)}})
        (data / "official_extra" / "manifest.json").write_text(json.dumps(rows))
        for target, name, value in ((G, "DATA", data), (G, "CACHE", data / "cache"), (C, "OFFICIAL", data / "official")):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def env(self, value):
        return mock.patch.dict(os.environ, {"CHC_AC_OFFICIAL_EXTRA": value})

    def test_only_when_switched_on(self):
        with self.env("0"):
            self.assertEqual(C.official_charts(), [])
            self.assertEqual(list(density_ref.official_charts()), [])
        with self.env("1"):
            songs = C.official_charts()
            self.assertEqual([(s["title"], s["style"]) for s in songs], [("extraone", "neversoft")])
            self.assertEqual(C.official_charts(extra=False), [])
            self.assertEqual([s for s, _m, _c in density_ref.official_charts()], ["neversoft"])
            self.assertEqual([s["style"] for s in TR.extra_songs()], ["neversoft"])
            with self.assertRaises(SystemExit):
                C.build(songs[0])                        # never into the official cache

    def test_cache_keys(self):
        with self.env("1"):
            key = OX.songs()[0]["key"]
            OX.cache_dir().mkdir(parents=True)
            (OX.cache_dir() / f"{key}.json").write_text("{}")
            (OX.cache_dir() / "oxt-gone.json").write_text("{}")
            self.assertEqual(OX.cached_keys(), {key})


def arm(f=0.8, lanes=0.3, red=0.6, nps=1.0, chord=0.2, broken=0, sus=0.15):
    parts, gen = {}, {"violations": {"output": 0}}
    for inst in ("drums", "bass", "guitar"):
        for diff in LEVELS:
            parts[f"hybrid-vs-all {inst} {diff}"] = {"F": f, "lanes": lanes, "nps": nps, "chord": chord, "sus": sus}
        for diff in LEVELS[1:]:
            gen[f"all/{inst}-{diff}-from-official-expert"] = {"onset_F": red}
    return gen, {"parts": parts, "violations": {"hybrid guitar expert out": {"crowded": broken, "notes": 100}}}


@unittest.skipIf(np is None, "needs numpy")
class Verdict(unittest.TestCase):
    def test_rules(self):
        base = arm()
        for want, other in (("pass", arm(f=0.806)), ("pass", arm(lanes=0.311)), ("pass", arm(red=0.611)),
                            ("no accuracy gain", arm(f=0.804)),
                            ("no accuracy gain", arm(f=0.82, lanes=0.29)),        # a gain, but lanes fell
                            ("accepted with drift", arm(f=0.81, sus=0.2)),
                            ("accepted with drift", arm(f=0.81, nps=1.15)),
                            ("reject", arm(f=0.81, nps=1.25)), ("reject", arm(f=0.81, chord=0.25)),
                            ("reject", arm(f=0.81, broken=1))):
            self.assertEqual(AB.judge(base, other)["verdict"], want, other[1]["parts"]["hybrid-vs-all bass expert"])

    def test_logged_settings_and_missing_base_files(self):
        log = "=== 2026-12-26 10:00:00 ab_official_beat: py.exe -u D:\\a\\train_nets.py beat --steps 40000\n"
        self.assertEqual(AB.logged_args(log, "ab_official_beat"), ["beat", "--steps", "40000"])
        with tempfile.TemporaryDirectory() as tmp:
            source, new, shipped, dest = (Path(tmp) / n for n in ("source", "new", "shipped", "dest"))
            for d in (source, new, shipped):
                d.mkdir()
                for name in AB.FILES:
                    (d / name).write_text(f"{d.name} {name}")
            for net in ("drums", "bass", "guitar"):
                (source / f"{net}.pt").write_text("x")
            notes = AB.compose_base(source, new, shipped, dest)
            self.assertEqual((dest / "beat.onnx").read_text(), "new beat.onnx")      # never trained in source
            self.assertEqual((dest / "bass.onnx").read_text(), "source bass.onnx")
            self.assertIn("beat.onnx", notes[0])


if __name__ == "__main__":
    unittest.main()
