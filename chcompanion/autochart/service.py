"""The Auto-chart feature of the app: its HTTP routes and the "autochart" job.

Sources: an audio file, a song link (Spotify or Apple Music: audio searched on YouTube; YouTube: that video's audio),
songs picked in the song search, or a song already in the library. All but the last make a new song folder; for a library song only the missing instruments / difficulties are made, into a copy
of the song or into the song itself (backed up first). Heavy modules (numpy, onnxruntime) are imported on use.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import threading
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from .. import cancel as _cancel
from .. import youtube
from ..align import chart_audio_files, ffmpeg_path
from ..i18n import _, msg_of
from ..jobs import Job, PRIO_BATCH, PRIO_USER
from ..libmgr import song_id
from ..library import Song, strip_tags
from ..midi import assemble, build_track, split_chunks
from ..net import urlopen
from ..paths import cache_dir, is_artefact_name
from ..process import run as run_process
from ..sources import itunes, links, spotify
from ..sng import open_sng, write_sng
from . import chartio, models, recipe as recipes
from .recipe import CHARTER, art_url_ok

log = logging.getLogger(__name__)

AUDIO_EXTS = (".mp3", ".ogg", ".opus", ".wav", ".flac", ".m4a")
INSTRUMENTS = ("guitar", "bass", "drums", "rhythm")
DIFFICULTIES = chartio.DIFFICULTIES
STYLE = "hybrid"        # the only charting style the app makes (conventions.py); requests cannot choose one
MAX_PICKS = 25
MAX_UPLOAD = 500 * 1024 * 1024
# Expert notes per second above which the 0-6 intensity goes up by one.
INTENSITY = {"guitar": (1.2, 2.0, 2.8, 3.8, 5.0, 6.5), "rhythm": (1.2, 2.0, 2.8, 3.8, 5.0, 6.5),
             "bass": (0.9, 1.5, 2.2, 3.0, 4.0, 5.5), "drums": (2.0, 3.0, 4.0, 5.0, 6.5, 8.0)}

SEPARATION_LOCK = threading.Lock()      # one separation at a time: each needs about 2 GB of RAM


class AutochartError(RuntimeError):
    pass


class NoAudioError(AutochartError):
    """The search found no audio for the song."""


# ================================================================ audio files

def _ffmpeg() -> str:
    ff = ffmpeg_path()
    if not ff:
        raise AutochartError(_("ingame.no_ffmpeg"))
    return ff


def probe(path: Path) -> dict:
    """{artist, title, album, duration} from the file's tags (ffprobe, else what ffmpeg prints)."""
    tags, duration = {}, 0.0
    ff = ffmpeg_path()
    ffprobe = shutil.which("ffprobe")
    try:
        if ffprobe:
            import json
            r = run_process([ffprobe, "-v", "error", "-of", "json", "-show_entries",
                             "format=duration:format_tags:stream_tags", str(path)], capture_output=True, timeout=30)
            data = json.loads(r.stdout or b"{}")
            fmt = data.get("format") or {}
            duration = float(fmt.get("duration") or 0)
            for block in [fmt, *(data.get("streams") or [])]:       # .ogg/.opus keep tags on the stream
                for k, v in (block.get("tags") or {}).items():
                    tags.setdefault(k.lower(), str(v))
        elif ff:
            r = run_process([ff, "-hide_banner", "-i", str(path)], capture_output=True, timeout=30)
            err = r.stderr.decode("utf-8", "replace")
            for m in re.finditer(r"^\s+(artist|title|album|album_artist)\s*:\s*(.+)$", err, re.M | re.I):
                tags.setdefault(m[1].lower(), m[2].strip())
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
            if m:
                duration = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    except (OSError, ValueError) as e:
        log.info("Could not read the tags of %s: %s", path.name, e)
    artist, title = tags.get("artist") or tags.get("album_artist") or "", tags.get("title") or ""
    if not title:       # no tags: "Artist - Title.mp3"
        a, sep, t = path.stem.partition(" - ")
        artist, title = (artist or a, t) if sep else (artist, path.stem)
    return {"artist": artist.strip(), "title": title.strip(), "album": tags.get("album", "").strip(),
            "duration": duration}


def _audio_info(path: str) -> dict:
    p = Path(path or "")
    if p.suffix.lower() not in AUDIO_EXTS or not p.is_file():
        raise AutochartError(_("ac.err.not_audio"))
    return {"path": str(p), "name": p.name, **probe(p)}


def _make_ogg(src: Path, out: Path) -> None:
    r = run_process([_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-map", "0:a:0", "-vn",
                     "-ac", "2", "-ar", "44100", "-c:a", "libvorbis", "-q:a", "6", str(out)],
                    capture_output=True, timeout=600)
    if r.returncode != 0 or not out.is_file():
        raise AutochartError(_("ac.err.convert", detail=r.stderr.decode("utf-8", "replace").strip()[-300:]))


def _embedded_art(src: Path, out: Path) -> None:
    try:
        run_process([_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-an", "-frames:v", "1",
                     str(out)], capture_output=True, timeout=60)
        if out.is_file() and not out.stat().st_size:
            out.unlink()
    except Exception as e:          # a cover is a nicety
        log.info("No cover art from %s: %s", src.name, e)


def _download_art(url: str, out: Path) -> None:
    if not art_url_ok(url):
        return
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CloneHeroCompanion"})
        with urlopen(req, timeout=20) as r:
            data = r.read(5 * 1024 * 1024)
        if data:
            out.write_bytes(data)
    except OSError as e:
        log.info("Could not download the album art: %s", e)


def _youtube_cover(video_id: str, work: Path, out: Path) -> None:
    """The video's thumbnail, cut square around the middle of its 16:9 picture."""
    thumb = work / "thumb.jpg"
    for size in ("maxresdefault", "hqdefault"):         # not every video has the large one
        _download_art(f"https://i.ytimg.com/vi/{video_id}/{size}.jpg", thumb)
        if thumb.is_file():
            break
    else:
        return
    side = "'min(iw,ih*16/9)*9/16'"
    try:
        run_process([_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(thumb), "-vf",
                     f"crop={side}:{side}", "-frames:v", "1", str(out)], capture_output=True, timeout=60)
    except Exception as e:          # a cover is a nicety
        log.info("Could not crop the thumbnail: %s", e)


