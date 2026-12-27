"""Train the lead guitar hand position model (models/hand_guitar.onnx, see chcompanion/autochart/hand.py).

    python train_hand.py

Official charts only, from the caches corpus.py already made (as train_frets_v2.py reads them): the fret
examples (fret / sepfret .npz), the cached spectra of the same stems and the note times of the charts.
Nothing is separated or decoded again, except the dev songs' separated stems. The fret model v2 found in
CHC_AUTOCHART_NETS is run once over every example, because its own frets are an input; the windows made
from that are cached in <cache>/hand and reused while the model and the feature code are unchanged.

CHC_AC_FRETS_V2_EXTRA: auto (default), 1 or 0, the extra official charts, as for fret v2.
Also CHC_AC_HAND_EPOCHS (60), _PATIENCE (10), _BATCH (32 songs), _LR (3e-3), _WORKERS (8), CHC_AC_DEVICE,
CHC_AC_OUT. Early stopping: hand position error on the official dev songs' separated stems.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import corpus as C  # noqa: E402
import gen_data as G  # noqa: E402
import official_extra as OX  # noqa: E402
import train_frets_v2 as T  # noqa: E402
from chcompanion.autochart import fretv2 as V2, hand as H, net, pitched as P  # noqa: E402
from chcompanion.autochart.conventions import convention  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402

TARGET_SIGMA = 0.3          # frets: how wide the training target is around the official position
MIN_NOTES = 4               # windows with fewer five-fret notes are not measured (as in fret_diagnostics)
_SESSION = {}


# ---------------------------------------------------------------- examples

def fret_probabilities(x: np.ndarray, ticks: np.ndarray) -> np.ndarray:
    """fret v2 on ready-made features, one thread per process (many processes run at once)."""
    path = str(net.model_path(V2.MODEL))
    if path not in _SESSION:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = opts.inter_op_num_threads = 1
        _SESSION[path] = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
    return np.concatenate([_SESSION[path].run(["prob"], {"x": np.ascontiguousarray(x[a:b][None])})[0][0]
                           for a, b in V2.phrases(ticks)])


def decode(prob: np.ndarray, midi: np.ndarray, style: str, bonus: np.ndarray | None = None) -> tuple:
    """(root frets, probabilities with the style's fret weights and ``bonus``) as the app decodes guitar."""
    c = convention(style, "guitar")
    prob = prob.copy()
    prob[:, :, :5] *= np.array(c["fret_bias"], np.float32)
    if bonus is not None:
        prob = H.apply(prob, bonus)
    return P.decode_frets(prob, bool(c["allow_open"]), P.motion_prior(midi, c["motion_weight"])), prob


def targets(root: np.ndarray, ticks: np.ndarray) -> tuple:
    """(official position, five-fret notes) per window."""
    ids, at = H.windows(ticks)
    pos, size = np.full(len(ids), 2.0, np.float32), np.zeros(len(ids), np.int32)
    for w in range(len(ids)):
        five = root[(at == w) & (root < 5)]
        size[w] = len(five)
        if len(five):
            pos[w] = five.mean()
    return pos, size


def example(base: np.ndarray, ticks, times, chord, semi, root, style: str) -> dict:
    """The windows of one stem of one song, and the fret model's probabilities behind them."""
    base = np.asarray(base, np.float32)
    ticks = np.asarray(ticks, np.int64)
    midi = (base[:, 0].astype(float) + 4) * 12
    prob = fret_probabilities(V2.features(base, ticks, times, chord, semi), ticks)
    lanes, _ = decode(prob, midi, style)
    pos, size = targets(np.asarray(root), ticks)
    return {"x": H.features(midi, ticks, times, chord, semi, lanes), "pos": pos, "size": size,
            "head": np.int64(H.HEADS.index(style)), "prob": prob, "midi": midi, "lanes": lanes}


def stamp() -> str:
    h = hashlib.md5()
    for p in (net.model_path(V2.MODEL), Path(H.__file__), Path(V2.__file__), Path(__file__)):
        h.update(p.read_bytes())
    return h.hexdigest()[:12]


def cached_song(job: tuple) -> list:
    """[cache file, ...] of one training song (made if missing). ``job``: (corpus folder, song, stamp)."""
    folder, song, mark = job
    key, made = song["key"], []
    try:
        if not (folder / f"{key}.json").exists():
            return []
        for kind, spectra in (("fret", "s"), ("sepfret", "seps")):
            npz, npy = folder / f"{key}.{kind}-guitar.npz", folder / f"{key}.{spectra}.npy"
            if not (npz.is_file() and npy.is_file()):
                continue
            dest = G.CACHE / "hand" / f"{key}.{kind}-{mark}.npz"
            if not dest.exists():
                ticks, times, chord = T.notes_of(song)
                d = np.load(npz)
                if len(d["root"]) != len(ticks):           # the chart changed since it was cached
                    continue
                semi = C.dequantise(np.load(npy)[:, T.GUITAR_SEMI])
                style = song["style"] if song.get("style") in H.HEADS else "harmonix"
                ex = example(d["x"], ticks, times, chord, semi, d["root"], style)
                tmp = dest.with_name(dest.stem + ".tmp.npz")
                np.savez(tmp, **{k: ex[k] for k in ("x", "pos", "size", "head")})
                tmp.replace(dest)
            made.append(str(dest))
    except Exception as e:  # noqa: BLE001 - one broken chart among thousands
        print(key, type(e).__name__, str(e)[:150], flush=True)
    return made


def training_data() -> tuple:
    """([{x, pos, size, head}], {"official": songs, "extra": songs, "skipped": songs})."""
    extra = T.use_extra()
    os.environ["CHC_AC_OFFICIAL_EXTRA"] = "1" if extra else "0"
    sources = [("official", C.DIR, C.training_songs())]
    if extra:
        sources.append(("extra", OX.cache_dir(), OX.songs()))
    (G.CACHE / "hand").mkdir(parents=True, exist_ok=True)
    mark, workers = stamp(), G.env("CHC_AC_HAND_WORKERS", 8, int)
    out, count = [], {"official": 0, "extra": 0, "skipped": 0}
    with ProcessPoolExecutor(max(workers, 1)) as pool:
        for name, folder, songs in sources:
            jobs = [(folder, song, mark) for song in songs]
            for i, made in enumerate(pool.map(cached_song, jobs, chunksize=4)):
                out += [dict(np.load(p)) for p in made]
                count[name if made else "skipped"] += 1
                if (i + 1) % 200 == 0:
                    print(f"  {name}: windows of {i + 1}/{len(songs)} songs", flush=True)
    if extra and not count["extra"]:
        raise SystemExit("extra official charts were asked for but none is cached")
    return out, count


def dev_data() -> list:
    """Per dev song: windows from its separated guitar, official notes and chords, the app's Harmonix
    conditioning; plus what the A/B needs to decode them again."""
    songs = []
    mark = stamp()
    for song in G.external_songs("dev"):
        d = G.sep_dir(song)
        if d is None:
            continue
        cache = G.CACHE / "hand" / f"{song['key']}.dev-{mark}.npz"
        if not cache.exists():
            chart = G.chart_of(song)
            if len(chart.parts.get(("guitar", "expert")) or []) < 16:
                continue
            audio = decode_audio(G.sep_files(d)["guitar"]).mean(axis=0)
            fx = C.fret_examples(chart, {**song, "style": "harmonix"}, "guitar", audio, np.random.default_rng(1))
            if not fx:
                continue
            ticks, times, chord = T.notes_of(song)
            ex = example(fx["x"], ticks, times, chord, V2.semi_of(audio), fx["root"], "harmonix")
            cache.parent.mkdir(parents=True, exist_ok=True)
            np.savez(cache, **ex, ticks=ticks, chord=chord, root=fx["root"], shape=fx["shape"])
        songs.append(dict(np.load(cache)))
    return songs


# ---------------------------------------------------------------- network

def make_net(mean, std, hidden: int = 48):
    """forward(x (batch, windows, DIM)) -> (batch, windows, heads, BINS) probabilities."""
    import torch
    from torch import nn

    heads, bins = len(H.HEADS), len(H.BINS)

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.register_buffer("mean", mean)
            self.register_buffer("std", std)
            self.enter = nn.Sequential(nn.Linear(mean.shape[0], 64), nn.ReLU(), nn.Dropout(0.3))
            self.gru = nn.GRU(64, hidden, 2, batch_first=True, bidirectional=True, dropout=0.3)
            self.mix = nn.Sequential(nn.Linear(2 * hidden + 64, 64), nn.ReLU(), nn.Dropout(0.3))
            self.out = nn.Linear(64, heads * bins)

        def logits(self, x, lengths=None):
            h = self.enter((x - self.mean) / self.std)
            if lengths is None:
                seq = self.gru(h)[0]
            else:
                packed = nn.utils.rnn.pack_padded_sequence(h, lengths, batch_first=True, enforce_sorted=False)
                seq = nn.utils.rnn.pad_packed_sequence(self.gru(packed)[0], batch_first=True,
                                                       total_length=h.shape[1])[0]
            return self.out(self.mix(torch.cat([seq, h], dim=2))).reshape(x.shape[0], -1, heads, bins)

        def forward(self, x):
            return self.logits(x).softmax(3)

    return Net()


def noisy(x: np.ndarray, rng) -> np.ndarray:
    """The fret model was trained on these songs, so its frets are better here than on a new song: blur them."""
    out = x.copy()
    shift = rng.normal(0, 0.15) + rng.normal(0, 0.2, len(x))
    for col in H.LANE_LEVEL:
        out[:, col] += shift / 4
    return out


def loss_of(net, songs: list, device, rng):
    import torch
    lengths = [len(s["pos"]) for s in songs]
    size = max(lengths)
    x = np.zeros((len(songs), size, H.DIM), np.float32)
    pos = np.zeros((len(songs), size), np.float32)
    weight = pos.copy()
    head = np.array([int(s["head"]) for s in songs])
    for k, s in enumerate(songs):
        n = lengths[k]
        x[k, :n] = noisy(s["x"], rng)
        pos[k, :n], weight[k, :n] = s["pos"], np.minimum(s["size"], 8) / 8
    logits = net.logits(torch.from_numpy(x).to(device), torch.tensor(lengths))
    logits = logits[torch.arange(len(songs), device=device), :, torch.from_numpy(head).to(device)]
    pos, weight = torch.from_numpy(pos).to(device), torch.from_numpy(weight).to(device)
    bins = torch.tensor(H.BINS, dtype=torch.float32, device=device)
    target = torch.softmax(-(bins - pos[..., None]) ** 2 / (2 * TARGET_SIGMA ** 2), dim=2)
    ce = -(target * logits.log_softmax(2)).sum(2)
    off = ((logits.softmax(2) * bins).sum(2) - pos).abs()
    return ((ce + off) * weight).sum() / weight.sum().clamp(min=1)


def dev_error(net, songs: list, device) -> float:
    """Mean |predicted - official| hand position over the dev windows with enough notes."""
    import torch
    total, count = 0.0, 0
    with torch.no_grad():
        for s in songs:
            prob = net(torch.from_numpy(s["x"][None]).to(device))[0, :, 0].cpu().numpy()
            use = s["size"] >= MIN_NOTES
            total += float(np.abs(H.position(prob)[0] - s["pos"])[use].sum())
            count += int(use.sum())
    return total / max(count, 1)


def fret_model_error(songs: list) -> float:
    """The same error for the fret model's own frets: what the hand model has to beat."""
    total, count = 0.0, 0
    for s in songs:
        pos, size = targets(s["lanes"], s["ticks"])
        use = (s["size"] >= MIN_NOTES) & (size > 0)
        total += float(np.abs(pos - s["pos"])[use].sum())
        count += int(use.sum())
    return total / max(count, 1)


def export(net, path: Path) -> None:
    import torch
    net.eval().cpu()
    with warnings.catch_warnings():     # legacy exporter and GRU tracing notices; the batch is always 1
        warnings.simplefilter("ignore")
        torch.onnx.export(net, (torch.zeros(1, 8, net.mean.shape[0]),), str(path), input_names=["x"],
                          output_names=["prob"], dynamic_axes={"x": {1: "n"}, "prob": {1: "n"}},
                          opset_version=17, dynamo=False)


def normaliser(songs: list) -> tuple:
    x = np.concatenate([s["x"] for s in songs]).astype(np.float64)
    return x.mean(axis=0).astype(np.float32), np.clip(x.std(axis=0), 0.05, None).astype(np.float32)


def fit(songs: list, dev: list, device, epochs: int, patience: int, batch: int, lr: float, hidden: int = 48):
    """(best network, its dev hand error, its epoch). Seeds fixed."""
    import torch
    torch.manual_seed(0)
    torch.cuda.manual_seed_all(0)
    rng = np.random.default_rng(0)
    mean, std = normaliser(songs)
    net_ = make_net(torch.from_numpy(mean), torch.from_numpy(std), hidden).to(device)
    opt = torch.optim.AdamW(net_.parameters(), lr=lr, weight_decay=0.05)
    steps = (len(songs) + batch - 1) // batch
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, lr, total_steps=epochs * steps, pct_start=0.15)
    best, state, at = np.inf, None, 0
    for epoch in range(epochs):
        net_.train()
        order = rng.permutation(len(songs))
        total = 0.0
        for a in range(0, len(order), batch):
            part = [songs[i] for i in order[a:a + batch]]
            loss = loss_of(net_, part, device, rng)
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net_.parameters(), 1.0)
            opt.step()
            sched.step()
            total += float(loss.detach()) * len(part)
        net_.eval()
        error = dev_error(net_, dev, device)
        print(f"  epoch {epoch + 1} loss {total / len(songs):.3f} dev hand error {error:.4f}", flush=True)
        if error < best - 1e-4:
            best, at = error, epoch + 1
            state = {k: v.detach().clone() for k, v in net_.state_dict().items()}
        elif epoch + 1 - at >= patience:
            break
    net_.load_state_dict(state)
    return net_, best, at


