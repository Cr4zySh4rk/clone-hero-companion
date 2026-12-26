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
from chcompanion import youtube
from chcompanion.autochart import chartio, models, service
from chcompanion.autochart.chartio import Chart, Note
from chcompanion.jobs import Job
from chcompanion.library import Library
from chcompanion.lyrics import clean_title
from chcompanion.process import run
from chcompanion.sng import open_sng, write_sng
from chcompanion.sources import itunes, links, spotify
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
    beta = False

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
        new = self.songs / "Band - Tune 2"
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
        self.assertEqual(self.fake.calls[0]["instruments"], ("bass",))     # the lead is there, the bass is not
        rhythm = service.read_rhythm((d / "notes.mid").read_bytes())
        self.assertEqual(sorted(rhythm), ["easy", "expert"])
        self.assertEqual(chartio.read_chart(d).parts[("guitar", "expert")], notes())
        self.assertIn("diff_rhythm", chartio.read_song_ini(d))

    def test_rhythm_is_woven_from_existing_charts_without_audio(self):
        d = self.folder_song(audio=())
        chartio.write_chart(d / "notes.chart", guitar_chart({("bass", "expert"): notes(lanes=(1,))}))
        job = self.library_job(self.scan()["Band - Tune"], {"rhythm": ["expert", "easy"]}, "inplace")
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(self.fake.calls, [])
        rhythm = service.read_rhythm((d / "notes.chart").read_bytes())
        self.assertEqual(sorted(rhythm), ["easy", "expert"])
        self.assertTrue(rhythm["expert"])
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
        new = self.songs / "Packed"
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
        new = self.songs / "A_B - New_ Song"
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
        self.assertEqual(self.fake.calls[-1]["style"], "hybrid")
        again = self.do(self.body())
        self.assertEqual(again.status, "done", again.error)
        self.assertTrue((self.songs / "A_B - New_ Song 2").is_dir())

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

    def test_page_and_routes_are_served(self):
        self.serve()
        self.assertIn(b"/static/autochart.js", self.request("/")[1])
        self.assertEqual(self.request("/static/autochart.js")[0], 200)
        self.assertEqual(self.request("/api/autochart/status")[0], 200)

    def test_a_supplied_style_is_ignored_and_no_suffix_is_added(self):
        for style in ("harmonix", "neversoft", "nope", None):
            job = self.do(self.body(style=style, title=f"Tune {style}"))
            self.assertEqual(job.status, "done", job.error)
            self.assertNotIn("style", job.options)
            self.assertEqual(self.fake.calls[-1]["style"], "hybrid")
            new = self.songs / f"A_B - Tune {style}"
            self.assertEqual(chartio.read_song_ini(new)["name"], f"Tune {style}")


class BetaBuildTests(AppCase):
    beta = True

    def test_beta_builds_name_songs_like_stable_ones(self):
        self.folder_song()
        job = self.library_job(self.scan()["Band - Tune"], {"bass": ["expert"]}, style="neversoft")
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(self.fake.calls[-1]["style"], "hybrid")
        self.assertEqual(chartio.read_song_ini(self.songs / "Band - Tune 2")["name"], "Tune")


class FollowUpTests(AppCase):
    """"Then add video, lyrics and metadata" after charting."""

    def setUp(self):
        super().setUp()
        self.queued = []
        p = mock.patch.object(self.c, "queue_song", lambda song, kind, prio, **kw: self.queued.append((song, kind)))
        p.start()
        self.addCleanup(p.stop)

    def body(self, **kw):
        return {"source": "file", "path": str(self.wav), "artist": "Band", "title": "Tune",
                "instruments": ["bass"], "difficulties": ["expert"], **kw}

    def test_queued_for_the_new_song(self):
        job = self.do(self.body(process=True))
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual([(service.song_id(s), kind) for s, kind in self.queued], [(job.output, "full")])
        self.assertTrue(job.public()["process"])

    def test_not_queued_when_off(self):
        for body in (self.body(process=False), self.body(title="Other")):
            job = self.do(body)
            self.assertEqual(job.status, "done", job.error)
            self.assertFalse(job.public()["process"])
        self.assertEqual(self.queued, [])

    def test_not_queued_after_a_failure(self):
        with mock.patch.object(generate, "generate", side_effect=RuntimeError("boom")):
            job = self.do(self.body(process=True))
        self.assertEqual(job.status, "failed")
        self.assertEqual(self.queued, [])

    def test_not_queued_after_a_cancel(self):
        def cancel(*a, **kw):
            next(iter(self.c.jobs.jobs.values())).cancel.set()
            return self.fake(*a, **kw)
        with mock.patch.object(generate, "generate", cancel):
            job = self.do(self.body(process=True))
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(self.queued, [])

    def test_a_library_song(self):
        self.folder_song()
        sid = self.scan()["Band - Tune"]
        job = self.library_job(sid, {"bass": ["expert"]}, "inplace", process=True)
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual([(service.song_id(s), kind) for s, kind in self.queued], [(sid, "full")])

    def test_the_audio_s_video_is_tried_first(self):
        def download(video_id, dest):
            shutil.copyfile(self.wav, dest + ".wav")
            return dest + ".wav"
        with mock.patch.object(self.c.game_yt, "download_audio", side_effect=download), \
                mock.patch.object(youtube.GATE, "wait_cooldown"), mock.patch.object(service, "_youtube_cover"):
            job = self.do(self.body(source="youtube", videoId="dQw4w9WgXcQ", process=True))
        self.assertEqual(job.status, "done", job.error)
        ((song, _kind),) = self.queued
        self.assertEqual(self.c.store.song(song.key).get("video_id"), "dQw4w9WgXcQ")

    def test_batch_route_passes_the_option(self):
        self.serve()
        code, out = self.request("/api/autochart/batch", {
            "songs": [{"id": "1", "artist": "Band", "title": "Tune", "duration": 2}],
            "instruments": ["bass"], "difficulties": ["expert"], "process": True})
        self.assertEqual(code, 200)
        self.assertTrue(self.c.jobs.jobs[out["jobs"]["1"]].options["process"])


