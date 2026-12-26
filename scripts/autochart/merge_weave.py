"""Blend official and community rhythm statistics into the weave's RENDER parameters, for review.

    python rhythm_analysis.py --include-community --json analysis.json
    python merge_weave.py --analysis analysis.json --out rhythm_weave_community.json

Only "render" changes (lane shift, chord rate and shapes, own strum patterns, density limits). The selector
(weights, mean, std) and the HMM stay as in the base file, which is the hand-set shipped model.

Two checks per parameter. (1) Where the sources disagree strongly the official number is taken. (2) The
style guard (style_guard.py) on the official rhythm-test songs, chart mode, against the current hand-set
weave: the value is rejected only for grammar violations or for NPS, chord share, fret change rate or
big-jump share rising by more than 20 %; other drift beyond 10 % is kept and listed as "accepted with
drift". A rejected blend falls back to the official value, and a rejected official value to the current one.
Never writes into the app's models folder.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import style_guard as SG  # noqa: E402
from chcompanion.autochart import rhythm  # noqa: E402

SHARE = 1 / 3            # community's part of a blend (a weight of 0.5 against official's 1)
MIN_SONGS = 20           # fewer community songs than this say nothing
LIMITS = {"lane_shift": 0.2, "shape_map": 0.35, "own_patterns": 0.5,     # total variation distance
          "chord_rate": 0.3, "nps": 0.2}                                  # relative difference
NPS = {"nps_solo": "p75", "nps_dense": "p90", "nps_cap": "p95"}
GUARD = {"nps_ratio": "NPS", "chord": "chord share", "fret_change": "fret change rate",
         "big_jumps": "big-jump share", "switches_per_bar": "switches per bar"}


def render_stats(expert: dict) -> dict:
    """The render parameters one group of the analysis (stats[group]["expert"]) measures."""
    bass, own = expert["bass_following"], expert["own_bars"]
    out: dict = {}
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
    for name, key in NPS.items():
        if key in expert.get("rhythm_bar_nps", {}):
            out[name] = expert["rhythm_bar_nps"][key]
    return out


def distance(a: dict, b: dict) -> float:
    """Total variation distance of two share tables, each normalised."""
    sa, sb = sum(a.values()) or 1.0, sum(b.values()) or 1.0
    return 0.5 * sum(abs(a.get(k, 0) / sa - b.get(k, 0) / sb) for k in set(a) | set(b))


def blend_table(a: dict, b: dict, share: float) -> dict:
    """Shares blended after normalising, at the official table's total."""
    sa, sb = sum(a.values()) or 1.0, sum(b.values()) or 1.0
    return {k: round(sa * ((1 - share) * a.get(k, 0) / sa + share * b.get(k, 0) / sb), 4)
            for k in sorted(set(a) | set(b))}


def merge(official: dict, community: dict, share: float = SHARE, limits: dict = LIMITS) -> tuple:
    """(merged render parameters that were measured, one line per decision)."""
    out, log = {}, []

    def note(name, what, a, b):
        log.append(f"{name}: {what}\n    official  {json.dumps(a)}\n    community {json.dumps(b)}")

    def table(name, a, b, limit):
        if a is None or b is None:
            note(name, "only " + ("official" if a is not None else "community") + " measured", a, b)
            return a if a is not None else b
        d = distance(a, b)
        if d > limit:
            note(name, f"disagree (distance {d:.2f} > {limit}): official taken", a, b)
            return a
        note(name, f"blended (distance {d:.2f})", a, b)
        return blend_table(a, b, share)

    def number(name, a, b, limit):
        if a is None or b is None:
            note(name, "only " + ("official" if a is not None else "community") + " measured", a, b)
            return a if a is not None else b
        d = abs(b - a) / max(abs(a), 1e-9)
        if d > limit:
            note(name, f"disagree ({d:.0%} apart): official taken", a, b)
            return a
        note(name, f"blended ({d:.0%} apart)", a, b)
        return round((1 - share) * a + share * b, 4)

    for name in ("lane_shift", "own_patterns"):
        if name in official or name in community:
            out[name] = table(name, official.get(name), community.get(name), limits[name])
    if "shape_map" in official or "shape_map" in community:
        a, b = official.get("shape_map", {}), community.get("shape_map", {})
        out["shape_map"] = {src: table(f"shape_map[{src}]", a.get(src), b.get(src), limits["shape_map"])
                            for src in sorted(set(a) | set(b))}
    for name in ("chord_rate", *NPS):
        if name in official or name in community:
            out[name] = number(name, official.get(name), community.get(name),
                               limits["chord_rate" if name == "chord_rate" else "nps"])
    return out, log


