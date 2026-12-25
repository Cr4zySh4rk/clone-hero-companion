"""The Auto-chart feature of the app: routes, the job and what it writes. The generator itself is faked."""
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import chcompanion
from chcompanion.align import ffmpeg_path
from chcompanion.app import Companion, serve
from chcompanion.autochart import chartio, models, service
from chcompanion.autochart.chartio import Chart, Note
from chcompanion.jobs import Job
from chcompanion.library import Library
from chcompanion.process import run
from chcompanion.sng import open_sng, write_sng
from chcompanion.sources import spotify
from chcompanion.store import Store

try:
    from chcompanion.autochart import generate
except ImportError:  # numpy not installed
    generate = None


def notes(step=192, n=64, lanes=(0, 1, 2, 3)):
    return [Note(i * step, 0, (lanes[i % len(lanes)],)) for i in range(n)]


def guitar_chart(extra=None) -> Chart:
    parts = {("guitar", "expert"): notes()}
    parts.update(extra or {})
    return Chart(192, [(0, 120.0)], [(0, 4, 4)], [], parts)


class FakeGenerate:
    def __init__(self):
        self.calls = []

    def __call__(self, audio=None, stems=None, instruments=chartio.INSTRUMENTS, style="harmonix",
                 difficulties=chartio.DIFFICULTIES, split_guitar=False, timeline=None, delay=0.0, progress=None, **kw):
        self.calls.append(dict(audio=audio, stems=stems, instruments=tuple(instruments), style=style,
                               difficulties=tuple(difficulties), split_guitar=split_guitar, timeline=timeline,
                               delay=delay))
        for message in ("Reading audio", "Separating instruments", "Finding the beat", "Done"):
            progress(0.5, message)
        chart = Chart(timeline.resolution, list(timeline.tempos)) if timeline else Chart(192, [(0, 120.0)])
        for inst in instruments:
            for diff in difficulties:
                chart.parts[(inst, diff)] = notes(chart.resolution)
        chart.rhythm = {d: notes(chart.resolution, lanes=(2, 3)) for d in difficulties} if split_guitar else {}
        return chart


@unittest.skipUnless(generate and ffmpeg_path(), "needs numpy and ffmpeg")
class AppCase(unittest.TestCase):
    beta = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)     # the library's background scan may still write
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.songs = root / "Songs"
        self.songs.mkdir()
        self.fake = FakeGenerate()
        for p in (mock.patch.dict(os.environ, {"HOME": str(root), "XDG_CONFIG_HOME": str(root / "cfg"),
                                               "APPDATA": str(root / "cfg"), "CHC_ACCEPT_TERMS": "1",
                                               "CHC_NO_TELEMETRY": "1", "CHC_NO_POT": "1"}),
                  mock.patch.object(chcompanion, "BETA", self.beta),
                  mock.patch.object(generate, "generate", self.fake),
                  mock.patch.object(models, "available", models.path)):
            p.start()
            self.addCleanup(p.stop)
        self.wav = root / "tone.wav"
        run([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "sine=frequency=220:duration=2", str(self.wav)], check=True, capture_output=True)
        self.c = Companion(root, Library([self.songs]), Store(root / "store.json"), use_youtube=False,
                           use_lrclib=False, in_game=False)
        self.addCleanup(self.c.jobs.shutdown)

    def serve(self):
        srv = serve(self.c, "127.0.0.1", 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_address[1]}"

    def request(self, path, body=None, raw=None):
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, data=data), timeout=20) as r:
                out = r.read()
                return r.status, json.loads(out) if "json" in r.headers["Content-Type"] else out
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def folder_song(self, name="Band - Tune", chart=None, mid=False, audio=("song.ogg",), ini_extra=""):
        d = self.songs / name
        d.mkdir()
        (d / "song.ini").write_text(f"[song]\nname = Tune\nartist = Band\ncharter = Someone\ndiff_guitar = 3\n{ini_extra}",
                                    encoding="utf-8")
        chart = chart or guitar_chart()
        if mid:
            head = b"MThd\x00\x00\x00\x06\x00\x01\x00\x01\x00\xc0" + \
                b"MTrk\x00\x00\x00\x0b\x00\xff\x51\x03\x07\xa1\x20\x00\xff\x2f\x00"
            (d / "notes.mid").write_bytes(chartio.merge_into_mid(head, chart))
        else:
            chartio.write_chart(d / "notes.chart", chart)
        for a in audio:
            shutil.copyfile(self.wav, d / (Path(a).stem + ".wav"))
        return d

    def scan(self):
        self.c.libmgr.rescan()
        return {s.path.name: service.song_id(s) for s in self.c.library.songs}

    def do(self, body) -> Job:
        r = service.start(self.c, body)
        self.assertIn("job", r, r)
        self.c.jobs.start()
        job = self.c.jobs.jobs[r["job"]]
        end = time.time() + 30
        while job.status in ("queued", "running", "waiting") and time.time() < end:
            time.sleep(0.02)
        return job

    def library_job(self, sid, cells, output="copy", **kw) -> Job:
        return self.do({"source": "library", "id": sid, "cells": cells, "output": output, **kw})


