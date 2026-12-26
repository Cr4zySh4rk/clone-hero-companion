"""How an auto-chart was made, so that another computer can make it again.

The recipe is one line of JSON in the song's song.ini (``autochart_recipe``) and travels as
``source["autochart"]`` on favourite and setlist rows. It never holds a file name, a path or anything about the
user: an audio file is only {"kind": "file"} and the song's names. Rows come from the cloud (and from friends), so
everything read here goes through clean(). No numpy: the library and cloud code import this.
"""
from __future__ import annotations

import hashlib
import json
import urllib.parse

from .. import __version__
from ..library import AUTOCHART_CHARTER, clean_auto_name as clean_name, strip_tags
from ..sources import links

INI_KEY = "autochart_recipe"
KEY_PREFIX = "autochart:"       # the cloud song_key: the same on every computer, whatever the chart's checksum
CHARTER = AUTOCHART_CHARTER
INSTRUMENTS = ("guitar", "bass", "drums", "rhythm")
DIFFICULTIES = ("easy", "medium", "hard", "expert")
NEW_KINDS = ("search", "spotify", "apple", "youtube", "file")
LEGACY_INSTRUMENTS = ("guitar", "bass", "drums")     # what an auto-chart without a recipe is charted with
ORIGINAL_SOURCE = ("encore_md5", "url", "rv_id", "rv_url")
ART_HOSTS = (".scdn.co", ".spotifycdn.com", ".mzstatic.com", ".ytimg.com")


def art_url_ok(url: str) -> bool:
    u = urllib.parse.urlparse(url or "")
    return u.scheme == "https" and bool(u.hostname) and u.hostname.endswith(ART_HOSTS)


def _line(value, limit: int = 300) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").strip()[:limit]


def _pick(values, allowed) -> list:
    return [v for v in allowed if isinstance(values, (list, tuple)) and v in values]


def song_link(url: str) -> str:
    """A pasted Spotify / Apple Music link without its share and tracking parameters; "" for anything else."""
    try:
        ref = links.parse(url)
        if ref["kind"] == "apple":
            return f"https://music.apple.com/{ref['country'] or 'us'}/song/{ref['id']}"
        if ref["kind"] == "spotify":
            if ref["url"].startswith("spotify:"):
                return ref["url"]
            u = urllib.parse.urlsplit(ref["url"])
            return f"https://{u.hostname}{u.path}"
    except ValueError:
        pass
    return ""


def clean(data, _depth: int = 0) -> dict | None:
    """A validated copy of a recipe (a dict or its JSON text), or None."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError):
            return None
    if not isinstance(data, dict):
        return None
    kind = data.get("kind")
    out = {"v": 1, "kind": kind, "artist": _line(data.get("artist")), "title": _line(data.get("title")),
           "album": _line(data.get("album")), "app": _line(data.get("app"), 30)}
    if not out["artist"] or not out["title"]:
        return None
    if kind == "library":
        cells = data.get("cells") if isinstance(data.get("cells"), dict) else {}
        out["cells"] = {i: _pick(cells.get(i), DIFFICULTIES) for i in INSTRUMENTS if _pick(cells.get(i), DIFFICULTIES)}
        orig = data.get("original") if isinstance(data.get("original"), dict) else {}
        src = orig.get("source") if isinstance(orig.get("source"), dict) else {}
        keep = {k: _line(src[k], 2000) for k in ORIGINAL_SOURCE if src.get(k)}
        inner = clean(src.get("autochart"), _depth + 1) if _depth == 0 and src.get("autochart") else None
        if inner and inner["kind"] != "library":
            keep["autochart"] = inner
        out["original"] = {"checksum": _line(orig.get("checksum"), 64), "artist": _line(orig.get("artist")),
                           "name": _line(orig.get("name")), "charter": _line(orig.get("charter")),
                           "album": _line(orig.get("album")), "source": keep}
        out["output"] = "inplace" if data.get("output") == "inplace" else "copy"
        if not out["cells"] or not out["original"]["name"]:
            return None
        return out
    if kind not in NEW_KINDS:
        return None
    out["instruments"] = _pick(data.get("instruments"), INSTRUMENTS)
    out["difficulties"] = _pick(data.get("difficulties"), DIFFICULTIES)
    if not out["instruments"] or not out["difficulties"]:
        return None
    if kind == "file":
        return out
    video = str(data.get("videoId") or "")
    if links.VIDEO_ID.fullmatch(video):
        out["videoId"] = video
    elif kind == "youtube":
        return None
    if data.get("trackId") and str(data["trackId"]).isdigit():
        out["trackId"] = str(data["trackId"])[:20]
    url = song_link(str(data.get("url") or "")) if data.get("url") else ""
    if url:
        out["url"] = url
    if art_url_ok(str(data.get("artUrl") or "")):
        out["artUrl"] = _line(data["artUrl"], 500)
    try:
        duration = float(data.get("duration") or 0)
    except (TypeError, ValueError, OverflowError):
        duration = 0
    if 0 < duration < 36000:
        out["duration"] = round(duration, 3)
    return out


def for_new(o: dict, video_id: str = "") -> dict | None:
    """The recipe of a new song, from the job's options."""
    return clean({**{k: o.get(k) for k in ("artist", "title", "album", "instruments", "difficulties", "url",
                                           "trackId", "artUrl", "duration")},
                  "kind": o["source"], "videoId": video_id or o.get("videoId"), "app": __version__})


