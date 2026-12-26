"""Auto-charts in favourites and setlists: the recipe in song.ini and on the cloud row, and another computer
(or a friend's) charting the song again from it. The generator, YouTube and the cloud are faked."""
import json
import os
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock

from chcompanion import api, cloud, youtube
from chcompanion.app import Companion
from chcompanion.autochart import chartio, models, recipe, service
from chcompanion.library import Library
from chcompanion.sources import encore, install as inst, rhythmverse
from chcompanion.store import Store
from test_autochart_app import ALL, AppCase, guitar_chart

USER = {"access_token": "a", "refresh_token": "r", "expires_at": 9_999_999_999, "user": {"id": "u1"}}


class RecipeTests(unittest.TestCase):
    NEW = {"kind": "search", "artist": "Band", "title": "Tune", "album": "", "instruments": ["bass"],
           "difficulties": ["expert"], "videoId": "abcdefghijk", "trackId": "42", "app": "2.13.0"}

    def test_cleaned_values_only(self):
        r = recipe.clean({**self.NEW, "path": "/home/someone/x.mp3", "name": "x.mp3", "token": "s",
                          "artUrl": "https://evil.example/a.jpg", "url": "file:///etc/passwd"})
        self.assertEqual(set(r), {"v", "kind", "artist", "title", "album", "app", "instruments", "difficulties",
                                  "videoId", "trackId"})
        self.assertIsNone(recipe.clean({**self.NEW, "instruments": ["kazoo"]}))
        self.assertIsNone(recipe.clean("not json"))

    def test_links_lose_their_share_parameters(self):
        self.assertEqual(recipe.song_link("https://open.spotify.com/track/abc?si=WHO"),
                         "https://open.spotify.com/track/abc")
        self.assertEqual(recipe.song_link("https://music.apple.com/in/album/x/1?i=99&uo=4"),
                         "https://music.apple.com/in/song/99")

    def test_key_ignores_version_and_the_video_a_search_found(self):
        a = recipe.clean(self.NEW)
        b = recipe.clean({**self.NEW, "app": "3.0", "videoId": "zzzzzzzzzzz"})
        self.assertEqual(recipe.key(a), recipe.key(b))
        self.assertNotEqual(recipe.key(a), recipe.key(recipe.clean({**self.NEW, "instruments": ["drums"]})))

    def test_row_states_and_no_online_lookup(self):
        boom = mock.Mock(side_effect=AssertionError("searched online"))
        old = {"artist": "Band", "name": "Tune", "charter": recipe.CHARTER, "source": {}}
        file = {**old, "source": {"autochart": {**self.NEW, "kind": "file"}}}
        for row, state in ((old, "old"), (file, "file"), ({**old, "source": {"autochart": self.NEW}}, "recipe")):
            self.assertEqual(recipe.state(row), state)
            self.assertIsNone(cloud.resolve_favourite(row, boom, boom))
            self.assertEqual(cloud.resolve_candidates(row, boom, boom), [])
        self.assertIsNone(recipe.state({"charter": "Harmonix", "source": {"encore_md5": "e"}}))


class FakeYouTube:
    def __init__(self, wav):
        self.wav, self.downloads, self.searches = wav, [], 0

    def find_album_audio(self, artist, title, duration):
        self.searches += 1
        return {"id": "abcdefghijk"}

    def search(self, song):
        self.searches += 1
        return [{"id": "abcdefghijk", "score": 99}]

    def download_audio(self, video, stem):
        self.downloads.append(video)
        shutil.copyfile(self.wav, stem + ".wav")
        return stem + ".wav"


