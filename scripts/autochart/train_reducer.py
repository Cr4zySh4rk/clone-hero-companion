#!/usr/bin/env python3
"""Train and evaluate the difficulty reducer on official Harmonix/Neversoft charts.

    python scripts/autochart/train_reducer.py SONGS --official OFF --external EXT   # train + score
    python scripts/autochart/train_reducer.py SONGS --external EXT --reuse          # score again
    python scripts/autochart/train_reducer.py SONGS --external EXT --final          # once, at the end

Training needs
scikit-learn for training only; the exported weights run on numpy.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pickle
import random
import re
import sys
import time
from pathlib import Path

# Boosting with several OpenMP threads crawls when anything else wants the CPU.
os.environ.setdefault("OMP_NUM_THREADS", "1")

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from chcompanion.autochart import reduce as R  # noqa: E402
from chcompanion.autochart.chartio import KICK, OPEN, read_chart, read_song_ini  # noqa: E402

INSTRUMENTS = ("guitar", "bass", "drums")


def style_of(ini: dict) -> str | None:
    """Official charts only; community charts return None."""
    text = re.sub(r"<[^>]*>", "", ini.get("charter", "") + " | " + ini.get("frets", "")).lower()
    if "neversoft" in text:
        return "neversoft"
    if "harmonix" in text or "onix" in text:
        return "harmonix"
    return None


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)|\[.*?\]|<.*?>", "", text.lower()))


def song_key(artist: str, name: str) -> tuple:
    """Same song, whatever the game, version tag or folder."""
    return _plain(re.sub(r"^the\s+", "", artist.lower().strip())), _plain(name)


def index_songs(root: Path) -> list:
    """Official charts under ``root`` (one folder each), without reading the charts yet."""
    songs = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        if (folder / "source.json").is_file():          # community chart (fetch_community.py): official only here
            continue
        ini = read_song_ini(folder)
        style = style_of(ini)
        if style:
            songs.append({"style": style, "folder": folder,
                          "title": _plain(ini.get("name") or folder.name),
                          "key": song_key(ini.get("artist", ""), ini.get("name") or folder.name)})
    return songs


def extra_songs() -> list:
    """The charts of fetch_official_extra.py as index_songs() entries; the style comes from their manifest."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import official_extra as OX
    return [{"style": row["style"], "folder": folder, "title": _plain(row.get("name") or folder.name),
             "key": song_key(row.get("artist", ""), row.get("name") or folder.name)} for row, folder in OX.rows()]


def load(song: dict) -> dict:
    if "chart" not in song:
        song["chart"], song["ctx"] = read_chart(song["folder"]), {}
    return song


def load_songs(root: Path) -> list:
    return [load(s) for s in index_songs(root)]


def split(songs: list, seed: int = 7, fraction: float = 0.2):
    """Song-level split of the library per style; two versions of one title stay on one side."""
    test = set()
    for style in R.STYLES:
        titles = sorted({s["title"] for s in songs if s["style"] == style})
        random.Random(seed).shuffle(titles)
        test |= set(titles[:max(1, round(len(titles) * fraction))])
    return [s for s in songs if s["title"] not in test], [s for s in songs if s["title"] in test]


def training_pool(library: list, official: list, excluded: set, calibration: float = 0.065, seed: int = 11):
    """(fit, calibration) songs: library training songs plus the official set, never a song whose
    key is in ``excluded``; one chart per (style, key), the library's copy first."""
    seen, pool = set(), []
    for s in library + official:
        if s["key"] not in excluded and (s["style"], s["key"]) not in seen:
            seen.add((s["style"], s["key"]))
            pool.append(s)
    keys = sorted({s["key"] for s in pool})
    random.Random(seed).shuffle(keys)
    held = set(keys[:round(len(keys) * calibration)])
    return [s for s in pool if s["key"] not in held], [s for s in pool if s["key"] in held]


