"""Songs, splits and the feature cache for training/evaluating the chart generator.

Only Harmonix and Neversoft charts are ever used. Data lives outside the repository. Environment (all
optional, shared by every training/evaluation script):

    CHC_AC_DATA    charts, stems, test sets (default /home/claude/acdata)
    CHC_AC_CACHE   feature cache (default /home/claude/acwork/cache)
    CHC_AC_OUT     where trained models and conventions.json go (default: the repo's models folder); the
                   evaluation then runs those models too
    CHC_AC_DEVICE  cpu (default) or cuda, for training and for separating training songs
    CHC_FFMPEG     path of the ffmpeg program
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from chcompanion.autochart import chartio, features as F, separate  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402


def env(name: str, default, cast=str):
    value = os.environ.get(name)
    return cast(value) if value else default


DATA = Path(env("CHC_AC_DATA", env("AC_DATA", "/home/claude/acdata")))
CACHE = Path(env("CHC_AC_CACHE", env("AC_CACHE", "/home/claude/acwork/cache")))
DEVICE = env("CHC_AC_DEVICE", "cpu")
OUT = env("CHC_AC_OUT", None, Path)
REPO_MODELS = REPO / "chcompanion" / "autochart" / "models"
MODELS = OUT or REPO_MODELS
if OUT:                  # start from the shipped models, so a partial retrain can still be evaluated
    OUT.mkdir(parents=True, exist_ok=True)
    for _f in REPO_MODELS.iterdir():
        if _f.suffix in (".onnx", ".json") and not (OUT / _f.name).exists():
            shutil.copy2(_f, OUT / _f.name)
    os.environ.setdefault("CHC_AUTOCHART_NETS", str(OUT))
    os.environ.setdefault("CHC_AUTOCHART_CONVENTIONS", str(OUT / "conventions.json"))
if os.environ.get("CHC_FFMPEG"):
    separate._ffmpeg = lambda: os.environ["CHC_FFMPEG"]


def style_of(ini: dict) -> str | None:
    text = re.sub(r"<[^>]*>", "", ini.get("charter", "") + " | " + ini.get("frets", "")).lower()
    if "neversoft" in text:
        return "neversoft"
    if "harmonix" in text or "onix" in text:
        return "harmonix"
    return None


def title_key(ini: dict, fallback: str) -> str:
    return re.sub(r"\(.*?\)|[^a-z0-9]", "", (ini.get("name") or fallback).lower())


def library_songs() -> list:
    """Every official library chart, with the fixed 80/20 train/held-out split (by title, seed 7)."""
    songs = []
    for folder in sorted(p for p in (DATA / "charts").iterdir() if p.is_dir()):
        ini = chartio.read_song_ini(folder)
        style = style_of(ini)
        if style:
            songs.append({"key": f"lib-{folder.name}", "folder": folder, "style": style, "ini": ini,
                          "title": title_key(ini, folder.name), "stems": DATA / "stems" / folder.name})
    held = set()
    for style in ("harmonix", "neversoft"):
        titles = sorted({s["title"] for s in songs if s["style"] == style})
        random.Random(7).shuffle(titles)
        held |= set(titles[:max(1, round(len(titles) * 0.2))])
    for s in songs:
        s["split"] = "held" if s["title"] in held else "train"
    return songs


def external_songs(split: str) -> list:
    songs = []
    for folder in sorted((DATA / "external" / split).iterdir()):
        meta = json.loads((folder / "meta.json").read_text())
        ini = chartio.read_song_ini(folder)
        songs.append({"key": f"ext-{folder.name[:12]}", "folder": folder, "style": meta["style"], "ini": ini,
                      "title": title_key(ini, folder.name), "stems": folder, "split": split})
    return songs


def all_songs() -> list:
    return library_songs() + external_songs("dev") + external_songs("final") + external_songs("rhythm")


def stem_groups(stems: Path) -> dict:
    """role -> [files]. In these rips rhythm.* is the bass unless there is also a bass.*."""
    if not stems.is_dir():
        return {}
    by = {}
    for p in sorted(stems.iterdir()):
        if p.suffix.lower() in (".opus", ".ogg", ".mp3", ".wav", ".flac", ".m4a"):
            by.setdefault(p.stem.lower(), []).append(p)
    get = lambda *names: [p for n in names for p in by.get(n, [])]
    has_bass = bool(get("bass"))
    groups = {"drums": get("drums", "drums_1", "drums_2", "drums_3", "drums_4"),
              "bass": get("bass") if has_bass else get("rhythm"),
              "guitar": get("guitar"),
              "rhythmgtr": get("rhythm") if has_bass else [],
              "backing": get("song", "keys", "crowd"),
              "vocals": get("vocals", "vocals_1", "vocals_2")}
    groups["mix"] = [p for k, v in groups.items() for p in v]
    return {k: v for k, v in groups.items() if v}


def sep_root() -> Path:
    """The separated test stems: CHC_AC_SEP, else <data>/sep."""
    return env("CHC_AC_SEP", DATA / "sep", Path)


def sep_dir(song: dict) -> Path | None:
    d = sep_root() / song["key"]
    return d if (d / "done").exists() and ((d / "guitar.opus").exists() or (d / "other.opus").exists()) else None


def sep_roles(names) -> dict:
    """role -> the separated stems that make it up. With a real guitar stem everything else is backing;
    without one, "other" is what the guitar is charted from."""
    guitar = "guitar" if "guitar" in names else "other"
    rest = ("vocals", "other", "piano") if guitar == "guitar" else ("vocals",)
    return {"drums": ["drums"], "bass": ["bass"], "guitar": [guitar], "backing": [n for n in rest if n in names]}


def sep_files(d: Path) -> dict:
    """role -> files of a data/sep folder."""
    roles = sep_roles({p.stem for p in d.glob("*.opus")})
    return {role: [d / f"{n}.opus" for n in names] for role, names in roles.items()}


def _feat(audio: np.ndarray, semi: bool) -> dict:
    x = F.mono(audio)
    level = F.loudness(x)
    out = {"mel": F.logmel(x, level).astype(np.float16), "level": np.float32(level)}
    if semi:
        out["semi"] = F.semitones(x, level).astype(np.float16)
    return out


def song_features(song: dict, separated: bool = False) -> dict | None:
    """Features of one song's stems (or of its Demucs-separated mix), in memory."""
    out = {}
    if separated:
        d = sep_dir(song)
        if d is None:
            return None
        stems = {r: decode_audio(files) for r, files in sep_files(d).items() if files}
        n = min(a.shape[1] for a in stems.values())
        stems = {r: a[:, :n] for r, a in stems.items()}
        audio = {**{r: stems[r] for r in ("drums", "bass", "guitar")}, "mix": sum(stems.values())}
    else:
        groups = stem_groups(song["stems"])
        if "drums" not in groups and "guitar" not in groups:
            return None
        audio = {role: decode_audio(files) for role, files in groups.items()}
    for role, a in audio.items():
        for k, v in _feat(a, role in ("bass", "guitar", "rhythmgtr", "backing", "mix")).items():
            out[f"{role}.{k}"] = v
    return out