class SyncCase(AppCase):
    def setUp(self):
        super().setUp()
        self.remote: dict = {}
        self.writes: list = []
        p = mock.patch.object(youtube.GATE, "wait_cooldown", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)
        for module in (encore, rhythmverse):
            p = mock.patch.object(module, "search", mock.Mock(side_effect=AssertionError("searched online")))
            p.start()
            self.addCleanup(p.stop)
        self.wire(self.c)

    def wire(self, c):
        """YouTube and the favourites table, faked."""
        c.game_yt = FakeYouTube(self.wav)
        c.update_settings({"auto_process_downloads": False})   # no video / lyrics jobs after charting
        c.cloud.session = USER
        c.cloudsync.schedule = lambda *a: None

        def rest(method, path, params=None, body=None, prefer=None):
            if path != "favorites":
                return []
            if method == "GET":
                return [dict(r) for r in self.remote.values()]
            self.writes.append(method)
            if method == "DELETE":
                self.remote.pop(params["song_key"][3:], None)
            else:
                for r in body:
                    assert set(r) == set(cloud.FAV_COLUMNS), r
                    self.remote[r["song_key"]] = {**r, "added_at": "2026-01-01T00:00:00Z"}
            return None
        c.cloud.rest = rest

    def other_computer(self):
        root = Path(self.tmp.name) / "b"
        (root / "Songs").mkdir(parents=True)
        p = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "cfg"), "APPDATA": str(root / "cfg")})
        p.start()
        self.addCleanup(p.stop)
        c = Companion(root, Library([root / "Songs"]), Store(root / "store.json"), use_youtube=False,
                      use_lrclib=False, in_game=False)
        self.addCleanup(c.jobs.shutdown)
        self.wire(c)
        return c

    def finish(self, c):
        c.jobs.start()
        end = time.time() + 30
        while any(j.status in ("queued", "running", "waiting") for j in c.jobs.jobs.values()) and time.time() < end:
            time.sleep(0.02)
        for j in c.jobs.jobs.values():
            self.assertEqual(j.status, "done", j.error)

    def star(self, c, folder):
        c.libmgr.rescan()
        c.libmgr.set_fav([s for s in c.library.songs if s.path.name == folder], True)
        c.cloudsync.sync_favorites()
        (row,) = self.remote.values()
        return row

    def search_body(self):
        return {"songs": [{"id": "42", "artist": "Band", "title": "Tune", "album": "LP", "duration": 2}],
                "instruments": ["bass", "drums"], "difficulties": ["expert"]}

    def chart_on_a(self):
        r = service.start_batch(self.c, self.search_body())
        self.assertIn("jobs", r, r)
        self.finish(self.c)
        return self.star(self.c, "Band - Tune (Auto-chart)")


