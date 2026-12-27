"""Compact, incremental training cache for large collections of official charts.

    python corpus.py                  # cache whatever is new; safe to re-run while data is arriving
    python corpus.py --watch 120      # keep going until the fetch job has been quiet for that many minutes
    python corpus.py --sep            # then add a Demucs-separated variant of every cached song

Songs: the official library train split and every chart under <data>/official that has stems. Held-out,
dev, final and rhythm songs (any version) are excluded by title and artist.

Per song, under <cache>/corpus:
  <key>.x.npy      uint8 (frames, 3 x 80 + 40): log-mel of drums, bass, guitar; everything else at 40 bands
  <key>.s.npy      uint8 (frames / 2, 2 x 73): semitone spectra of bass and guitar (50 fps)
  <key>.json       stem levels, beat grid, style, and the source
  <key>.lab.npz    expert notes of drums/bass/guitar (times and lane/flag bits)
  <key>.fret-<instrument>.npz   fret-network examples
  <key>.sepx.npy, .seps.npy, .seplv.npz, .sepfret-<instrument>.npz    the same from separated stems (--sep):
                   guitar = Demucs "guitar" if there is one, else "other"; see gen_data.sep_roles
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
import official_extra as OX  # noqa: E402
from chcompanion.autochart import chartio, features as F, pitched as P  # noqa: E402
from chcompanion.autochart.chartio import OPEN  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402

DIR = G.CACHE / "corpus"
OFFICIAL = G.DATA / "official"
ROLES = ("drums", "bass", "guitar", "backing")
SEMI_ROLES = ("bass", "guitar")
MIN_FREE = G.env("CHC_AC_MIN_FREE_GB", 2.5, float) * 1e9


def quantise(x: np.ndarray) -> np.ndarray:
    return np.clip(np.round((x + 6.0) * 32), 0, 255).astype(np.uint8)


def dequantise(q: np.ndarray) -> np.ndarray:
    return q.astype(np.float32) / 32 - 6.0


def clean(text: str) -> str:
    text = re.sub(r"<[^>]*>", "", text or "").lower()
    return re.sub(r"\(.*?\)|\[.*?\]|[^a-z0-9]", "", text)


def test_keys() -> set:
    """(title, artist) of every song we evaluate on: none of its versions may be learned from."""
    songs = [s for s in G.library_songs() if s["split"] == "held"]
    songs += [s for n in ("dev", "final", "rhythm") for s in G.external_songs(n)]
    return {(clean(s["ini"].get("name")), clean(s["ini"].get("artist"))) for s in songs}


def official_charts(extra: bool = True) -> list:
    """Every chart under <data>/official that is by Harmonix or Neversoft and not a test song.

    ``extra``: with CHC_AC_OFFICIAL_EXTRA=1, the charts of fetch_official_extra.py too."""
    root = OFFICIAL / "charts"
    more = OX.songs() if extra else []
    if not root.is_dir():
        return more
    banned = test_keys()
    titles = {t for t, _a in banned}
    out = []
    for folder in sorted(root.iterdir()):
        if (folder / "source.json").is_file():          # a community chart: never "official"
            continue
        ini = chartio.read_song_ini(folder)
        style = G.style_of(ini)
        if not style:
            continue
        key = (clean(ini.get("name")), clean(ini.get("artist")))
        # a different artist spelling must not let a test song through either
        if key in banned or (key[0] in titles and any(
                t == key[0] and (a in key[1] or key[1] in a) for t, a in banned)):
            continue
        out.append({"key": f"off-{folder.name[:12]}", "folder": folder, "style": style, "ini": ini,
                    "title": key[0], "artist": key[1], "stems": OFFICIAL / "stems" / folder.name, "split": "train"})
    return out + more


def training_songs() -> list:
    songs = [s for s in G.library_songs() if s["split"] == "train" and s["stems"].is_dir()]
    seen = {(clean(s["ini"].get("name")), clean(s["ini"].get("artist")), s["style"]) for s in songs}
    for s in official_charts(extra=False):     # extra charts are cached apart (winkit/extra_cache.py)
        k = (s["title"], s["artist"], s["style"])
        if s["stems"].is_dir() and k not in seen:
            seen.add(k)
            songs.append(s)
    return songs


def note_arrays(chart, song: dict) -> dict:
    out = {}
    delay = G.delay_of(song)
    for inst in ("drums", "bass", "guitar"):
        notes = chart.parts.get((inst, "expert"))
        if not notes:
            continue
        out[f"{inst}.on"] = G.times(chart, [n.tick for n in notes], delay).astype(np.float32)
        out[f"{inst}.off"] = G.times(chart, [n.tick + n.length for n in notes], delay).astype(np.float32)
        out[f"{inst}.lanes"] = np.array([sum(1 << l for l in n.lanes) for n in notes], np.uint8)
        out[f"{inst}.cym"] = np.array([sum(1 << l for l in range(2, 5) if f"cym{l}" in n.flags) for n in notes],
                                      np.uint8)
    return out


def shape_of(lanes: tuple) -> int:
    f = [l for l in lanes if l != OPEN]
    if len(f) >= 3:
        return 3
    return min(max(f[-1] - f[0] - 1, 0), 2) if len(f) == 2 else 0


def fret_examples(chart, song: dict, inst: str, audio: np.ndarray, rng) -> dict | None:
    notes = chart.parts.get((inst, "expert"))
    if not notes or len(notes) < 16:
        return None
    times = G.times(chart, [n.tick for n in notes], G.delay_of(song))
    ticks = np.array([n.tick * 192 // chart.resolution for n in notes])
    chord = np.array([len(n.lanes) > 1 for n in notes])
    held = np.array([n.length > 0 for n in notes])
    root = np.array([5 if n.lanes[0] == OPEN else n.lanes[0] for n in notes])
    shape = np.array([shape_of(n.lanes) if len(n.lanes) > 1 else -1 for n in notes])
    if root.max() > 5:
        return None
    pitch = P.pitches(audio, times + rng.normal(0, 0.012, len(times)), inst)
    x = P.fret_features(pitch, ticks, chord, held, song["style"] == "neversoft")
    return {"x": x.astype(np.float16), "root": root.astype(np.int8), "shape": shape.astype(np.int8)}


def onsets_only(notes: dict) -> dict:
    """Community charts teach timing: drop bass and guitar frets, chords, opens and sustains from the labels."""
    for inst in ("bass", "guitar"):
        if f"{inst}.on" in notes:
            notes[f"{inst}.off"] = notes[f"{inst}.on"].copy()
            notes[f"{inst}.lanes"] = np.ones_like(notes[f"{inst}.lanes"])
    return notes


def save_frets(dest: Path, key: str, inst: str, ex: dict, separated: bool, community: bool) -> None:
    """Community examples get their own file names (no official glob matches them) and no chord shapes."""
    kind = ("sep" if separated else "") + "fret"
    if community:
        kind, ex = "c" + kind, {**ex, "shape": np.full_like(ex["shape"], -1)}
    np.savez(dest / f"{key}.{kind}-{inst}.npz", **ex)


def build(song: dict, dest: Path | None = None, audio: dict | None = None, community: bool = False,
          extra: dict | None = None) -> bool:
    """Cache one song under ``dest`` (default: the official corpus). ``audio``: role -> (2, n) to use instead
    of the song's stem files. ``community``: onsets only in the labels, fret examples filed apart."""
    key = song["key"]
    dest = dest or DIR
    if dest == DIR and (community or song.get("style") == "community"):
        raise SystemExit(f"community song {key} may not enter the official corpus")
    if dest == DIR and key.startswith(OX.PREFIX):
        raise SystemExit(f"extra song {key} is cached apart from the official corpus")
    done = dest / f"{key}.json"
    if done.exists():
        return False
    chart = G.chart_of(song)
    groups = audio if audio is not None else G.stem_groups(song["stems"])
    notes = note_arrays(chart, song)
    if not notes or not ("drums" in groups or "guitar" in groups):
        return False
    if community:
        notes = onsets_only(notes)
    if audio is None:
        # everything that is not one of the three charted parts (for remixing and bleed augmentation)
        groups["backing"] = groups.get("backing", []) + groups.pop("rhythmgtr", []) + groups.pop("vocals", [])
    if chart.offset:
        return False
    rng = np.random.default_rng(int(hashlib.md5(key.encode()).hexdigest()[:8], 16))
    mels, semis, levels, frets = {}, {}, {}, {}
    for role in ROLES:
        if role not in groups or not len(groups[role]):
            continue
        mono = (audio[role] if audio is not None else decode_audio(groups[role])).mean(axis=0)
        levels[role] = F.loudness(mono)
        mels[role] = quantise(F.logmel(mono, levels[role]))
        if role in SEMI_ROLES:
            semis[role] = quantise(F.semitones(mono, levels[role]))
            ex = fret_examples(chart, song, role, mono, rng)
            if ex:
                frets[role] = ex
    frames = min(len(m) for m in mels.values()) if mels else 0
    if frames < 1000:
        return False
    empty = np.zeros((frames, F.N_MELS), np.uint8)
    cols = [mels.get(r, empty)[:frames] for r in ROLES[:3]]
    back = mels.get("backing", empty)[:frames].astype(np.uint16)
    cols.append(((back[:, 0::2] + back[:, 1::2]) // 2).astype(np.uint8))
    x = np.concatenate(cols, axis=1)
    none = np.zeros((frames, F.N_SEMI), np.uint8)
    s = np.concatenate([semis.get(r, none)[:frames] for r in SEMI_ROLES], axis=1)
    beats, down, scored = G.beat_grid(song, chart)
    np.save(dest / f"{key}.x.npy", x)
    np.save(dest / f"{key}.s.npy", s[::2])
    np.savez(dest / f"{key}.lab.npz", beats=beats.astype(np.float32), down=down, scored=scored, **notes)
    for inst, ex in frets.items():
        save_frets(dest, key, inst, ex, False, community)
    done.write_text(json.dumps({"style": song["style"], "levels": levels, "frames": frames,
                                "source": key.split("-")[0],
                                "parts": [i for i in ("drums", "bass", "guitar") if f"{i}.on" in notes],
                                **(extra or {})}))
    return True


# ---------------------------------------------------------------- separated variants

def separation_model(path: Path | None = None):
    """The app's Demucs model, on the GPU when CHC_AC_DEVICE=cuda."""
    from chcompanion.autochart import models, separate
    if path is None:
        path = models.available() or models.download()
    if G.DEVICE != "cuda":
        return separate.OnnxModel(path)
    import onnxruntime as ort
    if hasattr(ort, "preload_dlls"):
        ort.preload_dlls()                              # CUDA libraries installed with torch or pip
    model = separate.OnnxModel.__new__(separate.OnnxModel)
    model.session = ort.InferenceSession(str(path), providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
    if "CUDAExecutionProvider" not in model.session.get_providers():
        raise SystemExit("onnxruntime could not use CUDA (pip install onnxruntime-gpu, and check the CUDA DLLs)")
    model.sources = separate.model_sources(model.session)
    return model


def separated_audio(song: dict, model) -> dict:
    """role -> audio: from the stems already under <data>/sep, else made now from the song's mix."""
    from chcompanion.autochart import separate
    d = G.sep_dir(song)
    if d is not None:
        return {r: decode_audio(files) for r, files in G.sep_files(d).items() if files}
    stems = separate.separate_array(decode_audio(G.stem_groups(song["stems"])["mix"]), model)
    return {role: sum(stems[n] for n in names) for role, names in G.sep_roles(stems).items()}


def build_sep(song: dict, model, dest: Path | None = None, stems: dict | None = None,
              community: bool = False) -> bool:
    """The separated variant of a song already in the cache (once). ``stems``: role -> audio already
    separated."""
    key = song["key"]
    dest = dest or DIR
    done = dest / f"{key}.seplv.npz"
    if done.exists() or not (dest / f"{key}.json").exists():
        return False
    frames = json.loads((dest / f"{key}.json").read_text())["frames"]
    chart = G.chart_of(song)
    stems = stems if stems is not None else separated_audio(song, model)
    rng = np.random.default_rng(int(hashlib.md5(key.encode()).hexdigest()[8:16], 16))
    mels, semis, levels = [], [], {}
    for role in ROLES:
        audio = stems[role].mean(axis=0)
        level = levels[role] = F.loudness(audio)
        mel = quantise(F.logmel(audio, level))[:frames]
        mel = np.pad(mel, ((0, frames - len(mel)), (0, 0)))
        mels.append(mel)
        if role in SEMI_ROLES:
            semi = quantise(F.semitones(audio, level))[:frames]
            semis.append(np.pad(semi, ((0, frames - len(semi)), (0, 0))))
            ex = fret_examples(chart, song, role, audio, rng)
            if ex:
                save_frets(dest, key, role, ex, True, community)
    back = mels[3].astype(np.uint16)
    mels[3] = ((back[:, 0::2] + back[:, 1::2]) // 2).astype(np.uint8)
    np.save(dest / f"{key}.sepx.npy", np.concatenate(mels, axis=1))
    np.save(dest / f"{key}.seps.npy", np.concatenate(semis, axis=1)[::2])
    np.savez(done, **levels)                           # written last: marks the variant complete
    return True


def sweep_sep(shard: tuple = (0, 1), model_path: Path | None = None):
    songs = [s for n, s in enumerate(training_songs())
             if int(hashlib.md5(s["key"].encode()).hexdigest(), 16) % shard[1] == shard[0]
             and (DIR / f"{s['key']}.json").exists() and not (DIR / f"{s['key']}.seplv.npz").exists()]
    print(f"{len(songs)} songs to separate on {G.DEVICE}", flush=True)
    model = separation_model(model_path) if songs else None
    for n, song in enumerate(songs, 1):
        if shutil.disk_usage(DIR).free < MIN_FREE:
            print("disk floor reached; not caching more", flush=True)
            break
        try:
            build_sep(song, model)
        except Exception as e:  # noqa: BLE001 - one bad song must not stop the corpus
            print(song["key"], type(e).__name__, str(e)[:150], flush=True)
        if n % 20 == 0:
            print(f"{time.strftime('%H:%M')} separated {n}/{len(songs)}", flush=True)


def complete(song: dict) -> bool:
    """A stem folder the fetch job has finished with (untouched for two minutes)."""
    d = song["stems"]
    if not d.is_dir():
        return False
    if song["key"].startswith("off-"):
        files = list(d.iterdir())
        if not files or any(f.suffix in (".part", ".tmp") for f in files):
            return False
        return time.time() - max(f.stat().st_mtime for f in files) > 120
    return True


def sweep(failed: set, shard: tuple = (0, 1)) -> int:
    made = 0
    for n, song in enumerate(training_songs()):
        if int(hashlib.md5(song["key"].encode()).hexdigest(), 16) % shard[1] != shard[0]:
            continue
        if song["key"] in failed or (DIR / f"{song['key']}.json").exists() or not complete(song):
            continue
        if shutil.disk_usage(DIR).free < MIN_FREE:
            print("disk floor reached; not caching more", flush=True)
            break
        try:
            if build(song):
                made += 1
                if made % 20 == 0:
                    print(f"{time.strftime('%H:%M')} cached {len(list(DIR.glob('*.json')))}", flush=True)
            else:
                failed.add(song["key"])
        except Exception as e:  # noqa: BLE001 - one bad song must not stop the corpus
            failed.add(song["key"])
            print(song["key"], type(e).__name__, str(e)[:150], flush=True)
    return made


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", type=float, default=0, help="stop after this many quiet minutes")
    ap.add_argument("--shard", default="0/1", help="i/n: run n of these side by side")
    ap.add_argument("--sep", action="store_true", help="add separated-stem variants to the cached songs")
    ap.add_argument("--sep-model", type=Path, help="the Demucs ONNX file (default: the app's, downloaded)")
    args = ap.parse_args()
    shard = tuple(int(v) for v in args.shard.split("/"))
    DIR.mkdir(parents=True, exist_ok=True)
    if args.sep:
        sweep_sep(shard, args.sep_model)
        return
    failed, last = set(), time.time()
    while True:
        if sweep(failed, shard):
            last = time.time()
        print(f"{time.strftime('%H:%M')} total {len(list(DIR.glob('*.json')))} failed {len(failed)}", flush=True)
        if time.time() - last > args.watch * 60:
            break
        time.sleep(120)


if __name__ == "__main__":
    main()