def usable(songs: list, inst: str) -> list:
    return [s for s in songs if len(s["chart"].difficulties(inst)) == 4]


def context(song: dict, inst: str) -> R.Context:
    if inst not in song["ctx"]:
        song["ctx"][inst] = R.Context(song["chart"].parts[(inst, "expert")], inst, song["chart"])
    return song["ctx"][inst]


def truth(song: dict, inst: str, diff: str) -> dict:
    return {n.tick: n for n in song["chart"].parts[(inst, diff)]}


# ---------------------------------------------------------------- training

def stack(parts: list) -> np.ndarray:
    """np.vstack that frees each piece as it is copied (drum training is memory hungry)."""
    out = np.empty((sum(len(p) for p in parts), parts[0].shape[1]), np.float32)
    at = 0
    for i, p in enumerate(parts):
        out[at:at + len(p)] = p
        at += len(p)
        parts[i] = None
    return out


def fit(x, y, iters, leaves, rate=0.08, min_leaf=80):
    from sklearn.ensemble import HistGradientBoostingClassifier
    m = HistGradientBoostingClassifier(max_iter=iters, max_leaf_nodes=leaves, learning_rate=rate,
                                       min_samples_leaf=min_leaf, l2_regularization=1.0,
                                       early_stopping=False, random_state=0)
    return m.fit(x, y)


def export(model, classes=None) -> dict:
    """sklearn HistGradientBoosting -> the compact depth-first arrays read by reduce.Trees."""
    feature, value, right, roots = [], [], [], []
    for stage in model._predictors:
        for predictor in stage:
            nodes = predictor.nodes
            roots.append(len(feature))

            def walk(i):
                n = nodes[i]
                at = len(feature)
                if n["is_leaf"]:
                    feature.append(-1)
                    value.append(n["value"])
                    right.append(0)
                    return
                feature.append(int(n["feature_idx"]))
                value.append(n["num_threshold"])
                right.append(0)
                walk(int(n["left"]))
                right[at] = len(feature)
                walk(int(n["right"]))

            walk(0)
    value32 = np.array(value, np.float64).astype(np.float32)
    # keep "x <= threshold" true for the training value the threshold was taken from
    low = (value32 < np.array(value)) & (np.array(feature) >= 0)
    value32[low] = np.nextafter(value32[low], np.float32(np.inf))
    # leaf outputs do not need full precision; clearing their low bits shrinks the file a lot
    value32.view(np.uint32)[np.array(feature) < 0] &= np.uint32(0xFFFFF000)
    d = {"feature": R.pack(np.array(feature, np.int16)), "value": R.pack(value32),
         "right": R.pack(np.array(right, np.int32)), "roots": R.pack(np.array(roots, np.int32)),
         "baseline": [float(v) for v in np.ravel(model._baseline_prediction)]}
    if classes is not None:
        d["classes"] = [int(c) for c in classes]
    return d


# iterations, leaves, training rows wanted
SIZES = {"keep": (280, 127, 1_500_000), "keep_ns": (200, 63, 800_000), "rank": (300, 63, 1_200_000),
         "rank_ns": (150, 47, 700_000), "root": (50, 31, 700_000), "root_ns": (45, 31, 500_000),
         "dlane": (300, 63, 1_200_000)}
# expert notes per song per style, for turning "rows wanted" into a sampling rate
_NOTES_PER_SONG = 1300


class Store:
    """Training rows of one model, appended to disk so only one matrix is in memory at a time."""

    def __init__(self, folder: Path, name: str):
        self.x, self.y = folder / f"{name}.x", folder / f"{name}.y"
        self.columns = 0

    def add(self, x: np.ndarray, y: np.ndarray) -> None:
        self.columns = x.shape[1]
        with self.x.open("ab") as fx, self.y.open("ab") as fy:
            np.ascontiguousarray(x, np.float16).tofile(fx)   # half the disk
            np.asarray(y, np.int8).tofile(fy)

    def load(self):
        x = np.fromfile(self.x, np.float16).reshape(-1, self.columns).astype(np.float32)
        return x, np.fromfile(self.y, np.int8)


