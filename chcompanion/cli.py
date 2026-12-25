"""Command line entry point."""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time

import chcompanion

from . import APP_ID, DEFAULT_PORT, DISPLAY_VERSION, PRODUCT_NAME, __version__, youtube
from .app import Companion, serve
from . import ingame
from .library import Library
from .paths import config_dir, find_data_dir, import_stable_settings, read_settings, song_dirs
from .store import Store
from .process import open_url

BANNER = r"""
  {name} {v} - music videos + sing-along lyrics for Clone Hero
"""


def _setup_logging(verbose: bool):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname).1s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3",):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _log_to_file():
    try:
        fh = logging.FileHandler(config_dir() / "companion.log", mode="w", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname).1s %(name)s: %(message)s"))
        logging.getLogger().addHandler(fh)
    except Exception:
        pass


def _common(p: argparse.ArgumentParser):
    p.add_argument("--data-dir", help="Clone Hero data folder (the one containing settings.ini, Logs/ and Songs/)")
    p.add_argument("--songs-dir", action="append", default=[], help="extra song folder to index (repeatable)")
    p.add_argument("-v", "--verbose", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=APP_ID,
                                 description="Shows the current Clone Hero song's music video and synced lyrics.")
    ap.add_argument("--version", action="version", version=DISPLAY_VERSION)
    sub = ap.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="watch the game and serve the companion page (default)")
    _common(run)
    run.add_argument("--host", default="127.0.0.1",
                     help="address to listen on (use 0.0.0.0 to open the page from a TV/phone on your network)")
    run.add_argument("--port", type=int, default=DEFAULT_PORT)
    run.add_argument("--no-browser", action="store_true", help="never open the page automatically")
    run.add_argument("--no-youtube", action="store_true", help="only use video files found in song folders")
    run.add_argument("--no-lrclib", action="store_true", help="only use lyrics contained in the charts")
    run.add_argument("--no-in-game", action="store_true",
                     help="don't put videos/lyrics into song folders (companion page only)")
    run.add_argument("--no-prefetch", action="store_true",
                     help="don't prepare songs while they are highlighted in the menu")
    run.add_argument("--no-game-lyrics", action="store_true",
                     help="don't write LRCLIB lyrics into charts that have none (keeps chart checksums/scores unchanged)")
    run.add_argument("--prepare-library", action="store_true",
                     help="prepare every song in the library in the background")
    run.add_argument("--open-browser", action="store_true", help="open the companion page on start")
    run.add_argument("--max-height", type=int, default=1080, help="max video height for the companion page")
    run.add_argument("--window", action="store_true", help="open the app window (default when started without arguments)")
    run.add_argument("--smoke-window", action="store_true",
                     help="CI check: open the native window, wait for the page to load, print the backend and exit")
    run.add_argument("--game-max-height", type=int, default=720,
                     help="max height of videos saved for Clone Hero (default 720)")

    prep = sub.add_parser("prepare", aliases=["install-videos"],
                          help="put music videos and lyrics into song folders so Clone Hero shows them")
    _common(prep)
    prep.add_argument("filter", nargs="*", help="only songs whose 'Artist - Name' contains these words")
    prep.add_argument("--no-video", action="store_true")
    prep.add_argument("--no-lyrics", action="store_true")
    prep.add_argument("--force", action="store_true", help="replace videos that are already there")
    prep.add_argument("--limit", type=int, default=0, help="stop after N songs")
    prep.add_argument("--max-height", type=int, default=720)
    prep.add_argument("--dry-run", action="store_true", help="only show which video each song would get")

    rest = sub.add_parser("restore", help="undo everything the companion changed in your songs")
    _common(rest)
    rest.add_argument("filter", nargs="*")

    doc = sub.add_parser("doctor", help="check the setup")
    _common(doc)
    doc.add_argument("--report", help="also write the report to this file")

    ly = sub.add_parser("lyrics", help="print the synced lyrics found for a song (debugging)")
    _common(ly)
    ly.add_argument("song", help="'Artist - Name' as shown in the game")
    return ap


def _load(args) -> tuple:
    explicit = args.data_dir
    try:
        saved = Store(config_dir() / "config.json").get("settings", {}) or {}
    except Exception:
        saved = {}
    if not explicit:
        explicit = saved.get("data_dir") or None
    data_dir = find_data_dir(explicit)
    if data_dir is None and explicit and not args.data_dir:
        data_dir = find_data_dir(None)       # saved folder vanished: fall back to auto-detect
    if data_dir is None and getattr(args, "window", False):
        from .paths import candidate_data_dirs
        data_dir = candidate_data_dirs()[0]     # placeholder until the setup screen picks one
        logging.warning("Clone Hero data folder not found; the app will ask for it (Setup)")
    if data_dir is None:
        print("Could not find your Clone Hero data folder.\n"
              "Start Clone Hero once, or pass it with --data-dir \"/path/to/Clone Hero\".")
        sys.exit(2)
    roots = song_dirs(data_dir, args.songs_dir, only=saved.get("song_dirs") or None)
    lib = Library(roots)
    return data_dir, lib