def for_library(original: dict, added: dict, output: str) -> dict | None:
    """The recipe of parts added to a chart. ``original`` describes that chart before the change. Adding to a song
    that already has added parts keeps one recipe: the first original and all the added parts."""
    prior = clean((original.get("source") or {}).get("autochart"))
    cells = {i: set(v) for i, v in added.items()}
    if prior and prior["kind"] == "library":
        for i, levels in prior["cells"].items():
            cells.setdefault(i, set()).update(levels)
        original, output = prior["original"], prior["output"]
    return clean({"kind": "library", "artist": original.get("artist"), "title": original.get("name"),
                  "album": original.get("album"), "app": __version__, "original": original, "output": output,
                  "cells": {i: list(v) for i, v in cells.items()}})


def dumps(recipe: dict) -> str:
    return json.dumps(recipe, separators=(",", ":"), sort_keys=True)


def key(recipe: dict) -> str:
    """What makes two auto-charts the same one. Not the app version, nor the video a search happened to find."""
    if recipe["kind"] == "library":
        o = recipe["original"]
        same = ["library", o["checksum"].upper() or [o["artist"], o["name"], o["charter"]], recipe["cells"]]
    else:
        names = [recipe["artist"], recipe["title"], recipe["album"]]
        ident = recipe.get("videoId") if recipe["kind"] == "youtube" else recipe.get("trackId") or recipe.get("url")
        same = [recipe["kind"], names, ident or "", recipe["instruments"], recipe["difficulties"]]
    return KEY_PREFIX + hashlib.sha1(json.dumps(same, sort_keys=True).encode()).hexdigest()


def of_song(song) -> dict | None:
    text = song.meta.get(INI_KEY)
    return clean(text) if text else None


def of_row(row: dict) -> dict | None:
    """The recipe of a favourite / setlist row."""
    src = row.get("source")
    return clean(src.get("autochart")) if isinstance(src, dict) and src.get("autochart") else None


def legacy(artist: str, name: str, charter: str, album: str = "") -> dict | None:
    """The recipe for an auto-chart made before recipes: search for the song by its names. None for anything that
    is not recognisably one (our charter alone, or a name with a suffix earlier builds added)."""
    name = strip_tags(name or "")
    if strip_tags(charter or "") != CHARTER and clean_name(name) == name:
        return None
    return clean({"kind": "search", "artist": clean_name(strip_tags(artist or "")), "title": clean_name(name),
                  "album": strip_tags(album or ""), "instruments": LEGACY_INSTRUMENTS, "difficulties": DIFFICULTIES}
                 if name else None)


def legacy_row(row: dict) -> dict | None:
    src = row.get("source")
    if row.get("unknown") or (isinstance(src, dict) and src.get("autochart")):
        return None
    return legacy(row.get("artist"), row.get("name"), row.get("charter"), row.get("album"))


def for_row(row: dict) -> dict | None:
    """How to make a row's auto-chart again: its recipe, else the one made up for an old auto-chart."""
    return of_row(row) or legacy_row(row)


def for_song(song) -> dict | None:
    if song.meta.get(INI_KEY):
        return of_song(song)
    return legacy(song.artist, song.name, song.meta.get("charter") or song.meta.get("frets"), song.meta.get("album"))


def is_auto_charter(charter: str) -> bool:
    return CHARTER in strip_tags(charter or "")


def state(row: dict) -> str | None:
    """None for an ordinary chart (look it up online); for an auto-chart "recipe" (chart it again here), "file"
    (made from an audio file: the user has to choose it) or "old" (nothing to go on: a broken recipe, or parts added
    to someone's chart before recipes). One made before recipes is charted from a search for its names."""
    r = of_row(row)
    if r is None:
        if legacy_row(row):
            return "recipe"
        src = row.get("source")
        broken = isinstance(src, dict) and src.get("autochart")
        return "old" if broken or is_auto_charter(row.get("charter") or "") else None
    inner = r["original"]["source"].get("autochart") if r["kind"] == "library" else r
    return "file" if inner and inner["kind"] == "file" else "recipe"
