"""Fit the rhythm guitar's bar selector (chcompanion/autochart/rhythm.py) on the table rhythm_analysis.py writes.

    python train_rhythm_weave.py --bars bars.jsonl [--analysis analysis.json] [--out rhythm_weave.json]

* Selector: multinomial logistic regression (lead / bass / own) in numpy, standardised inputs, L2, on the
  Expert bars of split "train" that have a rhythm note and a lead or bass note. A "both" bar (lead and bass
  play the same onsets) says nothing about which to prefer, so its target is half lead, half bass. Every row is
  also used once without its section label, because generated charts have no sections.
* HMM: how often the part changes at a section start and inside a section ("both" keeps the part before it).
* Rendering: bass lane shifts, chord rate and shapes, and the "own" strums from --analysis; the density limits
  are percentiles of the official rhythm bars. Anything not measured stays as in the shipped model.

Validated on split "rhythm-test": a bar counts as right when the chosen part is the official class (lead or bass
for "both"). "always lead" is what the app did before.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from chcompanion.autochart import rhythm  # noqa: E402

TARGETS = {"follows_lead": (1.0, 0.0, 0.0), "follows_bass": (0.0, 1.0, 0.0), "own": (0.0, 0.0, 1.0),
           "both": (0.5, 0.5, 0.0)}
RIGHT = {"follows_lead": ("lead",), "follows_bass": ("bass",), "own": ("own",), "both": ("lead", "bass")}
L2 = 1e-2


def load_bars(path: Path, split: str) -> dict:
    """song -> its Expert bar rows in bar order."""
    songs = defaultdict(list)
    with open(path, encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if row["split"] == split and row["diff"] == "expert":
                songs[row["song"]].append(row)
    return {k: sorted(v, key=lambda r: r["bar"]) for k, v in songs.items()}


def usable(row: dict) -> bool:
    return row["class"] in TARGETS and row["l_n"] + row["b_n"] > 0


def softmax(z: np.ndarray) -> np.ndarray:
    e = np.exp(z - z.max(axis=1, keepdims=True))
    return e / e.sum(axis=1, keepdims=True)


def fit(x: np.ndarray, y: np.ndarray, l2: float = L2, steps: int = 4000) -> np.ndarray:
    """(classes, 1 + features) weights minimising cross-entropy + l2 (the bias is not penalised). Accelerated
    gradient descent; the problem is convex."""
    a = np.hstack([np.ones((len(x), 1)), x])
    reg = np.full(a.shape[1], l2)
    reg[0] = 0.0
    rate = 1.0 / (0.5 * np.linalg.norm(a, 2) ** 2 / len(a) + l2)
    w = v = np.zeros((a.shape[1], y.shape[1]))
    for i in range(steps):
        grad = a.T @ (softmax(a @ v) - y) / len(a) + reg[:, None] * v
        new = v - rate * grad
        v = new + i / (i + 3) * (new - w)
        w = new
    return w.T


def switch_rates(songs: dict) -> tuple:
    """(P(change) at a section or phrase start, inside one), with one pseudo-change in ten."""
    changes, steps = Counter(), Counter()
    for rows in songs.values():
        previous, start, last = None, False, None
        for row in rows:
            start |= row["section_start"]
            if not usable(row):
                continue
            state = previous if row["class"] == "both" else RIGHT[row["class"]][0]
            start |= last is not None and row["bar"] != last + 1          # after a rest
            if previous is not None and row["has_sections"]:
                steps[start] += 1
                changes[start] += state != previous
            previous, start, last = state or "lead", False, row["bar"]
    return tuple(round((changes[k] + 1) / (steps[k] + 10), 4) for k in (True, False))


def render_params(train: dict, analysis: dict | None, base: dict) -> dict:
    out = dict(base)
    nps = [r["r_nps"] for rows in train.values() for r in rows if usable(r)]
    if nps:
        out["nps_solo"], out["nps_dense"], out["nps_cap"] = (round(float(v), 3)
                                                             for v in np.percentile(nps, [75, 90, 95]))
    stats = ((analysis or {}).get("stats", {}).get("all", {}) or {}).get("expert")
    if not stats:
        return out
    bass, own = stats["bass_following"], stats["own_bars"]
    shifts = {k: v for k, v in bass["lane_shift_rhythm_minus_bass"].items() if -2 <= int(k) <= 2}
    if shifts:
        out["lane_shift"] = shifts
    if bass["single_bass_becomes_chord"] is not None:
        out["chord_rate"] = bass["single_bass_becomes_chord"]
    shapes: dict = {}
    for key, share in bass["chord_shapes_from_single_bass"].items():
        source, chord = key.split(">")
        if len(chord) == 2:
            shapes.setdefault(source, {})[chord] = share
    if shapes:
        out["shape_map"] = shapes
    patterns = {p: s for p, s in own["onset_patterns_16ths"].items() if len(p) == 16 and p.count("x") >= 2}
    if patterns:
        out["own_patterns"] = patterns
    return out


def train(songs: dict, base: dict, analysis: dict | None = None) -> dict:
    """A model (the contents of rhythm_weave.json) from the training songs' bar rows."""
    rows = [r for v in songs.values() for r in v if usable(r)]
    if not rows:
        raise SystemExit("no usable training bars")
    both = rows + [{**r, "section": "none"} for r in rows]
    x = np.array([rhythm.vector(r) for r in both], float)
    y = np.array([TARGETS[r["class"]] for r in both], float)
    mean, std = x.mean(axis=0), x.std(axis=0)
    std[std < 1e-6] = 1.0
    w = fit((x - mean) / std, y)
    names = rhythm.FEATURES
    start, inside = switch_rates(songs)
    return {"version": 1, "source": f"train_rhythm_weave.py: {len(songs)} songs, {len(rows)} bars",
            "mean": {n: round(float(v), 6) for n, v in zip(names, mean)},
            "std": {n: round(float(v), 6) for n, v in zip(names, std)},
            "weights": {state: {"bias": round(float(w[i, 0]), 6),
                                **{n: round(float(v), 6) for n, v in zip(names, w[i, 1:])}}
                        for i, state in enumerate(rhythm.STATES)},
            "hmm": {**base["hmm"], "p_switch_start": start, "p_switch_inside": inside},
            "render": render_params(songs, analysis, base["render"])}