ALL = ["easy", "medium", "hard", "expert"]


class PlanTests(unittest.TestCase):
    def test_only_guitar_offers_drums_and_bass_from_audio(self):
        todo = service.plan({"guitar": ["expert"]}, {"guitar": ALL, "bass": ALL, "drums": ["expert"]})
        self.assertEqual(todo["guitar"], {"reduce": ["easy", "medium", "hard"], "from": "expert", "audio": []})
        self.assertEqual(todo["bass"], {"reduce": [], "from": None, "audio": ALL})
        self.assertEqual(todo["drums"]["audio"], ["expert"])
        self.assertTrue(service.needs_separation(todo, set()))
        self.assertFalse(service.needs_separation(todo, {"bass", "drums"}))

    def test_existing_cells_are_never_made_again(self):
        self.assertEqual(service.plan({"guitar": ALL}, {"guitar": ALL}), {})
        todo = service.plan({"guitar": ["easy", "hard"]}, {"guitar": ALL})
        self.assertEqual(todo["guitar"], {"reduce": ["medium"], "from": "hard", "audio": ["expert"]})

    def test_intensity(self):
        chart = Chart(192, [(0, 120.0)])
        self.assertEqual(service.intensity("guitar", notes(384, 32), chart), 0)      # 1 note/s
        self.assertEqual(service.intensity("guitar", notes(48, 128), chart), 6)      # 8 notes/s
        self.assertEqual(service.intensity("drums", notes(96, 64), chart), 3)        # 4.06 notes/s