class FollowUpJobTests(AppCase):
    def test_it_is_an_ordinary_job(self):
        job = service.start(self.c, {"source": "file", "path": str(self.wav), "artist": "Band", "title": "Tune",
                                     "instruments": ["bass"], "difficulties": ["expert"], "process": True})
        made = self.c.jobs.jobs[job["job"]]
        self.c.jobs.busy = lambda j: j.kind == "full"       # held in the queue, so it can be looked at
        self.c.jobs.start()
        end = time.time() + 30
        while made.status in ("queued", "running", "waiting") and time.time() < end:
            time.sleep(0.02)
        (media,) = [j for j in list(self.c.jobs.jobs.values()) if j.kind == "full"]
        self.assertEqual(media.song_id, made.output)
        self.c.jobs.cancel(media.id)
        self.assertEqual(media.status, "cancelled")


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


class OldSuffixTests(unittest.TestCase):
    def test_video_and_lyrics_lookups_ignore_the_suffixes_of_beta_songs(self):
        for name in ("Tune (harmonix like)", "Tune (neversoft like)", "Tune (hybrid like)"):
            self.assertEqual(clean_title(name), "Tune")
            self.assertEqual(youtube.match_name(name), "Tune")


class LinkTests(unittest.TestCase):
    def test_apple_music(self):
        for url, country in (("https://music.apple.com/in/album/some-album/1440857781?i=1440857786", "in"),
                             ("https://music.apple.com/us/album/x/1?i=1440857786&uo=4", "us"),
                             ("music.apple.com/gb/song/some-song/1440857786", "gb"),
                             ("https://music.apple.com/song/1440857786", "")):
            self.assertEqual(links.parse(url), {"kind": "apple", "id": "1440857786", "country": country}, url)

    def test_youtube(self):
        for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "https://youtube.com/watch?list=RDdQw4w9WgXcQ&start_radio=1&v=dQw4w9WgXcQ",
                    "https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
                    "https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=abc&list=PL1",
                    "https://youtu.be/dQw4w9WgXcQ?si=abc", "youtu.be/dQw4w9WgXcQ",
                    "https://www.youtube.com/shorts/dQw4w9WgXcQ", "  HTTPS://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ "):
            self.assertEqual(links.parse(url), {"kind": "youtube", "videoId": "dQw4w9WgXcQ"}, url)

    def test_spotify(self):
        for url in ("https://open.spotify.com/intl-de/track/4uLU6hMCjMI75M1A2tKUQC?si=x",
                    "spotify:track:4uLU6hMCjMI75M1A2tKUQC"):
            self.assertEqual(links.parse(url)["kind"], "spotify", url)

    def test_everything_else_is_refused(self):
        for url in ("", "hello", "https://example.com/watch?v=dQw4w9WgXcQ", "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ",
                    "file:///etc/passwd", "https://www.youtube.com/watch?v=short", "https://youtu.be/",
                    "https://www.youtube.com/@channel", "https://www.youtube.com/playlist?list=PL1",
                    "https://music.apple.com/us/album/x/1440857781", "https://music.apple.com/us/playlist/x/pl.abc",
                    "https://soundcloud.com/a/b", "http://[bad"):
            with self.assertRaises(ValueError, msg=url):
                links.parse(url)

    def test_video_metadata(self):
        self.assertEqual(links.video_meta({"track": "Tune", "artists": ["Band", "Guest"], "album": "LP",
                                           "title": "whatever", "duration": 200}),
                         {"artist": "Band", "title": "Tune", "album": "LP", "duration": 200.0})
        for info, want in (
                ({"title": "Band - Tune (Official Music Video) [HD]", "channel": "BandVEVO"}, ("Band", "Tune")),
                ({"title": "Band \u2013 Tune (Live)", "channel": "x"}, ("Band", "Tune (Live)")),
                ({"title": "Tune - Remastered 2011", "channel": "Band - Topic"}, ("Band", "Tune - Remastered 2011")),
                ({"title": "Tune (Official Audio)", "uploader": "BandVEVO"}, ("Band", "Tune"))):
            got = links.video_meta(info)
            self.assertEqual((got["artist"], got["title"]), want, info)


