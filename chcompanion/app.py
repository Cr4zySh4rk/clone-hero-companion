"""Glue: watches the game, prepares lyrics/video for the current song and serves
the companion page over HTTP (with Server-Sent Events for live updates)."""
from __future__ import annotations

import json
import logging
import mimetypes
import queue
import re
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import chcompanion

from . import DISPLAY_VERSION, __version__, brand, net, telemetry, terms, youtube
from . import hwvideo, ingame, metadata, leaderboard
from .chlink import ChLink
from .cloud import Cloud, CloudSync
from .friends import Friends, POLL_S as FRIENDS_POLL_S
from .playstats import PlayLog, PlayWatcher, candidate_files
from .scoredata import ScoreDataCache, candidate_files as scoredata_candidates
from .jobs import Deferred, Job, JobManager, PRIO_BATCH, PRIO_HOVER, PRIO_LIBRARY, PRIO_PLAYED, PRIO_USER
from .libmgr import LibraryManager, song_id
from .library import Library, Song, norm_key
from .logwatch import ClockState, LogWatcher
from .lyrics import fetch_lrclib

SETLIST_WATCH_S = 5.0
from . import i18n
from .i18n import _, join, msg_of
from .paths import resource_path
from .store import Store
from .updater import Updater

log = logging.getLogger(__name__)
YT_ID = re.compile(r"(?:v=|youtu\.be/|/embed/|/shorts/|^)([A-Za-z0-9_-]{11})(?:[&?#/]|$)")