def _rates(songs: list, inst: str) -> dict:
    """Share of candidate rows each song contributes to each model."""
    n = {st: max(1, sum(s["style"] == st for s in songs)) for st in R.STYLES}
    total = sum(n.values()) * _NOTES_PER_SONG
    ns = n["neversoft"] * _NOTES_PER_SONG * (2 if inst == "guitar" else 1.6)
    out = {}
    for name, (_i, _l, rows) in SIZES.items():
        base = ns if name.endswith("_ns") else total
        # measured rows per Expert note when everything is kept
        per_note = {"keep": 2.1, "keep_ns": 2.6, "rank": 13.0, "rank_ns": 15.0,
                    "root": 1.6, "root_ns": 1.9, "dlane": 8.5}[name]
        out[name] = min(1.0, rows / (base * per_note))
    return out


def _count(stats: dict, song: dict, inst: str) -> None:
    for diff in R.LOWER:
        notes = song["chart"].parts[(inst, diff)]
        st = stats[diff, song["style"]]
        beats = np.array([n.tick / song["chart"].resolution for n in notes])
        st["gaps"].append(np.diff(beats).astype(np.float32))
        for n in notes:
            st["lanes"].update(n.lanes)
            st["sizes"][len(n.lanes)] += 1


def prepare(songs: list, instruments: list, folder: Path, families: list) -> dict:
    """One pass over the fit songs: sampled rows for every model, plus note statistics."""
    stores, stats, rates = {}, {}, {i: _rates(songs, i) for i in instruments}
    for inst in instruments:
        stats[inst] = {(d, st): {"gaps": [], "lanes": collections.Counter(), "sizes": collections.Counter()}
                       for d in R.LOWER for st in R.STYLES}
        for name in SIZES:
            stores[inst, name] = Store(folder, f"{inst}_{name}")
            stores[inst, name].x.unlink(missing_ok=True)
            stores[inst, name].y.unlink(missing_ok=True)
    rng = np.random.default_rng(0)
    used = collections.Counter()
    for number, song in enumerate(songs):
        keep_chart = "chart" in song
        try:
            chart = load(song)["chart"]
        except (OSError, ValueError, IndexError, KeyError) as e:
            print(f"  skipped {song['folder'].name}: {e}", flush=True)
            continue
        suffixes = ["", "_ns"] if song["style"] == "neversoft" else [""]
        for inst in instruments:
            if len(chart.difficulties(inst)) != 4:
                continue
            used[inst, song["style"]] += 1
            _count(stats[inst], song, inst)
            ctx = R.Context(chart.parts[(inst, "expert")], inst, chart)
            for diff in R.LOWER:
                t = truth(song, inst, diff)
                wanted = np.array([tick in t for tick in ctx.ticks])
                x = R.keep_features(ctx, diff, song["style"])
                for suffix in suffixes:
                    rows = rng.random(len(x)) < rates[inst]["keep" + suffix]
                    stores[inst, "keep" + suffix].add(x[rows], wanted[rows])
                kept = [int(i) for i in np.flatnonzero(wanted)]
                if not kept:
                    continue
                out = [t[ctx.ticks[i]] for i in kept]
                if inst == "drums":
                    x = R.drum_lane_features(ctx, kept, diff, song["style"])
                    rows = np.repeat(rng.random(len(kept)) < rates[inst]["dlane"], 5)
                    y = np.array([lane in n.lanes for n in out for lane in range(5)])
                    stores[inst, "dlane"].add(x[rows], y[rows])
                    continue
                x = R.lane_context(ctx, kept, diff, song["style"])
                frets = [R.expert_fret(ctx.notes[i]) for i in kept]
                roots = [n.lanes[0] for n in out]
                for suffix in suffixes:
                    if "frets" + suffix not in families:
                        continue
                    picks = np.flatnonzero(rng.random(len(kept)) < rates[inst]["root" + suffix])
                    if len(picks):
                        prevs = [R.root_features(roots[k - 1] if k else -1, frets[k - 1] if k else -1, frets[k])
                                 for k in picks]
                        stores[inst, "root" + suffix].add(np.hstack([x[picks], np.array(prevs, np.float32)]),
                                                          np.array(roots)[picks])
                    picks = np.flatnonzero(rng.random(len(kept)) < rates[inst]["rank" + suffix])
                    if len(picks):
                        cands = R.shapes(list(range({"easy": 3, "medium": 4, "hard": 5}[diff]))
                                         + ([R.OPEN] if song["style"] == "neversoft" else []), 2)
                        rows, y = [], []
                        for k in picks:
                            rows += R.shape_features(ctx.notes[kept[k]].lanes, out[k - 1].lanes if k else (),
                                                     frets[k - 1] if k else -1, frets[k], cands)
                            y += [c == out[k].lanes for c in cands]
                        stores[inst, "rank" + suffix].add(
                            np.hstack([np.array(rows, np.float32), np.repeat(x[picks], len(cands), axis=0)]),
                            np.array(y))
        if not keep_chart:
            del song["chart"], song["ctx"]
        if number % 250 == 249:
            print(f"  prepared {number + 1}/{len(songs)} songs", flush=True)
    return {"stores": stores, "stats": stats, "used": used}


