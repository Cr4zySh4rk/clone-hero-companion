"""Train the frame-level networks of the chart generator and export them to ONNX.

    python train_nets.py beat|drums|bass|guitar [--steps N] [--width W] [--init weights.pt]

Needs torch (training only; the app runs the ONNX files with onnxruntime). Trains on the compact corpus
of corpus.py (official library train split + official charts with stems; it may still be growing);
dev songs are only used for the validation loss (features from gen_data.py).
"""
from __future__ import annotations

import argparse
import copy
import json
import queue
import sys
import threading
import time
from pathlib import Path

import numpy as np
import torch
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parent))
import community as CM  # noqa: E402
import corpus as C  # noqa: E402
import gen_data as G  # noqa: E402
import official_extra as OX  # noqa: E402
from chcompanion.autochart import features as F  # noqa: E402
from chcompanion.autochart.chartio import OPEN  # noqa: E402

MODELS = G.MODELS
# drum classes: (lane, cymbal)
DRUM_CLASSES = ((0, False), (1, False), (2, False), (2, True), (3, False), (3, True), (4, False), (4, True))


# ---------------------------------------------------------------- data

def stamp(y: np.ndarray, col: int, t: float, soft: float = 0.5):
    i = int(round(t * F.FPS))
    if 0 <= i < len(y):
        y[i, col] = 1
        for j in (i - 1, i + 1):
            if 0 <= j < len(y):
                y[j, col] = max(y[j, col], soft)


def labels(task: str, song: dict, chart, frames: int):
    """(targets (frames, K), mask (frames, K), extras) or None when the song has no usable part."""
    delay = G.delay_of(song)
    if task == "beat":
        beats, down, scored = G.beat_grid(song, chart)
        y, m = np.zeros((frames, 2), np.float32), np.zeros((frames, 2), np.float32)
        for t, d, s in zip(beats, down, scored):
            if s:
                stamp(y, 0, t)
                if d:
                    stamp(y, 1, t)
        inside = beats[scored]
        if not len(inside):
            return None
        m[max(0, int(inside[0] * F.FPS) - 5):int(inside[-1] * F.FPS) + 5] = 1
        return y, m, {}
    notes = chart.parts.get((task, "expert"))
    if not notes:
        return None
    on = G.times(chart, [n.tick for n in notes], delay)
    if task == "drums":
        y = np.zeros((frames, 8), np.float32)
        for n, t in zip(notes, on):
            for c, (lane, cym) in enumerate(DRUM_CLASSES):
                if lane in n.lanes and (lane < 2 or (f"cym{lane}" in n.flags) == cym):
                    stamp(y, c, t)
        pro = any(f.startswith("cym") for n in notes for f in n.flags)
        return y, np.ones_like(y), {"pro": pro}
    off = G.times(chart, [n.tick + n.length for n in notes], delay)
    y, m = np.zeros((frames, 4), np.float32), np.zeros((frames, 4), np.float32)
    m[:, 0] = 1
    m[:, 2] = 1
    for n, t, e in zip(notes, on, off):
        stamp(y, 0, t)
        i = int(round(t * F.FPS))
        if 0 <= i < frames:
            m[max(0, i - 1):i + 2, 1] = 1
            m[max(0, i - 1):i + 2, 3] = 1
            y[max(0, i - 1):i + 2, 1] = len(n.lanes) > 1
            y[max(0, i - 1):i + 2, 3] = OPEN in n.lanes
            if n.length:
                y[i:int(e * F.FPS) + 1, 2] = 1
    return y, m, {}


ROLE = {"beat": "mix", "drums": "drums", "bass": "bass", "guitar": "guitar"}


def pack(a: np.ndarray) -> np.ndarray:
    return np.round(a * 2).astype(np.uint8)          # targets and masks only hold 0, 0.5 and 1