class OtherComputerTests(SyncCase):
    def test_recipe_is_in_song_ini_and_on_the_row(self):
        row = self.chart_on_a()
        ini = chartio.read_song_ini(self.songs / "Band - Tune (Auto-chart)")
        made = json.loads(ini["autochart_recipe"])
        self.assertEqual((made["kind"], made["trackId"], made["videoId"], made["instruments"]),
                         ("search", "42", "abcdefghijk", ["bass", "drums"]))
        self.assertEqual(row["source"], {"autochart": made})
        self.assertEqual(row["song_key"], recipe.key(made))

    def test_file_recipe_holds_no_path_or_file_name(self):
        job = self.do({"source": "file", "path": str(self.wav), "artist": "Band", "title": "Tune",
                       "instruments": ["bass"], "difficulties": ["expert"]})
        self.assertEqual(job.status, "done", job.error)
        text = chartio.read_song_ini(self.songs / "Band - Tune (Auto-chart)")["autochart_recipe"]
        row = self.star(self.c, "Band - Tune (Auto-chart)")
        for blob in (text, json.dumps(row["source"])):
            for secret in ("tone", ".wav", self.tmp.name, "path"):
                self.assertNotIn(secret, blob)
        self.assertEqual(json.loads(text)["kind"], "file")

    def test_charted_again_once_and_the_next_syncs_change_nothing(self):
        row = self.chart_on_a()
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        self.assertEqual([api._cloud_fav(r, b)["auto"] for r in api._missing_favs(b)], ["recipe"])
        out = api._install_cloud_favs(b, {})
        self.assertEqual((out["queued"], out["notFound"]), (1, []))
        (job,) = b.jobs.jobs.values()
        self.assertEqual(job.kind, "autochart")
        self.assertEqual(api._install_cloud_favs(b, {})["queued"], 1)     # asked twice: still one job
        self.assertEqual(len(b.jobs.jobs), 1)
        self.finish(b)
        self.assertEqual(b.game_yt.downloads, ["abcdefghijk"])
        self.assertEqual(b.game_yt.searches, 0)
        self.assertEqual(self.fake.calls[-1]["instruments"], ("bass", "drums"))
        self.assertEqual(len(b.libmgr.fav_ids()), 1)
        self.assertEqual(api._missing_favs(b), [])
        self.writes.clear()
        b.cloudsync.sync_favorites()
        self.c.cloudsync.sync_favorites()
        b.cloudsync.sync_favorites()
        self.assertEqual(self.writes, [])
        self.assertEqual(list(self.remote), [row["song_key"]])
        self.assertEqual((len(self.c.libmgr.fav_ids()), len(b.libmgr.fav_ids())), (1, 1))

    def test_a_matching_song_already_there_is_linked(self):
        row = self.chart_on_a()
        b = self.other_computer()
        shutil.copytree(self.songs / "Band - Tune (Auto-chart)", b.library.roots[0] / "Copied")
        b.libmgr.rescan()
        b.cloudsync.sync_favorites()
        self.assertEqual(len(b.libmgr.fav_ids()), 1)
        self.assertEqual(api._missing_favs(b), [])
        job = service.recipe_job(b, row, mark_fav=True, process=False)
        b.jobs.submit(job)
        calls = len(self.fake.calls)
        self.finish(b)
        self.assertEqual(len(self.fake.calls), calls)

    def test_trashed_here_is_charted_again(self):
        self.chart_on_a()
        shutil.rmtree(self.songs / "Band - Tune (Auto-chart)")
        self.c.libmgr.rescan()
        self.c.cloudsync.sync_favorites()
        self.assertEqual(len(api._missing_favs(self.c)), 1)
        self.assertEqual(api._install_cloud_favs(self.c, {})["queued"], 1)
        self.finish(self.c)
        self.assertEqual(api._missing_favs(self.c), [])

    def test_model_is_asked_for_first(self):
        self.chart_on_a()
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        with mock.patch.object(models, "available", lambda: None):
            self.assertTrue(api._install_cloud_favs(b, {})["needModel"])
            self.assertEqual(api._install_cloud_favs(b, {"noAutochart": True})["queued"], 0)
        self.assertEqual(b.jobs.jobs, {})

    def test_file_row_waits_for_the_file(self):
        self.do({"source": "file", "path": str(self.wav), "artist": "Band", "title": "Tune",
                 "instruments": ["bass"], "difficulties": ["expert"]})
        row = self.star(self.c, "Band - Tune (Auto-chart)")
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        self.assertEqual([api._cloud_fav(r, b)["auto"] for r in api._missing_favs(b)], ["file"])
        self.assertEqual(api._install_cloud_favs(b, {})["queued"], 0)
        self.assertEqual(api._chart_from_file(b, {"key": row["song_key"], "path": str(self.wav)}), {"queued": 1})
        self.finish(b)
        self.assertEqual((len(b.libmgr.fav_ids()), api._missing_favs(b)), (1, []))
        self.assertEqual(self.fake.calls[-1]["instruments"], ("bass",))
        self.assertEqual(list(self.remote), [row["song_key"]])

    def test_old_auto_chart_without_a_recipe(self):
        self.remote["AAAA"] = {"song_key": "AAAA", "checksum": "AAAA", "artist": "Band", "name": "Tune",
                               "charter": service.CHARTER, "album": "", "source": {}, "added_at": "2026-01-01"}
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        (item,) = [api._cloud_fav(r, b) for r in api._missing_favs(b)]
        self.assertEqual((item["auto"], item["notFound"]), ("old", False))
        self.assertEqual(api._install_cloud_favs(b, {}), {"queued": 0, "notFound": [], "failed": 0, "alreadyHave": 0})

    def test_library_recipe_fetches_the_original_then_adds_the_parts(self):
        d = self.folder_song()
        original = self.songs.parent / "original"
        shutil.copytree(d, original)
        job = self.library_job(self.scan()[d.name], {"bass": ["expert"]})
        self.assertEqual(job.status, "done", job.error)
        row = self.star(self.c, "Band - Tune (Auto-chart)")
        made = row["source"]["autochart"]
        self.assertEqual((made["kind"], made["cells"], made["original"]["charter"]),
                         ("library", {"bass": ["expert"]}, "Someone"))

        b = self.other_computer()
        b.cloudsync.sync_favorites()

        def install(item, dest, **kw):
            shutil.copytree(original, Path(dest) / "Band - Tune")
            return [Path(dest) / "Band - Tune"]
        item = {"source": "encore", "artist": "Band", "name": "Tune", "charter": "Someone", "md5": "e1",
                "downloadUrl": "https://files.enchor.us/e1.sng"}
        with mock.patch.object(cloud, "resolve_favourite", return_value=item) as find, \
                mock.patch.object(inst, "install", install):
            self.assertEqual(api._install_cloud_favs(b, {})["queued"], 1)
            self.finish(b)
        self.assertEqual(find.call_args[0][0]["charter"], "Someone")
        new = b.library.roots[0] / b.settings()["download_subdir"] / "Band - Tune (Auto-chart)"
        self.assertEqual(set(chartio.read_chart(new).parts), {("guitar", "expert"), ("bass", "expert")})
        self.assertEqual([b.libmgr.get(i).path for i in b.libmgr.fav_ids()], [new])
        self.assertEqual(api._missing_favs(b), [])

    def test_having_the_original_does_not_stand_for_the_added_parts(self):
        d = self.folder_song()
        original = self.songs.parent / "original"
        shutil.copytree(d, original)
        job = self.library_job(self.scan()[d.name], {"bass": ["expert"]}, "inplace")
        self.assertEqual(job.status, "done", job.error)
        row = self.star(self.c, "Band - Tune")
        b = self.other_computer()
        shutil.copytree(original, b.library.roots[0] / "Band - Tune")
        b.libmgr.rescan()
        b.cloudsync.sync_favorites()
        self.assertEqual(b.libmgr.fav_ids(), [])
        self.assertEqual(api._install_cloud_favs(b, {})["queued"], 1)
        self.finish(b)
        # the song the user had is not touched: the parts went into a copy, which is the favourite
        self.assertEqual((b.library.roots[0] / "Band - Tune" / "notes.chart").read_bytes(),
                         (original / "notes.chart").read_bytes())
        self.assertEqual([b.libmgr.get(i).path.name for i in b.libmgr.fav_ids()], ["Band - Tune (Auto-chart)"])
        self.assertEqual(list(self.remote), [row["song_key"]])


