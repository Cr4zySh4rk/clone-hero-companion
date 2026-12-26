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
        old = {"artist": "Band", "name": "Tune", "charter": "Someone + " + recipe.CHARTER, "source": {}}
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
        return self.star(self.c, "Band - Tune")


class OtherComputerTests(SyncCase):
    def test_recipe_is_in_song_ini_and_on_the_row(self):
        row = self.chart_on_a()
        ini = chartio.read_song_ini(self.songs / "Band - Tune")
        made = json.loads(ini["autochart_recipe"])
        self.assertEqual((made["kind"], made["trackId"], made["videoId"], made["instruments"]),
                         ("search", "42", "abcdefghijk", ["bass", "drums"]))
        self.assertEqual(row["source"], {"autochart": made})
        self.assertEqual(row["song_key"], recipe.key(made))

    def test_file_recipe_holds_no_path_or_file_name(self):
        job = self.do({"source": "file", "path": str(self.wav), "artist": "Band", "title": "Tune",
                       "instruments": ["bass"], "difficulties": ["expert"]})
        self.assertEqual(job.status, "done", job.error)
        text = chartio.read_song_ini(self.songs / "Band - Tune")["autochart_recipe"]
        row = self.star(self.c, "Band - Tune")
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

    def test_install_all_honours_its_checkbox(self):
        self.chart_on_a()
        for process, want in ((True, ["full"]), (False, [])):
            b = self.other_computer() if process else self.c
            if process:
                b.cloudsync.sync_favorites()
            else:
                shutil.rmtree(self.songs / "Band - Tune")
                b.libmgr.rescan()
                b.cloudsync.sync_favorites()
            queued = []
            with mock.patch.object(b, "queue_song", lambda song, kind, prio, **kw: queued.append(kind)):
                self.assertEqual(api._install_cloud_favs(b, {"process": process})["queued"], 1)
                self.finish(b)
            self.assertEqual(queued, want)

    def test_a_matching_song_already_there_is_linked(self):
        row = self.chart_on_a()
        b = self.other_computer()
        shutil.copytree(self.songs / "Band - Tune", b.library.roots[0] / "Copied")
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
        shutil.rmtree(self.songs / "Band - Tune")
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
        row = self.star(self.c, "Band - Tune")
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        self.assertEqual([api._cloud_fav(r, b)["auto"] for r in api._missing_favs(b)], ["file"])
        self.assertEqual(api._install_cloud_favs(b, {})["queued"], 0)
        self.assertEqual(api._chart_from_file(b, {"key": row["song_key"], "path": str(self.wav)}), {"queued": 1})
        self.finish(b)
        self.assertEqual((len(b.libmgr.fav_ids()), api._missing_favs(b)), (1, []))
        self.assertEqual(self.fake.calls[-1]["instruments"], ("bass",))
        self.assertEqual(list(self.remote), [row["song_key"]])

    def test_library_recipe_fetches_the_original_then_adds_the_parts(self):
        d = self.folder_song()
        original = self.songs.parent / "original"
        shutil.copytree(d, original)
        job = self.library_job(self.scan()[d.name], {"bass": ["expert"]})
        self.assertEqual(job.status, "done", job.error)
        row = self.star(self.c, "Band - Tune 2")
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
        new = b.library.roots[0] / b.settings()["download_subdir"] / "Band - Tune 2"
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
        self.assertEqual([b.libmgr.get(i).path.name for i in b.libmgr.fav_ids()], ["Band - Tune 2"])
        self.assertEqual(list(self.remote), [row["song_key"]])


def legacy_row(key, name, charter=recipe.CHARTER, source=None):
    return {"song_key": key, "checksum": key, "artist": "Band", "name": name, "charter": charter, "album": "LP",
            "source": source or {}, "added_at": "2026-01-01T00:00:00Z"}


