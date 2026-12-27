"""Train the lead guitar sequence model (models/fret_guitar_v2.onnx, see chcompanion/autochart/fretv2.py).

    python train_frets.py --model v2

Official charts only, from the caches corpus.py already made: the v1 fret examples (fret / sepfret .npz)
and the cached semitone spectra of the same stems (.s.npy / .seps.npy); note times come from the charts. No
audio is separated or decoded again, except for the dev songs' separated stems.

CHC_AC_FRETS_V2_EXTRA: auto (default: the extra official charts too, when they are cached), 1 or 0.
Also CHC_AC_FRET2_EPOCHS (40), _PATIENCE (8), _BATCH (64 phrases), _LR (3e-3), CHC_AC_DEVICE, CHC_AC_OUT.
Early stopping: exact-lane agreement on the official dev songs' separated stems, official notes and chords
given, decoded as the app decodes (so the dev figure of the chosen epoch is a little optimistic).
"""
from __future__ import annotations

import json
import os
import sys
import warnings
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import corpus as C  # noqa: E402
import gen_data as G  # noqa: E402
import official_extra as OX  # noqa: E402
from chcompanion.autochart import features as F, fretv2 as V2, pitched as P  # noqa: E402
from chcompanion.autochart.conventions import convention  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402

GUITAR_SEMI = slice(F.N_SEMI, 2 * F.N_SEMI)     # corpus.SEMI_ROLES = (bass, guitar)
LOSS = {"unary": 0.3, "contour": 0.3, "shape": 0.4}


