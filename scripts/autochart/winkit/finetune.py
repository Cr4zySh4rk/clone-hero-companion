"""Fine-tune Meta's htdemucs_6s (drums, bass, other, vocals, guitar, piano) on the official true stems.

Targets per song: drums = drums*, bass = bass.* (else rhythm.*), guitar = guitar.*, vocals = vocals*,
piano = keys.* (silence when absent), other = song.* and anything else (e.g. rhythm when there is a
bass); the mix is their sum. crowd/preview are left out. Dev songs are only scored, never trained on.

Resumable: work/finetune/last.pt every FT_SAVE steps; best.pt = best dev score; done.json and sdr.json at
the end. It stops after FT_STEPS steps or FT_HOURS hours, whichever comes first; raise either to continue.
"""
from __future__ import annotations

import json
import math
import os
import queue
import random
import subprocess
import threading
import time

import numpy as np

import common as K
import separate_gpu as SG

FT = SG.FT
SOURCES = ("drums", "bass", "other", "vocals", "guitar", "piano")
CHARTED = ("drums", "bass", "vocals", "guitar")          # the stems the score is the mean of
SEGMENT = 343980
SR = 44100


def targets(folder) -> dict:
    """source -> [files] of one song folder."""
    files = SG.stems_of(folder)
    has_bass = any(p.stem.lower() == "bass" for p in files)
    out: dict = {}
    for p in files:
        stem = p.stem.lower()
        if stem.startswith("drums"):
            src = "drums"
        elif stem == "bass" or (stem == "rhythm" and not has_bass):
            src = "bass"
        elif stem == "guitar":
            src = "guitar"
        elif stem.startswith("vocals"):
            src = "vocals"
        elif stem == "keys":
            src = "piano"
        else:
            src = "other"
        out.setdefault(src, []).append(p)
    return out


class Track:
    """One training song: its files and length."""

    def __init__(self, folder):
        import soundfile as sf
        self.targets = targets(folder)
        lengths = []
        for files in self.targets.values():
            for p in files:
                try:
                    lengths.append(sf.info(str(p)).duration)
                except RuntimeError:
                    pass
        self.seconds = max(lengths, default=0.0)
        self.weight = 1.0

    def segment(self, rng: random.Random) -> np.ndarray:
        """(6, 2, SEGMENT) at 44.1 kHz."""
        span = SEGMENT / SR
        start = rng.uniform(0, max(0.0, self.seconds - span))
        out = np.zeros((len(SOURCES), 2, SEGMENT), np.float32)
        for i, src in enumerate(SOURCES):
            for p in self.targets.get(src, ()):
                x = read(p, start, span)
                out[i, :, :x.shape[1]] += x
        return out


def read(path, start: float, span: float) -> np.ndarray:
    """(2, <=SEGMENT) at 44.1 kHz of one stem file."""
    import julius
    import soundfile as sf
    import torch
    try:
        with sf.SoundFile(str(path)) as f:
            sr = f.samplerate
            first = int(start * sr)
            if first >= f.frames:
                return np.zeros((2, 0), np.float32)
            f.seek(first)
            x = f.read(int(math.ceil(span * sr)) + 16, dtype="float32", always_2d=True).T
        x = np.repeat(x, 2, axis=0) if len(x) == 1 else x[:2]
        if sr != SR and x.shape[1]:
            x = julius.resample_frac(torch.from_numpy(np.ascontiguousarray(x)), sr, SR).numpy()
    except RuntimeError:                                  # a format libsndfile cannot seek: use ffmpeg
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start:.3f}", "-t", f"{span + 0.01:.3f}",
                            "-i", str(path), "-ac", "2", "-ar", str(SR), "-f", "f32le", "-"],
                           capture_output=True, check=True)
        x = np.frombuffer(r.stdout, np.float32).reshape(-1, 2).T
    return x[:, :SEGMENT]


def _decode(path) -> np.ndarray:
    """A whole stem file as (2, n) float32 at 44.1 kHz (ffmpeg decodes and resamples in one pass)."""
    ff = os.environ.get("CHC_FFMPEG") or "ffmpeg"
    r = subprocess.run([ff, "-v", "error", "-nostdin", "-i", str(path), "-ac", "2", "-ar", str(SR), "-f", "f32le", "-"],
                       capture_output=True, check=True)
    return np.frombuffer(r.stdout, np.float32).reshape(-1, 2).T


