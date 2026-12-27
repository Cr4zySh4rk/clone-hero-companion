"""Rhythm guitar: data study, fine-tuning the guitar network on PART RHYTHM, and evaluation.

The fine-tuned model did not beat writing the guitar transcription for both parts, so the app ships none
(GENERATOR_NOTES.md, "Rhythm guitar"). This script reproduces that result.

    python train_rhythm.py study                 # what the official rhythm parts look like
    python train_rhythm.py prepare               # feature cache of the songs with stems
    python train_rhythm.py train NAME [...]      # fine-tune; weights in <work>/NAME.pt and .onnx
    python train_rhythm.py train NAME-f0 --fold 0   # ... -f3, then
    python train_rhythm.py cv NAME|guitar        # thresholds and scores on train+val, out of fold
    python train_rhythm.py eval val --models guitar NAME [--mode true sep]
    python train_rhythm.py final CANDIDATES        # the test third, once

Data: <data>/external/rhythm (official charts with PART RHYTHM and stems), split by song with a fixed
seed into train / val (both used for fitting) and test (looked at once). CHC_AC_WORK sets <work>.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import corpus as C  # noqa: E402
import gen_data as G  # noqa: E402
from chcompanion.autochart import features as F  # noqa: E402
from chcompanion.autochart import density, net, pitched, service  # noqa: E402
from chcompanion.autochart.chartio import OPEN  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402

WORK = G.env("CHC_AC_WORK", G.CACHE.parent / "rhythm", Path)
SEED = 7


# ---------------------------------------------------------------- songs and charts

def parts_of(song: dict) -> tuple:
    chart = G.chart_of(song)
    part = service.read_rhythm((song["folder"] / "notes.mid").read_bytes(), song["ini"]).get("expert", [])
    return chart, chart.parts.get(("guitar", "expert"), []), part


def splits() -> dict:
    """train / val / test by song. Songs without PART RHYTHM and songs that are also in dev are left out."""
    taken = {C.clean(s["ini"].get("name")) for n in ("dev", "final") for s in G.external_songs(n)}
    songs = [s for s in G.external_songs("rhythm")
             if C.clean(s["ini"].get("name")) not in taken and all(parts_of(s)[1:])]
    random.Random(SEED).shuffle(songs)
    third = round(len(songs) / 3)
    val = max(1, round((len(songs) - third) / 5))
    return {"test": songs[:third], "val": songs[third:third + val], "train": songs[third + val:]}


FOLDS = 4


def pool() -> list:
    """The songs that may be used for fitting and choosing: train and val."""
    s = splits()
    return s["train"] + s["val"]


def summary(notes: list, seconds: float) -> dict:
    n = max(len(notes), 1)
    return {"nps": len(notes) / max(seconds, 1), "chord": sum(len(x.lanes) > 1 for x in notes) / n,
            "sustain": sum(x.length > 0 for x in notes) / n,
            "orange": sum(4 in x.lanes for x in notes) / n, "green": sum(0 in x.lanes for x in notes) / n}


def compare(lead: list, part: list) -> dict:
    a, b = {n.tick: n.lanes for n in lead}, {n.tick: n.lanes for n in part}
    both = set(a) & set(b)
    return {"same_onsets": 2 * len(both) / max(len(a) + len(b), 1),
            "same_lanes": sum(a[t] == b[t] for t in both) / max(len(both), 1),
            "identical": float(a == b)}


def chart_only() -> list:
    """Other official charts with a rhythm part (no stems here); test, dev and final songs left out."""
    banned = {C.clean(s["ini"].get("name")) for n in ("dev", "final") for s in G.external_songs(n)}
    banned |= {C.clean(s["ini"].get("name")) for s in splits()["test"]}
    manifest = json.loads((C.OFFICIAL / "manifest.json").read_text())
    out = []
    for e in manifest:
        folder = C.OFFICIAL / "charts" / e["md5"]
        if "rhythm" in e["levels"] and (folder / "notes.mid").exists() and C.clean(e["name"]) not in banned:
            out.append({"folder": folder, "style": e["style"], "ini": C.chartio.read_song_ini(folder)})
    import official_extra as OX
    out += [{"folder": folder, "style": row["style"], "ini": C.chartio.read_song_ini(folder)}
            for row, folder in OX.rows()                  # [] unless CHC_AC_OFFICIAL_EXTRA=1
            if "rhythm" in row["levels"] and (folder / "notes.mid").exists() and C.clean(row["name"]) not in banned]
    return out


def study():
    split = splits()
    groups = [("stems train+val", split["train"] + split["val"]), ("chart-only", chart_only())]
    for name, songs in groups:
        rows = {}
        for s in songs:
            chart, lead, part = parts_of(s)
            if not (lead and part):
                continue
            seconds = G.times(chart, [max(n.tick for n in lead)])[0]
            bass = chart.parts.get(("bass", "expert"), [])
            row = {f"lead_{k}": v for k, v in summary(lead, seconds).items()}
            row |= {f"rhythm_{k}": v for k, v in summary(part, seconds).items()}
            row |= compare(lead, part) | {"same_as_bass": compare(bass, part)["same_onsets"]}
            rows.setdefault(s["style"], []).append(row)
        for style, r in rows.items():
            print(f"== {name}, {style}: {len(r)} songs")
            print("  " + " ".join(f"{k}={np.mean([x[k] for x in r]):.3f}" for k in r[0]))


# ---------------------------------------------------------------- features

def pan_features(audio: np.ndarray, level: float | None = None, mel: np.ndarray | None = None) -> np.ndarray:
    """(frames, 2 * N_MELS): per band, how much of the sound is off-centre (-1 none .. 1 all of it) and
    which side it is on (left positive). Silent bands are zero."""
    a = np.asarray(audio, np.float32)
    if a.ndim != 2 or a.shape[0] != 2:
        a = np.stack([F.mono(a)] * 2)
    x = F.mono(a)
    level = level or F.loudness(x)
    mel = F.logmel(x, level) if mel is None else mel
    width = np.clip(F.logmel((a[0] - a[1]) / 2, level) - mel, -3, 1) / 2 + 0.5
    balance = np.clip(F.logmel(a[0], level) - F.logmel(a[1], level), -2, 2)
    # silence has no direction
    heard = np.clip((mel + 5.0) / 1.5, 0, 1)
    return np.hstack([width * heard, balance * heard]).astype(np.float32)



def stem_of(song: dict, mode: str) -> np.ndarray:
    files = G.sep_files(G.sep_dir(song))["guitar"] if mode == "sep" else G.stem_groups(song["stems"])["guitar"]
    return decode_audio(files)


def labels(chart, notes: list, delay: float, frames: int) -> tuple:
    """(targets, mask) (frames, 4): onset, chord, sustain, open, as in train_nets.py."""
    on = G.times(chart, [n.tick for n in notes], delay)
    off = G.times(chart, [n.tick + n.length for n in notes], delay)
    y, m = np.zeros((frames, 4), np.float32), np.zeros((frames, 4), np.float32)
    m[:, 0] = m[:, 2] = 1
    for note, t, e in zip(notes, on, off):
        i = int(round(t * F.FPS))
        if not 0 <= i < frames:
            continue
        y[i, 0] = 1
        for j in (i - 1, i + 1):
            if 0 <= j < frames:
                y[j, 0] = max(y[j, 0], 0.5)
        sel = slice(max(0, i - 1), i + 2)
        m[sel, 1] = m[sel, 3] = 1
        y[sel, 1] = len(note.lanes) > 1
        y[sel, 3] = OPEN in note.lanes
        if note.length:
            y[i:int(e * F.FPS) + 1, 2] = 1
    return y, m


def prepare():
    WORK.mkdir(parents=True, exist_ok=True)
    split = splits()
    for name, songs in split.items():
        print(name, len(songs), [s["ini"].get("name") for s in songs], flush=True)
    for song in [s for v in split.values() for s in v]:
        chart, lead, part = parts_of(song)
        for mode in ("true", "sep"):
            dest = WORK / f"{song['key']}.{mode}.npz"
            if dest.exists() or (mode == "sep" and G.sep_dir(song) is None):
                continue
            audio = stem_of(song, mode)
            x = F.mono(audio)
            level = F.loudness(x)
            mel = F.logmel(x, level)
            np.savez(dest, mel=mel.astype(np.float16), semi=F.semitones(x, level).astype(np.float16),
                     pan=pan_features(audio, level, mel).astype(np.float16))
        print(song["key"], flush=True)


# ---------------------------------------------------------------- model

def build_model(pan: bool = True):
    """The shipped guitar network in torch (weights read from its ONNX file; batch norms are already
    folded into the convolutions) plus a stereo branch that starts at zero."""
    import onnx
    import torch
    from onnx import numpy_helper
    from torch import nn

    graph = onnx.load(str(G.REPO_MODELS / "guitar.onnx")).graph
    named = {i.name: numpy_helper.to_array(i).copy() for i in graph.initializer}
    convs = [named[n] for node in graph.node if node.op_type == "Conv" for n in node.input[1:]]
    width = named["net.out.weight"].shape[1]

    class Branch(nn.Module):
        def __init__(self, bins):
            super().__init__()
            self.a = nn.Conv2d(2, 8, 3, padding=1)
            self.b = nn.Conv2d(8, 16, 3, padding=1)
            self.c = nn.Conv1d(16 * (bins // 4), width, 1)

        def front(self, x):
            pool = nn.functional.max_pool2d
            x = pool(torch.relu(self.a(x)), (2, 1))
            x = pool(torch.relu(self.b(x)), (2, 1))
            return self.c(x.flatten(1, 2))

        def forward(self, x):
            x = (x + 3.0) / 1.5
            d = torch.relu(x - torch.cat([x[:, :, :1], x[:, :, :-1]], dim=2))
            return self.front(torch.stack([x, d], dim=1))

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.mel, self.semi = Branch(F.N_MELS), Branch(F.N_SEMI)
            self.beat = nn.Conv1d(8, width, 1)
            self.blocks = nn.ModuleList([nn.Conv1d(width, width, 3, padding=d, dilation=d) for d in (1, 2, 4, 8, 16)])
            self.out = nn.Conv1d(width, 4, 1)
            self.pan = Branch(F.N_MELS) if pan else None
            if pan:
                nn.init.zeros_(self.pan.c.weight)
                nn.init.zeros_(self.pan.c.bias)
            self.drop = nn.Dropout(0.15)

        def forward(self, mel, semi, beat, pan=None):
            h = self.mel(mel) + self.semi(semi) + self.beat(beat)
            if self.pan is not None:
                p = pan.reshape(pan.shape[0], 2, F.N_MELS, pan.shape[2])
                h = h + self.pan.front(p)
            h = torch.relu(h)
            for conv in self.blocks:
                h = h + self.drop(torch.relu(conv(h)))
            return self.out(h)

    model = Net()
    layers = [model.mel.a, model.mel.b, model.mel.c, model.semi.a, model.semi.b, model.semi.c, model.beat,
              *model.blocks, model.out]
    assert len(convs) == 2 * len(layers)
    with torch.no_grad():
        for layer, w, b in zip(layers, convs[0::2], convs[1::2]):
            layer.weight.copy_(torch.from_numpy(w))
            layer.bias.copy_(torch.from_numpy(b))
    return model


def export(model, path: Path, pan: bool):
    import torch

    names = ["mel", "semi", "beat"] + (["pan"] if pan else [])
    sizes = {"mel": F.N_MELS, "semi": F.N_SEMI, "beat": 8, "pan": 2 * F.N_MELS}

    class Wrap(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.net = model

        def forward(self, *xs):
            return torch.sigmoid(self.net(*xs))

    torch.onnx.export(Wrap().eval(), tuple(torch.zeros(1, sizes[n], 256) for n in names), str(path),
                      input_names=names, output_names=["prob"],
                      dynamic_axes={n: {2: "t"} for n in names + ["prob"]}, opset_version=17, dynamo=False)


# ---------------------------------------------------------------- training

class Data:
    def __init__(self, songs: list, target: str):
        self.songs = []
        for song in songs:
            chart, lead, part = parts_of(song)
            notes = part if target == "rhythm" else lead
            versions = [dict(np.load(WORK / f"{song['key']}.{m}.npz")) for m in ("true", "sep")
                        if (WORK / f"{song['key']}.{m}.npz").exists()]
            frames = min(len(v["mel"]) for v in versions)
            y, m = labels(chart, notes, G.delay_of(song), frames)
            beats, down, _s = G.beat_grid(song, chart)
            bf = F.beat_features(beats, int(np.argmax(down)), frames)
            self.songs.append({"versions": versions, "y": y, "m": m, "beat": bf, "frames": frames})
        w = np.array([s["frames"] for s in self.songs], float)
        self.p = w / w.sum()

    def one(self, r, length: int, augment: bool) -> dict:
        s = self.songs[r.choice(len(self.songs), p=self.p)]
        v = s["versions"][r.integers(len(s["versions"]))]
        stretch = 2 ** r.uniform(-0.2, 0.2) if augment and r.random() < 0.7 else 1.0
        span = int(np.ceil(length * stretch)) + 1
        a = int(r.integers(0, max(1, s["frames"] - span)))
        at = a + np.arange(length) * stretch
        i = np.minimum(at.astype(int), s["frames"] - 2)
        f = np.clip(at - i, 0, 1)[:, None].astype(np.float32)

        def crop(x):
            return x[i].astype(np.float32) * (1 - f) + x[i + 1].astype(np.float32) * f

        mel, semi, pan = crop(v["mel"]), crop(v["semi"]), crop(v["pan"])
        if augment:
            bands = np.linspace(-1, 1, F.N_MELS)
            gain = r.uniform(-0.3, 0.3)
            eq = gain + r.uniform(-0.25, 0.25) * bands + r.uniform(-0.2, 0.2) * np.cos(np.pi * bands * r.uniform(0.5, 3))
            mel, semi = mel + eq.astype(np.float32), semi + np.float32(gain)
            shift = int(r.integers(-2, 3))
            if shift:
                mel, semi = np.roll(mel, shift, 1), np.roll(semi, shift, 1)
                edge = slice(0, shift) if shift > 0 else slice(shift, None)
                mel[:, edge], semi[:, edge] = -6, -6
                pan = np.hstack([np.roll(pan[:, :F.N_MELS], shift, 1), np.roll(pan[:, F.N_MELS:], shift, 1)])
            if r.random() < 0.5:                                  # the guitars swap sides
                pan[:, F.N_MELS:] *= -1
            if r.random() < 0.3:
                w, lo = int(r.integers(2, 10)), int(r.integers(0, F.N_MELS - 10))
                mel[:, lo:lo + w] = mel.mean()
        # targets: every marked source frame lands on its stretched position
        y0, m0 = s["y"][a:a + span], s["m"][a:a + span]
        y, m = np.zeros((length, 4), np.float32), np.zeros((length, 4), np.float32)
        dst = np.round(np.arange(len(y0)) / stretch).astype(int)
        inside = dst < length
        np.maximum.at(y, dst[inside], y0[inside])
        np.maximum.at(m, dst[inside], m0[inside])
        if stretch < 1:                                           # holes left in held spans
            near = np.clip(np.round(at).astype(int), 0, s["frames"] - 1)
            m[:, 2] = np.maximum(m[:, 2], s["m"][near, 2])
            m[:, 0] = 1
            y[:, 2] = s["y"][near, 2]
        bf = s["beat"][np.clip(np.round(at + (r.normal(0, 1.2) if augment else 0)).astype(int), 0, s["frames"] - 1)]
        return {"mel": mel.T, "semi": semi.T, "pan": pan.T, "beat": bf.T, "y": y.T, "m": m.T}

    def batch(self, r, size, length, augment=True) -> dict:
        import torch
        items = [self.one(r, length, augment) for _ in range(size)]
        return {k: torch.from_numpy(np.ascontiguousarray(np.stack([i[k] for i in items]))) for k in items[0]}


def train(args):
    import torch
    from torch import nn
    torch.manual_seed(SEED)
    torch.set_num_threads(G.env("CHC_AC_THREADS", 2, int))
    split = splits()
    fit = split["train"] + (split["val"] if args.all else [])
    if args.fold >= 0:                                            # cross-validation over train + val
        fit = [x for i, x in enumerate(pool()) if i % FOLDS != args.fold]
    data = Data(fit, args.target)
    check = Data(split["val"], args.target)
    vr = np.random.default_rng(1)
    vb = [check.batch(vr, 8, 800, False) for _ in range(6)]
    pan = not args.no_pan
    model = build_model(pan)
    fresh = [p for n, p in model.named_parameters() if n.startswith("pan.")]
    old = [p for n, p in model.named_parameters() if not n.startswith("pan.")]
    if args.head:                                                 # only the last layers move
        for p in old:
            p.requires_grad_(False)
        old = [*model.blocks[-2:].parameters(), *model.out.parameters()]
        for p in old:
            p.requires_grad_(True)
    groups = [{"params": old, "lr": args.lr}] + ([{"params": fresh, "lr": 2e-3}] if fresh else [])
    opt = torch.optim.AdamW(groups, weight_decay=0.01)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, [g["lr"] for g in opt.param_groups], total_steps=args.steps,
                                                pct_start=0.15)
    weight = torch.tensor([3.0, 1.0, 1.0, 1.0])[None, :, None]

    def loss_of(b):
        logits = model(b["mel"], b["semi"], b["beat"], b["pan"] if pan else None)
        l = nn.functional.binary_cross_entropy_with_logits(logits, b["y"], reduction="none", pos_weight=weight)
        return (l * b["m"]).sum() / b["m"].sum().clamp(min=1)

    def validate():
        model.eval()
        with torch.no_grad():
            return float(np.mean([float(loss_of(b)) for b in vb]))

    print(f"{args.name}: {len(data.songs)} songs, target {args.target}, start val {validate():.4f}", flush=True)
    r = np.random.default_rng(SEED)
    t0, run = time.time(), []
    for step in range(1, args.steps + 1):
        model.train()
        opt.zero_grad()
        loss = loss_of(data.batch(r, args.batch, args.length))
        loss.backward()
        opt.step()
        sched.step()
        run.append(float(loss.detach()))
        if step % 100 == 0 or step == args.steps:
            print(f"step {step} train {np.mean(run):.4f} val {validate():.4f} {time.time() - t0:.0f}s", flush=True)
            run = []
            torch.save(model.state_dict(), WORK / f"{args.name}.pt")
            export(model, WORK / f"{args.name}.onnx", pan)
            model.train()


# ---------------------------------------------------------------- evaluation

class Song:
    """What every candidate shares for one song: beat grid from the mix, stem and features."""

    def __init__(self, song: dict, mode: str):
        import eval_generate as E
        cache = WORK / f"{song['key']}.{mode}.grid.npz"
        if not cache.exists():
            d = E.SongData(song, mode, [])
            np.savez(cache, beats=d.grid.beats, downbeat=d.grid.downbeat, bpb=d.grid.beats_per_bar)
        z = np.load(cache)
        self.grid = E.B.BeatGrid(z["beats"], int(z["downbeat"]), int(z["bpb"]))
        self.song, self.style = song, song["style"]
        # what generate() does for stems it separated itself
        self.shaping = {"shape_beta": density.SEPARATED_BETA["guitar"]} if mode == "sep" else {}
        self.chart, lead, part = parts_of(song)
        self.ref = {"lead": lead, "rhythm": part}
        self.audio = F.mono(stem_of(song, mode)).astype(np.float16)    # all songs are held at once
        self.z = dict(np.load(WORK / f"{song['key']}.{mode}.npz"))
        self.bf = F.beat_features(self.grid.beats, self.grid.downbeat, len(self.z["mel"]))

    def prob(self, model: str) -> np.ndarray:
        """``model``: "guitar" (shipped) or a path to a rhythm ONNX file."""
        sess = net._session(str(net.model_path("guitar") if model == "guitar" else model))
        feed = {"mel": self.z["mel"], "semi": self.z["semi"], "beat": self.bf, "pan": self.z["pan"]}
        total = len(self.z["mel"])
        out = []
        for a in range(0, total, net.CHUNK):
            lo, hi = max(0, a - net.CONTEXT), min(total, a + net.CHUNK + net.CONTEXT)
            part = sess.run(["prob"], {i.name: np.ascontiguousarray(feed[i.name][lo:hi].T[None], np.float32)
                                       for i in sess.get_inputs()})[0][0].T
            out.append(part[a - lo:a - lo + min(net.CHUNK, total - a)])
        return np.concatenate(out)

    def notes(self, prob: np.ndarray, params: dict) -> list:
        ev = pitched.events(prob, self.grid, "guitar", self.style, {**self.shaping, **params})
        return pitched.notes_from_events("guitar", self.audio, ev, self.style)

    def score(self, gen: list, which: str) -> Counter:
        import eval_generate as E
        c = Counter()
        ref = self.ref[which]
        ref_t = G.times(self.chart, [n.tick for n in ref], G.delay_of(self.song))
        tempos, _first = self.grid.tempo_map()
        out = E.chartio.Chart(192, tempos)
        E.score_notes(c, "guitar", ref, ref_t, gen, G.times(out, [n.tick for n in gen]))
        return c


KEYS = ("onset_F", "nps_ratio", "lane_acc", "within1", "chord_rate", "chord_ref", "sus_rate", "sus_ref")


def metrics(c: Counter) -> dict:
    import eval_generate as E
    r = E.row("guitar", c)
    return {k: r[k] for k in KEYS}


def line(name: str, m: dict) -> str:
    return f"{name:34}" + " ".join(f"{k}={m[k]:.3f}" for k in KEYS)


def load(part: str, mode: str) -> list:
    return [Song(s, mode) for s in splits()[part] if mode == "true" or G.sep_dir(s) is not None]


def evaluate(args):
    for mode in args.mode:
        songs = load(args.split, mode)
        print(f"== {args.split} {mode}: {len(songs)} songs")
        for name in args.models:
            model = name if name == "guitar" else (name if name.endswith(".onnx") else WORK / f"{name}.onnx")
            over = json.loads(args.params) if args.params else {}
            total = {"lead": Counter(), "rhythm": Counter()}
            for s in songs:
                gen = s.notes(s.prob(str(model)), over.get(s.style, over) if over else {})
                for which in total:
                    total[which].update(s.score(gen, which))
            for which, c in total.items():
                print(line(f"{name} vs {which}", metrics(c)), flush=True)


def pooled(part: str) -> list:
    songs = pool() if part == "cv" else splits()[part]
    return [Song(s, mode) for i, s in enumerate(songs) for mode in ("true", "sep")]


def cv_probs(name: str, songs: list) -> list:
    """Out-of-fold probabilities: every song from the model (NAME-f<k>) that did not see it."""
    if name == "guitar":
        return [s.prob("guitar") for s in songs]
    order = [x["key"] for x in pool()]
    return [s.prob(str(WORK / f"{name}-f{order.index(s.song['key']) % FOLDS}.onnx")) for s in songs]


def tune(songs: list, probs: list, target: str = "rhythm") -> dict:
    """Onset, chord and sustain thresholds: onsets for F (small penalty on the note count), chords and
    sustains to the official rates."""
    import eval_generate as E

    def counts(params):
        c = Counter()
        for s, p in zip(songs, probs):
            ev = pitched.events(p, s.grid, "guitar", s.style, {**s.shaping, **params})
            notes = [E.chartio.Note(int(t), int(n), (0, 1) if ch else (0,))
                     for t, n, ch in zip(ev["ticks"], ev["length"], ev["chord"])]
            c.update(s.score(notes, target))
        return c

    def onset(v):
        r = metrics(counts({"onset_threshold": v}))
        return r["onset_F"] - 0.08 * abs(np.log(max(r["nps_ratio"], 1e-6)))

    params = {"onset_threshold": max((0.25, 0.32, 0.38, 0.45, 0.52, 0.6, 0.68), key=onset)}
    for key, grid, got, want in (("chord_threshold", (0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.55, 0.65), "chord_rate",
                                  "chord_ref"),
                                 ("sustain_threshold", (0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95), "sus_rate", "sus_ref")):
        def gap(v, key=key, got=got, want=want):
            r = metrics(counts(params | {key: v}))
            return abs(r[got] - r[want])
        params[key] = min(grid, key=gap)
    return params


def per_song(songs: list, probs: list, params: dict, target: str = "rhythm") -> list:
    """One Counter per entry, full decoding including frets."""
    return [s.score(s.notes(p, params), target) for s, p in zip(songs, probs)]


def report(name: str, songs: list, counts: list, which: str):
    keys = [s.song["key"] for s in songs]
    for mode, sel in (("true", 0), ("sep", 1)):
        total = sum((c for i, c in enumerate(counts) if i % 2 == sel), Counter())
        print(line(f"{name} {mode} vs {which}", metrics(total)), flush=True)
    assert len(keys) == len(counts)


def cv(args):
    songs = pooled("cv")
    out = WORK / f"cv-{args.model}{'-plain' if args.params == '{}' else ''}.json"
    probs = cv_probs(args.model, songs)
    params = json.loads(args.params) if args.params else None
    if params is None:
        params = tune(songs, probs)
    print(args.model, "params", json.dumps(params), flush=True)
    result = {"params": params}
    for which in ("rhythm", "lead"):
        counts = per_song(songs, probs, params if which == "rhythm" or args.params else {}, which)
        report(args.model, songs, counts, which)
        result[which] = [{k: int(v) for k, v in c.items()} for c in counts]
    out.write_text(json.dumps(result))


def final(args):
    """The test third: the single transcription for both parts, the same with rhythm thresholds, the old
    heuristic split and the fine-tuned models. Rows are written to <work>/test.json."""
    from chcompanion.autochart import guitarsplit
    chosen = json.loads(args.candidates)
    songs = load("test", "true") + load("test", "sep")
    n = {m: sum(1 for s in songs if bool(s.shaping) == (m == "sep")) for m in ("true", "sep")}
    print("test songs", n, flush=True)
    rows = {}

    def add(name, s, gen_lead, gen_rhythm):
        mode = "sep" if s.shaping else "true"
        for which, gen in (("lead", gen_lead), ("rhythm", gen_rhythm)):
            rows.setdefault((name, mode, which), []).append(s.score(gen, which))

    for s in songs:
        plain = s.notes(s.prob("guitar"), {})
        add("a: transcription for both", s, plain, plain)
        both = guitarsplit.parts(stem_of(s.song, "sep" if s.shaping else "true"), s.grid, s.style)
        add("b: heuristic split", s, both["lead"], both["rhythm"])
        for name, c in chosen.items():
            model = "guitar" if c["model"] == "guitar" else str(WORK / f"{c['model']}.onnx")
            add(name, s, plain, s.notes(s.prob(model), c["params"]))
        print(s.song["key"], "sep" if s.shaping else "true", flush=True)
    for (name, mode, which), counts in sorted(rows.items(), key=lambda kv: (kv[0][2], kv[0][1], kv[0][0])):
        print(line(f"{which} {mode} {name}", metrics(sum(counts, Counter()))))
    # paired bootstrap over songs: rhythm onset F against (a)
    r = np.random.default_rng(SEED)
    for (name, mode, which), counts in rows.items():
        if which != "rhythm" or name.startswith("a:"):
            continue
        base = rows[("a: transcription for both", mode, which)]
        diff = []
        for _ in range(4000):
            pick = r.integers(0, len(counts), len(counts))
            diff.append(metrics(sum((counts[i] for i in pick), Counter()))["onset_F"]
                        - metrics(sum((base[i] for i in pick), Counter()))["onset_F"])
        better = sum(metrics(a)["onset_F"] > metrics(b)["onset_F"] for a, b in zip(counts, base))
        print(f"{mode} {name}: rhythm onset F - (a), 95% interval {np.percentile(diff, 2.5):+.4f} .. "
              f"{np.percentile(diff, 97.5):+.4f}, better on {better}/{len(counts)} songs")
    (WORK / "test.json").write_text(json.dumps({"|".join(k): [{a: int(b) for a, b in c.items()} for c in v]
                                                for k, v in rows.items()}))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("study")
    sub.add_parser("prepare")
    t = sub.add_parser("train")
    t.add_argument("name")
    t.add_argument("--steps", type=int, default=600)
    t.add_argument("--lr", type=float, default=3e-4)
    t.add_argument("--batch", type=int, default=8)
    t.add_argument("--length", type=int, default=600)
    t.add_argument("--target", default="rhythm", choices=("rhythm", "lead"))
    t.add_argument("--no-pan", action="store_true")
    t.add_argument("--head", action="store_true", help="freeze all but the last layers")
    t.add_argument("--fold", type=int, default=-1, help="leave this cross-validation fold out")
    t.add_argument("--all", action="store_true", help="fit on train and val")
    e = sub.add_parser("eval")
    e.add_argument("split", choices=("train", "val"))
    e.add_argument("--models", nargs="+", default=["guitar"])
    e.add_argument("--mode", nargs="+", default=["true", "sep"])
    e.add_argument("--params", help="JSON decoding overrides")
    u = sub.add_parser("cv", help="tune and score on train+val with the out-of-fold models")
    u.add_argument("model", help="guitar, or the prefix of NAME-f0..f3")
    u.add_argument("--params", help="JSON decoding parameters instead of tuning them")
    f = sub.add_parser("final", help="the test third, once")
    f.add_argument("candidates", help='JSON {label: {"model": NAME|guitar, "params": {...}}}')
    args = ap.parse_args()
    if args.cmd == "train":
        train(args)
    elif args.cmd == "final":
        final(args)
    elif args.cmd == "cv":
        cv(args)
    elif args.cmd == "eval":
        evaluate(args)
    else:
        {"study": study, "prepare": prepare}[args.cmd]()


if __name__ == "__main__":
    main()
