#!/usr/bin/env python3
"""Time the app's real lookup + download path for one song and count the requests it makes to youtube.com.

    PYTHONPATH=<checkout> python3 scripts/measure_yt.py "Artist - Title" [--keep] [--runs 2]

Runs ingame.download_video (search -> candidate fetch -> download, the same call a job makes) on a throw-away
library, with a fresh YouTube() per run. Prints seconds per phase (search, extraction, media transfer, pacing
waits) and the number of extractions and HTTP requests by host. --runs 2 also shows the second run, which should
be served from the session caches (search results, cookie jar). Needs network and yt-dlp; ffmpeg for alignment.
"""
from __future__ import annotations

import argparse
import collections
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

LOCK = threading.Lock()
T = collections.Counter()          # seconds per phase
N = collections.Counter()          # request / call counts


def timed(label, fn):
    def wrapper(*a, **kw):
        t0 = time.time()
        try:
            return fn(*a, **kw)
        finally:
            with LOCK:
                T[label] += time.time() - t0
                N[label] += 1
    return wrapper


def install_probes():
    from yt_dlp import YoutubeDL
    from chcompanion import youtube

    orig_extract = YoutubeDL.extract_info
    inside = threading.local()           # extract_info calls process_ie_result itself: count only direct calls

    def extract_info(self, url, *a, **kw):
        dl = kw.get("download", a[0] if a else True)
        kind = "search" if str(url).startswith("ytsearch") else ("watch (extract+download)" if dl else "watch (extract)")
        with LOCK:
            N["extraction: " + kind] += 1
        inside.on = True
        try:
            return orig_extract(self, url, *a, **kw)
        finally:
            inside.on = False
    YoutubeDL.extract_info = extract_info

    orig_pie = YoutubeDL.process_ie_result

    def pie(self, ie_result, download=True, extra_info=None):
        if not getattr(inside, "on", False) and isinstance(ie_result, dict) and ie_result.get("formats") and ie_result.get("_type") in (None, "video"):
            with LOCK:
                N["download from cached stream list (no extraction)"] += 1
        return orig_pie(self, ie_result, download, extra_info)
    YoutubeDL.process_ie_result = pie

    orig_urlopen = YoutubeDL.urlopen

    def urlopen(self, req):
        u = getattr(req, "url", str(req))
        host = u.split("/")[2] if "//" in u else u
        with LOCK:
            if host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
                N["HTTP youtube.com"] += 1
            elif host.endswith("googlevideo.com"):
                N["HTTP googlevideo.com (media)"] += 1
            else:
                N["HTTP other: " + host] += 1
        return orig_urlopen(self, req)
    YoutubeDL.urlopen = urlopen

    YT = youtube.YouTube
    for name in ("search", "info", "fetch", "download"):
        if hasattr(YT, name):
            setattr(YT, name, timed("phase " + name, getattr(YT, name)))
    g = youtube.GATE
    g._sleep = timed("pacing waits (gate gaps, budget)", g._sleep)


def make_song(root: Path, artist: str, title: str):
    from chcompanion.library import Library
    d = root / "songs" / f"{artist} - {title}"
    d.mkdir(parents=True)
    (d / "song.ini").write_text(f"[song]\nname = {title}\nartist = {artist}\nalbum = Test\ncharter = measure\n"
                                "song_length = 240000\ndiff_guitar = 3\n", "utf-8")
    (d / "notes.chart").write_text("[Song]\n{\n  Resolution = 192\n}\n[SyncTrack]\n{\n  0 = TS 4\n  0 = B 120000\n}\n"
                                   "[Events]\n{\n}\n[ExpertSingle]\n{\n  0 = N 0 0\n  192 = N 1 0\n}\n", "utf-8")
    lib = Library([root / "songs"])
    lib.scan()
    song = lib.find(f"{artist} - {title}")
    assert song is not None, "could not build the test song"
    return song


def report(run: int, wall: float, outcome: str):
    print(f"\n=== run {run}: {outcome}, {wall:.1f} s wall ===")
    print("seconds per phase (phases nest: fetch includes the media transfer):")
    for k, v in sorted(T.items()):
        print(f"  {k:<42} {v:7.1f} s  ({N[k]} calls)")
    print("requests:")
    for k, v in sorted(N.items()):
        if k.startswith(("extraction", "HTTP", "download from")):
            print(f"  {k:<52} {v}")
    yt_ext = sum(v for k, v in N.items() if k.startswith("extraction"))
    print(f"  => youtube extractions this run: {yt_ext}; HTTP requests to youtube.com: {N['HTTP youtube.com']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("song", help='"Artist - Title"')
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--keep", action="store_true", help="keep the downloaded video")
    a = ap.parse_args()
    if " - " not in a.song:
        ap.error('song must look like "Artist - Title"')
    artist, title = (x.strip() for x in a.song.split(" - ", 1))
    os.environ.setdefault("CHC_NO_TELEMETRY", "1")
    from chcompanion import ingame, youtube
    from chcompanion.store import Store
    install_probes()
    with tempfile.TemporaryDirectory(prefix="measure-yt-") as tmp:
        root = Path(tmp)
        song = make_song(root, artist, title)
        yt = youtube.YouTube()                       # one session: run 2 shows what the caches save
        for run in range(1, a.runs + 1):
            T.clear(), N.clear()
            store = Store(root / f"store{run}.json")
            youtube.GATE.paused_until, youtube.GATE.strikes = 0.0, 0
            t0 = time.time()
            outcome = "ok"
            try:
                p = ingame.download_video(song, yt, store, force=True, convert=False)
                outcome = f"ok -> {Path(p).name}"
                if a.keep:
                    keep = Path.cwd() / f"measure-{run}{Path(p).suffix}"
                    keep.write_bytes(Path(p).read_bytes())
                    outcome += f" (kept as {keep})"
            except Exception as e:                   # noqa: BLE001 - report whatever stopped it
                outcome = f"{type(e).__name__}: {str(e)[:120]}"
            report(run, time.time() - t0, outcome)


if __name__ == "__main__":
    main()