# ================================================================ reading songs (folders and .sng)

def _safe_parts(name: str) -> list[str] | None:
    """An .sng entry name as relative path parts, or None when it would leave the folder."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p or "\0" in p for p in parts):
        return None
    return parts


def _ini_line(value) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def _extract_sng(path: Path, dest: Path, only=None) -> None:
    """Unpack an .sng into a song folder (song.ini is written from the package metadata)."""
    sng = open_sng(str(path))
    for name in sng.files:
        parts = _safe_parts(name)
        if parts is None or (only is not None and name.lower() not in only):
            continue
        _cancel.check()
        out = dest.joinpath(*parts)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(sng.read(name) or b"")
    _write_ini(dest / "song.ini", sng.metadata)


def _notes_file(folder: Path) -> Path | None:
    files = {p.name.lower(): p for p in folder.iterdir() if p.is_file()}
    return files.get("notes.mid") or files.get("notes.chart")


def _write_ini(path: Path, values: dict) -> None:
    lines = ["[song]"] + [f"{_ini_line(k)} = {_ini_line(v)}" for k, v in values.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def set_ini(path: Path, values: dict) -> None:
    """Set keys of a song.ini, keeping its encoding, line endings and everything else."""
    raw = path.read_bytes() if path.is_file() else b"[song]\n"
    text, encoding = chartio.decode_text(raw)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.lstrip("\ufeff").split(nl)
    if not any(l.strip().lower() == "[song]" for l in lines):
        lines.insert(0, "[song]")
    for key, value in values.items():
        line = f"{key} = {_ini_line(value)}"
        for i, old in enumerate(lines):
            if "=" in old and old.split("=", 1)[0].strip().lower() == key:
                lines[i] = line
                break
        else:
            at = next(i for i, l in enumerate(lines) if l.strip().lower() == "[song]")
            lines.insert(at + 1, line)
    out = nl.join(lines)
    try:
        data = out.encode(encoding)
    except UnicodeEncodeError:
        data = out.encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


# ---------------------------------------------------------------- the rhythm guitar (chartio knows lead/bass/drums)

_DIFF_NAMES = "Easy|Medium|Hard|Expert"


def _rename_track(chunk: bytes, name: str) -> bytes:
    events = [(t, i, raw) for i, (t, raw) in enumerate(chartio.track_events(chunk)) if raw[:2] != b"\xff\x03"]
    return build_track(name, events)


def _track_name(chunk: bytes) -> str:
    if chunk[:4] != b"MTrk":
        return ""
    for _tick, raw in chartio.track_events(chunk):
        if raw[:2] == b"\xff\x03":
            p = 2
            while raw[p] & 0x80:
                p += 1
            return raw[p + 1:].decode("latin-1").strip().upper()
    return ""


def read_rhythm(data: bytes, ini: dict | None = None) -> dict:
    """difficulty -> notes of the rhythm guitar part of a notes.mid / notes.chart."""
    if data[:4] == b"MThd":
        header, chunks = split_chunks(data)
        track = next((c for c in chunks if _track_name(c) == "PART RHYTHM"), None)
        if track is None:
            return {}
        chart = chartio.read_mid(assemble(header, [chunks[0], _rename_track(track, "PART GUITAR")]), ini)
    else:
        text = chartio.decode_text(data)[0].lstrip("\ufeff")
        blocks = {m[1]: m[0] for m in chartio._SECTION_RE.finditer(text)}
        rhythm = [re.sub(rf"\[({_DIFF_NAMES})DoubleRhythm\]", r"[\1Single]", b, count=1)
                  for n, b in blocks.items() if n.endswith("DoubleRhythm")]
        if not rhythm or "Song" not in blocks:
            return {}
        chart = chartio.read_dot_chart("\n".join([blocks["Song"], blocks.get("SyncTrack", ""), *rhythm]), ini)
    return {d: chart.parts[("guitar", d)] for d in DIFFICULTIES if chart.parts.get(("guitar", d))}


def merge_rhythm(data: bytes, chart, ini: dict | None = None) -> bytes:
    """Add the ``guitar`` parts of ``chart`` to a chart file as the rhythm guitar."""
    if data[:4] == b"MThd":
        header, chunks = split_chunks(data)
        index = next((i for i, c in enumerate(chunks) if _track_name(c) == "PART RHYTHM"), None)
        base = [chunks[0]] + ([_rename_track(chunks[index], "PART GUITAR")] if index is not None else [])
        merged = chartio.merge_into_mid(assemble(header, base), chart, ini)
        track = next(c for c in split_chunks(merged)[1] if _track_name(c) == "PART GUITAR")
        track = _rename_track(track, "PART RHYTHM")
        if index is None:
            chunks.append(track)
        else:
            chunks[index] = track
        return assemble(header, chunks)
    text, encoding = chartio.decode_text(data)
    text = re.sub(rf"\[({_DIFF_NAMES})Single\]", r"[\1Single__lead]", text)
    text = re.sub(rf"\[({_DIFF_NAMES})DoubleRhythm\]", r"[\1Single]", text)
    text = chartio.decode_text(chartio.merge_into_chart(text.encode(encoding), chart, ini))[0]
    text = re.sub(rf"\[({_DIFF_NAMES})Single\]", r"[\1DoubleRhythm]", text)
    text = re.sub(rf"\[({_DIFF_NAMES})Single__lead\]", r"[\1Single]", text)
    return text.encode(encoding)


def _existing_parts(notes: Path):
    """(Chart, {instrument: {difficulty: notes}}) of a chart file."""
    try:
        chart = chartio.read_chart(notes)
        rhythm = read_rhythm(notes.read_bytes(), chartio.read_song_ini(notes.parent))
    except (ValueError, IndexError, KeyError, OSError) as e:
        raise AutochartError(_("ac.err.bad_chart", detail=str(e))) from e
    have = {i: {d: chart.parts[(i, d)] for d in chart.difficulties(i)} for i in chartio.INSTRUMENTS}
    have["rhythm"] = rhythm
    return chart, have


@contextmanager
def _materialised(song: Song):
    """The song as a folder: itself, or an .sng's notes and metadata in a temporary one."""
    if not song.is_sng:
        yield song.path
        return
    tmp = Path(tempfile.mkdtemp(prefix="chc-ac-", dir=cache_dir()))
    try:
        _extract_sng(song.path, tmp, only=("notes.mid", "notes.chart"))
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _stem_roles(audio_names: list[str]) -> set:
    """Which instruments have their own stem (mirrors generate.stems_from_folder)."""
    stems = {n.lower().rsplit(".", 1)[0] for n in audio_names
             if n.lower().endswith((".opus", ".ogg", ".mp3", ".wav"))}
    if len(audio_names) < 2:            # a single file is the whole mix, whatever it is called
        return set()
    out = set()
    if stems & {"drums", "drums_1", "drums_2", "drums_3", "drums_4"}:
        out.add("drums")
    if stems & {"bass", "rhythm"}:
        out.add("bass")
    if "guitar" in stems:
        out.add("guitar")
    return out