class FriendTests(SyncCase):
    def test_friend_favourites_and_setlist_are_charted_here(self):
        row = self.chart_on_a()
        shared = {k: row[k] for k in cloud.FAV_COLUMNS}
        b = self.other_computer()
        b.cloud.session = None              # nothing of the friend's is uploaded from here
        data = {"friend": {"name": "Bob"}, "favorites": [shared], "setlists": [{"name": "Night", "items": [shared]}]}
        with mock.patch.object(b.friends, "friend_lists", return_value=data):
            out = api._install_friend(b, {"friend": "x", "list": {"kind": "everything"}, "process": False})
            self.assertEqual((out["queued"], out["notFound"], out["needFile"]), (1, [], 0))
            self.assertEqual([j.kind for j in b.jobs.jobs.values()], ["autochart"])
            self.finish(b)
        self.assertEqual(sorted(j.kind for j in b.jobs.jobs.values()), ["autochart", "setlist"])
        self.assertEqual(len(b.libmgr.fav_ids()), 1)
        from chcompanion import setlists
        (night,) = [x for x in setlists.list_all(b.data_dir) if x["name"] == "Night"]
        self.assertEqual(len(night["entries"]), 1)
        self.assertEqual([r["present"] for r in b.friends.annotate([shared])], [True])


if __name__ == "__main__":
    unittest.main()
