"""Community charts in training: who gets in, the sync check, weighting, and the A/B rules. Synthetic data."""
import json
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

try:
    import numpy as np
except ImportError:                                      # pragma: no cover
    np = None
try:
    import torch
except ImportError:                                      # pragma: no cover
    torch = None

ROOT = Path(__file__).resolve().parents[1]
if np is not None:
    for extra in (ROOT / "scripts" / "autochart", ROOT / "scripts" / "autochart" / "winkit"):
        sys.path.insert(0, str(extra))
    import ab_compare as AB
    import community as CM
    import corpus as C
    import gen_data as G
    import merge_weave as MW
    import style_guard as SG
    import sync_check as S

SR = 44100


def chart_file(folder: Path, name: str, artist: str, times, charter: str = "Someone") -> None:
    """notes.chart at 120 bpm (384 ticks a second) with Expert guitar, bass and drums on ``times``."""
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["[Song]", "{", "  Resolution = 192", "}", "[SyncTrack]", "{", "  0 = TS 4", "  0 = B 120000", "}"]
    for section in ("ExpertSingle", "ExpertDoubleBass", "ExpertDrums"):
        lines += [f"[{section}]", "{"]
        for i, t in enumerate(times):
            tick = int(round(t * 384))
            lines.append(f"  {tick} = N {i % 3} 40")
            if section != "ExpertDrums":
                lines.append(f"  {tick} = N {i % 3 + 1} 40")          # a chord, held
        lines.append("}")
    (folder / "notes.chart").write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    (folder / "song.ini").write_text(f"[song]\nname = {name}\nartist = {artist}\ncharter = {charter}\n",
                                     encoding="utf-8")


def clicks(times, seconds: float, shift: float = 0.0, seed: int = 0) -> "np.ndarray":
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 0.002, int(seconds * SR)).astype(np.float32)
    burst = (rng.normal(0, 0.5, 600) * np.exp(-np.arange(600) / 120)).astype(np.float32)
    for t in times:
        i = int(round((t + shift) * SR))
        if 0 <= i < len(x) - 600:
            x[i:i + 600] += burst
    return x


def write_wav(path: Path, mono) -> None:
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((np.clip(mono, -1, 1) * 32767).astype("<i2").tobytes())


def beat_times(seconds: float = 24.0, seed: int = 3):
    """Irregular 8th-note positions, so that only one lag can line up."""
    rng = np.random.default_rng(seed)
    grid = np.arange(2.0, seconds - 2.0, 0.25)
    return grid[rng.random(len(grid)) < 0.55]


