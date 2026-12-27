"""Train the pitch-contour -> fret networks (models/fret_bass.onnx, fret_guitar.onnx) from official charts
paired with their stems, and write the convention table (models/conventions.json) counted from the
official library training charts.

    python train_frets.py                        # networks, from the corpus.py cache
    python train_frets.py --conventions-only     # counts over every official chart
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import community as CM  # noqa: E402
import corpus as C  # noqa: E402
import gen_data as G  # noqa: E402
import official_extra as OX  # noqa: E402
from chcompanion.autochart import pitched as P  # noqa: E402
from chcompanion.autochart.chartio import OPEN  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402

MODELS = G.MODELS


def read_examples(paths: list, shapes: bool = True) -> tuple:
    """(features + previous fret, fret, shape or -1) of the example files, one array each per file."""
    xs, ys, zs = [], [], []
    for path in paths:
        d = np.load(path)
        x, y = d["x"].astype(np.float32), d["root"].astype(np.int64)
        prev = np.concatenate([[-1], y[:-1]])
        xs.append(np.hstack([x, np.eye(P.FRETS + 1, dtype=np.float32)[prev + 1]]))
        ys.append(y)
        zs.append(d["shape"].astype(np.int64) if shapes else np.full(len(y), -1, np.int64))
    return xs, ys, zs


def corpus_examples(inst: str) -> tuple:
    """The official examples of every corpus song, and how many song files."""
    kinds = ["fret"] + (["sepfret"] if G.env("CHC_AC_FRET_SEP", 1, int) else [])     # sepfret: separated stems
    paths = [p for kind in kinds for p in C.DIR.glob(f"*.{kind}-{inst}.npz")]
    if OX.enabled():
        allowed = OX.cached_keys()
        more = [p for kind in kinds for p in OX.cache_dir().glob(f"*.{kind}-{inst}.npz")
                if p.name.rsplit(f".{kind}-", 1)[0] in allowed]
        if not more:
            raise SystemExit(f"CHC_AC_OFFICIAL_EXTRA=1 but no extra {inst} fret examples are cached")
        paths += more
    for path in paths:
        if path.name.startswith(CM.PREFIX):
            raise SystemExit(f"community example in the official corpus: {path}")
    xs, ys, zs = read_examples(sorted(paths))
    return np.concatenate(xs), np.concatenate(ys), np.concatenate(zs), len(xs)


def community_examples(inst: str) -> tuple:
    """(features, fret, song files) of the eligible community songs. Root frets only, never chord shapes."""
    allowed = {s["key"] for s in CM.eligible()}
    kinds = ["cfret"] + (["csepfret"] if G.env("CHC_AC_FRET_SEP", 1, int) else [])
    paths = [p for kind in kinds for p in CM.cache_dir().glob(f"*.{kind}-{inst}.npz")
             if p.name.rsplit(f".{kind}-", 1)[0] in allowed]
    if not paths:
        raise SystemExit(f"CHC_AC_COMMUNITY_FRETS=1 but no community {inst} examples are cached")
    xs, ys, _z = read_examples(sorted(paths), shapes=False)
    return np.concatenate(xs), np.concatenate(ys), len(xs)


def dev_examples(inst: str) -> tuple:
    """The same for the external dev songs: a check on unseen songs, never trained on."""
    xs, ys = [], []
    rng = np.random.default_rng(1)
    for song in G.external_songs("dev"):
        cache = G.CACHE / f"{song['key']}.fretcheck-{inst}.npz"
        if not cache.exists():
            files = G.stem_groups(song["stems"]).get(inst)
            ex = files and C.fret_examples(G.chart_of(song), song, inst, decode_audio(files).mean(axis=0), rng)
            if not ex:
                continue
            np.savez(cache, **ex)
        d = np.load(cache)
        x, y = d["x"].astype(np.float32), d["root"].astype(np.int64)
        prev = np.concatenate([[-1], y[:-1]])
        xs.append(np.hstack([x, np.eye(P.FRETS + 1, dtype=np.float32)[prev + 1]]))
        ys.append(y)
    return np.concatenate(xs), np.concatenate(ys)


def train(inst: str, epochs: int, width: int):
    import torch
    from torch import nn
    torch.manual_seed(0)
    torch.set_num_threads(G.env("CHC_AC_THREADS", 1, int))
    dev = torch.device(G.DEVICE)
    size = G.env("CHC_AC_FRET_BATCH", 256, int)
    xa, ya, za, count = corpus_examples(inst)
    hxa, hya = dev_examples(inst)
    x, y, z = torch.from_numpy(xa), torch.from_numpy(ya), torch.from_numpy(za)
    hx, hy = torch.from_numpy(hxa), torch.from_numpy(hya)
    d = x.shape[1]
    # community: the official batches, their order and the number of steps stay those of the official-only
    # run; each step adds one community batch whose loss counts ``share`` times as much
    cx = cy = None
    share, extra = CM.fret_weight(), 0
    if CM.frets_enabled():
        cxa, cya, files = community_examples(inst)
        cx, cy, extra = torch.from_numpy(cxa).to(dev), torch.from_numpy(cya).to(dev), len(cya)
        picks = torch.Generator().manual_seed(1)
        print(f"fret {inst}: plus {files} community files, {extra} notes, loss weight {share}", flush=True)
    mean, std = x.mean(0), x.std(0).clamp(min=0.3)
    mean[-P.FRETS - 1:], std[-P.FRETS - 1:] = 0, 1
    print(f"fret {inst}: {count} songs, {len(y)} notes, {d} features", flush=True)

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.register_buffer("mean", mean)
            self.register_buffer("std", std)
            drop = 0.5 if len(y) < 100_000 else 0.3
            self.body = nn.Sequential(nn.Linear(d, width), nn.ReLU(), nn.Dropout(drop),
                                      nn.Linear(width, width), nn.ReLU(), nn.Dropout(drop))
            self.fret = nn.Linear(width, P.FRETS)
            self.shape = nn.Linear(width, P.SHAPES)

        def logits(self, v):
            h = self.body((v - self.mean) / self.std)
            return self.fret(h), self.shape(h)

        def forward(self, x):
            a, b = self.logits(x)
            return torch.cat([a.softmax(1), b.softmax(1)], dim=1)

    net = Net().to(dev)
    x, y, z, hx, hy = (t.to(dev) for t in (x, y, z, hx, hy))
    opt = torch.optim.AdamW(net.parameters(), lr=2e-3, weight_decay=0.3 if len(y) < 100_000 else 0.05)
    steps = epochs * (len(y) // size + 1)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, 4e-3, total_steps=steps)
    for epoch in range(epochs):
        net.train()
        total = 0.0
        for b in torch.randperm(len(y)).to(dev).split(size):
            a, s = net.logits(x[b])
            loss = nn.functional.cross_entropy(a, y[b])
            has = z[b] >= 0
            if has.any():
                loss = loss + 0.4 * nn.functional.cross_entropy(s[has], z[b][has])
            if cx is not None:
                j = torch.randint(extra, (len(b),), generator=picks).to(dev)
                loss = loss + share * nn.functional.cross_entropy(net.logits(cx[j])[0], cy[j])
            opt.zero_grad()
            loss.backward()
            opt.step()
            if sched.last_epoch < steps - 1:
                sched.step()
            total += float(loss.detach()) * len(b)
        if (epoch + 1) % 5 == 0:
            line = f"  epoch {epoch + 1} loss {total / len(y):.3f}"
            net.eval()
            with torch.no_grad():
                a = net.logits(hx)[0]
            line += (f" dev loss {float(nn.functional.cross_entropy(a, hy)):.3f}"
                     f" acc {float((a.argmax(1) == hy).float().mean()):.3f}")
            print(line, flush=True)
    net.eval().cpu()
    torch.onnx.export(net, (x[:2].cpu(),), str(MODELS / f"fret_{inst}.onnx"), input_names=["x"], output_names=["prob"],
                      dynamic_axes={"x": {0: "n"}, "prob": {0: "n"}}, opset_version=17, dynamo=False)
    if G.OUT:                       # proof for the A/B that this folder's network was trained, and on what
        (MODELS / f"fret_{inst}.trained.json").write_text(json.dumps(
            {"official": len(y), "community": extra, "weight": share if extra else 0, "epochs": epochs}))


def conventions(songs: list) -> dict:
    """Star power spacing/length and sustain habits counted from official charts (one chart at a time)."""
    stats = defaultdict(lambda: {"every": [], "beats": [], "gaps": [], "mins": []})
    for s in songs:
        CM.refuse(s["folder"])
        try:
            chart = G.chart_of(s)
        except Exception:  # noqa: BLE001 - a broken chart among thousands
            continue
        res = chart.resolution
        for inst in ("guitar", "bass", "drums"):
            notes = chart.parts.get((inst, "expert"))
            if not notes:
                continue
            st = stats[(s["style"], inst)]
            stars = chart.star_power.get(inst, [])
            if len(stars) > 1:
                st["every"].append(len(notes) / len(stars))
                st["beats"] += [round(l / res, 2) for _t, l in stars]
            if inst == "drums":
                continue
            for a, b in zip(notes, notes[1:]):
                if a.length:
                    st["mins"].append(round(a.length / res, 3))
                    g = (b.tick - a.tick - a.length) / res
                    if 0 <= g < 0.5:
                        st["gaps"].append(round(g * 16))
    out = {}
    for (style, inst), st in stats.items():
        c = {}
        if st["every"]:
            c["sp_every"] = round(float(np.median(st["every"])), 1)
            c["sp_beats"] = float(round(np.median(st["beats"])))
        if len(st["gaps"]) > 30:
            c["sustain_gap"] = round(float(np.median(st["gaps"]))) / 16
            c["sustain_min"] = round(float(np.percentile(st["mins"], 3)), 3)
        out.setdefault(style, {})[inst] = c
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--conventions-only", action="store_true")
    ap.add_argument("--instruments", nargs="+", default=["bass", "guitar"])
    ap.add_argument("--epochs", type=int, default=G.env("CHC_AC_FRET_EPOCHS", 15, int))
    ap.add_argument("--width", type=int, default=G.env("CHC_AC_FRET_WIDTH", 128, int))
    ap.add_argument("--model", choices=("v1", "v2"), default="v1",
                    help="v2: the lead guitar sequence model (train_frets_v2.py, fret_guitar_v2.onnx)")
    args = ap.parse_args()
    MODELS.mkdir(parents=True, exist_ok=True)
    if args.model == "v2" and not args.conventions_only:
        import train_frets_v2
        train_frets_v2.train()
        return
    path = MODELS / "conventions.json"
    if args.conventions_only:
        songs = [s for s in G.library_songs() if s["split"] == "train"] + C.official_charts()
        counted = conventions(songs)
        table = json.loads(path.read_text()) if path.exists() else {}
        for style, by in counted.items():
            for inst, c in by.items():
                table.setdefault(style, {}).setdefault(inst, {}).update(c)
        path.write_text(json.dumps(table, indent=1))
        print(f"conventions counted from {len(songs)} official charts")
        print(json.dumps(table))
        return
    for inst in args.instruments:
        train(inst, args.epochs, args.width)


if __name__ == "__main__":
    main()