class LibraryTests(AppCase):
    def test_grid_detection(self):
        self.folder_song()
        sid = self.scan()["Band - Tune"]
        self.serve()
        code, info = self.request(f"/api/autochart/song/{sid}")
        self.assertEqual(code, 200)
        self.assertEqual(info["parts"], {"guitar": ["expert"], "bass": [], "drums": [], "rhythm": []})
        self.assertTrue(info["hasAudio"])
        self.assertEqual(info["stems"], [])

    def test_copy_keeps_the_original_and_holds_everything(self):
        d = self.folder_song(audio=("guitar", "drums", "song"))
        (d / "album.png").write_bytes(b"png")
        (d / "notes.chart.chc-backup").write_bytes(b"old")
        before = {p.name: p.read_bytes() for p in d.iterdir()}
        job = self.library_job(self.scan()["Band - Tune"], {"bass": ["expert"], "drums": ["expert", "easy"]})
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual({p.name: p.read_bytes() for p in d.iterdir()}, before)
        new = self.songs / "Band - Tune (Auto-chart)"
        self.assertEqual({p.name for p in new.iterdir()},
                         {"song.ini", "notes.chart", "album.png", "guitar.wav", "drums.wav", "song.wav"})
        chart = chartio.read_chart(new)
        self.assertEqual(chart.parts[("guitar", "expert")], notes())
        self.assertEqual(chart.difficulties("drums"), ["easy", "expert"])
        self.assertEqual(chart.difficulties("bass"), ["expert"])
        ini = chartio.read_song_ini(new)
        self.assertEqual((ini["diff_guitar"], ini["pro_drums"]), ("3", "True"))
        self.assertIn("diff_bass", ini)
        self.assertIn(service.CHARTER, ini["charter"])
        call = self.fake.calls[0]
        self.assertEqual(call["instruments"], ("bass", "drums"))
        self.assertEqual(sorted(call["stems"]), ["drums", "guitar"])
        self.assertEqual(call["timeline"].tempos, [(0, 120.0)])
        self.assertEqual(job.output, self.scan()[new.name])

    def test_in_place_backs_up_and_adds(self):
        d = self.folder_song()
        original = (d / "notes.chart").read_bytes()
        ini = (d / "song.ini").read_bytes()
        job = self.library_job(self.scan()["Band - Tune"], {"drums": ["expert"]}, "inplace")
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual((d / "notes.chart.chc-backup").read_bytes(), original)
        self.assertEqual((d / "song.ini.chc-backup").read_bytes(), ini)
        self.assertEqual(set(chartio.read_chart(d).parts), {("guitar", "expert"), ("drums", "expert")})
        self.assertEqual(len(list(self.songs.iterdir())), 1)

    def test_lower_difficulties_need_no_audio_generation(self):
        d = self.folder_song(audio=())
        job = self.library_job(self.scan()["Band - Tune"], {"guitar": ["easy", "medium", "hard"]}, "inplace")
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(self.fake.calls, [])
        chart = chartio.read_chart(d)
        self.assertEqual(chart.difficulties("guitar"), ALL)
        self.assertEqual(chart.parts[("guitar", "expert")], notes())

    def test_rhythm_guitar_in_a_midi_chart(self):
        d = self.folder_song(mid=True)
        job = self.library_job(self.scan()["Band - Tune"], {"rhythm": ["expert", "easy"]}, "inplace")
        self.assertEqual(job.status, "done", job.error)
        self.assertTrue(self.fake.calls[0]["split_guitar"])
        rhythm = service.read_rhythm((d / "notes.mid").read_bytes())
        self.assertEqual(sorted(rhythm), ["easy", "expert"])
        self.assertEqual(chartio.read_chart(d).parts[("guitar", "expert")], notes())
        self.assertIn("diff_rhythm", chartio.read_song_ini(d))

    def test_rhythm_merge_in_a_dot_chart_keeps_the_lead(self):
        data = chartio.chart_text(guitar_chart()).encode()
        out = service.merge_rhythm(data, Chart(192, parts={("guitar", "expert"): notes(lanes=(4,))}))
        self.assertIn(b"[ExpertDoubleRhythm]", out)
        self.assertEqual(chartio.read_dot_chart(out.decode()).parts[("guitar", "expert")], notes())
        self.assertEqual(service.read_rhythm(out)["expert"], notes(lanes=(4,)))

    def sng_song(self):
        chart = chartio.chart_text(guitar_chart()).encode()
        path = self.songs / "Packed.sng"
        write_sng(str(path), {"name": "Tune", "artist": "Band", "charter": "Someone", "diff_guitar": "3"},
                  {"notes.chart": chart, "song.wav": self.wav.read_bytes()})
        return path, chart

    def test_sng_round_trip_in_place(self):
        path, chart = self.sng_song()
        before = path.read_bytes()
        job = self.library_job(self.scan()["Packed.sng"], {"bass": ["expert"]}, "inplace")
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(Path(str(path) + ".chc-backup").read_bytes(), before)
        sng = open_sng(str(path))
        self.assertEqual(sng.metadata["charter"], "Someone")
        self.assertIn("diff_bass", sng.metadata)
        self.assertEqual(sng.read("song.wav"), self.wav.read_bytes())
        got = chartio.read_dot_chart(sng.read("notes.chart").decode())
        self.assertEqual(set(got.parts), {("guitar", "expert"), ("bass", "expert")})

    def test_sng_copy_is_an_extracted_folder(self):
        path, _chart = self.sng_song()
        before = path.read_bytes()
        job = self.library_job(self.scan()["Packed.sng"], {"bass": ["expert"]})
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(path.read_bytes(), before)
        new = self.songs / "Packed (Auto-chart)"
        self.assertEqual({p.name for p in new.iterdir()}, {"song.ini", "notes.chart", "song.wav"})
        self.assertEqual(chartio.read_song_ini(new)["name"], "Tune")

    def test_sng_entries_cannot_leave_the_folder(self):
        for bad in ("../x", "a/../../x", "C:/x", ".."):
            self.assertIsNone(service._safe_parts(bad), bad)
        self.assertEqual(service._safe_parts("/etc/passwd"), ["etc", "passwd"])

    def test_cancel_leaves_no_half_made_song(self):
        self.folder_song()
        sid = self.scan()["Band - Tune"]

        def slow(*a, progress=None, **kw):
            while True:
                time.sleep(0.02)
                progress(0.1, "Finding the beat")
        with mock.patch.object(generate, "generate", slow):
            r = service.start(self.c, {"source": "library", "id": sid, "cells": {"bass": ["expert"]}})
            self.c.jobs.start()
            job = self.c.jobs.jobs[r["job"]]
            while job.status != "running" or self.c.jobs.active != 1:
                time.sleep(0.02)
            self.c.jobs.cancel(job.id)
            end = time.time() + 20
            while self.c.jobs.active and time.time() < end:
                time.sleep(0.02)
        self.assertEqual((job.status, self.c.jobs.active), ("cancelled", 0))
        self.assertEqual([p.name for p in self.songs.iterdir()], ["Band - Tune"])
        self.assertFalse(service.SEPARATION_LOCK.locked())

    def test_only_one_separating_job_at_a_time(self):
        a = Job("autochart", "a", options={"separates": True}, status="running")
        b = Job("autochart", "b", options={"separates": True})
        r = Job("autochart", "r", options={"separates": False})
        self.c.jobs.jobs.update({j.id: j for j in (a, b, r)})
        self.assertTrue(self.c._job_busy(b))
        self.assertFalse(self.c._job_busy(r))
        a.status = "done"
        self.assertFalse(self.c._job_busy(b))

    def test_parts_survive_a_lyrics_rewrite_from_the_backup(self):
        base = chartio.chart_text(guitar_chart()).encode()
        cur = chartio.merge_into_chart(base, Chart(192, parts={("drums", "expert"): notes(lanes=(1,))}))
        cur = service.merge_rhythm(cur, Chart(192, parts={("guitar", "expert"): notes(lanes=(4,))}))
        out = service.keep_added_parts(base, cur)
        got = chartio.read_dot_chart(out.decode())
        self.assertEqual(set(got.parts), {("guitar", "expert"), ("drums", "expert")})
        self.assertEqual(service.read_rhythm(out)["expert"], notes(lanes=(4,)))