def judge(now: dict, then: dict) -> dict:
    """The style guard: ``now`` measures of a trial weave against ``then``, the current one's."""
    return SG.judge({label: (then[k], now[k]) for k, label in GUARD.items()},
                    max(now["violations"] - then["violations"], 0))


def guard(base: dict, official: dict, merged: dict, measure) -> tuple:
    """Take the merged parameters one at a time, each only if the weave is not rejected with it (all
    accepted ones together are what is measured). ``measure(model)`` -> the GUARD measures and
    "violations". -> (model, log)."""
    model, log = copy.deepcopy(base), []
    reference = measure(base)
    log.append("current hand-set weave: " + json.dumps({k: reference[k] for k in GUARD}))
    for name, value in merged.items():
        choices = [("merged", value)] + ([("official", official[name])] if name in official else [])
        for label, candidate in choices:
            trial = copy.deepcopy(model)
            trial["render"][name] = candidate
            result = judge(measure(trial), reference)
            if result["status"] != SG.REJECT:
                model = trial
                log.append(f"guard {name}: {label} value {result['status']}")
                break
            log.append(f"guard {name}: {label} value reject ({', '.join(result['over'])})")
        else:
            log.append(f"guard {name}: current value kept")
    result = judge(measure(model), reference)
    log.append(f"VERDICT rhythm weave: {result['status']}")
    log += [f"    accepted with drift: {SG.describe(k, result['checks'][k])}" for k in result["drifted"]]
    return model, log


def rhythm_test_measure():
    """measure(model) on the official rhythm-test songs, chart mode."""
    import eval_rhythm as E
    import gen_data as G
    songs = [s for s in E.R.discover(G.DATA) if s["split"] == "rhythm-test"]
    if not songs:
        raise SystemExit("no official rhythm-test songs: the style guard cannot run")

    def measure(model: dict) -> dict:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):          # evaluate() prints every song
            result = E.evaluate(songs, "chart", model)
        return result["summary"]["all"]["weave"]

    return measure


def build(analysis: dict, base: dict, measure, share: float = SHARE, min_songs: int = MIN_SONGS) -> tuple:
    stats = analysis["stats"]
    official = (stats.get("all") or {}).get("expert")
    community = (stats.get("community") or {}).get("expert")
    if not official:
        raise SystemExit("the analysis has no official Expert statistics")
    if not community or community["songs"] < min_songs:
        raise SystemExit(f"only {community['songs'] if community else 0} community rhythm parts "
                         f"(need {min_songs}); nothing to merge")
    mine = render_stats(official)
    merged, log = merge(mine, render_stats(community), share)
    model, checked = guard(base, mine, merged, measure)
    model["source"] = (f"merge_weave.py: hand-set selector and HMM; render checked against {official['songs']} "
                       f"official and {community['songs']} community rhythm parts (community share {share:.2f})")
    return model, log + checked


def main(argv: list | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--analysis", type=Path, required=True)
    ap.add_argument("--base", type=Path, default=rhythm.MODEL_PATH)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--share", type=float, default=SHARE)
    ap.add_argument("--min-songs", type=int, default=MIN_SONGS)
    a = ap.parse_args(argv)
    if rhythm.MODEL_PATH.parent.resolve() in a.out.resolve().parents:
        raise SystemExit("--out may not be inside the app's models folder")
    base = json.loads(a.base.read_text(encoding="utf-8"))
    analysis = json.loads(a.analysis.read_text(encoding="utf-8"))
    model, log = build(analysis, base, rhythm_test_measure(), a.share, a.min_songs)
    print("\n".join(log))
    print("shipped render: " + json.dumps(base["render"]))
    print("merged render:  " + json.dumps(model["render"]))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(model, indent=1) + "\n", encoding="utf-8")
    print("wrote", a.out)
    return model


if __name__ == "__main__":
    main()