class LegacyTests(SyncCase):
    """Auto-charts made before recipes, with the suffixes earlier builds added."""

    def add_remote(self, *rows):
        self.remote.update({r["song_key"]: r for r in rows})

    def items(self, c):
        return [api._cloud_fav(r, c) for r in api._missing_favs(c)]

    def legacy_folder(self, c):
        d = c.library.roots[0] / "Band - Tune (Auto-chart)"
        d.mkdir()
        (d / "song.ini").write_text(f"[song]\nname = Tune (hybrid like)\nartist = Band\nalbum = LP\n"
                                    f"charter = {recipe.CHARTER}\n", encoding="utf-8")
        chartio.write_chart(d / "notes.chart", guitar_chart())
        shutil.copyfile(self.wav, d / "song.wav")
        return d

    def test_recipe_is_made_up_from_the_clean_names(self):
        for suffix in ("(harmonix like)", "(Neversoft Like)", "(hybrid like)", "(Auto-chart)"):
            row = legacy_row("AAAA", f"Tune (Clean Version) {suffix}")
            made = recipe.for_row(row)
            self.assertEqual((made["kind"], made["artist"], made["title"], made["album"]),
                             ("search", "Band", "Tune (Clean Version)", "LP"))
            self.assertEqual(made["instruments"], ["guitar", "bass", "drums"])
            self.assertEqual(made["difficulties"], list(recipe.DIFFICULTIES))
            self.assertEqual(recipe.state(row), "recipe")
        self.assertIsNone(recipe.for_row(legacy_row("A", "Tune", "Harmonix")))
        self.assertEqual(recipe.state(legacy_row("A", "Tune", source={"autochart": "broken"})), "old")

    def test_install_all_charts_them_and_replaces_the_rows(self):
        self.add_remote(legacy_row("AAAA", "Tune (hybrid like)"), legacy_row("BBBB", "Other (neversoft like)"))
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        self.assertEqual({(i["name"], i["auto"]) for i in self.items(b)}, {("Tune", "recipe"), ("Other", "recipe")})
        out = api._install_cloud_favs(b, {"keys": []})
        self.assertEqual((out["queued"], out["cantInstall"], out["needFile"]), (2, 0, 0))
        self.finish(b)
        made = b.library.roots[0] / b.settings()["download_subdir"]
        self.assertEqual({p.name for p in made.iterdir()}, {"Band - Tune", "Band - Other"})
        self.assertEqual(chartio.read_song_ini(made / "Band - Tune")["name"], "Tune")
        self.assertEqual(self.items(b), [])
        b.cloudsync.sync_favorites()
        self.assertEqual(sorted(r["name"] for r in self.remote.values()), ["Other", "Tune"])
        self.assertTrue(all(k.startswith(recipe.KEY_PREFIX) for k in self.remote), list(self.remote))
        self.writes.clear()
        b.cloudsync.sync_favorites()
        self.assertEqual(self.writes, [])
        self.assertEqual(len(b.libmgr.fav_ids()), 2)

    def test_a_computer_with_the_old_chart_does_not_bring_the_row_back(self):
        d = self.legacy_folder(self.c)
        ini = (d / "song.ini").read_bytes()
        self.c.libmgr.rescan()
        (song,) = self.c.library.songs
        self.assertEqual(song.to_public()["name"], "Tune")
        self.assertEqual(self.c.libmgr.entry(song)["name"], "Tune")
        md5 = self.c.libmgr.chart_md5(song, compute=True)
        self.c.libmgr.set_fav([song], True)
        # it was in the cloud under its checksum, and another computer has charted it again since
        self.c.cloudsync.state["synced"] = [md5]
        made = recipe.for_song(song)
        key = recipe.key(made)
        self.add_remote(legacy_row(key, "Tune", source={"autochart": made}) | {"checksum": "CCCC"})
        for _again in range(2):
            self.c.cloudsync.sync_favorites()
            self.assertEqual(list(self.remote), [key])
            self.assertEqual(len(self.c.libmgr.fav_ids()), 1)
        self.assertEqual((d / "song.ini").read_bytes(), ini)

    def test_the_old_chart_s_own_row_takes_the_new_key(self):
        self.legacy_folder(self.c)
        self.c.libmgr.rescan()
        (song,) = self.c.library.songs
        md5 = self.c.libmgr.chart_md5(song, compute=True)
        self.c.libmgr.set_fav([song], True)
        self.c.cloudsync.state["synced"] = [md5]
        self.add_remote(legacy_row(md5, "Tune (hybrid like)"))
        self.c.cloudsync.sync_favorites()
        (row,) = self.remote.values()
        self.assertEqual((row["name"], row["song_key"]), ("Tune", recipe.key(recipe.for_song(song))))
        self.assertIn("autochart", row["source"])
        self.assertEqual(len(self.c.libmgr.fav_ids()), 1)

    def test_setlist_entry_points_at_the_new_chart(self):
        b = self.other_computer()
        self.add_remote(legacy_row("A" * 32, "Tune (hybrid like)"))
        b.cloudsync.sync_favorites()
        api._install_cloud_favs(b, {})
        self.finish(b)
        from chcompanion import setlists
        stale = {k: legacy_row("A" * 32, "Tune (hybrid like)")[k] for k in cloud.FAV_COLUMNS}
        b.cloudsync._setlist_state()["meta"]["A" * 32] = stale
        b.cloudsync.set_lists_shared(True)
        sent = []
        b.cloud.rest = lambda method, path, params=None, body=None, prefer=None: sent.append(body) if body else []
        with mock.patch.object(setlists, "list_all", return_value=[{"name": "Night", "entries": [("a" * 32, 100)]}]):
            self.assertEqual(b.cloudsync.sync_setlists(), 1)
        ((item,),) = [x["p_items"] for x in sent]
        self.assertEqual(item["name"], "Tune")
        self.assertEqual(item["checksum"], b.libmgr.chart_md5(b.library.songs[0], compute=True))

    def test_install_all_says_why_nothing_can_be_installed(self):
        file = {**RecipeTests.NEW, "kind": "file"}
        self.add_remote(legacy_row("AAAA", "Tune", source={"autochart": file}),
                        legacy_row("BBBB", "Other", "Someone + " + recipe.CHARTER))
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        self.assertEqual(api._install_cloud_favs(b, {}), {"queued": 0, "notFound": [], "failed": 0, "alreadyHave": 0,
                                                          "needFile": 1, "skippedAuto": 0, "cantInstall": 1})

    def test_a_search_that_finds_nothing_offers_auto_chart(self):
        self.add_remote(legacy_row("AAAA", "Tune (hybrid like)"))
        b = self.other_computer()
        b.cloudsync.sync_favorites()
        b.game_yt.search = lambda song: []
        self.assertEqual(api._install_cloud_favs(b, {})["queued"], 1)
        b.jobs.start()
        end = time.time() + 30
        while any(j.status in ("queued", "running", "waiting") for j in b.jobs.jobs.values()) and time.time() < end:
            time.sleep(0.02)
        (job,) = b.jobs.jobs.values()
        self.assertEqual(job.status, "failed")
        self.assertIn("Open Auto-chart", job.error)
        self.assertEqual([i["auto"] for i in self.items(b)], ["failed"])

    def test_new_songs_never_get_a_suffix(self):
        body = self.search_body()
        body["songs"][0]["title"] = "Tune (hybrid like)"
        self.assertIn("jobs", service.start_batch(self.c, body))
        self.finish(self.c)
        d = self.songs / "Band - Tune"
        self.assertEqual([p.name for p in self.songs.iterdir()], [d.name])
        self.assertEqual(chartio.read_song_ini(d)["name"], "Tune")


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
