"""Extra official charts (fetch_official_extra.py) in the official loaders, only when CHC_AC_OFFICIAL_EXTRA=1.

Harmonix / Neversoft charts from Chorus Encore and RhythmVerse that the official set does not have. Charts live
in <data>/official_extra/charts/<dir>, listed in <data>/official_extra/manifest.json (the row schema of the
official manifest plus "dir", "game", "source", "check"). Their feature cache is its own folder
(<CHC_AC_CACHE>/corpus_extra), so the official cache and every job that does not set the variable stay as
they were. Unset or 0: nothing here is read.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
from chcompanion.autochart import chartio  # noqa: E402

PREFIX = "oxt-"


def enabled() -> bool:
    return G.env("CHC_AC_OFFICIAL_EXTRA", "0") == "1"


def root() -> Path:
    return G.DATA / "official_extra"


def cache_dir() -> Path:
    return G.CACHE / "corpus_extra"


def manifest_path() -> Path:
    return root() / "manifest.json"


def uid(row: dict) -> str:
    """A hex id for a manifest row (RhythmVerse charts have no chart md5)."""
    return hashlib.md5(str(row.get("id") or row["dir"]).encode()).hexdigest()


def rows() -> list:
    """(manifest row, chart folder) of every extra chart that is no test song; [] when switched off."""
    if not enabled():
        return []
    if not manifest_path().is_file():
        raise SystemExit(f"CHC_AC_OFFICIAL_EXTRA=1 but there is no {manifest_path()}: "
                         "run fetch_official_extra.py select, download, check")
    import community as CM
    tests = CM.TestSongs()
    if not tests:
        raise SystemExit("no evaluation songs found: refusing to use extra charts without the test-song guard")
    out = []
    for row in json.loads(manifest_path().read_text(encoding="utf-8")):
        folder = root() / "charts" / row["dir"]
        if folder.is_dir() and not tests.has(row.get("artist"), row.get("name"), row.get("md5")):
            out.append((row, folder))
    return out


def songs() -> list:
    """The extra charts in the shape of corpus.official_charts(); the style comes from the manifest."""
    import corpus as C
    return [{"key": PREFIX + uid(row)[:12], "folder": folder, "style": row["style"],
             "ini": chartio.read_song_ini(folder), "title": C.clean(row.get("name")),
             "artist": C.clean(row.get("artist")), "stems": folder, "split": "train"} for row, folder in rows()]


def cached_keys() -> set:
    """Keys that may be trained on: cached and still in the manifest."""
    allowed = {PREFIX + uid(row)[:12] for row, _folder in rows()}
    return {p.stem for p in cache_dir().glob("*.json")} & allowed


def signature() -> list:
    path = manifest_path()
    return [hashlib.md5(path.read_bytes()).hexdigest() if path.is_file() else "",
            len(list(cache_dir().glob("*.json")))]