def train_model(store: Store, name: str):
    iters, leaves, _rows = SIZES[name]
    x, y = store.load()
    if name.startswith("root"):
        common = [c for c, n in collections.Counter(y.tolist()).items() if n >= 200]
        rows = np.isin(y, common)
        x, y = x[rows], y[rows]
    model = fit(x, y, iters, leaves, min_leaf=100)
    return export(model, model.classes_ if name.startswith("root") else None)


def note_params(stats: dict, lane_share: float) -> dict:
    """Spacing, frets and chord size allowed per difficulty and style, from the charts."""
    params = {d: {} for d in R.LOWER}
    for diff in R.LOWER:
        for style in R.STYLES:
            st = stats[diff, style]
            total, count = sum(st["lanes"].values()), sum(st["sizes"].values())
            q = float(np.percentile(np.concatenate(st["gaps"]), 0.5))
            gap = min((1 / 6, 1 / 4, 1 / 3, 1 / 2, 2 / 3, 1.0), key=lambda v: abs(v - q)) - 0.01
            params[diff][style] = {
                "min_gap": round(gap, 3), "threshold": 0.46,
                # frets a difficulty really uses (Easy: green-yellow, Medium: green-blue); stray
                # ones under 2 % are left out
                "lanes": sorted(l for l, v in st["lanes"].items() if v >= lane_share * total),
                "max_size": max(k for k, v in st["sizes"].items() if v >= 0.01 * count),
            }
    return params


THRESHOLDS = np.arange(0.24, 0.721, 0.02)


