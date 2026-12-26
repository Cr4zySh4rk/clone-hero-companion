"""Community charts (fetch_community.py) as extra training data: who gets in, and who never does.

What they may teach: the beat network, the drum / bass / guitar ONSET networks, the separator (songs with
real stems), the rhythm weave's render statistics, and, in the A/B of ab_frets.bat only, the fret networks
(root frets, never chord shapes). Never chords, sustains, the reducer, HOPOs, star power, density or
conventions: those loaders skip or call :func:`refuse`, and the feature cache lives in its own folder
(<CHC_AC_CACHE>/corpus_community) under file names the official globs do not match. The referee stays
official: no version of a dev / final / rhythm-test (or held-out) song gets in.

Settings (environment):
    CHC_AC_COMMUNITY              1 adds community songs to timing-net and separator training (default 0)
    CHC_AC_COMMUNITY_WEIGHT       sampling weight of a community song, an official one being 1 (0.5)
    CHC_AC_COMMUNITY_FRETS        1 adds community frets to train_frets.py (default 0; separate switch)
    CHC_AC_COMMUNITY_FRET_WEIGHT  weight of the community loss beside the official one (0.3)
    CHC_AC_COMMUNITY_MAX_VIOL     largest share of rule-breaking notes in a charted part (0.02)
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
from chcompanion import favmatch  # noqa: E402
from chcompanion.autochart import chartio  # noqa: E402

PREFIX = "com-"                     # every community song key starts with this


def enabled() -> bool:
    return G.env("CHC_AC_COMMUNITY", "0") == "1"


def weight() -> float:
    return G.env("CHC_AC_COMMUNITY_WEIGHT", 0.5, float)


def frets_enabled() -> bool:
    return G.env("CHC_AC_COMMUNITY_FRETS", "0") == "1"


def fret_weight() -> float:
    return G.env("CHC_AC_COMMUNITY_FRET_WEIGHT", 0.3, float)


def max_violation() -> float:
    return G.env("CHC_AC_COMMUNITY_MAX_VIOL", 0.02, float)


def root() -> Path:
    return G.DATA / "community"


def cache_dir() -> Path:
    return G.CACHE / "corpus_community"


def manifest_path() -> Path:
    return root() / "manifest.json"


def manifest() -> list:
    path = manifest_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


# ---------------------------------------------------------------- the guards

def is_community(folder) -> bool:
    """A chart folder that came from a community site (under <data>/community, or fetched by it)."""
    folder = Path(folder)
    if (folder / "source.json").is_file():          # only fetch_community.py writes one
        return True
    return root().resolve() in [folder.resolve(), *folder.resolve().parents]


def refuse(folder) -> None:
    """For loaders that learn from official charts only."""
    if is_community(folder):
        raise SystemExit(f"community chart in an official-only loader: {folder}")


def _plain(text: str) -> str:
    import corpus as C
    return C.clean(text)


class TestSongs:
    """Every evaluation song, by chart hash and by title and artist, in any version."""

    def __init__(self, songs: list | None = None):
        if songs is None:       # a missing evaluation folder raises: better no run than a leaked test song
            songs = [s for s in G.library_songs() if s["split"] == "held"] if (G.DATA / "charts").is_dir() else []
            for split in ("dev", "final", "rhythm"):
                for s in G.external_songs(split):
                    meta = s["folder"] / "meta.json"
                    meta = json.loads(meta.read_text(encoding="utf-8")) if meta.is_file() else {}
                    songs.append({"ini": s["ini"], "md5": meta.get("md5") or s["folder"].name})
                    songs.append({"ini": meta, "md5": meta.get("md5")})
        self.md5s, self.keys, self.titles = set(), set(), {}
        for s in songs:
            ini = s.get("ini") or {}
            name, artist = ini.get("name") or "", ini.get("artist") or ""
            if s.get("md5"):
                self.md5s.add(str(s["md5"]).lower())
            for title in self._titles(name):
                self.titles.setdefault(title, set()).add(self._artist(artist))
            if name:
                self.keys.add(self._key(artist, name))

    @staticmethod
    def _titles(name: str) -> set:
        """A title as written, and without a " - Remastered" kind of ending (rather one song too many out)."""
        return {t for t in (_plain(name), _plain(name.split(" - ")[0])) if t}

    @staticmethod
    def _artist(artist: str) -> str:
        return favmatch.artist_key(artist).replace(" ", "")

    @staticmethod
    def _key(artist: str, name: str) -> tuple:
        return (favmatch.artist_key(artist).replace(" ", ""),
                favmatch.title_base(name).replace(" ", "") or favmatch.fold(name).replace(" ", ""))

    def __bool__(self) -> bool:
        return bool(self.md5s or self.keys or self.titles)

    def has(self, artist: str, name: str, md5: str | None = None) -> bool:
        if md5 and str(md5).lower() in self.md5s:
            return True
        if name and self._key(artist or "", name) in self.keys:
            return True
        a = self._artist(artist)            # a longer or shorter artist spelling is the same song
        return any(x in a or a in x for t in self._titles(name or "") for x in self.titles.get(t, ()))


def reason_out(row: dict, ini: dict, tests: TestSongs, limit: float, need_sync: bool = True) -> str:
    """Why a manifest row may not be trained on; "" if it may. ``need_sync``: the audio-sync check of
    sync_check.py must have passed (statistics that never touch audio only need it not to have failed)."""
    if tests.has(row.get("artist"), row.get("name"), row.get("md5")) or \
            tests.has(ini.get("artist"), ini.get("name")):
        return "test_song"
    if max(row.get("violations", {}).values(), default=0.0) > limit:
        return "violations"
    if row.get("timing_ok") is False:
        return "out_of_sync"
    if need_sync and row.get("timing_ok") is not True:
        return "sync_not_checked"
    return ""


def eligible(need_sync: bool = True, limit: float | None = None, tests: TestSongs | None = None,
             dropped: Counter | None = None) -> list:
    """Community songs in the shape of corpus.training_songs(), plus their manifest row."""
    rows = manifest()
    if not rows:
        return []
    tests = tests if tests is not None else TestSongs()
    if not tests:
        raise SystemExit("no evaluation songs found: refusing to use community charts without the test-song guard")
    limit = max_violation() if limit is None else limit
    out = []
    for row in rows:
        folder = root() / "charts" / row["dir"]
        if not folder.is_dir():
            why, ini = "missing_folder", {}
        else:
            ini = chartio.read_song_ini(folder)
            why = reason_out(row, ini, tests, limit, need_sync)
        if why:
            if dropped is not None:
                dropped[why] += 1
            continue
        out.append({"key": PREFIX + row["dir"], "folder": folder, "style": "community", "ini": ini,
                    "title": _plain(row.get("name")), "artist": _plain(row.get("artist")), "stems": folder,
                    "split": "train", "row": row})
    return out


# ---------------------------------------------------------------- audio

def audio_groups(folder: Path) -> dict:
    """gen_data.stem_groups without the crowd track."""
    groups = G.stem_groups(folder)
    groups = {k: [p for p in v if p.stem.lower() != "crowd"] for k, v in groups.items()}
    return {k: v for k, v in groups.items() if v}


def real_stems(folder: Path) -> set:
    """The instrument stems a community song really has. Only an exact "bass" counts: in community charts
    rhythm.* is usually the rhythm guitar."""
    names = {p.stem.lower() for p in Path(folder).iterdir()
             if p.suffix.lower() in (".opus", ".ogg", ".mp3", ".wav", ".flac", ".m4a")}
    found = {n for n in ("bass", "guitar") if n in names}
    for n in ("drums", "vocals"):
        if any(x.startswith(n) for x in names):
            found.add(n)
    return found


def timing_stems(folder: Path) -> bool:
    """Enough true stems to teach the timing nets directly (otherwise the mix is separated)."""
    return {"drums", "bass", "guitar"} <= real_stems(folder)


def separator_stems(folder: Path) -> bool:
    """Enough true stems to be separator targets: with one missing, its sound sits in song.* and the
    separator would be taught to put it in "other"."""
    return {"drums", "bass", "guitar", "vocals"} <= real_stems(folder)


# ---------------------------------------------------------------- what a training step depends on

def signature() -> list:
    path = manifest_path()
    digest = hashlib.md5(path.read_bytes()).hexdigest() if path.is_file() else ""
    return [digest, len(list(cache_dir().glob("*.json"))), weight(), max_violation()]