def cache_path(song: dict, separated: bool = False) -> Path:
    # features of another set of separations get their own cache files
    root = sep_root()
    tag = ".sep" if root == DATA / "sep" else f".sep-{root.name}"
    return CACHE / f"{song['key']}{tag if separated else ''}.npz"


def cache_song(song: dict, separated: bool = False) -> Path | None:
    """song_features() written to the cache (once)."""
    dest = cache_path(song, separated)
    if dest.exists():
        return dest
    out = song_features(song, separated)
    if out is None:
        return None
    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + ".tmp.npz")
    np.savez(tmp, **out)
    tmp.replace(dest)
    return dest


# ---------------------------------------------------------------- chart truth

def chart_of(song: dict) -> chartio.Chart:
    return chartio.read_chart(song["folder"])


def delay_of(song: dict) -> float:
    try:
        return float(song["ini"].get("delay", 0) or 0) / 1000
    except ValueError:
        return 0.0


def times(chart, ticks, delay=0.0) -> np.ndarray:
    tm = chart.tempo_map()
    return np.array([tm.seconds(t) for t in ticks], float) + delay


def beat_grid(song: dict, chart=None) -> tuple:
    """(beat times, is_downbeat, is_scored) from the official tempo map / time signatures.

    Only the stretch between the first and last note is scored: tempo maps are arbitrary outside it.
    """
    chart = chart or chart_of(song)
    res = chart.resolution
    notes = [n for p in chart.parts.values() for n in p]
    if not notes:
        return np.array([0.0]), np.array([True]), np.array([False])
    first, last = min(n.tick for n in notes), max(n.tick for n in notes)
    sigs = sorted(chart.timesigs) or [(0, 4, 4)]
    if sigs[0][0] > 0:
        sigs.insert(0, (0, 4, 4))
    ticks, down = [], []
    end = last + 8 * res
    for i, (t, num, den) in enumerate(sigs):
        stop = sigs[i + 1][0] if i + 1 < len(sigs) else end
        step = res if den <= 4 else res // 2
        bar = res * 4 * num // den
        x = t
        while x < stop:
            ticks.append(x)
            down.append((x - t) % bar == 0)
            x += step
    tm = times(chart, ticks, delay_of(song))
    scored = np.array([first - res <= t <= last + res for t in ticks])
    return tm, np.array(down), scored


if __name__ == "__main__":
    songs = all_songs()
    sel = sys.argv[1:] or ["train", "held", "dev", "final", "rhythm"]
    for i, s in enumerate(songs):
        if s["split"] not in sel:
            continue
        a = cache_song(s)
        b = cache_song(s, separated=True)
        if a or b:
            print(i, s["split"], s["key"], bool(a), bool(b), flush=True)