def calibrate_keep(model: dict, params: dict, songs: list, inst: str, log: list) -> None:
    """For each style pick which note models to average and the threshold, on calibration songs."""
    mixes = {"harmonix": [["keep"]], "neversoft": [["keep"]]}
    if "keep_ns" in model:
        mixes["neversoft"] += [["keep_ns"], ["keep", "keep_ns"]]
    for style, options in mixes.items():
        members = [s for s in usable(songs, inst) if s["style"] == style]
        results = []
        for names in options:
            counts = {d: np.zeros((len(THRESHOLDS), 3)) for d in R.LOWER}
            for s in members:
                ctx = context(s, inst)
                for diff in R.LOWER:
                    x = R.keep_features(ctx, diff, style)
                    p = R.repeat_average(ctx, sum(model[n].proba(x) for n in names) / len(names))
                    t = set(truth(s, inst, diff))
                    for i, th in enumerate(THRESHOLDS):
                        got = {ctx.ticks[k] for k in R.select(ctx.beats, p - th, params[diff][style]["min_gap"])}
                        counts[diff][i] += (len(got & t), len(got - t), len(t - got))
            best = {}
            for diff, c in counts.items():
                f1 = 2 * c[:, 0] / np.maximum(1, 2 * c[:, 0] + c[:, 1] + c[:, 2])
                density = (c[:, 0] + c[:, 1]) / np.maximum(1, c[:, 0] + c[:, 2])
                near = np.flatnonzero(f1 >= f1.max() - 0.003)     # near-ties: match the note count
                i = near[np.argmin(np.abs(density[near] - 1))]
                best[diff] = (float(f1[i]), float(THRESHOLDS[i]))
            mean = float(np.mean([f for f, _t in best.values()]))
            log.append(f"{inst} {style} notes {'+'.join(names)}: calibration F1 {mean:.4f} ({len(members)} songs)")
            results.append((mean, names, best))
        # a second model has to earn its size
        mean, names, best = max(results, key=lambda r: r[0] - 0.0015 * (r[1] != ["keep"]))
        for diff in R.LOWER:
            params[diff][style].update(keep=names, threshold=round(best[diff][1], 3))


def calibrate_frets(model: dict, params: dict, songs: list, inst: str, log: list) -> None:
    """Neversoft: shared or Neversoft-only fret models, by exact frets on calibration songs."""
    members = [s for s in usable(songs, inst) if s["style"] == "neversoft"][::2]
    scores = {}
    for suffix in ["", "_ns"] if "rank_ns" in model else [""]:
        hit = total = 0
        for s in members:
            ctx = context(s, inst)
            for diff in R.LOWER:
                t = truth(s, inst, diff)
                kept = [i for i, tick in enumerate(ctx.ticks) if tick in t]
                params[diff]["neversoft"]["frets"] = suffix
                trial = {**model, "params": params}
                for i, shape in zip(kept, R.assign_lanes(trial, ctx, kept, diff, "neversoft")):
                    hit += shape == t[ctx.ticks[i]].lanes
                    total += 1
        scores[suffix] = hit / max(1, total)
        log.append(f"{inst} neversoft frets {'own model' if suffix else 'shared'}: calibration {scores[suffix]:.4f}")
    use = "_ns" if scores.get("_ns", 0) > scores[""] + 0.005 else ""
    for diff in R.LOWER:
        params[diff]["neversoft"]["frets"] = use


def train_instrument(data: dict, calibration: list, inst: str, families: list, log: list) -> dict:
    names = ["keep"] + (["keep_ns"] if "keep_ns" in families else [])
    if inst == "drums":
        names.append("dlane")
    else:
        for suffix in ("", "_ns"):
            if "frets" + suffix in families:
                names += ["rank" + suffix, "root" + suffix]
    exported = {}
    for name in names:
        t0 = time.time()
        exported[name] = train_model(data["stores"][inst, name], name)
        kb = sum(len(v) for v in exported[name].values() if isinstance(v, str)) // 1024
        print(f"  {inst} {name}: {data['stores'][inst, name].y.stat().st_size} rows, {kb} KB, "
              f"{time.time() - t0:.0f}s", flush=True)
    params = note_params(data["stats"][inst], 0.005 if inst == "drums" else 0.02)
    model = {k: R.Trees(v) for k, v in exported.items()}
    calibrate_keep(model, params, calibration, inst, log)
    if inst != "drums":
        calibrate_frets(model, params, calibration, inst, log)
    used = {n for d in params.values() for par in d.values() for n in par["keep"]}
    used |= {"dlane"} if inst == "drums" else {
        kind + par.get("frets", "") for d in params.values() for par in d.values() for kind in ("rank", "root")}
    return {"params": params, "models": {k: v for k, v in exported.items() if k in used}}