class Companion:
    def __init__(self, data_dir: Path, library: Library, store: Store, *,
                 use_youtube: bool = True, use_lrclib: bool = True,
                 in_game: bool = True, prefetch: bool = True, max_height: int = 1080,
                 game_max_height: int = 720, game_lyrics: bool = True):
        self.data_dir = data_dir
        self.library = library
        self.store = store
        self.use_youtube = use_youtube and youtube.available()
        self.use_lrclib = use_lrclib
        self.in_game = in_game and self.use_youtube
        self.prefetch = prefetch
        self.game_lyrics = game_lyrics
        self.yt = youtube.YouTube(max_height=max_height)
        self.game_yt = youtube.YouTube(max_height=game_max_height)
        self.libmgr = LibraryManager(data_dir, library, store)
        # optional cloud account + play history (works signed out and offline)
        self.playlog = PlayLog()
        self.cloud = Cloud()
        self.cloudsync = CloudSync(self.cloud, store, self.libmgr, self.playlog)
        self.friends = Friends(self.cloud, self.cloudsync, self.libmgr)
        self.unplayable: list[str] = []
        self._fsl_submitted: set[str] = set()
        self.pending_setlists: dict[str, dict] = {}     # friend-setlist installs waiting for their download jobs
        self._psl_lock = threading.Lock()
        self._stop = threading.Event()
        self.libmgr.on_fav = self.cloudsync.fav_changed
        self.libmgr.on_rekey = self.cloudsync.rekey
        self.libmgr.on_scanned = self.refresh_unplayable
        self.lb = leaderboard.Client()
        self.chlink = ChLink(self)
        self._score_cache: tuple[float, list[Path]] = (0.0, [])
        self._scoredata_files_cache: tuple[float, list[Path]] = (0.0, [])
        self.scoredata = ScoreDataCache(self._scoredata_files)
        self.cloudsync.career = self.career_snapshot
        self.playwatcher = PlayWatcher(self.playlog, self._score_files, self._song_length,
                                       on_new=self.cloudsync.on_new_plays)
        self.jobs = JobManager(self._run_job, workers=int(self.settings().get("workers") or 0) or None,
                               busy=self._job_busy, on_change=self._job_changed)
        self.game_yt.pref_p = int(self.settings().get("pref_p", 720))
        self.game_yt.sd_min_p = self._sd_min_p()
        from .paths import config_dir
        youtube.GATE.attach(config_dir() / "youtube_activity.json")
        youtube.set_cookies(self.settings().get("yt_cookies"), self.settings().get("yt_cookies_file"))
        self.locales: list[str] = []          # the browser's languages, reported by the UI (for the "auto" setting)
        i18n.set_lang(i18n.resolve(self.settings().get("language"), i18n.os_locales()))
        self.clients: list[queue.Queue] = []
        self.clients_lock = threading.Lock()
        self.song: Song | None = None
        self.song_info: dict | None = None
        self.lyrics: dict = {"source": None, "lines": []}
        self.video: dict = {"kind": None}
        self.notice: str | None = None
        self.version = 0
        self.prepare_token = 0
        self.install_status: dict[str, str] = {}
        self.clock = ClockState()
        self.quit_requested = threading.Event()
        self.updater = Updater(self.quit_requested)
        self.watcher = LogWatcher(data_dir, self._on_clock,
                                  start_lead=lambda: float(self.store.get("start_lead", 2.0)),
                                  learn_lead=self._learn_lead)
        self.watcher.on_preview = self._on_preview
        self.preview_index: dict[int, list[Song]] = {}
        self.build_preview_index()

    def build_preview_index(self):
        idx: dict[int, list[Song]] = {}
        for s in self.library.songs:
            ms = s.preview_ms
            if ms is not None:
                idx.setdefault(ms, []).append(s)
        self.preview_index = idx

    def _on_preview(self, x: float):
        """A song preview started in the menu: get its video/lyrics ready before it is picked."""
        if not (self.in_game and self.prefetch):
            return
        ms = int(round(x * 1000))
        cands = []
        for k in (ms, ms - 1, ms + 1):
            cands += self.preview_index.get(k, [])
        if 0 < len(cands) <= 4:
            for s in cands:
                if self.needs_prep(s):
                    log.info("Highlighted in the menu: %s - preparing in-game video/lyrics", s.display)
                    self.queue_song(s, "media", PRIO_HOVER)

    # ------------------------------------------------------------ state
    def _learn_lead(self, v: float):
        self.store.learn_lead(v)
        log.info("Calibrated song start delay: observed %.2fs -> using %.2fs",
                 v, self.store.get("start_lead"))

    def snapshot(self, full: bool = True) -> dict:
        key = self.song.key if self.song else None
        per = self.store.song(key) if key else {}
        d = {
            "version": self.version, "app": DISPLAY_VERSION, "serverNow": time.time(), "lang": i18n.LANG,
            "clock": self.clock.public(),
            "song": self.song_info,
            "video": self.video,
            "offsets": {"lyrics": float(per.get("lyrics_offset", 0.0))
                        - (float(per.get("lyrics_offset_written", 0.0) or 0.0) if per.get("game_lyrics") else 0.0),
                        "video": float(per.get("video_offset", 0.0)),
                        "globalLyrics": float(self.store.get("lyrics_offset", 0.0)),
                        "sync": float(self.store.get("game_sync", 0.0))},
            "notice": self.notice,
            "install": self.song_job_status(self.song) if self.song else None,
            "inGame": self.in_game,
            "queue": self.jobs.snapshot(limit=0)["counts"].get("queued", 0),
            "lyricsSource": self.lyrics.get("source"),
        }
        if full:
            d["lyrics"] = self.lyrics
        return d

    def broadcast(self, full: bool = True):
        self.version += 1
        payload = json.dumps(i18n.deep_render(self.snapshot(full)))
        with self.clients_lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass

    def _on_clock(self, state: ClockState, why: str):
        self.clock = state
        if why == "load":
            name = state.song or ""
            song = self.library.find(name)
            if song is None:  # maybe a newly added song: rescan once
                self.library.scan()
                song = self.library.find(name)
            self.set_song(song, name)
            if song is not None and self.in_game and self.needs_prep(song):
                self.queue_song(song, "media", PRIO_PLAYED)  # done after this play, ready for the next
        elif why in ("quit", "cancel", "game-restarted"):
            self.notice = None
            self.broadcast(full=False)
        else:
            self.broadcast(full=False)

    def set_song(self, song: Song | None, logged_name: str = ""):
        self.prepare_token += 1
        token = self.prepare_token
        self.song = song
        self.lyrics = {"source": None, "lines": [], "loading": True}
        self.video = {"kind": None, "loading": True}
        if song is None:
            artist, __, name = logged_name.partition(" - ")
            self.song_info = {"key": None, "artist": artist, "name": name or logged_name}
            self.notice = _("np.song_not_found")
            self.lyrics["loading"] = False
            self.video["loading"] = False
            self.broadcast()
            return
        self.song_info = song.to_public()
        self.song_info["hasArt"] = song.art_file() is not None
        self.notice = None
        self.broadcast()
        threading.Thread(target=self._prepare_lyrics, args=(song, token), daemon=True).start()
        threading.Thread(target=self._prepare_video, args=(song, token), daemon=True).start()

    def _prepare_lyrics(self, song: Song, token: int):
        lines, source = song.chart_lyrics(), "chart"
        if not lines and self.use_lrclib:
            source = "lrclib"
            try:
                lines = fetch_lrclib(song.artist, song.name, song.length_s)
            except Exception as e:
                log.warning("LRCLIB lookup failed: %s", e)
        if token != self.prepare_token:
            return
        self.lyrics = {"source": source if lines else None, "lines": lines, "loading": False}
        log.info("Lyrics for %s: %s (%d lines)", song.display, source if lines else "none", len(lines))
        self.broadcast()

    def _prepare_video(self, song: Song, token: int, choose_index: int | None = None):
        """Video for the Now Playing screen: the song's own video file, else a downloaded copy
        in the cache (fetched right away), with a direct YouTube stream only as a stopgap."""
        video: dict = {"kind": None, "loading": False}
        local = song.local_video()
        per = self.store.song(song.key)
        try:
            if local and choose_index is None and not per.get("prefer_youtube"):
                # song.ini's video_start_time already contains the offset we wrote; the page adds
                # the stored per-song offset, so only add the part not yet written to the ini.
                video = {"kind": "local", "src": f"/media/local?t={token}", "name": local.name,
                         "startOffset": song.video_start_s - float(per.get("video_offset_written", 0.0) or 0.0)}
            elif choose_index is None and ingame.cached_video(per.get("video_id")):
                hit = ingame.cached_video(per.get("video_id"))
                video = {"kind": "cache", "src": f"/media/cache/{hit.name}", "name": hit.name,
                         "startOffset": 0.0, "candidates": per.get("candidates") or []}
            elif self.use_youtube:
                cands = per.get("candidates")
                vid = per.get("video_id")
                if choose_index is not None or not vid:
                    if not cands:
                        cands = self.yt.search(song)
                    if choose_index is not None and cands:
                        vid = cands[choose_index % len(cands)]["id"]
                        self.store.update_song(song.key, video_manual=True, video_failed=None)
                    elif not vid and cands and cands[0]["score"] >= youtube.MIN_SCORE:
                        vid = cands[0]["id"]
                    self.store.update_song(song.key, candidates=(cands or [])[:8], video_id=vid)
                hit = ingame.cached_video(vid)
                title = next((c.get("title") for c in cands or [] if c["id"] == vid), None)
                if hit:
                    video = {"kind": "cache", "src": f"/media/cache/{hit.name}", "name": hit.name, "title": title,
                             "startOffset": 0.0, "candidates": cands or []}
                elif vid:
                    video = {"kind": "pending", "id": vid, "title": title, "candidates": cands or [],
                             "message": _("np.getting_video")}
                    try:                      # quick stopgap while the download runs
                        r = self.yt.resolve(vid)
                        video.update(kind="youtube", src=f"/media/yt/{vid}", stream=True,
                                     title=r.get("title") or title)
                    except Exception as e:
                        log.info("No direct stream for %s (%s); waiting for the download", vid, e)
                    self._fetch_preview(song, token)
        except Exception as e:
            log.warning("Video lookup failed for %s: %s", song.display, e)
        if token != self.prepare_token:
            return
        self.video = video
        self.broadcast()

    def _fetch_preview(self, song: Song, token: int):
        """Download the video into the cache now; the song's own files are updated after it."""
        if getattr(self, "_preview_busy", None) == song.key:
            return
        self._preview_busy = song.key

        def work():
            try:
                ingame.fetch_preview_video(song, self.game_yt, self.store)
                if token == self.prepare_token:
                    self._prepare_video(song, token)
                if self.in_game and self.needs_prep(song):
                    self.queue_song(song, "media", PRIO_PLAYED)   # uses the cached copy
            except Exception as e:
                log.info("Could not get the video for %s now: %s", song.display, e)
                if token == self.prepare_token and self.video.get("kind") == "pending":
                    self.video = {"kind": None, "loading": False, "message": _("np.no_video", detail=msg_of(e))}
                    self.broadcast()
            finally:
                self._preview_busy = None
        threading.Thread(target=work, daemon=True, name="np-video").start()

    # ------------------------------------------------------------ actions
    def adjust_offset(self, kind: str, delta: float | None = None, value: float | None = None):
        if kind == "global":
            cur = float(self.store.get("lyrics_offset", 0.0))
            self.store.set("lyrics_offset", round(value if value is not None else cur + (delta or 0), 3))
        elif kind == "sync":     # whole Now Playing clock vs the game (lyrics and video together)
            cur = float(self.store.get("game_sync", 0.0))
            self.store.set("game_sync", round(max(-5.0, min(5.0, value if value is not None else cur + (delta or 0))), 3))
        elif self.song:
            field = "lyrics_offset" if kind == "lyrics" else "video_offset"
            cur = float(self.store.song(self.song.key).get(field, 0.0))
            new = round(value if value is not None else cur + (delta or 0), 3)
            self.store.update_song(self.song.key, **{field: new})
        self.broadcast(full=False)

    def next_video(self, step: int = 1):
        if not self.song:
            return
        per = self.store.song(self.song.key)
        cands = per.get("candidates") or []
        idx = next((i for i, c in enumerate(cands) if c["id"] == per.get("video_id")), -1)
        self.store.update_song(self.song.key, prefer_youtube=True)
        self.video = {"kind": None, "loading": True}
        self.broadcast(full=False)
        threading.Thread(target=self._prepare_video,
                         args=(self.song, self.prepare_token, idx + step), daemon=True).start()

    def set_video(self, url_or_id: str):
        if not self.song:
            return False
        m = YT_ID.search(url_or_id.strip())
        if not m:
            return False
        vid = m.group(1)
        per = self.store.song(self.song.key)
        cands = per.get("candidates") or []
        if not any(c["id"] == vid for c in cands):
            cands = [{"id": vid, "title": "(chosen manually)", "score": 99}] + cands
        self.store.update_song(self.song.key, video_id=vid, candidates=cands, prefer_youtube=True,
                               video_manual=True)
        threading.Thread(target=self._prepare_video,
                         args=(self.song, self.prepare_token, None), daemon=True).start()
        return True

    def install_current(self) -> str:
        """Re-do the in-game video/lyrics for the current song (e.g. after choosing a
        different video or changing offsets). Applied once the song is not playing."""
        song = self.song
        if not song:
            return "no song"
        self.queue_song(song, "media", PRIO_USER, force=True)
        return "queued"

    def prepare_library(self) -> int:
        n = 0
        for s in self.library.songs:
            if self.needs_prep(s):
                self.queue_song(s, "media", PRIO_LIBRARY)
                n += 1
        log.info("Queued %d songs for in-game video/lyrics", n)
        return n

    # ------------------------------------------------------------ settings / jobs
    DEFAULTS = {"workers": 0, "pref_p": 720, "in_game": True, "prefetch": True, "game_lyrics": True,
                "auto_process_downloads": True, "download_subdir": "", "metadata_overwrite": False,
                "replace_low_res": True, "sd_fallback": True, "sd_min_p": 360, "game_path": "", "data_dir": "", "song_dirs": [],
                "setup_done": False, "fav_setlist": True, "video_convert_asked": "",
                "ch_username": "", "ch_account_id": 0, "ch_verified": False, "launch_signed_in": True, "yt_cookies": "none", "yt_cookies_file": "",
                "language": "auto", "terms_version": 0, "accepted_at": ""}

    # ------------------------------------------------------------ videos that don't play everywhere
    def refresh_unplayable(self) -> int:
        """After a scan: which songs have a video (MP4...) that Clone Hero can't play on every system."""
        self.unplayable = [song_id(s) for s in ingame.unplayable_songs(list(self.library.songs))]
        return len(self.unplayable)

    def convert_status(self) -> dict:
        with self.jobs.lock:
            active = [j for j in self.jobs.jobs.values() if j.kind == "convert" and j.status in ("queued", "running", "waiting")]
            done = sum(1 for j in self.jobs.jobs.values() if j.kind == "convert" and j.status == "done")
        todo = [i for i in self.unplayable if i not in {j.song_id for j in active}]
        asked = self.settings().get("video_convert_asked") == __version__
        return {"count": len(todo), "active": len(active), "done": done,
                "prompt": bool(todo) and not asked and not active}

    def convert_videos(self) -> int:
        """Queue a conversion job for every song whose video won't play everywhere."""
        n = 0
        for s in list(self.library.songs):
            if song_id(s) in self.unplayable:
                self.queue_song(s, "convert", PRIO_LIBRARY)
                n += 1
        self.update_settings({"video_convert_asked": __version__})
        return n

    def repair_videos(self) -> int:
        """Rewrite DASH-fragmented video.mp4 files (YouTube downloads) into standard MP4s."""
        from .ingame import repair_fragmented_videos
        with self.jobs.lock:
            active = {j.song_id for j in self.jobs.jobs.values() if j.status in ("queued", "running", "waiting")}
        playing = song_id(self.song) if self.song and self.clock.status in ("playing", "paused") else None
        # every song: the fix is a lossless container rewrite, and older versions didn't
        # record which videos they wrote
        todo = [s for s in self.library.songs if song_id(s) not in active and song_id(s) != playing]
        n = repair_fragmented_videos(todo)
        if n:
            log.info("Fixed %d videos so they play on macOS", n)
            self.libmgr.version += 1
        return n

    def reconfigure(self, data_dir: Path, roots: list[Path]) -> None:
        """Switch Clone Hero data folder / song folders without restarting."""
        self.data_dir = data_dir
        self.library.roots = list(roots)
        lm = self.libmgr
        lm.data_dir = data_dir
        lm.disabled_dir = data_dir / "Disabled Songs"
        self.watcher.logs_dir = data_dir / "Logs"
        self.watcher.current_file = None
        log.info("Using Clone Hero data folder %s, song folders: %s", data_dir,
                 ", ".join(map(str, roots)) or "(none)")

        def work():
            lm.rescan()
            self.build_preview_index()
        threading.Thread(target=work, daemon=True, name="rescan").start()

    def _score_files(self) -> list[Path]:
        """Where Clone Hero writes scorestats.json (looked up at most once a minute)."""
        t, files = self._score_cache
        if time.time() - t > 60:
            from .libmgr import find_game
            from .paths import game_dir
            try:
                game = find_game(self.data_dir, self.settings().get("game_path"))
            except Exception:
                game = None
            files = candidate_files(game_dir(game) if game else None, self.data_dir)
            self._score_cache = (time.time(), files)
        return files

    def _scoredata_files(self) -> list[Path]:
        """Where Clone Hero keeps scoredata.bin (looked up at most once a minute)."""
        t, files = self._scoredata_files_cache
        if time.time() - t > 60:
            from .libmgr import find_game
            from .paths import game_dir
            try:
                game = find_game(self.data_dir, self.settings().get("game_path"))
            except Exception:
                game = None
            files = scoredata_candidates(self.data_dir, game_dir(game) if game else None)
            self._scoredata_files_cache = (time.time(), files)
        return files

    def _scoredata_rows(self, plays: list[dict]) -> list[dict]:
        """scoredata.bin rows with song identities (from recorded plays, else the library), or []."""
        from . import playstats
        rows = self.scoredata.read()
        if not rows:
            return []
        lm = self.libmgr
        idx = lm.hash_to_id()
        by_id = lm.by_id

        def lookup(checksum):
            s = by_id.get(idx.get(checksum))
            return (s.artist, s.name) if s else None
        return playstats.resolve_scoredata(rows, plays, lookup)

    def ch_account_id(self) -> int:
        """The VERIFIED CH Leaderboards account id (0 = none). A username saved before 2.7.0 without a CH sign-in does not count."""
        st = self.settings()
        return int(st.get("ch_account_id") or 0) if st.get("ch_verified") else 0

    def ch_launch_session(self) -> dict:
        """How Clone Hero would be launched: {"state": "unlinked" | "off" | "ready" | "needs_signin", "username", "expires", "token"}.
        `token` is only present for "ready" and is for launch_game() alone: never log it or send it to the UI."""
        st = self.settings()
        if not self.ch_account_id():
            return {"state": "unlinked"}
        base = {"username": st.get("ch_username") or ""}
        if not st.get("launch_signed_in", True):
            return dict(base, state="off")
        from . import chlink
        sess = chlink.load_session()           # an expired session is deleted here
        if not sess:
            return dict(base, state="needs_signin")
        return dict(base, state="ready", expires=sess["expires"], token=sess["token"])

    def refresh_ch_profile(self) -> None:
        """Fetch the verified CH Leaderboards profile live (Sync now): Profile uses it."""
        aid = self.ch_account_id()
        if aid:
            try:
                self.lb.profile(aid, max_age=0)
            except Exception as e:
                log.info("CH Leaderboards profile not refreshed: %s", e)

    def career_snapshot(self) -> dict:
        """The unfiltered Profile totals, as uploaded for the website (CH stats come from the server, not from here)."""
        from . import playstats
        plays = self.playlog.all()
        res = playstats.compute(plays, scoredata=self._scoredata_rows(plays))
        return playstats.career_snapshot(res, __version__)

    def _song_length(self, checksum: str, artist: str, name: str) -> float | None:
        from .library import norm_key
        want = norm_key(f"{artist} - {name}")
        for s in self.library.songs:
            if s.key == want and s.length_s:
                return s.length_s
        return None

    def set_ch_link(self, username: str, account_id: int, verified: bool) -> None:
        """Remember the CH account linked by a CH sign-in (or, with ('', 0, False), unlinked). Only chlink.py calls this
        after the server has verified the link; the typed-username path no longer exists."""
        self.update_settings({"ch_username": username, "ch_account_id": int(account_id), "ch_verified": bool(verified)})
        self.playlog.clear_leaderboard()      # another account (or none): imported scores must be re-fetched

    def after_login(self):
        """First sync after signing in; adopts a CH link verified on another machine (server-written, so trustworthy)."""
        self.cloudsync.sync_all()
        self.friends.poll()
        try:
            prof = self.cloud.get_profile() or {}
            if prof.get("ch_verified_at") and prof.get("ch_account_id") and not self.settings().get("ch_verified"):
                self.set_ch_link(str(prof.get("ch_username") or ""), int(prof["ch_account_id"]), True)
        except Exception as e:
            log.info("Could not read the cloud profile: %s", e)

    def settings(self) -> dict:
        s = dict(self.DEFAULTS)
        s.update(self.store.get("settings", {}) or {})
        return s

    def _sd_min_p(self) -> int:
        """Lowest SD class to accept when a video has no HD version; 0 when the setting is off."""
        s = self.settings()
        return min(youtube.SD_CHOICES[0], max(youtube.SD_CHOICES[-1], int(s.get("sd_min_p") or 360))) if s.get("sd_fallback") else 0

    def update_settings(self, values: dict) -> dict:
        cur = self.store.get("settings", {}) or {}
        for k, v in values.items():
            if k in self.DEFAULTS:
                cur[k] = v
        self.store.set("settings", cur)
        s = self.settings()
        self.in_game = bool(s["in_game"]) and self.use_youtube
        self.prefetch = bool(s["prefetch"])
        self.game_lyrics = bool(s["game_lyrics"])
        self.game_yt.pref_p = int(s["pref_p"])
        self.game_yt.sd_min_p = self._sd_min_p()
        if "yt_cookies" in values or "yt_cookies_file" in values:
            youtube.set_cookies(s.get("yt_cookies"), s.get("yt_cookies_file"))
            threading.Thread(target=youtube.check_cookies, daemon=True, name="cookie-check").start()
        if "language" in values:
            self.apply_language()
        self.jobs.set_workers(int(s["workers"]) or min(4, __import__("os").cpu_count() or 2))
        return s

    def apply_language(self) -> str:
        """Switch the backend (and, through the next snapshot, every open page) to the chosen language."""
        before = i18n.LANG
        lang = i18n.set_lang(i18n.resolve(self.settings().get("language"), self.locales or i18n.os_locales()))
        if lang != before:
            self.broadcast()
        return lang

    def needs_prep(self, song: Song) -> bool:
        per = self.store.song(song.key)
        if per.get("game_skip"):
            return False
        if not ingame.has_video(song) and not per.get("video_failed"):
            base = self.store.song(ingame.base_key(song))
            recent_fail = base.get("failed") and time.time() - float(base.get("failed_at") or 0) < ingame.FAIL_MEMORY_S
            if not recent_fail or base.get("video_id"):
                return True
        if (self.game_lyrics and not per.get("game_lyrics") and not per.get("lyrics_none")
                and not song.chart_lyrics()):
            return True
        return False

    def queue_song(self, song: Song, kind: str, priority: int = PRIO_BATCH, **options) -> Job:
        title = song.display
        job = Job(kind, title, song_id=song_id(song), options=options, priority=priority)
        try:
            job.chart = {"path": str(song.path), "md5": self.libmgr.chart_md5(song, compute=True),
                         "charter": self.libmgr.charter_of(song), "key": song.key}
        except Exception:
            job.chart = {"path": str(song.path), "md5": None, "charter": "", "key": song.key}
        return self.jobs.submit(job)

    def _locate_chart(self, job: Job) -> Song:
        """The Song this job is for, with a chart file that exists. If it moved, find it again by md5, else by
        charter; if it is gone, fail clearly (never a raw Errno)."""
        song = self.libmgr.get(job.song_id)
        if song is not None and song.path.exists():
            return song
        ch = job.chart or {}
        if song is not None or ch:
            try:
                self.library.scan()
                self.libmgr._reindex()
            except Exception as e:
                log.warning("rescan while looking for a moved chart failed: %s", e)
            same = [s for s in self.library.songs if s.path.exists() and s.key == (ch.get("key") or (song and song.key))]
            md5 = (ch.get("md5") or "").upper()
            hit = [s for s in same if md5 and (self.libmgr.chart_md5(s, compute=True) or "") == md5]
            if not hit and ch.get("charter"):
                want = norm_key(ch["charter"])
                hit = [s for s in same if norm_key(self.libmgr.charter_of(s)) == want]
            if len(hit) == 1:
                return hit[0]
        raise RuntimeError(ingame.chart_gone())

    def song_job_status(self, song: Song) -> str | None:
        sid = song_id(song)
        for j in self.jobs.snapshot()["jobs"]:
            if j["songId"] == sid:
                if j["status"] == "done":
                    return j["result"]
                if j["status"] == "failed":
                    return _("job.failed", error=j["error"])
                return j["step"] or j["status"]
        return None

    def _job_busy(self, job: Job):
        if job.kind == "autochart" and job.options.get("separates") and any(
                j is not job and j.kind == "autochart" and j.status == "running" and j.options.get("separates")
                for j in self.jobs.jobs.values()):
            return _("ac.step.waiting")
        if not job.song_id or not self.song:
            return False
        return (song_id(self.song) == job.song_id and self.clock.status in ("playing", "paused"))

    # ---- a friend's setlist: install what is missing, then write the .setlist from the local copies
    def register_friend_setlist(self, name: str, rows: list[dict], jobs: list[Job], append: bool = False):
        """Wait for these download jobs, then queue the 'setlist' job that writes the Clone Hero .setlist. A job
        may feed several setlists (options["fsl"] is a token or a list of tokens). Register BEFORE submitting the
        jobs; jobs that already finished are not waited for, and with nothing left to wait for the setlist is
        queued at once."""
        token = uuid.uuid4().hex
        with self._psl_lock:
            waiting = {j.id for j in jobs if j.status not in ("done", "failed", "cancelled")}
            if waiting:
                self.pending_setlists[token] = {"name": name, "rows": rows, "append": append, "jobs": waiting}
                for j in jobs:
                    if j.id in waiting:
                        cur = j.options.get("fsl")
                        toks = [cur] if isinstance(cur, str) else list(cur or [])
                        j.options["fsl"] = toks + [token]
                return
        self.submit_setlist_job(name, rows, append)

    def submit_friend_jobs(self, jobs: list[Job]):
        """Submit each job once, however many setlists wait for it."""
        for j in jobs:
            if j.id not in self._fsl_submitted:
                self._fsl_submitted.add(j.id)
                self.jobs.submit(j)

    def queue_friend_setlist(self, name: str, rows: list[dict], jobs: list[Job], append: bool = False):
        """Register the setlist, then submit its download jobs (those not already submitted)."""
        self.register_friend_setlist(name, rows, jobs, append)
        self.submit_friend_jobs(jobs)

    def submit_setlist_job(self, name: str, rows: list[dict], append: bool = False):
        self.jobs.submit(Job("setlist", _("job.setlist_title", name=name), options={"name": name, "rows": rows, "append": append},
                             priority=PRIO_USER))

    def _friend_job_finished(self, job: Job):
        cur = job.options.get("fsl")
        toks = [cur] if isinstance(cur, str) else list(cur or [])
        ready = []
        with self._psl_lock:
            for tok in toks:
                p = self.pending_setlists.get(tok)
                if not p:
                    continue
                p["jobs"].discard(job.id)
                if not p["jobs"]:
                    self.pending_setlists.pop(tok, None)
                    ready.append(p)
        for p in ready:
            self.submit_setlist_job(p["name"], p["rows"], p.get("append", False))

    def _run_setlist(self, job: Job, progress) -> str:
        from . import setlists as sl
        o = job.options
        progress(_("job.setlist_matching"))
        self.libmgr._reindex()
        self.libmgr._hash_index()
        find = self.friends.matcher()
        entries, seen, missing = [], set(), 0
        for r in o["rows"]:
            s = find(r)
            h = s is not None and self.libmgr.chart_md5(s, compute=True)
            if not h:
                missing += 1
            elif h not in seen:
                seen.add(h)
                entries.append((h, 100))
        if not entries:
            raise RuntimeError(_("job.setlist_empty"))
        progress(_("job.setlist_writing"))
        name = sl.safe(o["name"])
        if o.get("append"):
            sl.add(self.data_dir, name, [h for h, _sp in entries])
        else:
            sl.save(self.data_dir, name, entries)
        self.cloudsync.schedule()
        return _("job.setlist_saved", name=name, count=len(entries), missing=missing)

    def _setlist_watch(self):
        """New, renamed, deleted or edited .setlist files reach the cloud ~3 s later (when sharing is on)."""
        last = None
        while not self._stop.wait(SETLIST_WATCH_S):
            try:
                last = self.cloudsync.watch_setlists(self.data_dir, last)
            except Exception as e:
                log.debug("setlist watch failed: %s", e)

    def _friends_poll(self):
        while not self._stop.wait(FRIENDS_POLL_S):
            self.friends.poll()

    def _job_changed(self, job: Job):
        if job.options.get("fsl") and job.status in ("done", "failed", "cancelled"):
            self._friend_job_finished(job)
        if self.song and job.song_id == song_id(self.song):
            if job.status == "done" and self.video.get("kind") != "local":
                # the song now has its own video file: show that one
                threading.Thread(target=self._prepare_video, args=(self.song, self.prepare_token),
                                 daemon=True).start()
            self.broadcast(full=False)

    def _run_job(self, job: Job, progress) -> str:
        if job.kind == "download":
            return self._run_download(job, progress)
        if job.kind == "setlist":
            return self._run_setlist(job, progress)
        if job.kind == "autochart":
            from .autochart import service
            return service.run(self, job, progress)
        song = self._locate_chart(job)
        o = job.options
        parts = []
        if job.kind == "convert":
            try:
                name = ingame.convert_song_video(song, self.store, progress)
            finally:
                if song.path.exists():
                    self.libmgr.refresh_song(song)
            if name:
                job.video_added = True
                self.unplayable = [i for i in self.unplayable if i != job.song_id]
                self.store.update_song(song.key, game_video=name)
                return _("job.video_converted", file=name)
            self.unplayable = [i for i in self.unplayable if i != job.song_id]
            return _("job.already_set_up")
        try:
            if job.kind in ("metadata", "full"):
                ch = metadata.apply(song, overwrite=bool(o.get("overwrite", self.settings()["metadata_overwrite"])),
                                    progress=progress)
                parts.append(_("job.metadata_changed", fields=join([_("meta.field." + k) if i18n.has("meta.field." + k) else k
                                                                   for k in ch], ", ")) if ch else _("job.metadata_current"))
            if job.kind == "media" and o.get("resync"):
                r = ingame.resync(song, self.game_yt, self.store, progress=progress)
                bits = [x for x in ((r.get("video") and _("job.video_sync_updated")), (r.get("lyrics") and _("job.lyrics_moved"))) if x]
                return join(bits, ", ") if bits else _("job.nothing_to_update")
            if job.kind in ("media", "full"):
                if o.get("force"):
                    self.store.update_song(song.key, video_failed=None, lyrics_none=None,
                                           video_failed_at=None, video_failed_reason=None)
                    self.store.update_song(ingame.base_key(song), failed=None, failed_at=None)
                r = ingame.prepare(song, self.game_yt, self.store,
                                   video=o.get("video", True), lyrics=o.get("lyrics", self.game_lyrics),
                                   force_video=bool(o.get("force")),
                                   replace_low_res=o.get("replace_low_res", self.settings()["replace_low_res"]),
                                   progress=progress, defer_video=True, stage=True)
                cont = r.pop("continuation", None)
                if cont is not None:
                    # the VP8 encode runs on the conversion stage; this worker moves on to the next song
                    def finish(progress, cont=cont, song=song, job=job, o=o, parts=parts):
                        try:
                            r = cont(progress)
                            self._media_result(song, job, o, r, parts)
                        except FileNotFoundError as e:
                            if str(song.path) in str(e.filename or "") or not song.path.exists():
                                raise RuntimeError(ingame.chart_gone()) from e
                            raise
                        finally:
                            self._refresh_quietly(song)
                        return join(parts) if parts else _("job.done")
                    return Deferred(finish, cont.abort)
                self._media_result(song, job, o, r, parts)
        except FileNotFoundError as e:
            if str(song.path) in str(e.filename or "") or not song.path.exists():
                raise RuntimeError(ingame.chart_gone()) from e
            raise
        finally:
            try:
                if song.path.exists():
                    self.libmgr.refresh_song(song)
            except Exception as e:      # bookkeeping only; the song itself is done
                log.warning("Could not refresh %s in the library view: %s", song.display, e)
        return join(parts) if parts else _("job.done")

    MAX_VIDEO_RESUMES = 4

    def _refresh_quietly(self, song: Song):
        try:
            if song.path.exists():
                self.libmgr.refresh_song(song)
        except Exception as e:      # bookkeeping only; the song itself is done
            log.warning("Could not refresh %s in the library view: %s", song.display, e)

    def _media_result(self, song: Song, job: Job, o: dict, r: dict, parts: list) -> None:
        if r.get("lyrics") == "none found":
            self.store.update_song(song.key, lyrics_none=True)
        if r.get("video"):
            telemetry.event("add_video", result="ok")
        elif o.get("video", True) and self.store.song(song.key).get("video_failed"):
            telemetry.event("add_video", result="fail")
        if r.get("lyrics") in ("added", "none found"):
            telemetry.event("add_lyrics", result="ok" if r["lyrics"] == "added" else "fail")
        res = self.store.song(song.key).get("video_res")
        if r.get("video"):
            job.video_added = True
            sd = bool(self.store.song(song.key).get("video_sd") and res)
            if song.is_sng:
                parts.append(_("job.video_sng_sd" if sd else "job.video_sng_res", res=res) if res else _("job.video_sng"))
            else:
                parts.append(_("job.video_saved_sd" if sd else "job.video_saved_res", res=res, file=r["video"]) if res else _("job.video_saved", file=r["video"]))
        if r.get("lyrics") == "added":
            parts.append(_("job.lyrics_added"))
        if r.get("video_pending"):
            parts.append(self._video_pending(song, job, r["video_pending"]))
        else:
            self.store.update_song(song.key, video_pending=None)
        if not r.get("video") and not r.get("lyrics") == "added" and not r.get("video_pending"):
            parts.append(_("job.already_set_up"))

    def _video_pending(self, song: Song, job: Job, signal: str) -> str:
        """YouTube is limiting requests: the rest of the job is done; mark the video as pending and queue
        its video step again for when the cool-down ends (a later Run also picks it up)."""
        self.store.update_song(song.key, video_pending=True)
        n = int(job.options.get("resumes", 0))
        if job.cancel.is_set():
            return _("job.cancelled")
        label = youtube.SIGNAL_LABELS.get(signal, signal)
        if n < self.MAX_VIDEO_RESUMES:
            nj = self.queue_song(song, "media", PRIO_LIBRARY, lyrics=False, resumes=n + 1)
            nj.not_before = max(nj.not_before, youtube.GATE.paused_until + 1)
        return _("job.video_pending", signal=label)

    def adopt_existing(self, job: Job, item: dict, loose: bool = False):
        """An install of a missing favourite is skipped because the chart is already here: star that chart
        and drop the missing record. Finds it by md5, else by favmatch on the favourite's (or item's)
        artist/title/charter. loose: also accept the favourite's artist/title with the item's charter."""
        key = job.options.get("fav_key")
        if not (job.options.get("mark_fav") and key):
            return None
        lm = self.libmgr
        rec = dict((lm.store.get("favs", {}) or {}).get(key) or {})
        rec["md5"] = rec.get("md5") or job.options.get("fav_checksum") or item.get("md5")
        rec["artist"] = rec.get("artist") or item.get("artist")
        rec["name"] = rec.get("name") or item.get("name")
        rec["charter"] = rec.get("charter") or job.options.get("fav_charter") or ""
        found = lm.find_present_chart(rec)
        if found is None and item.get("charter"):
            found = lm.find_present_chart({"artist": item.get("artist"), "name": item.get("name"),
                                           "md5": item.get("md5"), "charter": item["charter"]})
        if found is None and loose and not rec["charter"]:
            found = lm.find_present_chart({**rec, "charter": item.get("charter") or ""})
        if found is None:
            return None
        if not lm.adopt_fav(key, found):                # no stored record (cloud-only row): just star it
            lm.set_fav([found], True)
            self.cloudsync.rekey(key, lm.chart_key(found, compute=True))
        return found

    def _run_download(self, job: Job, progress) -> str:
        from .sources import install as inst
        progress(_("job.checking_existing"))
        s = self.settings()
        root = self.library.roots[0] if self.library.roots else self.data_dir / "Songs"
        dest = root / s["download_subdir"] if s["download_subdir"] else root
        item = job.item or {}
        if not job.options.get("force"):
            have = self.adopt_existing(job, item)       # a favourite's chart that is already here (fuzzy)
            if have is not None:
                return _("job.in_library", name=have.path.name)
        if item.get("ownedSameChart") and not job.options.get("force"):
            self.adopt_existing(job, item, loose=True)
            return _("job.in_library_same")
        from .sources import fallback
        row = job.options.get("fav_row")

        def more(tried):        # a favourite: other charts by the same charter, ignoring links that just failed
            from .cloud import resolve_candidates
            return resolve_candidates(row, skip_urls=tried) if row else []
        try:
            paths, item = fallback.download_first_working(
                item, lambda it: inst.install(it, dest, progress=progress, cancel=job.cancel), more, progress)
        except inst.AlreadyInstalled as e:
            self.adopt_existing(job, item, loose=True)
            return _("job.in_library", name=e)
        gone = [p for p in paths if not Path(p).exists()]
        if gone:        # never go on to processing something that was not written
            raise RuntimeError(_("job.not_in_songs", name=gone[0].name))
        progress(_("job.indexing"))
        self.library.scan()
        self.libmgr._reindex()
        self.build_preview_index()
        new = [x for x in self.library.songs if any(str(x.path) == str(p) for p in paths)]
        fav_targets = list(new)
        want_c = norm_key(job.options.get("fav_charter") or "")
        if want_c:      # star exactly the chart that was favourited (the charter), not other charts in a pack
            fav_targets = [x for x in new if norm_key(self.libmgr.charter_of(x)) == want_c] or fav_targets
        for x in new:
            progress(_("job.saving_chart"))      # raises when the job was cancelled: nothing more is queued
            if item.get("source") == "encore":      # remember where it came from, to reinstall it elsewhere
                self.store.update_song(x.key, src_encore_md5=item.get("md5"), src_url=item.get("downloadUrl"))
            elif item.get("source") == "rhythmverse":
                self.store.update_song(x.key, src_rv_id=item.get("id"), src_rv_url=item.get("pageUrl"),
                                       src_url=item.get("downloadUrl"))
            if job.options.get("mark_fav") and x in fav_targets:      # installed from the cloud favourites list
                self.libmgr.set_fav([x], True)
                if job.options.get("fav_key"):
                    self.libmgr.drop_missing_fav(job.options["fav_key"], x)
                    self.cloudsync.state.setdefault("aliases", {})[job.options["fav_key"]] = \
                        self.libmgr.chart_key(x, compute=True)
            self.libmgr.refresh_song(x)
            if job.options.get("process", s["auto_process_downloads"]) and not job.cancel.is_set():
                progress(_("job.queuing_processing"))
                self.queue_song(x, "full", PRIO_BATCH)
        return _("job.installed", count=len(paths))

    def simulate(self, name: str):
        """Pretend the game loaded a song (for testing without the game)."""
        self.watcher.handle_line(f"[Log] Loading Song: {name}")

    def _telemetry_start(self) -> dict:
        """app_start properties (enums and buckets only)."""
        import platform
        try:
            hwvideo.capabilities()
            kind = {"cuda": "nvidia", "videotoolbox": "apple", "d3d11va": "d3d11", "vaapi": "vaapi",
                    "vaapi_enc": "vaapi", "cpu": "cpu"}.get(hwvideo.best().key, "unknown")
        except Exception:
            kind = "unknown"
        return {"arch": platform.machine().lower()[:12] or "unknown", "signed_in": bool(self.cloud.signed_in),
                "library_size_bucket": telemetry.library_bucket(len(self.library.songs)), "gpu_kind": kind}

    def start(self):
        from .paths import wipe_cache
        s = self.settings()
        telemetry.get().on_start = self._telemetry_start
        telemetry.get().allowed = lambda: terms.accepted(self.settings())      # statistics start only after acceptance
        threading.Thread(target=telemetry.apply, daemon=True, name="telemetry-start").start()
        wipe_cache()                 # the preview/work cache is per session; also removes the old config_dir/video-cache
        self.watcher.start()
        self.playwatcher.start()
        if self.cloud.signed_in:
            threading.Thread(target=self.cloudsync.sync_all, daemon=True, name="cloud-sync").start()
            threading.Thread(target=self.friends.poll, daemon=True, name="friends-poll").start()
        threading.Thread(target=self._friends_poll, daemon=True, name="friends-poll-loop").start()
        threading.Thread(target=self._setlist_watch, daemon=True, name="setlist-watch").start()
        self.jobs.start()
        threading.Thread(target=hwvideo.capabilities, daemon=True, name="hw-probe").start()
        def scan_then_repair():
            from .library import sweep_temp_files
            sweep_temp_files(self.library.roots + [self.libmgr.disabled_dir])
            self.libmgr.rescan()
            self.repair_videos()
        threading.Thread(target=scan_then_repair, daemon=True).start()
        if self.in_game and self.store.get("prepare_library"):
            self.prepare_library()