def inspect(song: Song) -> dict:
    """What a library song already has, for the grid."""
    audio = chart_audio_files(song.list_files())
    with _materialised(song) as folder:
        notes = _notes_file(folder)
        if notes is None:
            raise AutochartError(_("ac.err.no_chart"))
        _chart, have = _existing_parts(notes)
    return {"id": song_id(song), "artist": song.artist, "name": song.name, "sng": song.is_sng,
            "hasArt": song.art_file() is not None, "hasAudio": bool(audio), "stems": sorted(_stem_roles(audio)),
            "parts": {i: [d for d in DIFFICULTIES if d in have[i]] for i in INSTRUMENTS}}


def plan(have: dict, cells: dict) -> dict:
    """What to do for the requested cells. Existing ones are never regenerated. Difficulties below the highest
    existing one are reduced from it; anything else is charted from audio.
    have / cells: instrument -> difficulties. Returns instrument -> {"reduce": [...], "from": d, "audio": [...]}"""
    out = {}
    for inst in INSTRUMENTS:
        mine = [d for d in DIFFICULTIES if d in (have.get(inst) or ())]
        want = [d for d in DIFFICULTIES if d in (cells.get(inst) or ()) and d not in mine]
        if not want:
            continue
        top = DIFFICULTIES.index(mine[-1]) if mine else -1
        out[inst] = {"reduce": [d for d in want if DIFFICULTIES.index(d) < top], "from": mine[-1] if mine else None,
                     "audio": [d for d in want if DIFFICULTIES.index(d) > top]}
    return out


def audio_needs(todo: dict, have: dict) -> set:
    """The instruments that have to be charted from audio. The rhythm guitar is woven from the Expert lead and
    bass, so it needs audio only for the one of those the song does not have."""
    out = {i for i, t in todo.items() if t["audio"] and i != "rhythm"}
    if todo.get("rhythm", {}).get("audio"):
        out |= {i for i in ("guitar", "bass") if "expert" not in (have.get(i) or ())}
    return out


def needs_separation(todo: dict, stems: set, have: dict | None = None) -> bool:
    return bool(audio_needs(todo, have or {}) - stems)


# ================================================================ requests

def _clean_list(values, allowed) -> list:
    return [v for v in allowed if v in (values or [])]


def _options(c, body: dict) -> tuple[dict, str, bool]:
    """(job options, job title, needs the separation model) from a start request."""
    source = body.get("source")
    if source == "library":
        song = c.libmgr.get(str(body.get("id") or ""))
        if song is None:
            raise AutochartError(_("api.not_found"))
        info = inspect(song)
        cells = {i: _clean_list((body.get("cells") or {}).get(i), DIFFICULTIES) for i in INSTRUMENTS}
        todo = plan(info["parts"], cells)
        if not todo:
            raise AutochartError(_("ac.err.pick"))
        if not info["hasAudio"] and audio_needs(todo, info["parts"]):
            raise AutochartError(_("ac.err.no_audio"))
        opts = {"source": source, "song": song_id(song), "cells": cells,
                "output": "inplace" if body.get("output") == "inplace" else "copy",
                "process": bool(body.get("process"))}
        return opts, song.display, needs_separation(todo, set(info["stems"]), info["parts"])
    if source not in ("file", "spotify", "apple", "search", "youtube"):
        raise AutochartError(_("api.unknown_action"))
    instruments = _clean_list(body.get("instruments"), INSTRUMENTS)
    difficulties = _clean_list(body.get("difficulties"), DIFFICULTIES)
    artist, title = _ini_line(body.get("artist") or ""), _ini_line(body.get("title") or "")
    if not instruments or not difficulties:
        raise AutochartError(_("ac.err.pick"))
    artist, title = recipes.clean_name(artist), recipes.clean_name(title)
    if not artist or not title:
        raise AutochartError(_("ac.err.names"))
    opts = {"source": source, "artist": artist, "title": title, "album": _ini_line(body.get("album") or ""),
            "instruments": instruments, "difficulties": difficulties, "process": bool(body.get("process"))}
    if source == "file":
        opts["path"] = _audio_info(str(body.get("path") or ""))["path"]
    elif source == "youtube":
        video = str(body.get("videoId") or "")
        if not links.VIDEO_ID.fullmatch(video):
            raise AutochartError(_("ac.err.link_bad"))
        opts["videoId"] = video
    else:
        opts.update(artUrl=str(body.get("artUrl") or ""), duration=float(body.get("duration") or 0))
        # kept in the recipe, so that another computer can fetch the same song again
        if source == "search":
            opts["trackId"] = str(body.get("id") or "")
        else:
            opts["url"] = recipes.song_link(str(body.get("url") or ""))
    return opts, f"{artist} - {title}", True


