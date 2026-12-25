"""Learn where official Harmonix/Neversoft charts put star power -> models/starpower.json.

    python train_starpower.py [--limit N] [--iters 150] [--negatives 12]
    python train_starpower.py --eval dev [--notes generated]      # old even spacing vs the model

Training charts: the official library train split plus <data>/official (test songs excluded by title and
artist, see corpus.py). 10% of titles are kept back to choose the search parameter.
Charts are streamed; nothing is cached on disk. Needs scikit-learn (training only).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pickle
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import corpus  # noqa: E402
import gen_data as G  # noqa: E402
from train_reducer import export  # noqa: E402
from chcompanion.autochart import chartio, starpower as S  # noqa: E402

OTHERS_ORDER = ("guitar", "bass", "drums")      # the order generate() charts instruments in


def songs() -> list:
    out = [s for s in G.library_songs() if s["split"] == "train"]
    banned = corpus.test_keys()
    out = [s for s in out if (corpus.clean(s["ini"].get("name")), corpus.clean(s["ini"].get("artist"))) not in banned]
    seen = {(corpus.clean(s["ini"].get("name")), s["style"]) for s in out}
    out += [s for s in corpus.official_charts() if (s["title"], s["style"]) not in seen]
    return out


def is_validation(song: dict) -> bool:
    title = corpus.clean(song["ini"].get("name"))
    return hashlib.md5(title.encode()).digest()[0] < 26


def spans_of(part: S.Part, phrases: list) -> set:
    """(first, after-last) note index of each official phrase."""
    out = set()
    for start, length in phrases:
        a, b = np.searchsorted(part.ticks, [start, start + max(length, 1)])
        if b > a:
            out.add((int(a), int(b)))
    return out


def parts_of(chart: chartio.Chart, style: str):
    """(instrument, Part, official spans) for each Expert part with star power."""
    others: list = []
    for inst in OTHERS_ORDER:
        notes = chart.parts.get((inst, "expert"))
        phrases = chart.star_power.get(inst)
        if not notes or not phrases or len(notes) < S.MIN_NOTES_IN_SONG:
            continue
        part = S.Part(notes, chart, style, inst, others)
        yield inst, part, spans_of(part, phrases)
        others += phrases


def table_of(stats: dict) -> dict:
    return {style: {inst: {"beats_per_phrase": round(float(np.median(stats[style, inst]["per"])), 2),
                           "max_beats": round(float(np.quantile(stats[style, inst]["beats"], 0.97)), 2),
                           "max_notes": int(np.quantile(stats[style, inst]["notes"], 0.98)),
                           "phrases_q": [float(v) for v in np.quantile(stats[style, inst]["count"], [0.1, 0.5, 0.9])]}
                    for inst in S.INSTRUMENTS} for style in S.STYLES}


def compare(split: str, notes_from: str) -> None:
    """Even spacing (the old method) against the model, per style and instrument, on a test split."""
    from chcompanion.autochart.generate import _spaced_star_power
    if split == "valid":
        chosen = [s for s in songs() if is_validation(s)]
    elif split == "held":
        chosen = [s for s in G.library_songs() if s["split"] == "held"]
    else:
        chosen = G.external_songs(split)
    pools: dict = defaultdict(Counter)
    for song in chosen:
        official = G.chart_of(song)
        delay = G.delay_of(song)
        if notes_from == "generated":
            import eval_generate as E
            d = E.SongData(song, "true", list(OTHERS_ORDER))
            if not d.ok:
                continue
            tempos, _first = d.grid.tempo_map()
            base = chartio.Chart(192, tempos, [(0, d.grid.beats_per_bar, 4)])
            parts = {inst: d.generate(inst) for inst in OTHERS_ORDER if inst in d.prob}
            ref_delay = delay
        else:
            base = chartio.Chart(official.resolution, official.tempos, official.timesigs, official.sections)
            parts = {inst: official.parts[inst, "expert"] for inst in OTHERS_ORDER
                     if (inst, "expert") in official.parts}
            ref_delay = 0.0
        for method in ("spaced", "model"):
            chart = chartio.Chart(base.resolution, base.tempos, base.timesigs, base.sections)
            for inst, notes in parts.items():
                if not notes or not official.star_power.get(inst):
                    continue
                chart.parts[inst, "expert"] = notes
                others = [x for v in chart.star_power.values() for x in v]
                if method == "model":
                    chart.star_power[inst] = S.place(notes, chart, song["style"], inst, others)
                else:
                    chart.star_power[inst] = _spaced_star_power(notes, chart.resolution, song["style"], inst)
            for inst, c in S.evaluate(chart, official, ref_delay).items():
                pools[song["style"], inst, method].update(c)
                pools["all", inst, method].update(c)
                pools["all", "all", method].update(c)
    print(f"== {split}, {notes_from} notes")
    for key in sorted(pools):
        row = S.summary(pools[key])
        print(f"{'/'.join(key):28} songs={pools[key]['songs']} " + " ".join(f"{k}={v:.3f}" for k, v in row.items()))


CHUNK = 250


def extract(train: list, negatives: int, work: Path | None) -> tuple:
    """(features, labels, phrase statistics). With ``work``, every CHUNK charts are saved there and a
    restarted run picks them up."""
    xs, ys, stats = [], [], defaultdict(lambda: defaultdict(list))
    stamp = hashlib.md5(f"{negatives} {[s['key'] for s in train]}".encode()).hexdigest()[:8]
    started = time.time()
    for first in range(0, len(train), CHUNK):
        saved = work / f"sp-{stamp}-{first:05d}.pkl" if work else None
        if saved and saved.is_file():
            x, y, found = pickle.loads(saved.read_bytes())
        else:
            x, y, found = rows_of(train[first:first + CHUNK], first, negatives)
            if saved:
                work.mkdir(parents=True, exist_ok=True)
                saved.with_suffix(".tmp").write_bytes(pickle.dumps((x, y, found), 4))
                saved.with_suffix(".tmp").replace(saved)
        xs.append(x)
        ys.append(y)
        for key, values in found.items():
            for name, v in values.items():
                stats[key][name] += v
        print(f"  {min(first + CHUNK, len(train))} charts, {time.time() - started:.0f} s", flush=True)
    return np.concatenate(xs), np.concatenate(ys), stats


def rows_of(chunk: list, first: int, negatives: int) -> tuple:
    rng = np.random.default_rng(7 + first)
    xs, ys, stats = [], [], {}
    for count, song in enumerate(chunk, first):
        try:
            chart = G.chart_of(song)
        except Exception as error:      # a broken chart is not worth stopping for
            print("skipped", song["key"], error)
            continue
        if count % 2:                   # half without sections: audio-only charts have none
            chart.sections = []
        for inst, part, official in parts_of(chart, song["style"]):
            if not official:
                continue
            found = stats.setdefault((song["style"], inst), {"beats": [], "notes": [], "count": [], "per": []})
            found["beats"] += [float(part.beat[b - 1] + part.sustain[b - 1] - part.beat[a]) for a, b in official]
            found["notes"] += [b - a for a, b in official]
            found["count"].append(len(official))
            found["per"].append(float(part.span_beats / len(official)))
            a, b = part.candidates(32.0, 80)
            index = {(int(x), int(y)): i for i, (x, y) in enumerate(zip(a, b))}
            pos = [index[s] for s in sorted(official) if s in index]
            if not pos:
                continue
            # negatives: anywhere, plus near misses (right start or right end, wrong other end)
            starts, ends = {s[0] for s in official}, {s[1] for s in official}
            near = [i for (x, y), i in index.items() if (x in starts) != (y in ends) and (x, y) not in official]
            want = negatives * len(pos)
            picked = set(rng.choice(len(a), min(len(a), want), replace=False).tolist())
            if near:
                picked |= set(rng.choice(near, min(len(near), want // 3), replace=False).tolist())
            picked = sorted(picked - set(pos))
            rows = pos + picked
            xs.append(part.span_features(a[rows], b[rows]))
            ys.append(np.array([1] * len(pos) + [0] * len(picked), np.int8))
    empty = np.zeros((0, 1), np.float32), np.zeros(0, np.int8)
    return (np.concatenate(xs), np.concatenate(ys), stats) if xs else (*empty, stats)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--iters", type=int, default=150)
    ap.add_argument("--leaves", type=int, default=47)
    ap.add_argument("--negatives", type=int, default=12, help="per official phrase")
    ap.add_argument("--out", type=Path, default=G.MODELS / "starpower.json")
    ap.add_argument("--work", type=Path, help="folder for resumable feature checkpoints")
    ap.add_argument("--eval", choices=("valid", "held", "dev", "final"), help="compare instead of training")
    ap.add_argument("--notes", default="official", choices=("official", "generated"))
    args = ap.parse_args()
    if args.eval:
        compare(args.eval, args.notes)
        return
    from sklearn.ensemble import HistGradientBoostingClassifier

    rng = np.random.default_rng(7)
    all_songs = songs()
    if args.limit:
        all_songs = [all_songs[i] for i in rng.permutation(len(all_songs))[:args.limit]]
    train = [s for s in all_songs if not is_validation(s)]
    valid = [s for s in all_songs if is_validation(s)]
    print(f"{len(train)} training, {len(valid)} validation charts", flush=True)

    started = time.time()
    x, y, stats = extract(train, args.negatives, args.work)
    print(f"{len(y)} rows ({int(y.sum())} official phrases), {x.shape[1]} features", flush=True)
    model = HistGradientBoostingClassifier(max_iter=args.iters, max_leaf_nodes=args.leaves, learning_rate=0.1,
                                           min_samples_leaf=100, l2_regularization=1.0, early_stopping=False,
                                           random_state=0).fit(x, y)
    del x, y
    data = {"trees": export(model), "tables": table_of(stats),
            "params": {"keep": 500, "spacing_weight": 2.0, "count_scale": 0.94}}    # count scale set on dev
    args.out.write_text(json.dumps(data, separators=(",", ":")))
    print("model written", args.out.stat().st_size, "bytes", flush=True)

    # search parameter: placement on official notes of the validation charts
    S.load_model.cache_clear()
    loaded = S.load_model(str(args.out))
    cache = []
    for song in valid[:120]:
        chart = G.chart_of(song)
        chart.sections = []
        others: list = []
        for inst, part, _official in parts_of(chart, song["style"]):
            cache.append((chart, song["style"], inst, part.notes, others[:], chart.star_power[inst]))
            others += chart.star_power[inst]
    results = []
    for weight in (0.0, 0.25, 0.5, 1.0, 2.0):
        loaded["params"]["spacing_weight"] = weight
        inter = union = 0.0
        hit = total = 0
        for chart, style, inst, notes, others, ref in cache:
            spans = S.place(notes, chart, style, inst, others, model=loaded)
            over = S._overlap([(t, t + l) for t, l in spans], [(t, t + l) for t, l in ref])
            inter += over
            union += sum(l for _t, l in spans) + sum(l for _t, l in ref) - over
            total += len(spans)
            hit += sum(S._overlap([(t, t + l)], [(a, a + b) for a, b in ref]) > 0 for t, l in spans)
        results.append((hit / max(total, 1) + inter / max(union, 1e-9), weight))
        print(f"spacing_weight {weight}: hit {hit / max(total, 1):.3f} IoU {inter / max(union, 1e-9):.3f}", flush=True)
    data["params"]["spacing_weight"] = max(results)[1]
    args.out.write_text(json.dumps(data, separators=(",", ":")))
    print("done", json.dumps(data["tables"]), data["params"], f"{time.time() - started:.0f} s")


if __name__ == "__main__":
    main()