def train() -> None:
    import torch
    torch.set_num_threads(G.env("CHC_AC_THREADS", 4, int))
    device = torch.device(G.DEVICE)
    if not net.model_path(V2.MODEL).is_file():
        raise SystemExit(f"no {net.model_path(V2.MODEL)}: the hand model sits on top of fret v2")
    dev = dev_data()
    if not dev:
        raise SystemExit("no dev songs with separated stems: early stopping needs them")
    songs, count = training_data()
    if not songs:
        raise SystemExit("no cached guitar fret examples: run the corpus caching (train_generator) first")
    total = sum(len(s["pos"]) for s in songs)
    before = fret_model_error(dev)
    print(f"hand position: songs {count}, {len(songs)} stems, {total} windows, {H.DIM} features; "
          f"dev {len(dev)} songs, fret v2 alone has hand error {before:.4f}", flush=True)
    model, best, epoch = fit(songs, dev, device, G.env("CHC_AC_HAND_EPOCHS", 60, int),
                             G.env("CHC_AC_HAND_PATIENCE", 10, int), G.env("CHC_AC_HAND_BATCH", 32, int),
                             G.env("CHC_AC_HAND_LR", 3e-3, float))
    params = sum(p.numel() for p in model.parameters())
    G.MODELS.mkdir(parents=True, exist_ok=True)
    path = G.MODELS / f"{H.MODEL}.onnx"
    export(model, path)
    (G.MODELS / f"{H.MODEL}.json").write_text(json.dumps(H.DEFAULT_PARAMS))     # the A/B tunes these
    (G.MODELS / f"{H.MODEL}.trained.json").write_text(json.dumps(
        {"songs": count, "windows": total, "dev_hand_error": round(best, 4),
         "dev_hand_error_fret_v2": round(before, 4), "epoch": epoch, "params": params}))
    print(f"wrote {path} ({path.stat().st_size / 1e6:.2f} MB, {params} parameters), best epoch {epoch}, "
          f"dev hand error {best:.4f} (fret v2 alone {before:.4f})", flush=True)


if __name__ == "__main__":
    train()