def itunes_result(n=1, **kw):
    return {"wrapperType": "track", "kind": "song", "trackId": n, "trackName": f"Song {n}", "artistName": "Band",
            "collectionName": "LP", "releaseDate": "1999-05-01T07:00:00Z", "trackTimeMillis": 201000,
            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg", **kw}


def reply(*results):
    return lambda *a, **k: io.BytesIO(json.dumps({"results": list(results)}).encode())


class ItunesTests(unittest.TestCase):
    def setUp(self):
        itunes.reset()
        self.addCleanup(itunes.reset)

    def test_search_parses_songs_and_caches(self):
        rows = (itunes_result(1), itunes_result(2, kind="music-video"), {"wrapperType": "collection"})
        with mock.patch.object(itunes, "urlopen", side_effect=reply(*rows)) as net:
            got = itunes.search("  Band   Song ")
            self.assertEqual(itunes.search("band song"), got)
        net.assert_called_once()
        query = urllib.parse.parse_qs(urllib.parse.urlparse(net.call_args[0][0].full_url).query)
        self.assertEqual(query, {"term": ["band song"], "entity": ["song"], "limit": ["25"]})
        art = "https://is1-ssl.mzstatic.com/image/thumb/a/"
        self.assertEqual(got, [{"id": "1", "title": "Song 1", "artist": "Band", "album": "LP", "year": "1999",
                                "duration": 201.0, "artUrl": art + "600x600bb.jpg", "thumb": art + "300x300bb.jpg"}])
        self.assertTrue(service.art_url_ok(got[0]["artUrl"]))

    def test_the_rate_limit_is_kept(self):
        with mock.patch.object(itunes, "urlopen", side_effect=reply()) as net:
            for n in range(itunes.LIMIT):
                itunes.search(f"song {n}")
            with self.assertRaises(itunes.ItunesError):
                itunes.search("one more")
        self.assertEqual(net.call_count, itunes.LIMIT)

    def test_offline_and_unknown_track(self):
        with mock.patch.object(itunes, "urlopen", side_effect=urllib.error.URLError("no network")), \
                self.assertRaises(itunes.ItunesError):
            itunes.search("x")
        with mock.patch.object(itunes, "urlopen", side_effect=reply()), self.assertRaises(itunes.ItunesError):
            itunes.lookup("5")

    def test_lookup_asks_the_links_store(self):
        with mock.patch.object(itunes, "urlopen", side_effect=reply(itunes_result(5))) as net:
            self.assertEqual(itunes.lookup("5", "in")["title"], "Song 5")
        self.assertIn("id=5&country=in", net.call_args[0][0].full_url)


class SongSourceTests(AppCase):
    OPTS = {"instruments": ["guitar"], "difficulties": ["expert"], "style": "neversoft"}

    def setUp(self):
        super().setUp()
        itunes.reset()
        self.addCleanup(itunes.reset)

        def download(video_id, dest):
            shutil.copyfile(self.wav, dest + ".wav")
            return dest + ".wav"
        self.hits = mock.patch.object(self.c.game_yt, "find_album_audio", return_value={"id": "abcdefghijk"}).start()
        self.download = mock.patch.object(self.c.game_yt, "download_audio", side_effect=download).start()
        mock.patch.object(youtube.GATE, "wait_cooldown").start()
        mock.patch.object(service, "_download_art").start()
        self.addCleanup(mock.patch.stopall)

    def picks(self, n):
        return [{"id": str(i), "artist": "Band", "title": f"Song {i}", "duration": 2} for i in range(1, n + 1)]

    def wait(self, ids):
        self.c.jobs.start()
        jobs = [self.c.jobs.jobs[i] for i in ids]
        end = time.time() + 40
        while any(j.status in ("queued", "running", "waiting") for j in jobs) and time.time() < end:
            time.sleep(0.02)
        self.assertEqual([j.status for j in jobs], ["done"] * len(jobs), [j.error for j in jobs])
        return jobs

    def test_search_route(self):
        self.serve()
        with mock.patch.object(itunes, "urlopen", side_effect=reply(itunes_result(1))):
            code, out = self.request("/api/autochart/search", {"term": "song"})
        self.assertEqual((code, out["results"][0]["id"]), (200, "1"))
        with mock.patch.object(itunes, "urlopen", side_effect=OSError("offline")):
            self.assertEqual(self.request("/api/autochart/search", {"term": "other"})[0], 400)

    def test_one_job_per_pick(self):
        self.serve()
        code, out = self.request("/api/autochart/batch", {"songs": self.picks(2), **self.OPTS})
        self.assertEqual((code, sorted(out["jobs"])), (200, ["1", "2"]))
        jobs = self.wait(out["jobs"].values())
        self.assertEqual({j.public()["source"] for j in jobs}, {"search"})
        self.assertEqual({p.name for p in self.songs.iterdir()},
                         {"Band - Song 1", "Band - Song 2"})
        self.assertEqual(self.hits.call_args[0][0], "Band")

    def test_a_batch_ignores_the_style(self):
        for style in ("harmonix", "neversoft"):
            out = service.start_batch(self.c, {"songs": self.picks(1), **self.OPTS, "style": style})
            self.wait(out["jobs"].values())
        self.assertEqual([c["style"] for c in self.fake.calls], ["hybrid", "hybrid"])
        self.assertEqual({p.name for p in self.songs.iterdir()},
                         {"Band - Song 1", "Band - Song 1 2"})
        self.assertEqual({chartio.read_song_ini(p)["name"] for p in self.songs.iterdir()}, {"Song 1"})

    def test_a_bad_pick_queues_nothing(self):
        for songs in ([], self.picks(service.MAX_PICKS + 1), self.picks(1) + [{"id": "9"}], "x"):
            with self.assertRaises(service.AutochartError):
                service.start_batch(self.c, {"songs": songs, **self.OPTS})
        self.assertEqual(self.c.jobs.jobs, {})
        with mock.patch.object(models, "available", lambda: None):
            self.assertIn("needModel", service.start_batch(self.c, {"songs": self.picks(2), **self.OPTS}))
        self.assertEqual(self.c.jobs.jobs, {})

    def test_links_and_the_exact_video(self):
        self.serve()
        info = {"title": "Band - Tune (Official Video)", "channel": "Band", "duration": 2}
        with mock.patch.object(self.c.game_yt, "info", return_value=info) as look:
            code, out = self.request("/api/autochart/link", {"url": "https://youtu.be/dQw4w9WgXcQ?list=PL1"})
        look.assert_called_once_with("dQw4w9WgXcQ")
        self.assertEqual((code, out["kind"], out["videoId"], out["artist"], out["title"]),
                         (200, "youtube", "dQw4w9WgXcQ", "Band", "Tune"))
        self.assertEqual(self.request("/api/autochart/link", {"url": "https://example.com/a"})[0], 400)
        with mock.patch.object(itunes, "urlopen", side_effect=reply(itunes_result(5))):
            code, apple = self.request("/api/autochart/link", {"url": "https://music.apple.com/us/album/a/1?i=5"})
        self.assertEqual((code, apple["kind"], apple["title"]), (200, "apple", "Song 5"))
        with mock.patch.object(youtube.GATE, "remaining", return_value=90), \
                mock.patch.object(self.c.game_yt, "info") as look:
            self.assertEqual(self.request("/api/autochart/link", {"url": "youtu.be/dQw4w9WgXcQ"})[0], 400)
        look.assert_not_called()
        with mock.patch.object(service, "_youtube_cover") as cover:
            job = self.do({"source": "youtube", "videoId": out["videoId"], "artist": "Band", "title": "Tune",
                           **self.OPTS})
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(self.download.call_args[0][0], "dQw4w9WgXcQ")
        self.hits.assert_not_called()
        cover.assert_called_once()
        with self.assertRaises(service.AutochartError):
            service.start(self.c, {"source": "youtube", "videoId": "../x", "artist": "a", "title": "b", **self.OPTS})

    def test_the_thumbnail_becomes_a_square_cover(self):
        for size, side in (("640x360", 360), ("480x360", 270)):
            def fetch(url, out, size=size):
                run([ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                     f"color=red:size={size}", "-frames:v", "1", str(out)], check=True, capture_output=True)
            out = self.songs.parent / "cover.jpg"
            with mock.patch.object(service, "_download_art", fetch):
                service._youtube_cover("dQw4w9WgXcQ", self.songs.parent, out)
            r = run([ffmpeg_path(), "-hide_banner", "-i", str(out)], capture_output=True)
            self.assertIn(f"{side}x{side}", r.stderr.decode())


if __name__ == "__main__":
    unittest.main()