def _model_question(body: dict, separates: bool) -> tuple[dict | None, bool]:
    """(what to ask the user before starting, or None; whether to fetch the newer model)."""
    if separates and models.available() is None:
        if not body.get("downloadModel"):
            return {"needModel": True, "size": models.current().size}, False
    elif separates and not models.is_present():          # an older model works; offer the current one once
        if body.get("downloadModel"):
            return None, True
        if body.get("keepModel"):
            models.decline_upgrade()
        elif models.upgrade_offer():
            return {"offerModel": True, "size": models.current().size}, False
    return None, False


def _submit(c, opts: dict, title: str, separates: bool, upgrade: bool) -> str:
    opts["separates"] = separates
    if upgrade:
        opts["upgrade"] = True
    # song_id (in place only): the job waits while that song is being played, like every job that changes a song
    job = Job("autochart", _("ac.job_title", name=title), options=opts, priority=PRIO_USER,
              song_id=opts["song"] if opts.get("output") == "inplace" else None)
    return c.jobs.submit(job).id


def start(c, body: dict) -> dict:
    opts, title, separates = _options(c, body)
    question, upgrade = _model_question(body, separates)
    return question or {"job": _submit(c, opts, title, separates, upgrade)}


def start_batch(c, body: dict) -> dict:
    """One job per song picked in the search, all with the same instruments and difficulties."""
    songs = body.get("songs")
    if not isinstance(songs, list) or not 0 < len(songs) <= MAX_PICKS or not all(isinstance(x, dict) for x in songs):
        raise AutochartError(_("ac.err.pick"))
    common = {k: body.get(k) for k in ("instruments", "difficulties", "process")}
    ready = [(str(x.get("id") or ""), _options(c, {**x, **common, "source": "search"})) for x in songs]
    question, upgrade = _model_question(body, True)          # all are checked before any is queued
    return question or {"jobs": {key: _submit(c, *item, upgrade) for key, item in ready}}


def lookup_link(c, url: str) -> dict:
    """{kind, artist, title, album, artUrl, duration[, videoId]} of the song a pasted link points at."""
    ref = links.parse(url)
    if ref["kind"] == "spotify":
        return {**spotify.fetch_track(ref["url"]), "kind": "spotify"}
    if ref["kind"] == "apple":
        return {**itunes.lookup(ref["id"], ref["country"]), "kind": "apple"}
    video = ref["videoId"]
    wait = max(youtube.GATE.remaining(), youtube.GATE.budget_wait())        # a page request can't sit that out
    if wait:
        raise AutochartError(_("job.wait_cooldown", time=f"{wait // 60}:{wait % 60:02d}"))
    try:
        info = c.game_yt.info(video)
    except Exception as e:
        log.info("Could not look up the video %s: %s", video, e)
        raise AutochartError(_("ac.err.video", detail=str(e)[:200])) from e
    return {**links.video_meta(info), "kind": "youtube", "videoId": video,
            "artUrl": f"https://i.ytimg.com/vi/{video}/mqdefault.jpg"}


def _upload(h, q: dict) -> dict:
    """Receive a dropped / browsed file (the raw request body) into a temporary folder."""
    size = int(h.headers.get("Content-Length") or 0)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", q.get("name") or "").strip(" .")[-120:]
    if Path(name).suffix.lower() not in AUDIO_EXTS:
        raise AutochartError(_("ac.err.not_audio"))
    if not 0 < size <= MAX_UPLOAD:
        raise AutochartError(_("ac.err.too_big"))
    folder = Path(tempfile.mkdtemp(prefix="chc-acup-", dir=cache_dir()))      # emptied at the next start
    out = folder / name
    left = size
    with open(out, "wb") as f:
        while left > 0:
            chunk = h.rfile.read(min(1 << 18, left))
            if not chunk:
                shutil.rmtree(folder, ignore_errors=True)
                raise AutochartError(_("ac.err.not_audio"))
            f.write(chunk)
            left -= len(chunk)
    return _audio_info(str(out))


def handle(h, method: str, path: str, q: dict, body: dict) -> bool:
    """/api/autochart/*."""
    c = h.companion
    route = path[len("/api/autochart/"):]
    try:
        if route == "status" and method == "GET":
            out = {"model": models.available() is not None, "modelSize": models.current().size}
        elif route.startswith("song/") and method == "GET":
            song = c.libmgr.get(route[5:])
            if song is None:
                return h._json({"error": _("api.not_found")}, 404) or True
            out = inspect(song)
        elif route == "pick" and method == "POST":
            from ..gui import pick_path
            res = pick_path("audio")
            out = {"native": res is not None, **(_audio_info(res) if res else {})}
        elif route == "upload" and method == "POST":
            out = _upload(h, q)
        elif route == "link" and method == "POST":
            try:
                out = lookup_link(c, str(body.get("url") or ""))
            except Exception as e:
                raise AutochartError(msg_of(e)) from e
        elif route == "search" and method == "POST":
            try:
                out = {"results": itunes.search(str(body.get("term") or ""))}
            except itunes.ItunesError as e:
                raise AutochartError(msg_of(e)) from e
        elif route == "batch" and method == "POST":
            out = start_batch(c, body)
        elif route == "start" and method == "POST":
            out = start(c, body)
        else:
            return False
    except AutochartError as e:
        return h._json({"error": msg_of(e)}, 400) or True
    h._json(out)
    return True


# ================================================================ the job

_STEPS = {"Reading audio": "ac.step.reading", "Finding the beat": "ac.step.beat",
          "Charting drums": "ac.step.drums", "Charting bass": "ac.step.bass", "Charting guitar": "ac.step.guitar",
          "Making easier difficulties": "ac.step.reducing", "Done": "ac.step.writing"}


def _generate(progress, separates: bool, **kw):
    """generate.generate with job progress; one separation at a time."""
    from . import generate

    def report(fraction, message):
        if message == "Separating instruments":
            progress(_("ac.step.separating", pct=max(0, min(100, int((fraction - 0.02) / 0.7 * 100)))))
        else:
            progress(_(_STEPS.get(message, "ac.step.working")))

    if not separates:
        return generate.generate(progress=report, **kw)
    if not SEPARATION_LOCK.acquire(blocking=False):
        progress(_("ac.step.waiting"))
        _cancel.acquire(SEPARATION_LOCK)
    try:
        return generate.generate(progress=report, **kw)
    finally:
        SEPARATION_LOCK.release()


