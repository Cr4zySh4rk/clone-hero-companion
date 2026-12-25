"""Choose the decoding thresholds per style on the dev set and write them into models/conventions.json.

    python tune.py [--mode true|sep] [--instruments drums bass guitar]

Onset (and per-pad drum) thresholds maximise F1 against the official notes, with a small penalty for
straying from the official note count; chord, sustain and open thresholds match the official rates;
the motion weight maximises fret agreement.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_generate as E  # noqa: E402
import gen_data as G  # noqa: E402
from chcompanion.autochart import conventions, drums, grammar  # noqa: E402

PATH = G.MODELS / "conventions.json"


def save(style: str, inst: str, values: dict):
    table = json.loads(PATH.read_text()) if PATH.exists() else {}
    table.setdefault(style, {}).setdefault(inst, {}).update(values)
    PATH.write_text(json.dumps(table, indent=1))
    conventions._learned.cache_clear()


def made(d, inst: str, params: dict, frets: bool = False) -> list:
    """The Expert part as the app writes it: decoded (shaped on separated stems), then the grammar."""
    return grammar.clean(d.generate(inst, params, frets=frets), inst, "expert", d.song["style"])


def counts(data: list, inst: str, params: dict, frets: bool = False) -> Counter:
    total = Counter()
    for d in data:
        d.score(inst, made(d, inst, params, frets), total)
    return total


def objective(c: Counter, key: str = "") -> float:
    ratio = max(c[key + "gen"], 1) / max(c[key + "ref"], 1)
    return E.f1(c, key)[2] - 0.08 * abs(np.log(ratio))


def best_of(values, score):
    results = [(score(v), v) for v in values]
    return max(results)[1]


def tune_drums(data: list, style: str):
    thr = [0.5] * 8
    grid = (0.12, 0.18, 0.25, 0.32, 0.4, 0.5, 0.6, 0.7, 0.8)
    for _pass in range(2):
        for cls in range(8):
            def score(v, cls=cls):
                c = counts(data, "drums", {"class_thresholds": thr[:cls] + [v] + thr[cls + 1:], "scale": 1.0})
                return objective(c, str(cls))
            thr[cls] = best_of(grid, score)
        print(style, "drums", _pass, thr, flush=True)
    save(style, "drums", {"class_thresholds": thr})


def tune_pitched(data: list, inst: str, style: str):
    params = {"onset_threshold": 0.5, "chord_threshold": 0.5, "sustain_threshold": 0.5, "open_threshold": 0.5}
    params["onset_threshold"] = best_of((0.15, 0.22, 0.3, 0.38, 0.45, 0.52, 0.6, 0.7),
                                        lambda v: objective(counts(data, inst, params | {"onset_threshold": v})))
    base = counts(data, inst, params)
    chord_ref = sum(len(n.lanes) > 1 for d in data for n in d.chart.parts[(inst, "expert")]) / max(base["ref"], 1)

    def chord_rate(v):
        c = Counter()
        for d in data:
            d.score(inst, made(d, inst, params | {"chord_threshold": v}), c)
        return -abs(c["gen_chord"] / max(c["gen"], 1) - chord_ref)

    params["chord_threshold"] = best_of((0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85), chord_rate)

    def sus_rate(v):
        c = counts(data, inst, params | {"sustain_threshold": v})
        return -abs(c["gen_sus"] / max(c["gen"], 1) - c["ref_sus"] / max(c["ref"], 1))

    params["sustain_threshold"] = best_of((0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9), sus_rate)
    if conventions.convention(style, inst)["allow_open"]:
        def open_rate(v):
            c = counts(data, inst, params | {"open_threshold": v}, frets=True)
            return -abs(c["gen_open"] / max(c["gen"], 1) - c["ref_open"] / max(c["ref"], 1))
        params["open_threshold"] = best_of((0.2, 0.35, 0.5, 0.65, 0.8), open_rate)
    save(style, inst, params)

    def motion(v):
        save(style, inst, {"motion_weight": v})
        c = counts(data, inst, {}, frets=True)
        n = max(c["tp"], 1)
        return c["move_ok"] / max(c["move_n"], 1) + c["motion_ok"] / max(c["motion_n"], 1) + c["exact"] / n

    save(style, inst, {"motion_weight": best_of((0.0, 0.3, 0.7, 1.2, 2.0, 3.0), motion)})
    print(style, inst, conventions.convention(style, inst), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="true", choices=("true", "sep"))
    ap.add_argument("--instruments", nargs="+", default=["drums", "bass", "guitar"])
    args = ap.parse_args()
    songs = G.external_songs("dev")
    data = []
    for s in songs:
        d = E.SongData(s, args.mode, args.instruments)
        if d.ok:
            d.z = None      # only needed to build prob and audio; keeping it for 40 songs runs out of memory
            data.append(d)
    for style in ("harmonix", "neversoft"):
        for inst in args.instruments:
            part = [d for d in data if d.song["style"] == style and inst in d.prob]
            if not part:
                continue
            (tune_drums(part, style) if inst == "drums" else tune_pitched(part, inst, style))


if __name__ == "__main__":
    main()