class World(unittest.TestCase):
    """A data folder with one dev, final and rhythm song, and a cache folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data, self.cache = Path(tmp.name) / "data", Path(tmp.name) / "cache"
        (self.data / "charts").mkdir(parents=True)
        for split, name, artist in (("dev", "Dev Song", "The Devs"), ("final", "Final Song", "Finals"),
                                    ("rhythm", "Rhythm Song", "Rhythms")):
            folder = self.data / "external" / split / (split[0] * 32)
            chart_file(folder, name, artist, [1, 2], charter="Harmonix")
            (folder / "meta.json").write_text(json.dumps(
                {"name": name, "artist": artist, "style": "harmonix", "md5": split[0] * 32}))
        for target, value in ((("DATA"), self.data), (("CACHE"), self.cache)):
            patcher = mock.patch.object(G, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.env(CHC_AC_COMMUNITY="0", CHC_AC_COMMUNITY_WEIGHT="", CHC_AC_COMMUNITY_MAX_VIOL="")
        self.rows = []

    def env(self, **values):
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, key: str, name: str, artist: str = "Band", times=(1, 2, 3), **row) -> Path:
        folder = CM.root() / "charts" / key
        chart_file(folder, name, artist, times)
        (folder / "source.json").write_text("{}")
        self.rows.append({"dir": key, "name": name, "artist": artist, "md5": None, "violations": {"guitar": 0.0},
                          "timing_ok": True, "has_rhythm": False, "source": "encore", **row})
        CM.manifest_path().write_text(json.dumps(self.rows))
        return folder


@unittest.skipIf(np is None, "numpy not installed")
class Eligibility(World):
    def test_test_songs_and_problem_charts_stay_out(self):
        self.add("good", "Good Song")
        self.add("dev", "Dev Song (Live)", "The Devs")
        self.add("dev2", "Dev Song", "Devs feat. Someone")
        self.add("fin", "Final Song - Remastered 2011", "Finals")
        self.add("rhy", "rhythm song", "RHYTHMS")
        self.add("md5", "Renamed", "Other", md5="d" * 32)
        self.add("viol", "Crowded", violations={"guitar": 0.04})
        self.add("late", "Late", timing_ok=False)
        self.add("new", "Unchecked", timing_ok=None)
        self.assertEqual([s["key"] for s in CM.eligible()], ["com-good"])
        self.assertEqual({s["key"] for s in CM.eligible(need_sync=False)}, {"com-good", "com-new"})

    def test_no_guard_no_community(self):
        self.add("good", "Good Song")
        with mock.patch.object(G, "external_songs", side_effect=FileNotFoundError):
            with self.assertRaises(FileNotFoundError):
                CM.eligible()
        with self.assertRaises(SystemExit):
            CM.eligible(tests=CM.TestSongs([]))


@unittest.skipIf(np is None, "numpy not installed")
class OfficialOnlyLoaders(World):
    def test_frets_reducer_density_never_see_community(self):
        import density_ref
        import train_frets
        import train_reducer
        official = self.data / "official"
        chart_file(official / "charts" / "a", "Real", "Band", [1, 2], charter="Harmonix")
        chart_file(official / "charts" / "b", "Sneaky", "Band", [1, 2], charter="Harmonix")
        (official / "charts" / "b" / "source.json").write_text("{}")       # fetched by the community fetcher
        (official / "manifest.json").write_text(json.dumps(
            [{"md5": m, "style": "harmonix", "name": n} for m, n in (("a", "Real"), ("b", "Sneaky"))]))
        self.assertEqual([m for _s, m, _c in density_ref.official_charts()], ["a"])
        self.assertEqual([s["folder"].name for s in train_reducer.index_songs(official / "charts")], ["a"])
        with mock.patch.object(C, "OFFICIAL", official):
            self.assertEqual([s["folder"].name for s in C.official_charts()], ["a"])
        folder = self.add("x", "Community")
        self.assertTrue(CM.is_community(folder))
        with self.assertRaises(SystemExit):
            train_frets.conventions([{"folder": folder, "style": "harmonix"}])
        corpus = self.cache / "corpus"
        corpus.mkdir(parents=True)
        ex = {"x": np.zeros((3, 4)), "root": np.array([0, 1, 2]), "shape": np.array([0, 1, 2])}
        C.save_frets(corpus, "off-1", "bass", ex, False, False)
        C.save_frets(corpus, "com-x", "bass", ex, False, True)          # even misplaced, it is not matched
        C.save_frets(corpus, "com-x", "bass", ex, True, True)
        with mock.patch.object(C, "DIR", corpus):
            self.assertEqual(train_frets.corpus_examples("bass")[3], 1)

    def test_community_cache_has_onsets_only(self):
        times = beat_times(14.0)
        folder = self.add("x", "Community", times=times)
        song = CM.eligible()[0]
        audio = np.stack([clicks(times, 14.0)] * 2)
        roles = {r: audio for r in ("drums", "bass", "guitar", "backing")}
        dest = CM.cache_dir()
        dest.mkdir(parents=True)
        with self.assertRaises(SystemExit):
            C.build(song, audio=roles, community=True)                  # never into the official corpus
        self.assertTrue(C.build(song, dest, audio=roles, community=True))
        self.assertTrue(folder.is_dir())
        lab = np.load(dest / "com-x.lab.npz")
        self.assertEqual(set(lab["bass.lanes"]) | set(lab["guitar.lanes"]), {1})
        np.testing.assert_array_equal(lab["guitar.on"], lab["guitar.off"])
        self.assertEqual(list(dest.glob("*.fret-*")), [])
        self.assertEqual(set(np.load(dest / "com-x.cfret-bass.npz")["shape"]), {-1})

        if torch is None:
            return
        import train_nets as T
        self.env(CHC_AC_COMMUNITY="1", CHC_AC_COMMUNITY_WEIGHT="0.5")
        corpus = self.cache / "corpus"
        corpus.mkdir()
        with mock.patch.object(C, "DIR", corpus), mock.patch.object(T, "_community_keys", None):
            songs = T.corpus_songs("guitar", {})
            self.assertEqual([(s.key, s.weight) for s in songs], [("com-x", 0.5)])
            self.assertGreater(songs[0].m[:, 0].sum(), 0)
            self.assertEqual(int(songs[0].m[:, 1:].sum()), 0)           # no chord / sustain / open targets
            self.env(CHC_AC_COMMUNITY="0")
            self.assertEqual(T.corpus_songs("guitar", {}), [])

    @unittest.skipIf(torch is None, "torch not installed")
    def test_weighting(self):
        import train_nets as T
        song = lambda frames, weight: type("S", (), {"frames": frames, "weight": weight})()
        np.testing.assert_allclose(T.song_probabilities([song(1000, 1.0), song(1000, 0.5)]), [2 / 3, 1 / 3])
        np.testing.assert_allclose(T.song_probabilities([song(90000, 1.0), song(36000, 1.0)]), [0.5, 0.5])


@unittest.skipIf(np is None, "numpy not installed")
class SyncCheck(World):
    def test_synthetic_offsets(self):
        times = beat_times()
        for shift, why in ((0.0, ""), (0.025, ""), (0.08, "offset"), (-0.1, "offset"), (0.25, "offset"),
                           (0.33, "offset")):
            m = S.measure(clicks(times, 24.0, shift), times)
            self.assertEqual(S.judge(m), why, (shift, m))
            if abs(shift) <= 0.15:
                self.assertAlmostEqual(m["lag_ms"], shift * 1000, delta=15)
        noise = np.random.default_rng(1).normal(0, 0.1, 24 * SR)
        self.assertEqual(S.judge(S.measure(noise, times)), "weak_peak")
        self.assertEqual(S.judge(S.measure(noise, times[:5])), "too_short")
        self.assertEqual(S.judge(S.measure(clicks(times, 24.0, 0.05), times), zero_ms=20.0), "")

    def test_tempo_drift(self):
        times = beat_times(36.0)
        late = np.where(times > 24, times + 0.1, times)
        self.assertEqual(S.judge(S.measure(clicks(late, 36.0), times)), "drift")

    def test_manifest_gets_timing_ok(self):
        import shutil
        if not (os.environ.get("CHC_FFMPEG") or shutil.which("ffmpeg")):
            self.skipTest("ffmpeg not installed")
        times = beat_times()
        for key, shift in (("on", 0.0), ("off", 0.09)):
            folder = self.add(key, key, times=times, timing_ok=None)
            write_wav(folder / "song.wav", clicks(times, 24.0, shift))
        report = S.check_manifest()
        self.assertEqual({r["dir"]: r["timing_ok"] for r in CM.manifest()}, {"on": True, "off": False})
        self.assertEqual(report["verdicts"], {"ok": 1, "offset": 1})


@unittest.skipIf(np is None, "numpy not installed")
class Rules(unittest.TestCase):
    def test_timing_verdict(self):
        results = lambda d, b, g: {f"all/{i}": {"onset_F": v}
                                   for i, v in zip(("drums", "bass", "guitar"), (d, b, g))}
        base = results(0.9, 0.85, 0.8)
        self.assertTrue(AB.verdict(base, results(0.906, 0.856, 0.806))["community_better"])
        self.assertTrue(AB.verdict(base, results(0.915, 0.846, 0.806))["community_better"])
        self.assertFalse(AB.verdict(base, results(0.93, 0.844, 0.83))["community_better"])    # one drops too far
        self.assertFalse(AB.verdict(base, results(0.904, 0.854, 0.804))["community_better"])  # too little
        with self.assertRaises(ValueError):
            AB.verdict(base, {})

    def test_style_guard_rejects_only_overcharting(self):
        status = lambda label, b, **kw: SG.judge({label: (1.0, b)}, **kw)["status"]
        self.assertEqual(status("NPS", 1.08), SG.PASS)
        self.assertEqual(status("NPS", 1.15), SG.DRIFT)
        self.assertEqual(status("NPS", 1.25), SG.REJECT)
        self.assertEqual(status("chord share", 0.5), SG.DRIFT)                  # simpler is kept
        self.assertEqual(status("open share", 2.0), SG.DRIFT)                   # not an overcharting measure
        self.assertEqual(status("NPS", 1.0, violations=1), SG.REJECT)
        self.assertEqual(status("NPS", 1.0, gain_ok=False), SG.NO_GAIN)
        self.assertEqual(status("NPS", 1.5, gain_ok=False), SG.REJECT)
        self.assertEqual(SG.judge({"chord share": (0.0, 0.004)})["status"], SG.PASS)

    def test_fret_verdict(self):
        def results(lanes, nps=1.0, broken=0):
            row = {"lanes": lanes, "chord": 0.2, "change": 0.5, "big": 0.1, "frets_2bar": 3.0, "nps": nps,
                   "open": 0.05}
            return {"parts": {f"hybrid-vs-all {i} expert": dict(row) for i in ("bass", "guitar")},
                    "violations": {f"hybrid {i} {d} out": {"notes": 100, "crowded": broken}
                                   for i in ("bass", "guitar") for d in ("expert", "easy")}}
        base = results(0.30)
        judge = lambda other: AB.fret_verdict(base, other)["bass"]
        self.assertEqual((judge(results(0.32))["status"], judge(results(0.32))["adopt"]), (SG.PASS, True))
        self.assertEqual(judge(results(0.305))["status"], SG.NO_GAIN)
        self.assertEqual(judge(results(0.32, nps=0.7))["status"], SG.DRIFT)
        self.assertEqual(judge(results(0.32, nps=1.3))["status"], SG.REJECT)
        self.assertEqual(judge(results(0.32, broken=1))["status"], SG.REJECT)
        self.assertIn("accepted with drift",
                      "\n".join(AB.fret_lines(AB.fret_verdict(base, results(0.32, nps=0.7)))))

    def test_weave_merge(self):
        official = {"chord_rate": 0.4, "nps_cap": 8.0, "lane_shift": {"0": 1.0}}
        community = {"chord_rate": 0.46, "nps_cap": 14.0, "lane_shift": {"0": 0.9, "-1": 0.1}}
        merged, _log = MW.merge(official, community)
        self.assertEqual(merged["nps_cap"], 8.0)                                # far apart: official
        self.assertAlmostEqual(merged["chord_rate"], 0.42)
        self.assertAlmostEqual(merged["lane_shift"]["-1"], 0.0333, places=3)

        def measure(model):
            rate = model["render"]["chord_rate"]
            return {"nps_ratio": model["render"]["nps_cap"] / 8, "chord": rate, "fret_change": 0.5,
                    "big_jumps": 0.1, "switches_per_bar": 0.1, "violations": 0}

        base = {"render": {"chord_rate": 0.38, "nps_cap": 8.0, "lane_shift": {"0": 1.0}}}
        model, log = MW.guard(base, {"chord_rate": 0.4}, {"chord_rate": 0.6}, measure)
        self.assertEqual(model["render"]["chord_rate"], 0.4)                    # blend overcharts
        model, log = MW.guard(base, {"nps_cap": 11.0}, {"nps_cap": 12.0}, measure)
        self.assertEqual(model["render"]["nps_cap"], 8.0)                       # both do: current stays
        model, log = MW.guard(base, {}, {"chord_rate": 0.3}, measure)
        self.assertEqual(model["render"]["chord_rate"], 0.3)
        self.assertTrue(any("accepted with drift: chord share" in line for line in log))


@unittest.skipIf(np is None, "numpy not installed")
class Orchestration(unittest.TestCase):
    def test_arms_and_official_signatures(self):
        import pipeline as P
        cfg = json.loads((ROOT / "scripts/autochart/winkit/commands.json").read_text(encoding="utf-8"))
        values = {k: str(v) for k, v in cfg["vars"].items()}
        values.update(py="py", app="a", kit="k", winkit="w", data="d", work="x", models="m", EXTRA_args="")
        steps = {s["name"]: s for job in cfg["jobs"].values() for s in job}
        for job in ("ab_community", "ab_separator", "ab_frets"):
            for s in cfg["jobs"][job]:
                env = s.get("env", {})
                if "_official" in s["name"]:
                    self.assertEqual((env.get("CHC_AC_COMMUNITY"), env.get("CHC_AC_COMMUNITY_FRETS", "0")),
                                     ("0", "0"), s["name"])
                self.assertNotIn("models_new", json.dumps(env))
        for task in ("beat", "drums", "bass", "guitar"):
            a, b = steps[f"ab_official_{task}"], steps[f"ab_community_{task}"]
            self.assertEqual((a["cmd"], b["cmd"]), (steps[f"train_{task}"]["cmd"],) * 2)    # same steps
        with mock.patch.dict(os.environ, {"CHC_AC_COMMUNITY": "0"}), \
                mock.patch.object(P, "community_signature", return_value=["changed"]):
            self.assertNotIn("changed", P.step_signature(steps["train_beat"], cfg, values, []))
            self.assertNotIn("changed", P.step_signature(steps["ab_official_beat"], cfg, values, []))
            self.assertIn("changed", P.step_signature(steps["ab_community_beat"], cfg, values, []))


if __name__ == "__main__":
    unittest.main()