def _ensure_model(progress, upgrade: bool = False) -> None:
    """Download the model if there is none, or (upgrade) the current one over an older one. A failed upgrade
    (offline, say) is not an error: the older model is used, and the offer comes again next time."""
    older = models.available()
    if older is not None and (not upgrade or models.is_present()):
        return
    last = [-1]

    def report(f):
        pct = int(f * 100)
        if pct != last[0]:
            last[0] = pct
            progress(_("ac.step.model", pct=pct))
    report(0)
    try:
        models.download(report)
    except models.ModelError as e:
        if older is None:
            raise AutochartError(_("ac.err.model", detail=str(e))) from e
        log.warning("keeping the older separation model: %s", e)


def intensity(instrument: str, notes: list, chart) -> int:
    """The 0-6 difficulty shown in Clone Hero, from the Expert notes per second."""
    if len(notes) < 2:
        return 0
    tm = chart.tempo_map()
    secs = tm.seconds(notes[-1].tick) - tm.seconds(notes[0].tick)
    nps = len(notes) / secs if secs > 0 else 0
    return sum(nps > bound for bound in INTENSITY[instrument])


def _folder_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:150].rstrip(" .") or "Song"


def _publish(stage: Path, parent: Path, base: str) -> Path:
    """Move a finished staging folder to "<base>" (the song's own name), numbered if that exists."""
    name = _folder_name(base)
    dest, n = parent / name, 1
    while dest.exists():
        n += 1
        dest = parent / f"{name} {n}"
    os.chmod(stage, 0o755)          # mkdtemp makes private folders
    os.rename(stage, dest)
    return dest


def _index(c, path: Path) -> str | None:
    """Rescan the library and return the id of the song at ``path``."""
    lm = c.libmgr
    c.library.scan()
    lm._reindex()
    c.build_preview_index()
    song = next((s for s in c.library.songs if s.path == path), None)
    if song is None:
        return None
    lm.refresh_song(song)
    return song_id(song)


def run(c, job: Job, progress) -> str:
    o = job.options
    work = Path(tempfile.mkdtemp(prefix="chc-ac-", dir=cache_dir()))
    try:
        if o.get("recipe"):
            return _run_recipe(c, job, progress, work)
        if o.get("separates"):
            _ensure_model(progress, o.get("upgrade", False))
        if o["source"] == "library":
            message, job.output = _run_library(c, o, progress, work)
        else:
            dest = _run_new(c, o, progress, work)
            job.output = _index(c, dest)
            message = _("ac.done_new", name=dest.name)
        _follow_up(c, job)
        return message
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _follow_up(c, job: Job) -> None:
    """"Then add video, lyrics and metadata": the same job a downloaded chart gets, for the song just made. It
    keeps what the song already has. Nothing is queued for a cancelled job or one that made nothing."""
    o = job.options
    song = c.libmgr.get(job.output) if o.get("process") and job.output and not job.cancel.is_set() else None
    if song is None:
        return
    # the video the audio came from is tried first; the video job still rejects it if it is only a still picture
    video = o.get("audioVideo")
    if video and not c.store.song(song.key).get("video_id"):
        c.store.update_song(song.key, video_id=video)
    c.queue_song(song, "full", PRIO_BATCH)


def _youtube_audio(c, o: dict, progress, work: Path) -> Path:
    progress(_("ac.step.youtube"))
    youtube.GATE.wait_cooldown(progress)
    yt = c.game_yt
    if o["source"] == "youtube":            # exactly the video that was pasted
        o["audioVideo"] = o["videoId"]
        progress(_("ac.step.downloading"))
        return Path(yt.download_audio(o["videoId"], str(work / "audio")))
    if o.get("videoId"):                    # a recipe: the video used the first time, else search again
        progress(_("ac.step.downloading"))
        try:
            path = Path(yt.download_audio(o["videoId"], str(work / "audio")))
            o["audioVideo"] = o["videoId"]
            return path
        except _cancel.Cancelled:
            raise
        except Exception as e:
            log.info("The video %s is not available, searching again: %s", o["videoId"], e)
            progress(_("ac.step.youtube"))
    hit = yt.find_album_audio(o["artist"], o["title"], o["duration"]) if o.get("duration") else None
    if hit is None:
        length = {"song_length": str(int(o["duration"] * 1000))} if o.get("duration") else {}
        cands = yt.search(Song(work, False, {"artist": o["artist"], "name": o["title"], **length}))
        hit = next((x for x in cands if x["score"] >= youtube.MIN_SCORE), None)
    if hit is None:
        raise NoAudioError(_("ac.err.no_youtube"))
    progress(_("ac.step.downloading"))
    o["usedVideo"] = o["audioVideo"] = hit["id"]
    return Path(yt.download_audio(hit["id"], str(work / "audio")))