class NewSongTests(AppCase):
    def body(self, **kw):
        return {"source": "file", "path": str(self.wav), "artist": "A/B", "title": "New: Song", "album": "LP",
                "instruments": ["guitar", "drums", "rhythm"], "difficulties": ["expert", "hard"], **kw}

    def test_new_song_folder_and_ini(self):
        job = self.do(self.body())
        self.assertEqual(job.status, "done", job.error)
        new = self.songs / "A_B - New_ Song (Auto-chart)"
        self.assertEqual({p.name for p in new.iterdir()}, {"song.ogg", "notes.chart", "song.ini"})
        ini = chartio.read_song_ini(new)
        self.assertEqual({k: ini[k] for k in ("name", "artist", "album", "charter", "pro_drums", "delay")},
                         {"name": "New: Song", "artist": "A/B", "album": "LP", "charter": service.CHARTER,
                          "pro_drums": "True", "delay": "0"})
        self.assertAlmostEqual(int(ini["song_length"]), 2000, delta=100)
        self.assertEqual(ini["diff_bass"], "-1")
        for k in ("diff_guitar", "diff_drums", "diff_rhythm"):
            self.assertIn(int(ini[k]), range(7))
        text = (new / "notes.chart").read_text("utf-8")
        self.assertIn('MusicStream = "song.ogg"', text)
        self.assertIn("[HardDoubleRhythm]", text)
        self.assertEqual(set(chartio.read_dot_chart(text).parts),
                         {(i, d) for i in ("guitar", "drums") for d in ("hard", "expert")})
        self.assertEqual(job.output, self.scan()[new.name])
        self.assertEqual(job.public()["source"], "file")
        again = self.do(self.body())
        self.assertEqual(again.status, "done", again.error)
        self.assertTrue((self.songs / "A_B - New_ Song (Auto-chart) 2").is_dir())

    def test_a_failure_leaves_nothing_behind_and_is_shown(self):
        with mock.patch.object(generate, "generate", side_effect=RuntimeError("boom")), \
                self.assertLogs("chcompanion.jobs", level="ERROR"):
            job = self.do(self.body())
        self.assertEqual(job.status, "failed")
        self.assertIn("boom", str(job.error))
        self.assertEqual(list(self.songs.iterdir()), [])

    def test_the_newer_model_is_offered_and_can_be_declined_or_fail(self):
        with mock.patch.object(models, "is_present", lambda *a, **k: False), \
                mock.patch.object(models, "available", lambda: Path("older.onnx")):
            with mock.patch.object(models, "upgrade_offer", lambda: True):
                self.assertEqual(service.start(self.c, self.body()),
                                 {"offerModel": True, "size": models.current().size})
                self.assertEqual(self.c.jobs.jobs, {})
            with mock.patch.object(models, "decline_upgrade") as decline, \
                    mock.patch.object(models, "download") as download:
                job = self.do(self.body(keepModel=True))
            decline.assert_called_once()
            download.assert_not_called()
            self.assertEqual(job.status, "done", job.error)
            with mock.patch.object(models, "download", side_effect=models.ModelError("offline")) as download:
                job = self.do(self.body(downloadModel=True, title="Again"))
            download.assert_called_once()
            self.assertEqual(job.status, "done", job.error)

    def test_the_model_is_asked_for_once(self):
        with mock.patch.object(models, "available", lambda: None):
            self.assertEqual(service.start(self.c, self.body()), {"needModel": True, "size": models.current().size})
            self.assertEqual(self.c.jobs.jobs, {})
            with mock.patch.object(models, "download") as download:
                job = self.do(self.body(downloadModel=True))
        download.assert_called_once()
        self.assertEqual(job.status, "done", job.error)

    def test_upload_and_bad_requests(self):
        self.serve()
        code, info = self.request("/api/autochart/upload?name=" + urllib.parse.quote("Some One - Hit.wav"),
                                  raw=self.wav.read_bytes())
        self.assertEqual(code, 200)
        self.assertEqual((info["artist"], info["title"]), ("Some One", "Hit"))
        self.assertEqual(Path(info["path"]).read_bytes(), self.wav.read_bytes())
        self.assertEqual(self.request("/api/autochart/upload?name=evil.exe", raw=b"x")[0], 400)
        self.assertEqual(self.request("/api/autochart/start", self.body(path=str(self.songs)))[0], 400)
        self.assertEqual(self.request("/api/autochart/start", self.body(instruments=[]))[0], 400)

    def test_page_script_is_served_in_beta(self):
        self.serve()
        self.assertIn(b"/static/autochart.js", self.request("/")[1])
        self.assertEqual(self.request("/static/autochart.js")[0], 200)
        self.assertTrue(self.request("/api/settings")[0] == 200)