def _song_segments(track, seed: int, per_song: int) -> list:
    """Decode one song once, then cut several random training segments out of it (float16)."""
    rng = random.Random(seed)
    stems = {}
    for src in SOURCES:
        parts = [_decode(p) for p in track.targets.get(src, ())]
        if parts:
            n = max(x.shape[1] for x in parts)
            acc = np.zeros((2, n), np.float32)
            for x in parts:
                acc[:, :x.shape[1]] += x
            stems[src] = acc
    n = max((x.shape[1] for x in stems.values()), default=0)
    if n < SEGMENT:
        return []
    k = max(2, min(per_song, n // SEGMENT))
    out = []
    for _ in range(k * 2):
        if len(out) >= k:
            break
        a = rng.randrange(0, n - SEGMENT + 1)
        seg = np.zeros((len(SOURCES), 2, SEGMENT), np.float32)
        for i, src in enumerate(SOURCES):
            x = stems.get(src)
            if x is not None and x.shape[1] > a:
                piece = x[:, a:a + SEGMENT]
                seg[i, :, :piece.shape[1]] = piece
        if np.sqrt((seg.sum(0) ** 2).mean()) > 1e-3:              # not silence
            out.append(seg.astype(np.float16))
    return out


def _worker(tracks, weights, seed, per_song, q):
    """Process: keep decoding random songs and handing their segments to the trainer."""
    rng = random.Random(seed)
    while True:
        t = rng.choices(tracks, weights)[0]
        try:
            for seg in _song_segments(t, rng.randrange(1 << 30), per_song):
                q.put(seg)
        except Exception as e:  # noqa: BLE001 - a broken file: skip the song
            q.put(("error", str(e)[:200]))


class Loader:
    """Batches of random segments drawn from a pool in RAM that worker processes keep refilling.

    Each worker decodes a whole song once (all stems, resampled by ffmpeg) and cuts FT_PER_SONG random
    segments from it, so the GPU no longer waits on per-step seeks and resampling. A segment is used
    up to FT_REUSE times (with the random gain/sign/remix augmentation applied each time) before it is
    replaced by a fresh one."""

    def __init__(self, tracks: list, batch: int, threads: int, seed: int):
        import multiprocessing as mp
        self.batch = batch
        self.pool_size = K.knob("FT_POOL", int) if _has_knob("FT_POOL") else 320
        self.reuse = K.knob("FT_REUSE", int) if _has_knob("FT_REUSE") else 3
        per_song = K.knob("FT_PER_SONG", int) if _has_knob("FT_PER_SONG") else 8
        workers = max(1, threads)
        weights = [min(t.seconds, 600) * t.weight for t in tracks]
        ctx = mp.get_context("spawn")
        self.q = ctx.Queue(maxsize=96)
        self.procs = [ctx.Process(target=_worker, args=(tracks, weights, seed * 1000 + i, per_song, self.q), daemon=True)
                      for i in range(workers)]
        for p in self.procs:
            p.start()
        self.pool, self.uses, self.rng = [], [], random.Random(seed)
        K.log(f"loader: {workers} decoding processes, pool of {self.pool_size} segments, "
              f"{per_song} per song, each used up to {self.reuse}x")
        self._fill(min(self.pool_size, max(batch * 8, 32)), block=True)
        K.log(f"loader: pool ready ({len(self.pool)} segments)")

    def _take(self, block: bool) -> bool:
        try:
            item = self.q.get(block=block, timeout=600 if block else None)
        except queue.Empty:
            return False
        if isinstance(item, tuple):
            K.log(f"loader: skipped a song: {item[1]}")
            return True
        if len(self.pool) < self.pool_size:
            self.pool.append(item); self.uses.append(0)
        else:                                   # replace the most-used segment
            i = max(range(len(self.uses)), key=self.uses.__getitem__)
            self.pool[i], self.uses[i] = item, 0
        return True

    def _fill(self, target: int, block: bool) -> None:
        while len(self.pool) < target:
            self._take(block=True)

    def next(self) -> np.ndarray:
        while True:                             # take whatever the workers have ready, without waiting
            try:
                if not self._take(block=False):
                    break
            except queue.Empty:
                break
        fresh = [i for i in range(len(self.pool)) if self.uses[i] < self.reuse]
        while len(fresh) < self.batch:          # everything used up: wait for new segments
            self._take(block=True)
            fresh = [i for i in range(len(self.pool)) if self.uses[i] < self.reuse]
        pick = self.rng.sample(fresh, self.batch)
        for i in pick:
            self.uses[i] += 1
        return np.stack([self.pool[i] for i in pick]).astype(np.float32)


def _has_knob(name: str) -> bool:
    if os.environ.get(name):
        return True
    try:
        return name in json.loads((K.HERE / "commands.json").read_text(encoding="utf-8"))["vars"]
    except Exception:  # noqa: BLE001
        return False


def community_tracks() -> list:
    """With CHC_AC_COMMUNITY=1: eligible community songs that have real drums, bass, guitar and vocals stems."""
    import community as CM
    if not CM.enabled():
        return []
    out = []
    for s in CM.eligible():
        if not CM.separator_stems(s["folder"]):
            continue
        track = Track(s["folder"])
        track.weight = CM.weight()
        if track.seconds > 10 and "drums" in track.targets:
            out.append(track)
    if not out:
        raise SystemExit("CHC_AC_COMMUNITY=1 but no eligible community song has all four stems "
                         "(run fetch_community.bat and sync_check.py first)")
    K.log(f"fine-tune: plus {len(out)} community songs with real stems, weight {CM.weight()}")
    return out


def augment(x, remix: float):
    """x: (batch, sources, 2, time) on the GPU. Gain, channel swap, sign, and stems traded between songs."""
    import torch
    b, s = x.shape[:2]
    dev = x.device
    x = x * (torch.empty(b, s, 1, 1, device=dev).uniform_(0.25, 1.25))
    x = x * (torch.randint(0, 2, (b, s, 1, 1), device=dev) * 2 - 1)
    swap = torch.rand(b, s, 1, 1, device=dev) < 0.5
    x = torch.where(swap, x.flip(2), x)
    cols = [x[torch.randperm(b, device=dev), i] if random.random() < remix else x[:, i] for i in range(s)]
    return torch.stack(cols, dim=1)


def sdr(ref: np.ndarray, est: np.ndarray):
    ref, est = ref.astype(np.float64), est.astype(np.float64)
    energy = np.sum(ref ** 2)
    if energy / ref.size < 1e-6:                        # (nearly) silent: undefined
        return None
    return float(10 * np.log10(energy / (np.sum((ref - est) ** 2) + 1e-9)))


def dev_audio(folder, seconds: float = 0.0):
    """(mix, {source: audio}) of a dev song, optionally an excerpt from a third of the way in."""
    from chcompanion.autochart.separate import decode_audio
    refs = {src: decode_audio(files) for src, files in targets(folder).items()}
    n = max(a.shape[1] for a in refs.values())
    a, b = 0, n
    if seconds and n > seconds * SR:
        a = n // 3
        b = min(n, a + int(seconds * SR))
    full = {}
    for src in SOURCES:
        x = np.zeros((2, n), np.float32)
        if src in refs:
            x[:, :refs[src].shape[1]] = refs[src]
        full[src] = x[:, a:b]
    return sum(full.values()), full


def score(separator: SG.Separator, songs) -> dict:
    """{stem: [SDR per song]}. A 4-stem model's "other" is scored as its guitar; its "other4" is its
    "other" against other + guitar + piano."""
    out: dict = {}
    four = "guitar" not in separator.sources
    for mix, refs in songs:
        est = separator(mix)
        for src in SOURCES:
            if four and src == "piano":
                continue
            guess = est["other"] if four and src == "guitar" else est[src]
            ref = refs[src]
            if four and src == "other":
                src, ref = "other4", refs["other"] + refs["guitar"] + refs["piano"]
            v = sdr(ref, guess)
            if v is not None:
                out.setdefault(src, []).append(v)
    return out


def summary(scores: dict) -> dict:
    out = {k: round(float(np.median(v)), 2) for k, v in scores.items()}
    out["charted_mean"] = round(float(np.mean([out[k] for k in CHARTED if k in out])), 2)
    return out


def final_report(device: str, dev_folders: list, best_step: int) -> None:
    K.log("final SDR on the full dev songs (median dB per stem)")
    table = {}
    names = ["htdemucs", "htdemucs_6s"] + (["finetuned"] if (FT / "best.pt").is_file() else [])
    for name in names:
        K.status(step=f"scoring {name}")
        table[name] = summary(score(SG.Separator(name, device, K.knob("SEP_BATCH", int), False),
                                    (dev_audio(f) for f in dev_folders)))     # one song in memory at a time
    cols = ["drums", "bass", "guitar", "vocals", "piano", "other", "other4", "charted_mean"]
    K.log(f"{'model':14}" + "".join(f"{c:>13}" for c in cols))
    for name, row in table.items():
        K.log(f"{name:14}" + "".join(f"{row.get(c, float('nan')):13.2f}" for c in cols))
    use = "htdemucs"
    if best_step > 0 and "finetuned" in table and \
            table["finetuned"]["charted_mean"] >= table["htdemucs"]["charted_mean"]:
        use = "finetuned"
    K.write_json(FT / "sdr.json", table)
    K.write_json(FT / "done.json", {"use_for_separation": use, "best_step": best_step, "dev_sdr": table})
    K.log(f"separator for the training songs: {use}")


def main() -> None:
    device = os.environ.get("CHC_AC_DEVICE") or "cuda"
    K.environment(device)
    K.import_app()
    import torch
    from demucs.pretrained import get_model
    import corpus as C

    FT.mkdir(parents=True, exist_ok=True)
    max_steps, max_hours = K.knob("FT_STEPS", int), K.knob("FT_HOURS", float)
    batch, lr = K.knob("FT_BATCH", int), K.knob("FT_LR", float)
    save_every, val_every = K.knob("FT_SAVE", int), K.knob("FT_VAL", int)
    remix = K.knob("FT_REMIX", float)
    dev_limit = int(os.environ.get("WINKIT_LIMIT") or 0)
    if device == "cuda" and not torch.cuda.is_available():
        raise SystemExit("CUDA is not available to torch")
    random.seed(0)
    torch.manual_seed(0)
    torch.set_num_threads(1)

    folders = [s["stems"] for s in C.official_charts() if s["stems"].is_dir()]    # test songs excluded
    K.log(f"fine-tune: reading {len(folders)} training songs")
    with __import__("concurrent.futures").futures.ThreadPoolExecutor(8) as ex:
        tracks = [t for t in ex.map(Track, folders) if t.seconds > 10 and "drums" in t.targets]
    if not tracks:
        raise SystemExit("no training songs with stems: run fetch.bat first")
    tracks += community_tracks()
    dev_folders = [f for f in sorted((K.DATA / "external" / "dev").glob("*")) if (f / "meta.json").exists()]
    if dev_limit:
        dev_folders = dev_folders[:dev_limit]
    if not dev_folders:
        raise SystemExit("no dev songs: run fetch.bat first")
    quick = [dev_audio(f, K.knob("FT_VAL_SECONDS", float)) for f in dev_folders]

    bag = get_model("htdemucs_6s")
    model = bag.models[0]
    assert tuple(model.sources) == SOURCES and int(model.segment * model.samplerate) == SEGMENT
    model.to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=0.01)
    use_amp = device == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
    step, spent, best, best_step = 0, 0.0, None, 0
    if (FT / "last.pt").is_file():
        ck = torch.load(FT / "last.pt", map_location="cpu", weights_only=True)
        model.load_state_dict(ck["model"])
        opt.load_state_dict(ck["opt"])
        scaler.load_state_dict(ck["scaler"])
        step, spent, best, best_step, batch = ck["step"], ck["seconds"], ck["best"], ck["best_step"], ck["batch"]
        K.log(f"resuming at step {step}")

    def validate() -> float:
        model.eval()
        row = summary(score(SG.Separator("finetuned", device, K.knob("SEP_BATCH", int), False, model=model), quick))
        K.log(f"step {step} dev SDR {row}")
        return row["charted_mean"]

    def save(path, full: bool) -> None:
        state = {"model": {k: v.cpu() for k, v in model.state_dict().items()}, "step": step, "best": best,
                 "best_step": best_step}
        if full:
            state.update(opt=opt.state_dict(), scaler=scaler.state_dict(), seconds=spent, batch=batch)
        torch.save(state, path.with_suffix(".tmp"))
        os.replace(path.with_suffix(".tmp"), path)

    finished = lambda: step >= max_steps or spent >= max_hours * 3600
    if best is None:
        best = validate()                       # the pretrained model is the one to beat
        save(FT / "best.pt", False)
        K.log(f"pretrained htdemucs_6s: {best} dB (mean of median drums/bass/vocals/guitar SDR)")

    loader = Loader(tracks, batch, K.knob("FT_WORKERS", int), seed=step) if not finished() else None
    t0, losses, pending = time.time(), [], []
    while not finished():
        progress = max(step / max_steps, spent / (max_hours * 3600))
        warm = min(1.0, (step + 1) / 500)
        for g in opt.param_groups:
            g["lr"] = lr * warm * (0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * min(progress, 1.0))))
        model.train()
        try:
            x = torch.from_numpy(loader.next()).to(device, non_blocking=True)
            x = augment(x, remix)
            mix = x.sum(1)
            ref = mix.mean(1, keepdim=True)
            mean, std = ref.mean(-1, keepdim=True), ref.std(-1, keepdim=True).clamp(min=1e-3)
            mix = (mix - mean) / std
            x = (x - mean[:, None]) / std[:, None]
            opt.zero_grad(set_to_none=True)
            with torch.autocast("cuda", dtype=torch.float16, enabled=use_amp):
                y = model(mix)
            loss = torch.nn.functional.l1_loss(y.float(), x)
            if not torch.isfinite(loss):
                K.log(f"step {step}: non-finite loss, batch skipped")
                loader_bad = sum(1 for v in pending if not math.isfinite(v)) + 1
                pending.append(float("nan"))
                if loader_bad > 50:
                    raise SystemExit("the loss keeps being non-finite")
                continue
            scaler.scale(loss).backward()
            scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            scaler.step(opt)
            scaler.update()
        except torch.cuda.OutOfMemoryError:
            if batch == 1:
                raise
            batch = max(1, batch - max(1, batch // 4))
            loader.batch = batch
            opt.zero_grad(set_to_none=True)
            torch.cuda.empty_cache()
            K.log(f"GPU out of memory; batch now {batch}")
            continue
        step += 1
        losses.append(float(loss.detach()))
        now = time.time()
        spent, t0 = spent + now - t0, now
        if step % 25 == 0 or finished():
            left = min((max_steps - step) * spent / step, max_hours * 3600 - spent)
            K.status(step="fine-tuning", counts={"step": step, "of": max_steps, "batch": batch},
                     loss=round(float(np.mean(losses[-200:])), 4), eta_minutes=round(max(left, 0) / 60, 1))
        if step % 100 == 0:
            K.log(f"step {step}/{max_steps} loss {np.mean(losses[-100:]):.4f} {spent / 3600:.2f} h")
        if step % val_every == 0 or finished():
            v = validate()
            if v > best:
                best, best_step = v, step
                save(FT / "best.pt", False)
                K.log(f"new best at step {step}: {v} dB")
            t0 = time.time()                      # validation does not count as training time
        if step % save_every == 0 or finished():
            save(FT / "last.pt", True)

    del model, opt, loader
    if device == "cuda":
        torch.cuda.empty_cache()
    best_step = torch.load(FT / "best.pt", map_location="cpu", weights_only=True)["best_step"]
    previous = FT / "done.json"
    if previous.exists() and json.loads(previous.read_text()).get("best_step") == best_step:
        K.log("already scored; nothing new to report (see work/finetune/done.json)")
        return
    final_report(device, dev_folders, best_step)


if __name__ == "__main__":
    main()