def _run_new(c, o: dict, progress, work: Path) -> Path:
    """Make a new song folder; returns it."""
    from . import generate
    source = Path(o["path"]) if o["source"] == "file" else _youtube_audio(c, o, progress, work)
    if not source.is_file():
        raise AutochartError(_("ac.err.file_gone"))
    # no suffixes in song.ini or the folder name, whatever an older row or recipe called the song
    o = {**o, "artist": recipes.clean_name(o["artist"]), "title": recipes.clean_name(o["title"])}
    sub = c.settings()["download_subdir"]
    root = c.library.roots[0] if c.library.roots else c.data_dir / "Songs"
    parent = root / sub if sub else root
    parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="chc-ac-", dir=parent))      # "chc-" folders are never indexed
    try:
        progress(_("ac.step.converting"))
        _make_ogg(source, stage / "song.ogg")
        if o["source"] == "file":
            _embedded_art(source, stage / "album.jpg")
        elif o["source"] == "youtube":
            _youtube_cover(o["videoId"], work, stage / "album.jpg")
        else:
            _download_art(o.get("artUrl", ""), stage / "album.jpg")
        wanted = o["instruments"]
        split = "rhythm" in wanted
        parts = tuple(i for i in chartio.INSTRUMENTS if i in wanted or (i == "guitar" and split))
        levels = tuple(d for d in DIFFICULTIES if d in o["difficulties"] or d == "expert")     # expert: intensity
        chart = _generate(progress, True, audio=str(stage / "song.ogg"), instruments=parts, style=STYLE,
                          difficulties=levels, split_guitar=split)
        rhythm = getattr(chart, "rhythm", None) or {}
        diffs = {}
        for inst in INSTRUMENTS:
            notes = rhythm.get("expert") if inst == "rhythm" else chart.parts.get((inst, "expert"))
            diffs[inst] = intensity(inst, notes, chart) if notes and inst in wanted else -1
        for key in [k for k in chart.parts if k[1] not in o["difficulties"] or k[0] not in wanted]:
            del chart.parts[key]
        chart.rhythm = {d: n for d, n in rhythm.items() if split and d in o["difficulties"]}
        if not chart.parts and not chart.rhythm:
            raise AutochartError(_("ac.err.nothing"))
        _cancel.check()
        progress(_("ac.step.writing"))
        generate.write(stage / "notes.chart", chart, {"Name": o["title"], "Artist": o["artist"], "Album": o["album"],
                                                      "Charter": CHARTER, "MusicStream": "song.ogg"})
        length = probe(stage / "song.ogg")["duration"]
        _write_ini(stage / "song.ini", {
            "name": o["title"], "artist": o["artist"], "album": o["album"], "charter": CHARTER,
            "song_length": int(length * 1000), **{f"diff_{i}": diffs[i] for i in INSTRUMENTS},
            "pro_drums": "True", "delay": 0, **_recipe_line(o.get("recipe") or recipes.for_new(o, o.get("usedVideo")))})
        return _publish(stage, parent, f"{o['artist']} - {o['title']}")
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _recipe_line(made_how: dict | None) -> dict:
    return {recipes.INI_KEY: recipes.dumps(made_how)} if made_how else {}


def _copy_song(song: Song, stage: Path) -> None:
    if song.is_sng:
        _extract_sng(song.path, stage)
        return
    for p in song.path.iterdir():
        _cancel.check()
        if is_artefact_name(p.name) or p.name.startswith("chc-"):      # our own staging folder
            continue
        if p.is_file():
            shutil.copy2(p, stage / p.name)
        elif p.is_dir() and not any(p.rglob("song.ini")) and not any(p.rglob("*.sng")):    # never copy other songs
            shutil.copytree(p, stage / p.name, dirs_exist_ok=True)


def _new_chart(source_chart, todo: dict, have: dict, made, style: str):
    """(lead/bass/drums Chart, rhythm Chart) holding exactly the parts to add, on the song's timeline."""
    from . import generate, reduce, rhythm as weaving

    def empty():
        return chartio.Chart(source_chart.resolution, list(source_chart.tempos), list(source_chart.timesigs),
                             offset=source_chart.offset)
    new, rhythm = empty(), empty()
    for inst, t in todo.items():
        target, name = (rhythm, "guitar") if inst == "rhythm" else (new, inst)
        if t["reduce"]:
            out = reduce.reduce_all(have[inst][t["from"]], name, source_chart, style, tuple(t["reduce"]))
            for diff, notes in out.items():
                if notes:
                    target.parts[(name, diff)] = notes
        if not t["audio"]:
            continue
        if inst == "rhythm":
            lead, bass = (have[i].get("expert") or (made.parts.get((i, "expert")) if made is not None else None) or []
                          for i in ("guitar", "bass"))
            woven = weaving.build(lead, bass, source_chart, (*t["audio"], "expert"), style) if lead or bass else {}
            expert = woven.get("expert")
            sp = generate.add_star_power(expert, source_chart.resolution, style, "guitar") if expert else []
        elif made is not None:
            woven = {d: made.parts.get((inst, d)) for d in t["audio"]}
            sp = made.star_power.get(inst)
        else:
            continue
        for diff in t["audio"]:
            if woven.get(diff):
                target.parts[(name, diff)] = woven[diff]
        if sp and not have[inst] and target.parts:
            target.star_power[name] = sp
    return new, rhythm