def score(songs: dict, params: dict) -> dict:
    """Share of bars with the right part: the selector alone, smoothed, and always the lead."""
    hits, seen, confusion, switches = Counter(), 0, Counter(), 0
    for rows in songs.values():
        chosen = rhythm.decode(rows, params)
        previous = None
        for row, state in zip(rows, chosen):
            if state:
                switches += previous is not None and state != previous
                previous = state
            if not usable(row):
                continue
            seen += 1
            em = rhythm.emissions(row, params)
            alone = rhythm.STATES[max(range(3), key=em.__getitem__)]
            hits["selector"] += alone in RIGHT[row["class"]]
            hits["smoothed"] += state in RIGHT[row["class"]]
            hits["always_lead"] += "lead" in RIGHT[row["class"]]
            confusion[f"{row['class']}>{state}"] += 1
    n = max(seen, 1)
    return {"songs": len(songs), "bars": seen,
            **{k: round(hits[k] / n, 4) for k in ("selector", "smoothed", "always_lead")},
            "switches_per_bar": round(switches / n, 4), "confusion": dict(sorted(confusion.items()))}


def main(argv: list | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bars", type=Path, required=True)
    ap.add_argument("--analysis", type=Path, help="analysis.json (default: next to --bars, if there)")
    ap.add_argument("--out", type=Path, default=rhythm.MODEL_PATH)
    a = ap.parse_args(argv)
    path = a.analysis or a.bars.with_name("analysis.json")
    analysis = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if analysis is None:
        print(f"no {path}: the rendering parameters stay as shipped")
    base = rhythm.load_params()
    model = train(load_bars(a.bars, "train"), base, analysis)
    test = load_bars(a.bars, "rhythm-test")
    model["validation"] = {"rhythm-test": score(test, model), "rhythm-test_default_model": score(test, base)}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(model, indent=1) + "\n", encoding="utf-8")
    print(model["source"])
    print(f"switch probability: {model['hmm']['p_switch_start']} at section starts, "
          f"{model['hmm']['p_switch_inside']} inside")
    for name, result in model["validation"].items():
        print(name, json.dumps(result))
    print("wrote", a.out)
    return model


if __name__ == "__main__":
    main()