# ======================================================================== HTTP
# POSTs that keep working while an update is required: the update screen itself, the UI reporting its language
# (so the screen is translated), and quitting.
UPDATE_OPEN_POSTS = frozenset({"/api/update/check", "/api/update/install", "/api/i18n", "/api/quit"})


def _branded(data: bytes) -> bytes:
    """Pages and catalogs carry the product's name; the beta shows its own."""
    if not chcompanion.BETA:
        return data
    return brand(data.decode("utf-8")).replace("Clone Hero<br>Companion", "Clone Hero<br>Companion Beta").encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "CloneHeroCompanion/" + __version__
    companion: Companion = None  # set by serve()

    def log_message(self, fmt, *args):
        log.debug("http: " + fmt, *args)

    # -------------------------------------------------- helpers
    def _send(self, code: int, body: bytes, ctype: str = "application/json", extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(i18n.deep_render(obj)).encode("utf-8"))

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _serve_file(self, path: Path, ctype: str | None = None):
        size = path.stat().st_size
        ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng and rng.startswith("bytes="):
            a, __, b = rng[6:].split(",")[0].partition("-")
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            else:
                start = max(0, size - int(b))
            end = min(end, size - 1)
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _proxy_youtube(self, vid: str):
        c = self.companion
        for attempt in range(2):
            try:
                r = c.yt.resolve(vid)
            except Exception as e:
                return self._json({"error": msg_of(e)}, 502)
            headers = {k: v for k, v in (r.get("headers") or {}).items()
                       if k.lower() in ("user-agent", "accept-language")}
            if self.headers.get("Range"):
                headers["Range"] = self.headers["Range"]
            req = urllib.request.Request(r["url"], headers=headers)
            try:
                up = net.urlopen(req, timeout=20)
            except urllib.error.HTTPError as e:
                if e.code in (403, 410) and attempt == 0:
                    c.yt._cache.pop(vid, None)
                    continue
                if e.code == 416:
                    return self._send(416, b"", "text/plain")
                return self._json({"error": _("api.upstream", code=e.code)}, 502)
            except Exception as e:
                return self._json({"error": msg_of(e)}, 502)
            try:
                self.send_response(up.status)
                for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    if up.headers.get(h):
                        self.send_header(h, up.headers[h])
                if not up.headers.get("Accept-Ranges"):
                    self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                while True:
                    chunk = up.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # browser seeked / closed
            finally:
                up.close()
            return

    # -------------------------------------------------- routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        c = self.companion
        url = urllib.parse.urlparse(self.path)
        p = url.path
        try:
            if p in ("/", "/app", "/index.html"):
                html = resource_path("web", "app.html").read_bytes()
                if chcompanion.BETA:      # beta-only pages are added by their own script
                    html = html.replace(b"</body>", b'<script src="/static/autochart.js"></script>\n</body>')
                return self._send(200, _branded(html), "text/html; charset=utf-8")
            if p in ("/now", "/karaoke"):
                html = resource_path("web", "index.html").read_bytes()
                return self._send(200, _branded(html), "text/html; charset=utf-8")
            if p.startswith("/static/i18n/"):
                code = p.rsplit("/", 1)[-1]
                f = resource_path("web", "i18n", code)
                if not re.fullmatch(r"[A-Za-z-]{2,8}\.json", code) or not f.is_file():
                    return self._json({"error": _("api.not_found")}, 404)
                return self._send(200, _branded(f.read_bytes()), "application/json; charset=utf-8")
            if p.startswith("/static/"):
                name = p.rsplit("/", 1)[-1]
                f = resource_path("web", name)
                if not f.is_file() or "/" in name or "\\" in name or (name == "autochart.js" and not chcompanion.BETA):
                    return self._json({"error": _("api.not_found")}, 404)
                ctype = {"js": "text/javascript", "css": "text/css", "svg": "image/svg+xml",
                         "png": "image/png"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
                return self._send(200, f.read_bytes(), ctype + "; charset=utf-8" if ctype.startswith("text") else ctype)
            from . import api
            try:
                if api.handle(self, "GET", p, urllib.parse.parse_qs(url.query), {}):
                    return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                raise
            except Exception as e:
                log.exception("API error on %s", p)
                return self._json({"error": msg_of(e)}, 500)
            if p == "/api/state":
                return self._json(c.snapshot())
            if p == "/api/debug":
                return self._json({"events": c.watcher.debug_events, "raw": c.watcher.raw_lines[-120:], "log": c.watcher.current_file,
                                   "startLead": c.store.get("start_lead"),
                                   "leadSamples": c.store.get("lead_samples"),
                                   "songs": len(c.library.songs)})
            if p == "/events":
                return self._sse()
            if p.startswith("/media/cache/"):
                name = urllib.parse.unquote(p.rsplit("/", 1)[-1])
                f = ingame.video_cache_dir() / name
                if "/" in name or "\\" in name or name.startswith(".") or not f.is_file():
                    return self._json({"error": _("api.not_found")}, 404)
                return self._serve_file(f)
            if p == "/media/local":
                v = c.song.local_video() if c.song else None
                if not v:
                    return self._json({"error": _("api.no_video")}, 404)
                return self._serve_file(v)
            if p == "/media/art":
                art = c.song.art_file() if c.song else None
                if not art:
                    return self._json({"error": _("api.no_art")}, 404)
                name, data = art
                return self._send(200, data, mimetypes.guess_type(name)[0] or "image/png")
            if p.startswith("/media/yt/"):
                return self._proxy_youtube(p.rsplit("/", 1)[-1][:11])
            return self._json({"error": _("api.not_found")}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_POST(self):
        c = self.companion
        url = urllib.parse.urlparse(self.path)
        p = url.path
        # an uploaded audio file is streamed to disk by its route, not read here as JSON
        b = {} if chcompanion.BETA and p == "/api/autochart/upload" else self._body()
        u = getattr(c, "updater", None)
        if u is not None and u.required and p not in UPDATE_OPEN_POSTS:
            # a stale tab must not keep working on an outdated app; the update screen's own calls stay open
            return self._json(u.gate_payload(), 426)
        if p not in terms.OPEN_POSTS and not terms.accepted(c.settings()):
            # the Terms of Use / Privacy Policy have not been accepted (yet); the acceptance screen's own calls stay open
            return self._json({"error": "terms_not_accepted", "message": _("api.terms_required")}, 451)
        from . import api
        try:
            if api.handle(self, "POST", p, urllib.parse.parse_qs(url.query), b):
                return
        except Exception as e:
            log.exception("API error on %s", p)
            return self._json({"error": msg_of(e)}, 500)
        if p == "/api/i18n":
            # the UI reports the browser's languages; with the "auto" setting they decide the language
            locs = [str(x) for x in (b.get("locales") or []) if isinstance(x, str)][:8]
            if locs:
                c.locales = locs
            c.apply_language()
            return self._json({"lang": i18n.LANG, "setting": c.settings().get("language"), "languages": i18n.LANGUAGES})
        if p == "/api/offset":
            c.adjust_offset(b.get("kind", "lyrics"), b.get("delta"), b.get("value"))
            return self._json({"ok": True})
        if p == "/api/video/next":
            c.next_video(int(b.get("step", 1)))
            return self._json({"ok": True})
        if p == "/api/video/set":
            return self._json({"ok": c.set_video(str(b.get("url", "")))})
        if p == "/api/video/local":
            if c.song:
                c.store.update_song(c.song.key, prefer_youtube=None)
                threading.Thread(target=c._prepare_video, args=(c.song, c.prepare_token), daemon=True).start()
            return self._json({"ok": True})
        if p == "/api/install":
            return self._json({"status": c.install_current()})
        if p == "/api/prepare-library":
            c.store.set("prepare_library", True)
            return self._json({"queued": c.prepare_library()})
        if p == "/api/quit":
            c.quit_requested.set()  # before replying, so the caller sees it already set
            return self._json({"ok": True})
        if p == "/api/simulate":
            c.simulate(str(b.get("song", "")))
            return self._json({"ok": True})
        if p == "/api/clock":  # manual control (simulate pause/resume)
            line = {"pause": "[Log] Seeking to song time:%s" % round(c.clock.now(), 3)}.get(b.get("action"))
            if b.get("action") == "resume":
                line = "[Log] Seeking to song time:%s" % round(max(0, c.clock.now() - 1.5), 3)
            if line:
                c.watcher.handle_line(line)
            return self._json({"ok": True})
        return self._json({"error": _("api.not_found")}, 404)

    def _sse(self):
        c = self.companion
        q: queue.Queue = queue.Queue(maxsize=50)
        with c.clients_lock:
            c.clients.append(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(f"data: {json.dumps(i18n.deep_render(c.snapshot()))}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=10)
                    self.wfile.write(f"data: {msg}\n\n".encode())
                except queue.Empty:
                    # heartbeat keeps the connection and the page's clock in sync
                    self.wfile.write(f"event: ping\ndata: {time.time()}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with c.clients_lock:
                if q in c.clients:
                    c.clients.remove(q)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(companion: Companion, host: str, port: int) -> Server:
    Handler.companion = companion
    last_err = None
    for p in [port] + list(range(port + 1, port + 10)):
        try:
            srv = Server((host, p), Handler)
            threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
            return srv
        except OSError as e:
            last_err = e
    raise last_err  # type: ignore[misc]