def _merge_into(notes: Path, new, rhythm) -> None:
    if new.parts:
        chartio.merge_into_file(notes, new)
    if rhythm.parts:
        data = merge_rhythm(notes.read_bytes(), rhythm, chartio.read_song_ini(notes.parent))
        tmp = notes.with_name(notes.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(notes)


def _ini_updates(ini: dict, todo: dict, have: dict, new, rhythm, copy: bool) -> dict:
    """Intensities for the instruments that are new to the song."""
    out = {}
    for inst in todo:
        chart, name = (rhythm, "guitar") if inst == "rhythm" else (new, inst)
        levels = chart.difficulties(name)
        if have[inst] or not levels:
            continue
        try:
            old = int(float(ini.get(f"diff_{inst}", -1)))
        except (ValueError, OverflowError):
            old = -1
        if old < 0:
            out[f"diff_{inst}"] = intensity(inst, chart.parts[(name, levels[-1])], chart)
        if inst == "drums":
            out["pro_drums"] = "True"
    if copy:
        who = strip_tags(ini.get("charter") or ini.get("frets") or "")
        if CHARTER not in who:
            out["charter"] = f"{who} + {CHARTER}" if who else CHARTER
    return out


def _original_of(c, song: Song) -> dict:
    """What identifies a chart before parts are added to it."""
    lm = c.libmgr
    return {"checksum": lm.chart_md5(song, compute=True) or "", "artist": song.artist, "name": song.name,
            "charter": lm.charter_of(song), "album": strip_tags(song.meta.get("album", "")), "source": lm.source_of(song)}


def _added(new, rhythm) -> dict:
    out = {i: new.difficulties(i) for i in chartio.INSTRUMENTS if new.difficulties(i)}
    if rhythm.difficulties("guitar"):
        out["rhythm"] = rhythm.difficulties("guitar")
    return out


def _run_library(c, o: dict, progress, work: Path) -> tuple[str, str | None]:
    """Add parts to a library song; returns (message, id of the song made or changed)."""
    from . import generate
    lm = c.libmgr
    song = lm.get(o["song"])
    if song is None or not song.path.exists():
        raise AutochartError(_("ac.err.file_gone"))
    progress(_("ac.step.reading"))
    if song.is_sng:
        folder = work / "song"
        folder.mkdir()
        _extract_sng(song.path, folder)
    else:
        folder = song.path
    notes = _notes_file(folder)
    if notes is None:
        raise AutochartError(_("ac.err.no_chart"))
    chart, have = _existing_parts(notes)
    todo = plan(have, o["cells"])
    if not todo:
        return _("ac.done_nothing"), None
    original = _original_of(c, song)
    made = None
    charted = audio_needs(todo, have)
    if charted:
        names = chart_audio_files([p.name for p in folder.iterdir() if p.is_file()])
        if not names:
            raise AutochartError(_("ac.err.no_audio"))
        stems = generate.stems_from_folder(folder) if len(names) > 1 else {}
        instruments = tuple(i for i in chartio.INSTRUMENTS if i in charted)
        levels = tuple(d for d in DIFFICULTIES if d == "expert"
                       or any(d in todo[i]["audio"] for i in instruments if i in todo))
        ini = chartio.read_song_ini(folder)
        try:
            delay = float(ini.get("delay") or 0) / 1000
        except ValueError:
            delay = 0.0
        separates = needs_separation(todo, _stem_roles(names), have)
        if separates:
            _ensure_model(progress, o.get("upgrade", False))
        made = _generate(progress, separates, audio=[folder / n for n in names], stems=stems or None,
                         instruments=instruments, style=STYLE, difficulties=levels,
                         timeline=chart, delay=delay + chart.offset)
    if any(t["reduce"] for t in todo.values()):
        progress(_("ac.step.reducing"))
    new, rhythm = _new_chart(chart, todo, have, made, STYLE)
    if not new.parts and not rhythm.parts:
        raise AutochartError(_("ac.err.nothing"))
    _cancel.check()
    progress(_("ac.step.writing"))
    line = _recipe_line(o.get("recipe") or recipes.for_library(original, _added(new, rhythm), o["output"]))
    if o["output"] == "copy":
        # next to the original; a song lying directly in the songs folder gets its copy inside that folder
        parent = song.path if song.path in c.library.roots else song.path.parent
        stage = Path(tempfile.mkdtemp(prefix="chc-ac-", dir=parent))
        try:
            _copy_song(song, stage)
            target = _notes_file(stage)
            updates = _ini_updates(chartio.read_song_ini(stage), todo, have, new, rhythm, copy=True)
            if song.shown_name != song.name:
                updates["name"] = song.shown_name
            _merge_into(target, new, rhythm)
            set_ini(stage / "song.ini", {**updates, **line})
            dest = _publish(stage, parent, recipes.clean_name(song.path.stem if song.is_sng else song.path.name))
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        made_id = _index(c, dest)
        return _("ac.done_new", name=dest.name), made_id
    _in_place(c, song, folder, notes, todo, have, new, rhythm, line)
    _index(c, song.path)        # the recipe in song.ini has to be read again
    return _("ac.done_inplace"), song_id(song)


def _in_place(c, song: Song, folder: Path, notes: Path, todo, have, new, rhythm, line: dict) -> None:
    from .. import ingame
    lock = ingame._lock_for(song.key)          # not while another job is packing this song
    _cancel.acquire(lock)
    try:
        updates = {**_ini_updates(chartio.read_song_ini(folder), todo, have, new, rhythm, copy=False), **line}
        if song.is_sng:
            # read the chart again under the lock: a lyrics job may have changed it while we were charting
            src = open_sng(str(song.path))
            name = next(n for n in src.files if n.lower() == notes.name.lower())
            notes.write_bytes(src.read(name))
            _merge_into(notes, new, rhythm)
            files: dict = {n: n for n in src.files}
            files[name] = notes.read_bytes()
            ingame._backup(song.path)
            write_sng(str(song.path), {**src.metadata, **{k: str(v) for k, v in updates.items()}}, files, src=src)
        else:
            ingame._backup(notes)
            ini = song.path / "song.ini"
            if updates and ini.is_file():
                ingame._backup(ini)
            _merge_into(notes, new, rhythm)
            if updates:
                set_ini(ini, updates)
    finally:
        lock.release()
    # ingame.resync rebuilds the chart from the backup when lyrics move: it has to keep the parts added here
    c.store.update_song(song.key, autochart_parts=True)


# ================================================================ charting again from a recipe (cloud / friends)

def recipe_job(c, row: dict, *, mark_fav: bool, process: bool, path: str = "") -> Job:
    """The job that makes the auto-chart of a favourite / setlist row on this computer (not yet submitted). A job
    already queued or running for the same recipe is returned instead. ``path``: the audio file, for a "file" one."""
    made_how = recipes.for_row(row)
    key = recipes.key(made_how)
    for job in list(getattr(c.jobs, "jobs", {}).values()):
        if job.options.get("recipe_key") == key and job.status in ("queued", "waiting", "running"):
            if mark_fav:
                job.options.update(mark_fav=True, fav_key=row.get("song_key"))
            if process:
                job.options["process"] = True
            return job
    opts = {"source": "sync", "recipe": made_how, "recipe_key": key, "separates": True, "mark_fav": mark_fav,
            "fav_key": row.get("song_key"), "process": process, "path": path,
            "legacy": recipes.of_row(row) is None}
    title = _("ac.job_title", name=f"{made_how['artist']} - {made_how['title']}")
    return Job("autochart", title, options=opts, priority=PRIO_USER)


def _local_recipe(c, made_how: dict) -> Song | None:
    """A song here that was made by the same recipe."""
    key = recipes.key(made_how)
    for song in list(c.library.songs):
        have = recipes.for_song(song)
        if have and recipes.key(have) == key and song.path.exists():
            return song
    return None


def _song_at(c, sid: str | None) -> Song:
    song = c.libmgr.get(sid) if sid else None
    if song is None:
        raise AutochartError(_("ac.err.file_gone"))
    return song


def _run_recipe(c, job: Job, progress, work: Path) -> str:
    o = job.options
    c.library.scan()
    c.libmgr._reindex()
    song = _local_recipe(c, o["recipe"])
    fresh = song is None
    if fresh:
        try:
            song = _from_recipe(c, job, progress, work, o["recipe"])
        except NoAudioError:
            if not o.get("legacy"):
                raise
            if o.get("fav_key"):        # the list now offers Auto-chart, to chart it from a link
                c.cloudsync.not_found.add(o["fav_key"])
            raise AutochartError(_("ac.err.no_match_legacy")) from None
    if o.get("mark_fav"):
        _link_favourite(c, o.get("fav_key"), song)
    job.output = song_id(song)
    if not fresh:
        return _("job.in_library", name=song.path.name)
    _follow_up(c, job)
    return _("ac.done_new", name=song.path.name)


def _link_favourite(c, old_key: str | None, song: Song) -> None:
    """The missing favourite is this song now."""
    c.libmgr.set_fav([song], True)
    if old_key:
        c.libmgr.drop_missing_fav(old_key, song)
        c.cloudsync.not_found.discard(old_key)
        c.cloudsync.rekey(old_key, c.cloudsync.fav_key_of(song))


def _from_recipe(c, job: Job, progress, work: Path, made_how: dict) -> Song:
    step = Path(tempfile.mkdtemp(dir=work))
    if made_how["kind"] == "library":
        original = made_how["original"]
        inner = recipes.clean(original["source"].get("autochart"))
        song = _local_recipe(c, inner) if inner else _find_original(c, original)
        fetched = song is None
        if fetched:
            song = _from_recipe(c, job, progress, work, inner) if inner else _download_original(c, job, progress, original)
        # a chart the user already had is never changed: the parts go into a copy
        o = {"source": "library", "song": song_id(song), "cells": made_how["cells"], "recipe": made_how,
             "output": made_how["output"] if fetched else "copy", "upgrade": False}
        _message, sid = _run_library(c, o, progress, step)
        return _song_at(c, sid) if sid else song          # nothing to add: the chart has the parts already
    o = {**made_how, "source": made_how["kind"], "recipe": made_how, "path": job.options.get("path") or ""}
    if made_how["kind"] == "file" and not o["path"]:
        raise AutochartError(_("ac.err.file_gone"))
    _ensure_model(progress)
    dest = _run_new(c, o, progress, step)
    if o.get("audioVideo"):
        job.options["audioVideo"] = o["audioVideo"]
    return _song_at(c, _index(c, dest))


def _find_original(c, original: dict) -> Song | None:
    songs = [s for s in c.library.songs if not recipes.of_song(s) and s.path.exists()]
    row = {**original, "source": {k: v for k, v in original["source"].items() if k != "autochart"}}
    return c.libmgr._match_in(row, songs)


def _download_original(c, job: Job, progress, original: dict) -> Song:
    """Install the chart the parts were added to, the way a missing favourite is installed."""
    from ..cloud import resolve_candidates, resolve_favourite
    from ..sources import fallback, install as inst
    row = {k: original[k] for k in ("artist", "name", "charter", "checksum", "source")}
    item = resolve_favourite(row)
    if item is None:
        raise AutochartError(_("ac.err.no_original"))
    sub = c.settings()["download_subdir"]
    root = c.library.roots[0] if c.library.roots else c.data_dir / "Songs"
    paths = []
    try:
        paths, item = fallback.download_first_working(
            item, lambda it: inst.install(it, root / sub if sub else root, progress=progress, cancel=job.cancel),
            lambda tried: resolve_candidates(row, skip_urls=tried), progress)
    except inst.AlreadyInstalled as e:
        log.info("The original chart is installed already: %s", e)
    c.library.scan()
    c.libmgr._reindex()
    new = [s for s in c.library.songs if any(str(s.path) == str(p) for p in paths)]
    for s in new:       # remember where it came from, like any download
        if item.get("source") == "encore":
            c.store.update_song(s.key, src_encore_md5=item.get("md5"), src_url=item.get("downloadUrl"))
        elif item.get("source") == "rhythmverse":
            c.store.update_song(s.key, src_rv_id=item.get("id"), src_rv_url=item.get("pageUrl"),
                                src_url=item.get("downloadUrl"))
        c.libmgr.refresh_song(s)
    song = c.libmgr._match_in(row, new) if new else _find_original(c, original)
    if song is None and len(new) == 1:
        song = new[0]
    if song is None:
        raise AutochartError(_("ac.err.no_original"))
    return song


def keep_added_parts(base: bytes, current: bytes, ini: dict | None = None) -> bytes:
    """``base`` (an older copy of a chart being rewritten) plus the parts only ``current`` has."""
    mid = base[:4] == b"MThd"
    read = chartio.read_mid if mid else (lambda d, i: chartio.read_dot_chart(chartio.decode_text(d)[0], i))
    old, cur = read(base, ini), read(current, ini)
    add = chartio.Chart(cur.resolution, list(cur.tempos), list(cur.timesigs), offset=cur.offset,
                        parts={k: v for k, v in cur.parts.items() if k not in old.parts},
                        star_power=cur.star_power)
    out = base
    if add.parts:
        out = (chartio.merge_into_mid if mid else chartio.merge_into_chart)(out, add, ini)
    had = read_rhythm(base, ini)
    more = {("guitar", d): n for d, n in read_rhythm(current, ini).items() if d not in had}
    if more:
        out = merge_rhythm(out, chartio.Chart(cur.resolution, list(cur.tempos), list(cur.timesigs), parts=more), ini)
    return out