# ---------------------------------------------------------------- evaluation

def score(pred: list, gold: dict) -> collections.Counter:
    c = collections.Counter()
    got = {n.tick: n for n in pred}
    both = got.keys() & gold.keys()
    c["tp"], c["fp"], c["fn"] = len(both), len(got) - len(both), len(gold) - len(both)
    c["lane"] = sum(got[t].lanes == gold[t].lanes for t in both)
    c["size"] = sum(len(got[t].lanes) == len(gold[t].lanes) for t in both)
    return c


def summary(c: collections.Counter) -> dict:
    tp = c["tp"]
    return {"P": tp / max(1, tp + c["fp"]), "R": tp / max(1, tp + c["fn"]),
            "F1": 2 * tp / max(1, 2 * tp + c["fp"] + c["fn"]), "lane": c["lane"] / max(1, tp),
            "size": c["size"] / max(1, tp), "dens": (tp + c["fp"]) / max(1, tp + c["fn"]),
            # share of the human chart reproduced exactly (tick and lanes), with false notes counted
            "exact": c["lane"] / max(1, tp + c["fp"] + c["fn"])}


def baseline_gaps(train: list, inst: str) -> dict:
    """The baseline gets its best spacing per difficulty, chosen on the training songs."""
    gap, sample = {}, usable(train, inst)[::3]
    for diff in R.LOWER:
        def f1(g):
            c = collections.Counter()
            for s in sample:
                c += score(R.baseline_reduce(s["chart"].parts[(inst, "expert")], inst, s["chart"], diff, g),
                           truth(s, inst, diff))
            return summary(c)["F1"]
        gap[diff] = max((0.24, 0.32, 0.49, 0.65, 0.99), key=f1)
    return gap


def evaluate(models: dict, train: list, test: list) -> list:
    rows = []
    for inst, model in models.items():
        gap = baseline_gaps(train, inst)
        acc = collections.defaultdict(collections.Counter)
        songs = usable(test, inst)
        for s in songs:
            ctx, style = context(s, inst), s["style"]
            prob = R.predict_keep(model, ctx, style)
            within = None
            for diff in ("hard", "medium", "easy"):
                kept = R.choose_notes(model, ctx, prob[diff], diff, style, within)
                within = {ctx.ticks[i] for i in kept}
                pred = R._finish(ctx, kept, R.assign_lanes(model, ctx, kept, diff, style), diff)
                base = R.baseline_reduce(ctx.notes, inst, s["chart"], diff, gap[diff])
                for group in (style, "all"):
                    acc["learned", diff, group] += score(pred, truth(s, inst, diff))
                    acc["rules", diff, group] += score(base, truth(s, inst, diff))
        for (kind, diff, group), c in acc.items():
            rows.append({"inst": inst, "diff": diff, "style": group, "kind": kind,
                         "songs": len([s for s in songs if group in ("all", s["style"])]), **summary(c)})
    return rows


def table(rows: list) -> str:
    out = ["| instrument | diff | style | songs | rules F1 / lane / size | learned P / R / F1 | lane | size | notes vs human |",
           "|---|---|---|---|---|---|---|---|---|"]
    by = {(r["inst"], r["diff"], r["style"], r["kind"]): r for r in rows}
    for inst in INSTRUMENTS:
        for diff in ("hard", "medium", "easy"):
            for style in ("harmonix", "neversoft", "all"):
                r, b = by.get((inst, diff, style, "learned")), by.get((inst, diff, style, "rules"))
                if r:
                    out.append(f"| {inst} | {diff} | {style} | {r['songs']} | {b['F1']:.3f} / {b['lane']:.3f} / "
                               f"{b['size']:.3f} | {r['P']:.3f} / {r['R']:.3f} / **{r['F1']:.3f}** | "
                               f"{r['lane']:.3f} | {r['size']:.3f} | {r['dens']:.2f}x |")
    return "\n".join(out)