def youtube_activity_line(st: dict) -> str:
    """'YouTube activity: ...' for doctor and Settings."""
    ll = st.get("lastLimit")
    if ll:
        import time as _t
        ago = max(0, int((_t.time() - ll["at"]) // 60))
        last = (f"last limit {ago} min ago: {ll.get('signalLabel') or ll.get('signal')}"
                f"{' on ' + ll['videoId'] if ll.get('videoId') else ''}"
                f" ({ll.get('requests10')} requests in the 10 min before, {ll.get('requests60')} in 60)"
                f" - {ll.get('message') or ''}")
    else:
        last = "no limit seen"
    ck = st.get("cookies") or {}
    sign = (f"sign-in from {ck['mode']}" if ck.get("active") else "no sign-in") + \
           (f" ({ck['error']})" if ck.get("error") else "")
    return (f"YouTube activity: {st.get('requests60', 0)} lookups in the last hour "
            f"(budget {st.get('budget')}), {last}; {sign}")


def update_check_line() -> str:
    """Never blocks and never fails the doctor run."""
    from . import updater
    try:
        r = updater.check_once(timeout=5.0)
    except Exception as e:
        return f"Update check: offline ({e})"
    skipped = "beta build" if chcompanion.BETA else f"{updater.SKIP_ENV}=1"
    return {"skipped": f"Update check: skipped ({skipped})",
            "available": f"Update check: update available {r['latest']} (running {__version__})",
            "current": f"Update check: up to date ({__version__})",
            "offline": f"Update check: offline ({updater.LAST_ERROR or 'no response'})"}[r["state"]]


def cmd_doctor(args) -> int:
    out: list[str] = []
    say = out.append
    data_dir, lib = _load(args)
    say(f"Data folder : {data_dir}")
    say(f"Song folders: {', '.join(str(r) for r in lib.roots) or '(none)'}")
    n = lib.scan()
    sng = sum(1 for s in lib.songs if s.is_sng)
    vids = sum(1 for s in lib.songs if not s.is_sng and s.local_video())
    say(f"Songs       : {n} ({sng} .sng packages, {vids} with a video file)")
    logs = sorted((data_dir / "Logs").glob("Session-*.log"))
    say(f"Game logs   : {logs[-1].name if logs else 'none found - start the game once'}")
    cp = read_settings(data_dir)
    sv = cp.get("custom", "song_videos", fallback="?")
    say(f"In-game song videos setting: {'on' if sv == '1' else 'OFF (Settings > Custom Content > Song Videos)' if sv == '0' else 'unknown'}")
    say(f"yt-dlp      : {'available' if youtube.available() else 'missing'}")
    rt = youtube.js_runtime()
    dn = youtube.deno_info() if rt and rt[0] == "deno" else None
    if dn:
        where = "bundled" if dn["bundled"] else "system"
        say(f"JS runtime  : deno {dn['version'] or 'unknown (does not run)'} ({where})")
        say(f"JS path     : {dn['path']}")
    elif rt:
        say(f"JS runtime  : {rt[0]} {rt[1]}")
    else:
        say(f"JS runtime  : none - {youtube.JS_HELP}")
    say(f"yt-dlp-ejs  : {youtube.ejs_status()}")
    from . import potserver
    try:
        say(f"PO tokens   : {potserver.status_line()}")
    finally:
        potserver.stop()
    from . import ytupdate
    ai = ytupdate.active_info()
    say(f"yt-dlp ver  : {ai['version']} ({ai['source']})")
    youtube.GATE.attach(config_dir() / "youtube_activity.json")
    say(youtube_activity_line(youtube.GATE.status()))
    say(update_check_line())
    from . import telemetry
    st = Store(config_dir() / "config.json").get("settings", {}) or {}
    say("Telemetry   : " + ("off (CHC_NO_TELEMETRY)" if telemetry.env_disabled() else "on"))
    from . import gui
    say(f"Window      : {gui.describe_backend()}")
    from .align import ffmpeg_path
    ff = ffmpeg_path()
    say(f"ffmpeg      : {ff or 'not found (needed for video/lyrics alignment)'}")
    if ff:
        from . import hwvideo
        say(hwvideo.describe())
    if ff:
        import subprocess
        from .process import run as run_process, ToolStartError
        try:
            result = run_process([ff, "-version"], capture_output=True, timeout=15)
            say("ffmpeg check: OK" if result.returncode == 0 else f"ffmpeg check: failed (exit {result.returncode})")
            if result.returncode == 0:
                # Exercise media processing from the installed app, not only -version.
                media = run_process([ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                                     "-i", "sine=frequency=440:duration=0.1", "-f", "null", "-"],
                                    capture_output=True, timeout=30)
                say("ffmpeg media: OK" if media.returncode == 0 else f"ffmpeg media: failed (exit {media.returncode})")
        except (OSError, subprocess.TimeoutExpired, ToolStartError) as e:
            say(f"ffmpeg check: failed ({e})")
    try:
        import numpy
        say(f"numpy       : {numpy.__version__}")
    except Exception as e:
        say(f"numpy       : missing ({e})")
    from . import i18n
    have = [c for c in i18n.LANGUAGES if i18n.catalog(c)]
    say(f"Languages   : {len(have)} catalogs" + ("" if len(have) == len(i18n.LANGUAGES) else
                                                 f" (missing: {', '.join(c for c in i18n.LANGUAGES if c not in have)})"))
    store = Store(config_dir() / "config.json")
    say(f"Config      : {config_dir()}  (song start delay {store.get('start_lead')}s, "
        f"{store.get('lead_samples')} calibration samples)")
    text = "\n".join(out)
    print(text)
    if args.report:
        from pathlib import Path
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 0


def cmd_lyrics(args) -> int:
    from .lyrics import fetch_lrclib
    _, lib = _load(args)
    lib.scan()
    song = lib.find(args.song)
    if not song:
        print("Song not found")
        return 1
    lines, src = song.chart_lyrics(), "chart"
    if not lines:
        lines, src = fetch_lrclib(song.artist, song.name, song.length_s), "lrclib"
    print(f"{song.display}  [{src}, {len(lines)} lines]")
    for l in lines:
        print(f"{l['start']:8.2f}  {l['text']}")
    return 0


def _filtered(lib, words):
    words = [w.lower() for w in words]
    return [s for s in sorted(lib.songs, key=lambda s: s.display.lower())
            if all(w in s.display.lower() for w in words)]


def cmd_prepare(args) -> int:
    data_dir, lib = _load(args)
    lib.scan()
    store = Store(config_dir() / "config.json")
    yt = youtube.YouTube(max_height=args.max_height)
    done = skipped = failed = 0
    for s in _filtered(lib, args.filter):
        if args.limit and done >= args.limit:
            break
        if args.dry_run:
            c = yt.search(s)
            print(f"{s.display}: {c[0]['title'] if c else 'nothing found'} "
                  f"({'https://youtu.be/' + c[0]['id'] if c else ''})")
            continue
        need_v = not args.no_video and (args.force or not ingame.has_video(s))
        per = store.song(s.key)
        need_l = (not args.no_lyrics and not per.get("game_lyrics") and not per.get("lyrics_none")
                  and not s.chart_lyrics())
        if not need_v and not need_l:
            skipped += 1
            continue
        print(f"{s.display} ...", end=" ", flush=True)
        try:
            r = ingame.prepare(s, yt, store, video=need_v, lyrics=need_l, force_video=args.force,
                               progress=lambda m, d=s.display: print(f"\r{d} ... {m}      ", end="", flush=True))
            if r.get("lyrics") == "none found":
                store.update_song(s.key, lyrics_none=True)
            parts = [p for p in (r.get("video") and "video", r.get("lyrics") == "added" and "lyrics") if p]
            print(f"\r{s.display} ... {'added ' + ' + '.join(parts) if parts else 'nothing new'}            ")
            done += 1
        except Exception as e:
            print(f"\r{s.display} ... failed: {e}            ")
            failed += 1
    print(f"\nDone: {done} prepared, {skipped} already set up, {failed} failed.")
    cp = read_settings(data_dir)
    if cp.get("custom", "song_videos", fallback="1") == "0":
        print("Note: turn on Settings > Custom Content > Song Videos in Clone Hero to see the videos.")
    return 0 if not failed else 1


def cmd_restore(args) -> int:
    _, lib = _load(args)
    lib.scan()
    store = Store(config_dir() / "config.json")
    n = 0
    for s in _filtered(lib, args.filter):
        changed = ingame.restore(s, store)
        if changed:
            n += 1
            print(f"{s.display}: restored {', '.join(changed)}")
    print(f"Restored {n} songs.")
    return 0


def _running_instance(port: int) -> str | None:
    import json
    import urllib.request
    url = f"http://127.0.0.1:{port}/"
    try:
        with urllib.request.urlopen(url + "api/state", timeout=1.5) as r:
            if "clock" in json.loads(r.read().decode("utf-8")):
                return url
    except Exception:
        pass
    return None


def cmd_run(args) -> int:
    data_dir, lib = _load(args)
    print(BANNER.format(name=PRODUCT_NAME, v=DISPLAY_VERSION))
    # Already running? Just show the existing page.
    existing = _running_instance(args.port)
    if existing:
        logging.info("%s is already running at %s", PRODUCT_NAME, existing)
        if args.window:
            from .gui import run_window
            run_window(existing, threading.Event(), config_dir() / "window")
        elif not args.no_browser:
            open_url(existing)
        return 0
    logging.info("Clone Hero data folder: %s", data_dir)
    lib.scan()
    store = Store(config_dir() / "config.json")
    comp = Companion(data_dir, lib, store, use_youtube=not args.no_youtube,
                     use_lrclib=not args.no_lrclib, in_game=not args.no_in_game,
                     prefetch=not args.no_prefetch, max_height=args.max_height,
                     game_max_height=args.game_max_height, game_lyrics=not args.no_game_lyrics)
    if args.prepare_library:
        store.set("prepare_library", True)
    if not args.no_youtube and not youtube.available():
        logging.warning("yt-dlp not available - YouTube videos disabled")
    srv = serve(comp, args.host, args.port)
    port = srv.server_address[1]
    comp.start()
    url = f"http://127.0.0.1:{port}/"
    logging.info("Companion page: %s  (open it on any screen, or add it to OBS as a Browser Source)", url)
    if args.host not in ("127.0.0.1", "localhost"):
        logging.info("Listening on %s:%d for other devices on your network", args.host, port)
    logging.info("Waiting for Clone Hero... (Ctrl+C to quit)")
    if comp.in_game:
        logging.info("In-game mode: videos and lyrics are added to your songs so Clone Hero shows them.")
        cp = read_settings(data_dir)
        if cp.get("custom", "song_videos", fallback="1") == "0":
            logging.warning("Clone Hero's Song Videos setting is OFF - turn it on in Settings > Custom Content.")
    from . import ytupdate
    ytupdate.start_background_check()
    comp.updater.start()          # blocks the UI (not the CLI commands) when a newer release exists; CHC_SKIP_UPDATE_CHECK=1 disables

    # periodic rescan so newly added songs are found
    def rescan():
        while True:
            time.sleep(900)
            try:
                comp.libmgr.rescan()
                comp.build_preview_index()
            except Exception:
                pass
    threading.Thread(target=rescan, daemon=True).start()
    stop = comp.quit_requested
    try:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except Exception:
        pass
    if args.window:
        from .gui import run_window
        smoke = bool(getattr(args, "smoke_window", False))
        run_window(url, stop, config_dir() / "window", smoke=smoke)
        stop.set()
        if smoke:
            from .gui import SMOKE
            print(f"SMOKE-WINDOW {'OK' if SMOKE['ok'] else 'FAIL'}: {SMOKE['detail']}", flush=True)
            return 0 if SMOKE["ok"] else 1
    else:
        first_run = not store.get("opened_once")
        if not args.no_browser and (args.open_browser or first_run):
            store.set("opened_once", True)
            threading.Timer(0.8, lambda: open_url(url)).start()
        try:
            while not stop.is_set():
                stop.wait(1)
        except KeyboardInterrupt:
            pass
    from . import potserver, telemetry
    comp.jobs.shutdown()
    potserver.stop()
    telemetry.shutdown()
    logging.info("Bye!")
    return 0


def main(argv=None) -> int:
    import os
    if sys.stdout is None:   # windowed (no console) builds
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    from . import ytupdate
    ytupdate.activate_cached()
    youtube.setup_deno_env()
    ap = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    # macOS passes -psn_* when an .app is opened from Finder
    argv = [a for a in argv if not a.startswith("-psn_")]
    if not argv:
        argv = ["run", "--window"]
    elif argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version"):
        argv = ["run"] + argv
    args = ap.parse_args(argv)
    import_stable_settings()      # beta, first run only; before anything reads the settings
    _setup_logging(getattr(args, "verbose", False))
    if getattr(args, "smoke_window", False):
        args.window = True
    if getattr(args, "window", False):
        _log_to_file()
    return {"run": cmd_run, "prepare": cmd_prepare, "install-videos": cmd_prepare,
            "restore": cmd_restore, "doctor": cmd_doctor, "lyrics": cmd_lyrics}[args.cmd](args)