class Song:
    """One training song of the compact corpus (corpus.py): its stems, targets and beat grid."""

    def __init__(self, task: str, key: str, folder: Path | None = None, weight: float = 1.0):
        folder = folder or C.DIR
        meta = json.loads((folder / f"{key}.json").read_text())
        lab = np.load(folder / f"{key}.lab.npz")
        self.key, self.frames, self.levels = key, meta["frames"], meta["levels"]
        self.community, self.weight = key.startswith(CM.PREFIX), weight
        self.is_separated = bool(meta.get("separated_only"))        # its "stems" are separator output
        self.x = np.load(folder / f"{key}.x.npy", mmap_mode="r")
        self.s = np.load(folder / f"{key}.s.npy", mmap_mode="r") if task in ("bass", "guitar") else None
        self.beats = lab["beats"].astype(float)
        self.down = int(np.argmax(lab["down"])) if lab["down"].any() else 0
        y, m, self.pro = corpus_labels(task, lab, self.frames)
        if self.community and task in ("bass", "guitar"):
            m[:, 1:] = 0                        # onsets only: no chord, sustain or open targets
        self.y, self.m = pack(y), pack(m)
        self.seps = sep_versions(task, key, folder)

    def mel(self, role: str, a: int, b: int) -> np.ndarray:
        i = C.ROLES.index(role) * F.N_MELS
        if role == "backing":
            return np.repeat(C.dequantise(self.x[a:b, i:]), 2, axis=1)
        return C.dequantise(self.x[a:b, i:i + F.N_MELS])

    def semi(self, role: str, a: int, b: int) -> np.ndarray:
        i = C.SEMI_ROLES.index(role) * F.N_SEMI
        return half_rate(self.s, i, a, b)