class StableBuildTests(AppCase):
    beta = False

    def test_beta_off_means_404(self):
        self.serve()
        for path, body in (("/api/autochart/status", None), ("/api/autochart/song/x", None),
                           ("/api/autochart/start", {"source": "file"}), ("/api/autochart/pick", {}),
                           ("/api/autochart/upload?name=a.wav", {}), ("/api/autochart/spotify", {}),
                           ("/static/autochart.js", None)):
            self.assertEqual(self.request(path, body)[0], 404, path)
        self.assertNotIn(b"autochart", self.request("/")[1])


class SpotifyTrackTests(unittest.TestCase):
    def test_fetch_track(self):
        entity = {"type": "track", "name": "Song", "artists": [{"name": "Artist"}], "duration": 213560,
                  "visualIdentity": {"image": [{"url": "https://i.scdn.co/s", "maxWidth": 64},
                                               {"url": "https://i.scdn.co/l", "maxWidth": 640}]}}
        html = '<script id="__NEXT_DATA__" type="application/json">%s</script>' % json.dumps({"p": [{"e": entity}]})
        with mock.patch.object(spotify, "urlopen", return_value=io.BytesIO(html.encode())):
            got = spotify.fetch_track("https://open.spotify.com/intl-de/track/4uLU6hMCjMI75M1A2tKUQC?si=x")
        self.assertEqual(got, {"artist": "Artist", "title": "Song", "album": "", "artUrl": "https://i.scdn.co/l",
                               "duration": 213.56})
        with self.assertRaises(ValueError):
            spotify.fetch_track("https://open.spotify.com/playlist/4uLU6hMCjMI75M1A2tKUQC")
        self.assertTrue(service.art_url_ok("https://image-cdn-fa.spotifycdn.com/image/x"))
        self.assertFalse(service.art_url_ok("https://evil.example/x.scdn.co"))


if __name__ == "__main__":
    unittest.main()