def notes_of(song: dict) -> tuple:
    """(ticks at 192 per beat, times, chord flags) of the official Expert lead, as corpus.fret_examples."""
    chart = G.chart_of(song)
    notes = chart.parts.get(("guitar", "expert")) or []
    ticks = np.array([n.tick * V2.TPB // chart.resolution for n in notes], np.int64)
    times = G.times(chart, [n.tick for n in notes], G.delay_of(song))
    return ticks, times, np.array([len(n.lanes) > 1 for n in notes])


def example(base: np.ndarray, ticks, times, chord, semi, root, shape) -> list:
    """One (features, root, shape) per phrase of one song."""
    x = V2.features(base.astype(np.float32), ticks, times, chord, semi).astype(np.float16)
    return [(x[a:b], root[a:b].astype(np.int64), shape[a:b].astype(np.int64)) for a, b in V2.phrases(ticks)]


def song_examples(folder: Path, song: dict, separated: bool = True) -> list:
    """The phrases of one cached song, from its true and (``separated``) its separated-stem examples."""
    key = song["key"]
    found, ticks = [], None
    for kind, spectra in (("fret", "s"), ("sepfret", "seps")) if separated else (("fret", "s"),):
        npz, npy = folder / f"{key}.{kind}-guitar.npz", folder / f"{key}.{spectra}.npy"
        if not (npz.is_file() and npy.is_file()):
            continue
        if ticks is None:
            ticks, times, chord = notes_of(song)
        d = np.load(npz)
        if len(d["root"]) != len(ticks):           # the chart changed since it was cached
            continue
        semi = C.dequantise(np.load(npy)[:, GUITAR_SEMI])
        found += example(d["x"], ticks, times, chord, semi, d["root"], d["shape"])
    return found


def use_extra() -> bool:
    wanted = os.environ.get("CHC_AC_FRETS_V2_EXTRA") or "auto"
    if wanted == "auto":
        return OX.manifest_path().is_file() and any(OX.cache_dir().glob("*.fret*-guitar.npz"))
    return wanted == "1"


def training_data() -> tuple:
    """(phrases, {"official": songs, "extra": songs, "skipped": songs})."""
    extra = use_extra()
    os.environ["CHC_AC_OFFICIAL_EXTRA"] = "1" if extra else "0"
    sources = [("official", C.DIR, C.training_songs())]
    if extra:
        sources.append(("extra", OX.cache_dir(), OX.songs()))
    out, count = [], {"official": 0, "extra": 0, "skipped": 0}
    separated = bool(G.env("CHC_AC_FRET_SEP", 1, int))
    for name, folder, songs in sources:
        for i, song in enumerate(songs):
            try:
                found = song_examples(folder, song, separated) if (folder / f"{song['key']}.json").exists() else []
            except Exception as e:  # noqa: BLE001 - one broken chart among thousands
                print(song["key"], type(e).__name__, str(e)[:150], flush=True)
                found = []
            out += found
            count[name if found else "skipped"] += 1
            if (i + 1) % 200 == 0:
                print(f"  {name}: read {i + 1}/{len(songs)} songs", flush=True)
    if extra and not count["extra"]:
        raise SystemExit("extra official charts were asked for but none is cached")
    return out, count


def dev_data() -> list:
    """Per dev song: features from its separated guitar, official notes and chords, Harmonix conditioning."""
    songs = []
    for song in G.external_songs("dev"):
        d = G.sep_dir(song)
        if d is None:
            continue
        cache = G.CACHE / f"{song['key']}.fretv2dev-{V2.DIM}.npz"
        if not cache.exists():
            chart = G.chart_of(song)
            if len(chart.parts.get(("guitar", "expert")) or []) < 16:
                continue
            audio = decode_audio(G.sep_files(d)["guitar"]).mean(axis=0)
            # the app conditions lead guitar on Harmonix whatever the song's own style
            ex = C.fret_examples(chart, {**song, "style": "harmonix"}, "guitar", audio, np.random.default_rng(1))
            if not ex:
                continue
            ticks, times, chord = notes_of(song)
            x = V2.features(ex["x"].astype(np.float32), ticks, times, chord, V2.semi_of(audio))
            G.CACHE.mkdir(parents=True, exist_ok=True)
            np.savez(cache, x=x.astype(np.float16), ticks=ticks, root=ex["root"], shape=ex["shape"], chord=chord,
                     midi=(ex["x"][:, 0].astype(np.float32) + 4) * 12)
        songs.append(dict(np.load(cache)))
    return songs


def make_net(mean, std, hidden: int = 96):
    """The network. forward(x (batch, notes, DIM)) -> (batch, notes, previous states, FRETS + SHAPES)."""
    import torch
    from torch import nn

    states, frets = P.FRETS + 1, P.FRETS

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.register_buffer("mean", mean)
            self.register_buffer("std", std)
            index, mask = torch.zeros(states, frets, dtype=torch.long), torch.zeros(states, frets)
            for prev in range(5):
                for cur in range(5):
                    index[prev + 1, cur], mask[prev + 1, cur] = cur - prev + 4, 1
            self.register_buffer("move_index", index.reshape(-1))
            self.register_buffer("move_mask", mask)
            self.enter = nn.Sequential(nn.Linear(mean.shape[0], hidden), nn.ReLU(), nn.Dropout(0.3))
            self.gru = nn.GRU(hidden, hidden, 2, batch_first=True, bidirectional=True, dropout=0.3)
            self.mix = nn.Sequential(nn.Linear(3 * hidden, 128), nn.ReLU(), nn.Dropout(0.3))
            self.unary = nn.Linear(128, frets)          # where on the neck
            self.move = nn.Linear(128, 9)               # change of fret from the previous note, -4 .. 4
            self.contour = nn.Linear(128, 3)            # down, same, up (auxiliary loss)
            self.shape = nn.Linear(128, P.SHAPES)

        def heads(self, x, lengths=None):
            h = self.enter((x - self.mean) / self.std)
            if lengths is None:
                seq = self.gru(h)[0]
            else:
                packed = nn.utils.rnn.pack_padded_sequence(h, lengths, batch_first=True, enforce_sorted=False)
                seq = nn.utils.rnn.pad_packed_sequence(self.gru(packed)[0], batch_first=True,
                                                       total_length=h.shape[1])[0]
            m = self.mix(torch.cat([seq, h], dim=2))
            unary, move = self.unary(m), self.move(m)
            step = move.index_select(2, self.move_index).reshape(x.shape[0], -1, states, frets) * self.move_mask
            return unary.unsqueeze(2) + step, unary, self.contour(m), self.shape(m)

        def forward(self, x):
            pair, _unary, _contour, shape = self.heads(x)
            shape = shape.softmax(2).unsqueeze(2).expand(-1, -1, states, -1)
            return torch.cat([pair.softmax(3), shape], dim=3)

    return Net()


def labels(root: np.ndarray) -> tuple:
    """(previous fret + 1, contour class or -100) of the official frets of one phrase."""
    prev = np.concatenate([[-1], root[:-1]])
    contour = np.where((prev < 0) | (prev == 5) | (root == 5), -100, np.sign(root - prev) + 1)
    return prev + 1, contour.astype(np.int64)


def loss_of(net, phrases: list, device):
    import torch
    from torch import nn
    ce = nn.functional.cross_entropy
    lengths = [len(r) for _x, r, _s in phrases]
    size = max(lengths)
    x = np.zeros((len(phrases), size, phrases[0][0].shape[1]), np.float32)
    root = np.full((len(phrases), size), -100, np.int64)
    shape, contour = root.copy(), root.copy()
    prev = np.zeros((len(phrases), size), np.int64)
    for k, (fx, r, s) in enumerate(phrases):
        n = len(r)
        x[k, :n], root[k, :n] = fx, r
        shape[k, :n] = np.where(s >= 0, s, -100)
        prev[k, :n], contour[k, :n] = labels(r)
    pair, unary, turn, chords = net.heads(torch.from_numpy(x).to(device), torch.tensor(lengths))
    root, shape, contour, prev = (torch.from_numpy(a).to(device) for a in (root, shape, contour, prev))
    given = pair.gather(2, prev[:, :, None, None].expand(-1, -1, 1, P.FRETS)).squeeze(2)
    real = root >= 0
    loss = ce(given[real], root[real]) + LOSS["unary"] * ce(unary[real], root[real])
    if (contour >= 0).any():
        loss = loss + LOSS["contour"] * ce(turn[contour >= 0], contour[contour >= 0])
    if (shape >= 0).any():
        loss = loss + LOSS["shape"] * ce(chords[shape >= 0], shape[shape >= 0])
    return loss


def decode(prob: np.ndarray, midi: np.ndarray, chord: np.ndarray) -> list:
    """Lanes per note as pitched.notes_from_events decodes them in the hybrid style (guitar)."""
    c = convention("harmonix", "guitar")
    prob = prob.copy()
    prob[:, :, :5] *= np.array(c["fret_bias"], np.float32)
    frets = P.decode_frets(prob, bool(c["allow_open"]), P.motion_prior(midi, c["motion_weight"]))
    prevs = np.concatenate([[0], frets[:-1] + 1])
    shapes = prob[np.arange(len(frets)), prevs, P.FRETS:] * np.array(c["shape_bias"])
    return [P.chord_lanes(int(f), int(np.argmax(shapes[i]))) if chord[i] else (int(f),)
            for i, f in enumerate(frets)]


def dev_accuracy(net, songs: list, device) -> float:
    import torch
    right = total = 0
    with torch.no_grad():
        for s in songs:
            x = torch.from_numpy(s["x"].astype(np.float32)).to(device)
            prob = np.concatenate([net(x[a:b][None])[0].cpu().numpy() for a, b in V2.phrases(s["ticks"])])
            for i, lanes in enumerate(decode(prob, s["midi"], s["chord"])):
                r = int(s["root"][i])
                ref = P.chord_lanes(r, int(s["shape"][i])) if s["shape"][i] >= 0 else (r,)
                right += lanes == ref
            total += len(s["root"])
    return right / max(total, 1)


def export(net, path: Path) -> None:
    import torch
    net.eval().cpu()
    with warnings.catch_warnings():     # legacy exporter and GRU tracing notices; the batch is always 1
        warnings.simplefilter("ignore")
        torch.onnx.export(net, (torch.zeros(1, 8, net.mean.shape[0]),), str(path), input_names=["x"],
                          output_names=["prob"], dynamic_axes={"x": {1: "n"}, "prob": {1: "n"}},
                          opset_version=17, dynamo=False)


def normaliser(phrases: list) -> tuple:
    total = sum(len(p[0]) for p in phrases)
    mean = sum(p[0].astype(np.float64).sum(axis=0) for p in phrases) / total
    var = sum(((p[0].astype(np.float64) - mean) ** 2).sum(axis=0) for p in phrases) / total
    return mean.astype(np.float32), np.clip(np.sqrt(var), 0.3, None).astype(np.float32)


def fit(phrases: list, dev: list, device, epochs: int, patience: int, batch: int, lr: float, hidden: int = 96):
    """(best network, its dev exact-lane agreement, its epoch). Seeds fixed."""
    import torch
    torch.manual_seed(0)
    torch.cuda.manual_seed_all(0)
    rng = np.random.default_rng(0)
    mean, std = normaliser(phrases)
    net = make_net(torch.from_numpy(mean), torch.from_numpy(std), hidden).to(device)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=0.05)
    steps = (len(phrases) + batch - 1) // batch
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, lr, total_steps=epochs * steps, pct_start=0.15)
    lengths = np.array([len(p[1]) for p in phrases])
    best, state, at = -1.0, None, 0
    for epoch in range(epochs):
        net.train()
        # phrases of similar length together (little padding), the batches in random order
        order = np.lexsort((rng.random(len(phrases)), lengths // 16))
        batches = [order[a:a + batch] for a in range(0, len(order), batch)]
        total = 0.0
        for k in rng.permutation(len(batches)):
            loss = loss_of(net, [phrases[i] for i in batches[k]], device)
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            sched.step()
            total += float(loss.detach()) * len(batches[k])
        net.eval()
        acc = dev_accuracy(net, dev, device)
        print(f"  epoch {epoch + 1} loss {total / len(phrases):.3f} dev exact lane {acc:.4f}", flush=True)
        if acc > best + 1e-4:
            best, at = acc, epoch + 1
            state = {k: v.detach().clone() for k, v in net.state_dict().items()}
        elif epoch + 1 - at >= patience:
            break
    net.load_state_dict(state)
    return net, best, at


def train() -> None:
    import torch
    torch.set_num_threads(G.env("CHC_AC_THREADS", 4, int))
    device = torch.device(G.DEVICE)
    dev = dev_data()
    if not dev:
        raise SystemExit("no dev songs with separated stems: early stopping needs them")
    phrases, count = training_data()
    if not phrases:
        raise SystemExit("no cached guitar fret examples: run the corpus caching (train_generator) first")
    notes = sum(len(p[1]) for p in phrases)
    print(f"fret v2 guitar: songs {count}, {len(phrases)} phrases, {notes} notes, {V2.DIM} features; "
          f"dev {len(dev)} songs", flush=True)
    net, best, epoch = fit(phrases, dev, device, G.env("CHC_AC_FRET2_EPOCHS", 40, int),
                           G.env("CHC_AC_FRET2_PATIENCE", 8, int), G.env("CHC_AC_FRET2_BATCH", 64, int),
                           G.env("CHC_AC_FRET2_LR", 3e-3, float))
    params = sum(p.numel() for p in net.parameters())
    G.MODELS.mkdir(parents=True, exist_ok=True)
    path = G.MODELS / f"{V2.MODEL}.onnx"
    export(net, path)
    (G.MODELS / f"{V2.MODEL}.trained.json").write_text(json.dumps(
        {"songs": count, "notes": notes, "dev_exact_lane": round(best, 4), "epoch": epoch, "params": params}))
    print(f"wrote {path} ({path.stat().st_size / 1e6:.2f} MB, {params} parameters), best epoch {epoch}, "
          f"dev exact lane {best:.4f}", flush=True)


if __name__ == "__main__":
    train()