def half_rate(s: np.ndarray, i: int, a: int, b: int) -> np.ndarray:
    """Frames a..b of the semitone columns from column i of a 50 fps array."""
    half = C.dequantise(s[a // 2:(b + 2) // 2, i:i + F.N_SEMI])
    return np.repeat(half, 2, axis=0)[a % 2:a % 2 + b - a]


def sep_versions(task: str, key: str, folder: Path | None = None) -> list:
    """Separated-stem variants of a training song, each {"mel": (a, b) -> frames, "semi": ...}."""
    folder = folder or C.DIR
    out = []
    pitched_task = task in ("bass", "guitar")
    path = G.CACHE / f"{key}.sep.npz"                  # full-precision cache of gen_data.py
    if path.exists():
        z = np.load(path)
        role = ROLE[task]
        mel = z[f"{role}.mel"]
        v = {"mel": lambda a, b, x=mel: x[a:b].astype(np.float32)}
        if pitched_task:
            semi = z[f"{role}.semi"]
            v["semi"] = lambda a, b, x=semi: x[a:b].astype(np.float32)
        out.append(v)
    if task != "beat" and (folder / f"{key}.seplv.npz").exists():   # compact one of corpus.py --sep
        x = np.load(folder / f"{key}.sepx.npy", mmap_mode="r")
        i = C.ROLES.index(task) * F.N_MELS
        v = {"mel": lambda a, b: C.dequantise(x[a:b, i:i + F.N_MELS])}
        if pitched_task:
            s = np.load(folder / f"{key}.seps.npy", mmap_mode="r")
            j = C.SEMI_ROLES.index(task) * F.N_SEMI
            v["semi"] = lambda a, b: half_rate(s, j, a, b)
        out.append(v)
    return out


def corpus_labels(task: str, lab, frames: int):
    if task == "beat":
        y, m = np.zeros((frames, 2), np.float32), np.zeros((frames, 2), np.float32)
        for t, d, sc in zip(lab["beats"], lab["down"], lab["scored"]):
            if sc:
                stamp(y, 0, t)
                if d:
                    stamp(y, 1, t)
        inside = lab["beats"][lab["scored"]]
        m[max(0, int(inside[0] * F.FPS) - 5):int(inside[-1] * F.FPS) + 5] = 1
        return y, m, True
    on, off = lab[f"{task}.on"], lab[f"{task}.off"]
    lanes, cym = lab[f"{task}.lanes"], lab[f"{task}.cym"]
    if task == "drums":
        y = np.zeros((frames, 8), np.float32)
        for t, l, c_ in zip(on, lanes, cym):
            for c, (lane, is_cym) in enumerate(DRUM_CLASSES):
                if l >> lane & 1 and (lane < 2 or bool(c_ >> lane & 1) == is_cym):
                    stamp(y, c, t)
        return y, np.ones_like(y), bool(cym.any())
    y, m = np.zeros((frames, 4), np.float32), np.zeros((frames, 4), np.float32)
    m[:, 0] = 1
    m[:, 2] = 1
    for t, e, l in zip(on, off, lanes):
        stamp(y, 0, t)
        i = int(round(float(t) * F.FPS))
        if 0 <= i < frames:
            sel = slice(max(0, i - 1), i + 2)
            m[sel, 1] = m[sel, 3] = 1
            y[sel, 1] = bin(int(l)).count("1") > 1
            y[sel, 3] = l >> OPEN & 1
            if e > t + 0.01:
                y[i:int(e * F.FPS) + 1, 2] = 1
    return y, m, True


_community_keys = None


def community_keys() -> set:
    """The community songs that may be trained on now (read once per run)."""
    global _community_keys
    if _community_keys is None:
        _community_keys = {s["key"] for s in CM.eligible()}
    return _community_keys


_extra_keys = None


def extra_keys() -> set:
    """The cached extra official charts (read once per run)."""
    global _extra_keys
    if _extra_keys is None:
        _extra_keys = OX.cached_keys()
    return _extra_keys


def corpus_songs(task: str, have: dict) -> list:
    """Songs cached so far that can teach this task (``have``: already loaded ones, by key). Official ones,
    plus the eligible community ones when CHC_AC_COMMUNITY=1."""
    sources = [(path, C.DIR, 1.0) for path in sorted(C.DIR.glob("*.json"))
               if not path.stem.startswith(CM.PREFIX)]
    if CM.enabled():
        allowed, folder, w = community_keys(), CM.cache_dir(), CM.weight()
        sources += [(path, folder, w) for path in sorted(folder.glob("*.json")) if path.stem in allowed]
    if OX.enabled():
        allowed, folder = extra_keys(), OX.cache_dir()
        if not allowed:
            raise SystemExit("CHC_AC_OFFICIAL_EXTRA=1 but no extra chart is cached (winkit/extra_cache.py)")
        sources += [(path, folder, 1.0) for path in sorted(folder.glob("*.json")) if path.stem in allowed]
    for path, folder, weight in sources:
        key = path.stem
        if key in have:
            continue
        meta = json.loads(path.read_text())
        parts = meta["parts"]
        if task != "beat" and (task not in parts or task not in meta["levels"]):
            continue
        try:
            have[key] = Song(task, key, folder, weight)
        except (OSError, ValueError, KeyError, IndexError) as e:
            print(key, e, flush=True)
            have[key] = None
    return [s for s in have.values() if s is not None]


def song_probabilities(songs: list) -> np.ndarray:
    """How often each song is sampled: by length (capped) times its weight."""
    w = np.array([min(s.frames, 36000) * s.weight for s in songs], float)
    return w / w.sum()


def add(a: np.ndarray, b: np.ndarray, rel: float) -> np.ndarray:
    """Power-domain sum of two log10 spectrograms, b scaled by ``rel`` (power)."""
    return np.log10(10.0 ** a + rel * 10.0 ** b)


def degrade(r, mel: np.ndarray) -> np.ndarray:
    """What source separation does to a true stem: quiet detail goes missing and levels wobble."""
    if r.random() < 0.5:                             # gate: quiet bins pushed down
        thr = r.uniform(-4.5, -2.8)
        mel = mel - np.float32(r.uniform(0.3, 1.5)) * np.clip((thr - mel) * 2, 0, 1)
    if r.random() < 0.5:                             # smooth random gain over time and frequency
        n, bands = mel.shape
        coarse = r.normal(0, r.uniform(0.05, 0.25), (n // 20 + 2, 9)).astype(np.float32)
        t = np.linspace(0, len(coarse) - 1.001, n)
        f = np.linspace(0, 7.999, bands)
        ti, fi = t.astype(int), f.astype(int)
        tw, fw = (t - ti)[:, None].astype(np.float32), (f - fi).astype(np.float32)
        rows = coarse[ti] * (1 - tw) + coarse[ti + 1] * tw
        mel = mel + rows[:, fi] * (1 - fw) + rows[:, fi + 1] * fw
    return mel


class Sampler:
    def __init__(self, task: str, songs: list, length: int, seed: int = 0, augment: bool = True,
                 separated: float = 0.0):
        """``separated``: how strongly to imitate Demucs output (full backing kept with the guitar,
        more of the quiet detail lost)."""
        self.task, self.length, self.augment, self.separated = task, length, augment, separated
        self.rng = np.random.default_rng(seed)
        self.set_songs(songs)

    def set_songs(self, songs: list):
        self.songs = songs
        self.p = song_probabilities(songs)

    def one(self):
        r, task, n = self.rng, self.task, self.length
        s = self.songs[r.choice(len(self.songs), p=self.p)]
        stretch = 2 ** r.uniform(-0.22, 0.22) if r.random() < 0.7 else 1.0
        m_src = int(np.ceil(n * stretch)) + 1
        a = int(r.integers(0, max(1, s.frames - m_src)))
        at = np.arange(n) * stretch

        def crop(c):
            if len(c) < m_src:
                c = np.pad(c, ((0, m_src - len(c)), (0, 0)), constant_values=-6)
            i = at.astype(int)
            f = (at - i)[:, None].astype(np.float32)
            return c[i] * (1 - f) + c[i + 1] * f

        semi, b = None, a + m_src
        use_sep = bool(s.seps) and r.random() < G.env("CHC_AC_SEP_PROB", 0.6, float)
        if use_sep:
            v = s.seps[-1]
            mel = crop(v["mel"](a, b))
            if "semi" in v:
                semi = crop(v["semi"](a, b))
        elif task == "beat":                         # remix the song from its stems
            total = np.sqrt(sum(x * x for x in s.levels.values()))
            mel, drop = None, r.random() < 0.5
            for role, level in s.levels.items():
                keep = {"drums": 0.85, "bass": 0.85, "guitar": 0.8, "backing": 0.8}[role]
                if not drop or r.random() < keep:
                    c = crop(s.mel(role, a, b)[:s.frames - a]) + np.float32(
                        2 * np.log10(level / total) + (r.uniform(-0.5, 0.5) if drop else 0.0))
                    mel = c if mel is None else add(mel, c, 1.0)
            if mel is None:
                mel = crop(s.mel(next(iter(s.levels)), a, b))
        else:
            level = s.levels[task]
            mel = crop(s.mel(task, a, b))
            if task != "drums":
                semi = crop(s.semi(task, a, b))
            for role, other in s.levels.items():
                if role == task:
                    continue
                if task == "guitar" and role == "backing":
                    # Demucs' "other" keeps keys/backing with the guitar
                    g = 10 ** r.uniform(-1.0, 0.0) if r.random() < 0.7 else 0.0
                    if r.random() < self.separated:
                        g = 10 ** r.uniform(-0.2, 0.0)
                else:
                    g = 10 ** r.uniform(-3.0, -1.3) if r.random() < 0.5 else 0.0
                if g:
                    rel = (other / level) ** 2 * g
                    mel = add(mel, crop(s.mel(role, a, b)), rel)
                    if semi is not None and role in C.SEMI_ROLES:
                        semi = add(semi, crop(s.semi(role, a, b)), rel)
        if self.augment and not use_sep and not s.is_separated:
            mel = degrade(r, mel)
            if r.random() < self.separated * 0.6:
                mel = degrade(r, mel)
        gain = r.uniform(-0.3, 0.3) if self.augment else 0.0
        x = np.linspace(-1, 1, F.N_MELS)
        shift = 0
        if self.augment:
            eq = gain + r.uniform(-0.25, 0.25) * x + r.uniform(-0.2, 0.2) * np.cos(np.pi * x * r.uniform(0.5, 3))
            mel = mel + eq.astype(np.float32)
            shift = int(r.integers(-2, 3))
        if shift:                                    # small transposition
            mel = np.roll(mel, shift, axis=1)
            mel[:, :shift if shift > 0 else 0] = -6
        if self.augment and r.random() < 0.4:        # a band goes missing
            w, lo = int(r.integers(2, 10)), int(r.integers(0, F.N_MELS - 10))
            mel[:, lo:lo + w] = mel.mean()
        out = {"mel": np.asarray(mel, np.float32).T}
        if semi is not None:
            semi = semi + np.float32(gain)
            if shift:
                semi = np.roll(semi, shift, axis=1)
                semi[:, :shift if shift > 0 else 0] = -6
                if shift < 0:
                    semi[:, shift:] = -6
            out["semi"] = semi.astype(np.float32).T
        # targets: every marked source frame lands on its stretched position
        y0 = s.y[a:a + m_src].astype(np.float32) / 2
        m0 = s.m[a:a + m_src].astype(np.float32) / 2
        y, m = np.zeros((n, y0.shape[1]), np.float32), np.zeros((n, y0.shape[1]), np.float32)
        dst = np.round(np.arange(len(y0)) / stretch).astype(int)
        inside = dst < n
        np.maximum.at(y, dst[inside], y0[inside])
        np.maximum.at(m, dst[inside], m0[inside])
        if stretch < 1:                               # fill the holes stretching leaves in held spans
            near = np.minimum(np.round(at).astype(int), len(y0) - 1)
            m = np.maximum(m, m0[near])
            if task in ("bass", "guitar"):
                y[:, 2] = y0[near, 2]
        if task != "beat":
            jitter = r.normal(0, 0.012)
            bf = F.beat_features(s.beats + jitter, -1 if r.random() < 0.2 else s.down, a + m_src)
            i = np.minimum(np.round(a + at).astype(int), len(bf) - 1)
            out["beat"] = bf[i].T
        out["y"], out["m"] = y.T, m.T
        out["pro"] = np.float32(s.pro)
        return out

    def batch(self, size: int) -> dict:
        items = [self.one() for _ in range(size)]
        return {k: torch.from_numpy(np.ascontiguousarray(np.stack([i[k] for i in items]))) for k in items[0]}


def validation(task: str, length: int, size: int, batches: int = 6) -> list:
    """Fixed batches from the external dev songs (never trained on), true stems, no augmentation."""
    songs = []
    for song in G.external_songs("dev")[::3]:
        path = G.CACHE / f"{song['key']}.npz"
        if not path.exists():
            continue
        z, chart = np.load(path), G.chart_of(song)
        role = ROLE[task]
        if f"{role}.mel" not in z.files:
            continue
        lab = labels(task, song, chart, len(z[f"{role}.mel"]))
        if lab is None:
            continue
        y, m, extra = lab
        beats, down, _s = G.beat_grid(song, chart)
        semi = z[f"{role}.semi"] if task in ("bass", "guitar") else None
        songs.append((z[f"{role}.mel"], semi, F.beat_features(beats, int(np.argmax(down)), len(y)), y, m,
                      extra.get("pro", True)))
    rng = np.random.default_rng(1)
    out = []
    for _ in range(batches if songs else 0):
        items = []
        for _k in range(size):
            mel, semi, bf, y, m, pro = songs[rng.integers(len(songs))]
            a = int(rng.integers(0, max(1, len(y) - length)))
            it = {"mel": mel[a:a + length].astype(np.float32).T, "y": y[a:a + length].T,
                  "m": m[a:a + length].T, "pro": np.float32(pro)}
            if semi is not None:
                it["semi"] = semi[a:a + length].astype(np.float32).T
            if task != "beat":
                it["beat"] = bf[a:a + length].T
            items.append(it)
        out.append({k: torch.from_numpy(np.ascontiguousarray(np.stack([i[k] for i in items]))) for k in items[0]})
    return out


# ---------------------------------------------------------------- model

class Branch(nn.Module):
    """Small 2-D front end over (time, frequency) of a spectrogram and its rise."""

    def __init__(self, bins: int, width: int, c1: int = 8, c2: int = 16):
        super().__init__()
        self.a = nn.Sequential(nn.Conv2d(2, c1, 3, padding=1), nn.BatchNorm2d(c1), nn.ReLU(), nn.MaxPool2d((2, 1)))
        self.b = nn.Sequential(nn.Conv2d(c1, c2, 3, padding=1), nn.BatchNorm2d(c2), nn.ReLU(), nn.MaxPool2d((2, 1)))
        self.c = nn.Conv1d(c2 * (bins // 4), width, 1)

    def forward(self, x):                                      # (batch, bins, time), log10 power
        x = (x + 3.0) / 1.5
        d = torch.relu(x - torch.cat([x[:, :, :1], x[:, :, :-1]], dim=2))
        h = self.b(self.a(torch.stack([x, d], dim=1)))
        return self.c(h.flatten(1, 2))


class Block(nn.Module):
    def __init__(self, width: int, dilation: int, drop: float):
        super().__init__()
        self.conv = nn.Conv1d(width, width, 3, padding=dilation, dilation=dilation)
        self.norm = nn.BatchNorm1d(width)
        self.drop = nn.Dropout(drop)

    def forward(self, x):
        return x + self.drop(torch.relu(self.norm(self.conv(x))))


class Net(nn.Module):
    def __init__(self, task: str, width: int = 64, drop: float = 0.15):
        super().__init__()
        self.task = task
        self.mel = Branch(F.N_MELS, width)
        self.semi = Branch(F.N_SEMI, width) if task in ("bass", "guitar") else None
        self.beat = nn.Conv1d(8, width, 1) if task != "beat" else None
        dilations = (1, 2, 4, 8, 16, 32, 64) if task == "beat" else (1, 2, 4, 8, 16)
        self.blocks = nn.Sequential(*[Block(width, d, drop) for d in dilations])
        self.out = nn.Conv1d(width, {"beat": 2, "drums": 8, "bass": 4, "guitar": 4}[task], 1)
        self.out.bias.data.fill_(-3.0)

    def forward(self, mel, semi=None, beat=None):
        h = self.mel(mel)
        if self.semi is not None:
            h = h + self.semi(semi)
        if self.beat is not None:
            h = h + self.beat(beat)
        return self.out(self.blocks(torch.relu(h)))


def loss_fn(task: str, logits, b):
    y, m = b["y"], b["m"]
    pw = torch.ones(y.shape[1], device=y.device)
    if task == "beat":
        pw[:] = 4.0
    elif task == "drums":
        pw[:] = 3.0
    else:
        pw[0] = 3.0
        pw[2] = 1.0
    l = nn.functional.binary_cross_entropy_with_logits(logits, y, reduction="none", pos_weight=pw[None, :, None])
    if task == "drums":
        pro = b["pro"][:, None, None]
        if (pro < 1).any():          # no cymbal/tom information: only "this pad was hit"
            p = torch.sigmoid(logits)
            lanes_p = 1 - (1 - p[:, 2::2]) * (1 - p[:, 3::2])
            lanes_y = torch.maximum(y[:, 2::2], y[:, 3::2])
            coarse = -(3 * lanes_y * torch.log(lanes_p + 1e-6) + (1 - lanes_y) * torch.log(1 - lanes_p + 1e-6))
            fine = torch.cat([l[:, :2], l[:, 2:] * pro], dim=1)
            return (fine * m).sum() / m.sum() + (coarse * (1 - pro)).mean() * 0.4
    return (l * m).sum() / m.sum().clamp(min=1)


def inputs(task: str) -> list:
    return ["mel"] + (["semi"] if task in ("bass", "guitar") else []) + (["beat"] if task != "beat" else [])


def export(net: Net, path: Path):
    net.eval()
    names = inputs(net.task)
    sizes = {"mel": F.N_MELS, "semi": F.N_SEMI, "beat": 8}
    dummy = tuple(torch.zeros(1, sizes[n], 256) for n in names)

    class Wrap(nn.Module):
        def __init__(self, net):
            super().__init__()
            self.net = net

        def forward(self, *xs):
            return torch.sigmoid(self.net(**dict(zip(names, xs))))

    tmp = path.with_name(path.name + ".tmp")          # an interrupted run must not leave half a model
    torch.onnx.export(Wrap(net).eval(), dummy, str(tmp), input_names=names, output_names=["prob"],
                      dynamic_axes={n: {2: "t"} for n in names + ["prob"]}, opset_version=17, dynamo=False)
    tmp.replace(path)


def batches(samplers: list, size: int):
    """Endless training batches: made on the spot with one sampler, ahead of time by threads with more."""
    if len(samplers) == 1:
        while True:
            yield samplers[0].batch(size)
    ready = queue.Queue(maxsize=2 * len(samplers))

    def work(s):
        try:
            while True:
                ready.put(s.batch(size))
        except Exception as e:  # noqa: BLE001 - handed to the training loop
            ready.put(e)

    for s in samplers:
        threading.Thread(target=work, args=(s,), daemon=True).start()
    while True:
        b = ready.get()
        if isinstance(b, Exception):
            raise b
        yield b


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task", choices=("beat", "drums", "bass", "guitar"))
    ap.add_argument("--steps", type=int, default=G.env("CHC_AC_STEPS", 6000, int))
    ap.add_argument("--out", default=None)
    ap.add_argument("--separated", type=float, default=0.0, help="imitate separated stems (0..1)")
    ap.add_argument("--init", default=None, help="start from these weights (.pt)")
    ap.add_argument("--width", type=int, default=G.env("CHC_AC_WIDTH", 64, int))
    ap.add_argument("--batch", type=int, default=G.env("CHC_AC_BATCH", 12, int))
    ap.add_argument("--length", type=int, default=G.env("CHC_AC_LENGTH", 600, int))
    ap.add_argument("--threads", type=int, default=G.env("CHC_AC_THREADS", 1, int))
    ap.add_argument("--workers", type=int, default=G.env("CHC_AC_WORKERS", 1, int), help="batch-making threads")
    ap.add_argument("--drop", type=float, default=0.15)
    ap.add_argument("--wd", type=float, default=0.02)
    ap.add_argument("--lr", type=float, default=4e-3)
    args = ap.parse_args()
    torch.set_num_threads(args.threads)
    torch.manual_seed(0)
    task = args.task
    have = {}
    train = corpus_songs(task, have)
    print(f"{task}: {len(train)} training songs ({sum(x.frames for x in train) / F.FPS / 3600:.1f} h)", flush=True)
    if CM.enabled():
        p = song_probabilities(train)
        extra = [i for i, x in enumerate(train) if x.community]
        if not extra:
            raise SystemExit("CHC_AC_COMMUNITY=1 but no eligible community song is cached "
                             "(sync_check.py, then winkit/community_cache.py)")
        print(f"{task}: {len(extra)} of them community, weight {CM.weight()}: "
              f"{p[extra].sum():.0%} of the samples", flush=True)
    vbatches = validation(task, args.length, args.batch)
    dev = torch.device(G.DEVICE)
    net = Net(task, args.width, args.drop)
    if args.init:
        net.load_state_dict(torch.load(args.init, map_location="cpu"))
    net.to(dev)
    vbatches = [{k: v.to(dev) for k, v in b.items()} for b in vbatches]
    opt = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=args.wd)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.steps, pct_start=0.1)
    samplers = [Sampler(task, train, args.length, seed=i, separated=args.separated)
                for i in range(max(1, args.workers))]
    feed = batches(samplers, args.batch)
    t0, run = time.time(), []
    out = Path(args.out) if args.out else MODELS / f"{task}.onnx"
    out.parent.mkdir(parents=True, exist_ok=True)
    if args.out:
        checkpoint = out.with_suffix(".pt")
    else:
        checkpoint = (G.OUT or G.CACHE.parent / "models") / f"{out.stem}.pt"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    for step in range(1, args.steps + 1):
        net.train()
        b = {k: v.to(dev) for k, v in next(feed).items()}
        opt.zero_grad()
        loss = loss_fn(task, net(**{k: b[k] for k in inputs(task)}), b)
        loss.backward()
        opt.step()
        sched.step()
        run.append(float(loss.detach()))
        if step % 250 == 0 or step == args.steps:
            net.eval()
            with torch.no_grad():
                v = np.mean([float(loss_fn(task, net(**{k: b[k] for k in inputs(task)}), b)) for b in vbatches] or [0])
            songs = corpus_songs(task, have)                   # the corpus may still be growing
            for s in samplers:
                s.set_songs(songs)
            print(f"step {step} train {np.mean(run):.4f} val {v:.4f} songs {len(songs)} "
                  f"{time.time() - t0:.0f}s", flush=True)
            run = []
            export(copy.deepcopy(net).cpu(), out)
            torch.save(net.state_dict(), checkpoint)


if __name__ == "__main__":
    main()
