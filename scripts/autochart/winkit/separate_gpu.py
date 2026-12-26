"""Separate the training and evaluation songs and build the training cache.

For every song of the fetched training set: the true-stem features (corpus.build), a GPU separation of
its mix, and the features of the separated stems (corpus.build_sep). The separated audio is deleted once
cached (KEEP_SEP=1 keeps it); the true stems are always kept, so anything can be redone.

Layout of data/sep/<key>/ is the one gen_data.py and corpus.py read:
    drums.opus, bass.opus   those stems
    other.opus              what the guitar is charted from (4-stem model: "other"; 6-stem: "guitar")
    vocals.opus             everything else (6-stem: vocals + other + piano)
Segmenting, overlap and normalisation are those of the app (chcompanion/autochart/separate.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import numpy as np

import common as K

AUDIO = (".opus", ".ogg", ".mp3", ".wav", ".flac", ".m4a")
FT = Path(os.environ.get("WINKIT_FT_DIR") or K.WORK / "finetune")      # the A/B job trains into its own folders
EXCLUDED = ("crowd", "preview")


# ---------------------------------------------------------------- the model

def chosen_model() -> str:
    """htdemucs | htdemucs_6s | finetuned. "auto": the fine-tuned one if finetune.py judged it good enough."""
    want = K.knob("SEP_MODEL")
    if want != "auto":
        if want == "finetuned" and not (FT / "best.pt").is_file():
            K.log("no fine-tuned checkpoint: using htdemucs")
            return "htdemucs"
        return want
    try:
        use = json.loads((FT / "done.json").read_text())["use_for_separation"]
    except (OSError, ValueError, KeyError):
        K.log("no finished fine-tune: using htdemucs")
        return "htdemucs"
    return use


def model_id(name: str) -> str:
    if name != "finetuned":
        return name
    st = (FT / "best.pt").stat()
    return f"finetuned-{st.st_size}-{int(st.st_mtime)}"


class Separator:
    def __init__(self, name: str, device: str, batch: int, half: bool, model=None):
        import torch
        from demucs.pretrained import get_model
        from chcompanion.autochart import separate as S

        self.torch, self.S, self.device, self.batch = torch, S, device, batch
        if device == "cuda" and not torch.cuda.is_available():
            raise SystemExit("CUDA is not available to torch; run setup.bat and check setup.log")
        if model is None:
            bag = get_model("htdemucs" if name == "htdemucs" else "htdemucs_6s")
            assert len(bag.models) == 1
            model = bag.models[0]
            if name == "finetuned":
                model.load_state_dict(torch.load(FT / "best.pt", map_location="cpu", weights_only=True)["model"])
        self.model = model.to(device).eval()
        self.sources = list(model.sources)
        self.half = half and device == "cuda"

    def forward(self, x):
        torch = self.torch
        if self.half:
            try:
                with torch.autocast("cuda", dtype=torch.float16):
                    y = self.model(x)
                if torch.isfinite(y).all():
                    return y.float()
                K.log("half precision gave non-finite values; using full precision")
            except RuntimeError as e:
                if "out of memory" in str(e).lower():
                    raise
                K.log(f"half precision not usable ({str(e)[:120]}); using full precision")
            self.half = False
        return self.model(x)

    def __call__(self, mix: np.ndarray) -> dict:
        torch, S = self.torch, self.S
        ref = mix.mean(axis=0)
        mean, std = float(ref.mean()), float(ref.std(ddof=1)) or 1.0
        x = (mix - mean) / std
        length = x.shape[1]
        offsets = list(range(0, length, int((1 - S.OVERLAP) * S.SEGMENT)))
        weight = torch.from_numpy(S._weights(S.SEGMENT)).to(self.device)
        out = torch.zeros((len(self.sources), 2, length), device=self.device)
        total = torch.zeros(length, device=self.device)
        i = 0
        while i < len(offsets):
            part = offsets[i:i + self.batch]
            sizes = [min(S.SEGMENT, length - o) for o in part]
            chunk = np.stack([S._padded_chunk(x, o, n, S.SEGMENT) for o, n in zip(part, sizes)]).astype(np.float32)
            try:
                with torch.inference_mode():
                    y = self.forward(torch.from_numpy(chunk).to(self.device))
            except RuntimeError as e:
                if "out of memory" not in str(e).lower() or self.batch == 1:
                    raise
                self.batch //= 2
                torch.cuda.empty_cache()
                K.log(f"GPU out of memory; batch now {self.batch}")
                continue
            for k, (o, n) in enumerate(zip(part, sizes)):
                trim = (S.SEGMENT - n) // 2
                out[..., o:o + n] += y[k, ..., trim:trim + n] * weight[:n]
                total[o:o + n] += weight[:n]
            i += len(part)
        out = (out / total * std + mean).cpu().numpy()
        return {name: out[n] for n, name in enumerate(self.sources)}


def app_layout(stems: dict) -> dict:
    """Model stems -> the four files of data/sep (see the module docstring)."""
    if "guitar" not in stems:
        return stems
    return {"drums": stems["drums"], "bass": stems["bass"], "other": stems["guitar"],
            "vocals": stems["vocals"] + stems["other"] + stems["piano"]}


# ---------------------------------------------------------------- files

def stems_of(folder) -> list:
    return sorted(p for p in folder.iterdir()
                  if p.suffix.lower() in AUDIO and p.stem.lower() not in EXCLUDED)


def done(dest, mid: str) -> bool:
    try:
        return json.loads((dest / "done").read_text(encoding="utf-8"))["model"] == mid and \
            ((dest / "guitar.opus").exists() or (dest / "other.opus").exists())
    except (OSError, ValueError, KeyError):
        return False


def encode(job: dict, stems: dict) -> None:
    dest = job["dest"]
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "done").unlink(missing_ok=True)
    for name, audio in stems.items():
        channels, rate = (2, "96k") if name == "other" else (1, "64k")
        part = dest / f"{name}.opus.part"
        data = np.ascontiguousarray(np.clip(audio, -1.0, 1.0).T, dtype="<f4").tobytes()
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "f32le", "-ar", "44100",
                            "-ac", "2", "-i", "-", "-ac", str(channels), "-c:a", "libopus", "-b:a", rate,
                            "-f", "opus", str(part)], input=data, capture_output=True)
        if r.returncode:
            raise IOError(r.stderr.decode(errors="replace")[-300:])
        os.replace(part, dest / f"{name}.opus")
    (dest / "done").write_text(json.dumps({"key": job["key"], "model": job["model"], "stems_in": job["names"]}),
                               encoding="utf-8")


# ---------------------------------------------------------------- feature cache (runs in worker processes)

def cache_song(song: dict, keep_sep: bool) -> bool:
    """True stems (again, a no-op if cached) and the separated variant of one training song."""
    K.import_app()
    import corpus as C
    C.DIR.mkdir(parents=True, exist_ok=True)
    key = song["key"]
    C.build(song)
    if not (C.DIR / f"{key}.json").exists():
        mark = K.WORK / "unusable" / key
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("no notes or too short")
        usable = False
    else:
        C.build_sep(song, None)                 # reads data/sep/<key>, written just before
        usable = True
    if not keep_sep:
        shutil.rmtree(K.DATA / "sep" / key, ignore_errors=True)
    return usable


def drop_separated_cache(C) -> None:
    """The separator changed: everything made from the old one is stale."""
    for pattern in ("*.sepx.npy", "*.seps.npy", "*.seplv.npz", "*.sepfret-*.npz"):
        for f in C.DIR.glob(pattern):
            f.unlink()
    shutil.rmtree(K.DATA / "sep", ignore_errors=True)
    for f in K.CACHE.glob("*.sep.npz"):
        f.unlink()


def run_batch(jobs: list, model: Separator, label: str, after=None) -> int:
    """Decode (threads) -> separate (GPU) -> encode (threads) -> after(job) (processes). Returns failures."""
    from chcompanion.autochart.separate import decode_audio

    bar = K.Progress(label, len(jobs))
    failures = 0

    def load(job):
        files = stems_of(job["dir"])
        job["names"] = [p.name for p in files]
        return decode_audio(files)

    workers = K.knob("CACHE_JOBS", int)
    with ThreadPoolExecutor(3) as decoders, ThreadPoolExecutor(4) as encoders, \
            ProcessPoolExecutor(workers) as cachers:
        queue, writing, caching, waiting = deque(), deque(), deque(), iter(jobs)

        def feed():
            for job in waiting:
                queue.append((job, decoders.submit(load, job)))
                if len(queue) >= 4:
                    return

        def fail(job, what, e):
            nonlocal failures
            failures += 1
            K.log(f"FAIL {what} {job['key']}: {type(e).__name__}: {str(e)[:300]}")
            bar.tick(False)
            if failures >= 10 and bar.done == bar.failed:
                raise SystemExit("the first 10 songs all failed; see the log")

        def drain(n_writing: int, n_caching: int):
            while len(writing) > n_writing:
                job, f = writing.popleft()
                try:
                    f.result()
                except Exception as e:  # noqa: BLE001
                    fail(job, "write", e)
                    continue
                if after:
                    caching.append((job, cachers.submit(*after(job))))
                else:
                    bar.tick()
            while len(caching) > n_caching:
                job, f = caching.popleft()
                try:
                    f.result()
                    bar.tick()
                except Exception as e:  # noqa: BLE001
                    fail(job, "cache", e)

        feed()
        while queue:
            if shutil.disk_usage(K.ROOT).free < K.knob("KEEP_FREE_GB", float) * 1e9:
                raise SystemExit("disk floor reached during separation")
            job, future = queue.popleft()
            feed()
            try:
                stems = app_layout(model(future.result()))
                writing.append((job, encoders.submit(encode, job, stems)))
            except Exception as e:  # noqa: BLE001 - one bad song must not stop the batch
                fail(job, "separate", e)
            drain(4, workers * 2)          # bounded: separated audio never piles up
        drain(0, 0)
    return failures


def main() -> None:
    device = os.environ.get("CHC_AC_DEVICE") or "cuda"
    K.environment(device)
    K.import_app()
    import corpus as C

    limit = int(os.environ.get("WINKIT_LIMIT") or 0)
    sep_limit = int(os.environ.get("WINKIT_SEP_LIMIT") or 0)
    batch, half = K.knob("SEP_BATCH", int), bool(K.knob("SEP_HALF", int))
    C.DIR.mkdir(parents=True, exist_ok=True)
    name = chosen_model()
    mid = model_id(name)
    record = K.WORK / "sep_model.txt"
    if record.exists() and record.read_text() != mid:
        K.log(f"separator changed ({record.read_text()} -> {mid}): redoing everything separated")
        drop_separated_cache(C)
    record.write_text(mid)
    K.log(f"separating with {mid} on {device}")
    K.status(separator=mid)

    def jobs_for(split, folder_name, model):
        out = []
        for folder in sorted((K.DATA / "external" / split).glob("*")):
            dest = K.DATA / folder_name / f"ext-{folder.name[:12]}"
            if (folder / "meta.json").exists() and not done(dest, model):
                out.append({"key": f"ext-{folder.name[:12]}", "dir": folder, "dest": dest, "model": model})
        return out[:limit] if limit else out

    # evaluation songs: with the chosen separator, and with the app's current one for the comparison
    failures = total = 0
    for folder_name, which, ident in (("sep", name, mid), ("sep_shipped", "htdemucs", "htdemucs")):
        todo = [j for split in K.SPLITS for j in jobs_for(split, folder_name, ident)]
        if sep_limit:
            todo = todo[:sep_limit]
        if todo:
            failures += run_batch(todo, Separator(which, device, batch, half), f"evaluation songs ({folder_name})")
            total += len(todo)

    songs = []
    for s in C.training_songs():
        if not s["stems"].is_dir():
            continue
        if (C.DIR / f"{s['key']}.seplv.npz").exists() or (K.WORK / "unusable" / s["key"]).exists():
            continue
        songs.append(s)
    songs.sort(key=lambda s: hashlib.md5(s["key"].encode()).hexdigest())     # a style-mixed order
    if sep_limit:
        songs = songs[:sep_limit]
    jobs = [{"key": s["key"], "dir": s["stems"], "dest": K.DATA / "sep" / s["key"], "model": mid, "song": s}
            for s in songs]
    K.log(f"training songs to separate and cache: {len(jobs)}")
    keep = bool(K.knob("KEEP_SEP", int))
    if jobs:
        ready = [j for j in jobs if done(j["dest"], mid)]          # separated before an interruption
        for j in ready:
            try:
                cache_song(j["song"], keep)
            except Exception as e:  # noqa: BLE001
                K.log(f"FAIL cache {j['key']}: {e}")
        jobs = [j for j in jobs if j not in ready]
    if jobs:
        failures += run_batch(jobs, Separator(name, device, batch, half), "separate+cache training songs",
                              after=lambda j: (cache_song, j["song"], keep))
        total += len(jobs)
    cached = len(list(C.DIR.glob("*.json")))
    K.log(f"corpus: {cached} songs, {len(list(C.DIR.glob('*.seplv.npz')))} with separated variants")
    if failures > max(5, total * 0.1):
        raise SystemExit(f"{failures} of {total} songs failed")


if __name__ == "__main__":
    main()