def progress(rows: list) -> str:
    """Means over instrument x difficulty (all styles together)."""
    out = ["| method | note F1 | lane acc | chord-size acc | exact (note+frets) |", "|---|---|---|---|---|"]
    for kind in ("rules", "learned"):
        sel = [r for r in rows if r["kind"] == kind and r["style"] == "all"]
        out.append(f"| {kind} | " + " | ".join(f"{np.mean([r[k] for r in sel]):.3f}"
                                             for k in ("F1", "lane", "size", "exact")) + " |")
    return "\n".join(out)


def save(models: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "instruments": {i: {"params": m["params"], "models": m["models"]}
                                          for i, m in models.items()}}
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")


def load_models(paths: list) -> dict:
    models = {}
    for p in paths:
        models.update(R.load_model(str(p)))
    return models


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("songs", type=Path, help="library songs (a fifth of them are held out)")
    ap.add_argument("--official", type=Path, help="more official charts to learn from")
    ap.add_argument("--external", type=Path, help="folder with dev/ and final/ song folders never trained on")
    ap.add_argument("--work", type=Path, default=Path("/tmp/reducer_work"), help="training rows, metrics")
    ap.add_argument("--out", type=Path, default=R.MODEL_PATH)
    ap.add_argument("--reuse", action="store_true", help="only score --out on the held-out and dev songs")
    ap.add_argument("--resume", action="store_true", help="train on the rows already prepared in --work")
    ap.add_argument("--final", action="store_true", help="only score --out on external/final (do this once)")
    ap.add_argument("--instruments", nargs="+", default=list(INSTRUMENTS))
    ap.add_argument("--models", nargs="+", default=["frets"],
                    help="model families; add keep_ns / frets_ns to try Neversoft-only models")
    args = ap.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    library = load_songs(args.songs)
    train, test = split(library)

    def report(name, group):
        rows = evaluate(R.load_model(str(args.out)), train, group)
        stem = name.replace(" ", "_")
        (args.work / f"{stem}.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
        print(f"\n## {name}\n\n{progress(rows)}\n\n{table(rows)}", flush=True)

    if args.final:
        report("external final", load_songs(args.external / "final"))
        return
    if not args.reuse:
        official = index_songs(args.official) if args.official else []
        if os.environ.get("CHC_AC_OFFICIAL_EXTRA") == "1":
            official += extra_songs()
        excluded = {s["key"] for s in test}
        if args.external:
            for part in ("dev", "final"):
                excluded |= {s["key"] for s in index_songs(args.external / part)}
        fit_songs, calibration = training_pool(train, official, excluded)
        print(f"{len(fit_songs)} songs to fit ({collections.Counter(s['style'] for s in fit_songs)}), "
              f"{len(calibration)} to calibrate, {len(test)} library songs held out", flush=True)
        t0 = time.time()
        saved = args.work / "prepared.pkl"
        if args.resume and saved.is_file():
            data = pickle.loads(saved.read_bytes())     # our own file, written below
        else:
            data = prepare(fit_songs, args.instruments, args.work, args.models)
            saved.write_bytes(pickle.dumps(data))
        for s in calibration:
            load(s)
        print(f"rows ready in {time.time() - t0:.0f}s; charts used: {dict(data['used'])}", flush=True)
        models, log = {}, []
        for inst in args.instruments:
            models[inst] = train_instrument(data, calibration, inst, args.models, log)
            save(models, args.out)
        print("\n".join(log))
        print(f"wrote {args.out} ({args.out.stat().st_size / 1024:.0f} KB, {time.time() - t0:.0f}s)")
    report("library held-out", test)
    if args.external:
        report("external dev", load_songs(args.external / "dev"))


if __name__ == "__main__":
    main()
