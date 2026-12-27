"""A/B of the lead guitar hand position step: fret v2 alone against fret v2 plus the hand model.

    python ab_hand.py prepare     copy the v2 arm of ab_frets_v2 (only read) to models_ab_hand
    python ab_hand.py tune        grid search of the pull's strength on dev; writes hand_guitar.json
    python ab_hand.py compare     both arms on dev (separated stems), the shipped "hybrid" style

Arms: models_ab_frets_v2 (CHC_AUTOCHART_HAND=0) and models_ab_hand (=1). Output: ab_out/compare_hand.txt
and .json.

Tuning: official notes and chords given. A setting is allowed only if chord share, fret change rate,
big-jump share and distinct frets per 2 bars stay within 10 % of fret v2 alone and no accuracy figure drops
by more than 0.005; of those, the best gain in units of the adoption thresholds wins (none: strength 0).

Verdict (the owner's rules), lead guitar Expert, full generator: "reject" only for a grammar violation or
NPS / chord share / fret change rate / big-jump share more than 20 % above v2 alone; else "no accuracy
gain" unless (exact lane up 0.01, or root up 0.02, or hand error down 0.05) with no accuracy measure down
by more than 0.005; else "accepted with drift" (listed) or "pass".
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from collections import Counter

import common as K

BASE, NEW_ARM = K.ROOT / "models_ab_frets_v2", K.ROOT / "models_ab_hand"
OUT = K.ROOT / "ab_out"
MODEL, V2_MODEL = "hand_guitar.onnx", "fret_guitar_v2.onnx"
ARMS = {"v2": (BASE, "0"), "hand": (NEW_ARM, "1")}
KEY = "hybrid-vs-all guitar expert"
DROP = 0.005
GAINS = {"exact lane": 0.01, "root": 0.02, "hand-position error": 0.05}
STYLE = (("nps", "NPS"), ("chord", "chord share"), ("change", "fret change rate"), ("big", "big-jump share"),
         ("frets_2bar", "distinct frets per 2 bars"))
# label -> +1 if higher is better, -1 if lower is
ACCURACY = {"exact lane": 1, "root": 1, "contour": 1, "chord-shape agreement": 1, "hand-position error": -1,
            "onset F": 1}
GRID = {"strength": (0.25, 0.5, 1.0, 2.0, 4.0, 8.0), "width": (0.25, 0.5, 1.0), "keep": (0.0, 0.5, 1.0),
        "smooth": (0.0, 0.5, 1.0)}
GUARD, BAND = ("chord", "change", "big", "frets_2bar"), 0.10
TUNE_ACCURACY = {"exact": 1, "root": 1, "contour": 1, "chord_shape": 1, "hand_error": -1}
TUNE_UNITS = {"exact": 0.01, "root": 0.02, "hand_error": -0.05}


# ---------------------------------------------------------------- tuning

def allowed(base: tuple, new: tuple) -> bool:
    """``base`` / ``new``: (accuracy metrics, style row) of one setting against fret v2 alone."""
    (a, style_a), (b, style_b) = base, new
    if any(abs(style_b[k] - style_a[k]) > max(BAND * abs(style_a[k]), DROP) + 1e-9 for k in GUARD):
        return False
    return all((b[k] - a[k]) * sign >= -DROP - 1e-9 for k, sign in TUNE_ACCURACY.items())


def gain(base: tuple, new: tuple) -> float:
    return sum((new[0][k] - base[0][k]) / unit for k, unit in TUNE_UNITS.items())


def pick(base: tuple, tried: list) -> tuple:
    """(setting, its result) of ``tried`` [(setting, result)]; strength 0 when nothing allowed gains."""
    best = ({"strength": 0.0, "width": 0.5, "keep": 1.0, "smooth": 0.5}, base)
    for setting, result in tried:
        if allowed(base, result) and gain(base, result) > gain(base, best[1]) + 1e-9:
            best = (setting, result)
    return best


def settings() -> list:
    return [{"strength": s, "width": w, "keep": k, "smooth": m} for s in GRID["strength"] for w in GRID["width"]
            for k in GRID["keep"] for m in GRID["smooth"]]


def score_setting(songs: list, predicted: list, setting: dict | None) -> tuple:
    """(accuracy metrics, style row) of the dev songs decoded with ``setting`` (None: fret v2 alone)."""
    import numpy as np
    import eval_styles as ES
    import fret_diagnostics as FD
    import train_hand as TH
    from chcompanion.autochart import hand as H, pitched as P
    from chcompanion.autochart.chartio import Note
    from chcompanion.autochart.conventions import convention

    shape_bias = np.array(convention("harmonix", "guitar")["shape_bias"])
    counts, style = Counter(), ES.Stats()
    for s, (mu, spread) in zip(songs, predicted):
        bonus = None if setting is None else H.note_prior(s["ticks"], s["lanes"], mu, spread, setting)
        frets, prob = TH.decode(s["prob"], s["midi"], "harmonix", bonus)
        prevs = np.concatenate([[0], frets[:-1] + 1])
        shapes = prob[np.arange(len(frets)), prevs, P.FRETS:] * shape_bias
        gen, ref = [], []
        for i, t in enumerate(s["ticks"]):
            f, r = int(frets[i]), int(s["root"][i])
            lanes = P.chord_lanes(f, int(np.argmax(shapes[i]))) if s["chord"][i] else (7 if f == 5 else f,)
            want = P.chord_lanes(r, int(s["shape"][i])) if s["shape"][i] >= 0 else (7 if r == 5 else r,)
            gen.append(Note(int(t), 0, lanes))
            ref.append(Note(int(t), 0, want))
        FD.count(counts, ref, gen, [(i, i) for i in range(len(ref))], 192)
        one = ES.Stats()
        one.part(gen, 192, "guitar")
        style.c.update(one.c)
    return FD.metrics(counts), style.row("guitar")


def tune() -> None:
    import train_hand as TH
    from chcompanion.autochart import hand as H
    songs = TH.dev_data()
    if not songs:
        raise SystemExit("no dev songs with separated stems")
    predicted = [H.predict(s["x"], "harmonix") for s in songs]
    base = score_setting(songs, predicted, None)
    tried = []
    for i, setting in enumerate(settings()):
        tried.append((setting, score_setting(songs, predicted, setting)))
        if (i + 1) % 27 == 0:
            K.log(f"tune {i + 1}/{len(settings())}")
    best, result = pick(base, tried)
    keep = lambda r: {**{k: r[0][k] for k in TUNE_ACCURACY}, **{k: round(r[1][k], 4) for k in GUARD}}
    record = {**best, "songs": len(songs), "allowed": sum(allowed(base, r) for _s, r in tried),
              "tried": len(tried), "v2": keep(base), "chosen": keep(result)}
    K.write_json(NEW_ARM / "hand_guitar.json", record)
    print(json.dumps(record, indent=1), flush=True)


# ---------------------------------------------------------------- verdict

def measures(styles: dict, diag: dict) -> tuple:
    """(accuracy, style) figures of one arm, lead guitar Expert."""
    if KEY not in styles.get("parts", {}) or "expert" not in diag.get("modes", {}).get("full", {}):
        raise ValueError("no lead guitar result in one arm: cannot judge")
    row, full = styles["parts"][KEY], diag["modes"]["full"]["expert"]
    accuracy = {"exact lane": full["exact"], "root": full["root"], "contour": full["contour"],
                "chord-shape agreement": full["chord_shape"], "hand-position error": full["hand_error"],
                "onset F": row["F"]}
    return accuracy, {label: row[name] for name, label in STYLE}


def violations(styles: dict) -> int:
    return sum(v for k, counts in styles["violations"].items()
               if k.startswith("hybrid guitar ") and k.endswith(" out")
               for name, v in counts.items() if name != "notes")


def judge(base: tuple, new: tuple) -> dict:
    """``base`` / ``new``: (eval_styles result, fret_diagnostics result)."""
    import style_guard as SG
    (a, style_a), (b, style_b) = measures(*base), measures(*new)
    change = {k: round(b[k] - a[k], 4) for k in ACCURACY}
    fell = {k: v for k, v in change.items() if v * ACCURACY[k] < -DROP - 1e-9}
    gains = [k for k, need in GAINS.items() if change[k] * ACCURACY[k] >= need - 1e-9]
    result = SG.judge({k: (style_a[k], style_b[k]) for k in style_a}, violations(new[0]),
                      bool(gains) and not fell)
    return {"verdict": result["status"], "adopt": result["status"] in SG.ACCEPTED, "change": change,
            "gains": gains, "fell": fell, "over": result["over"], "drifted": result["drifted"],
            "violations": violations(new[0]), "accuracy": {"v2": a, "hand": b},
            "style": {"v2": style_a, "hand": style_b}}


# ---------------------------------------------------------------- arms

def md5(path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def copy_arm(source, dest) -> None:
    """``dest`` := the models and tables of ``source``; a hand model already trained in ``dest`` stays."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in source.iterdir():
        if f.suffix in (".onnx", ".json") and not f.name.endswith(".trained.json") \
                and not f.name.startswith("hand_guitar"):
            shutil.copy2(f, dest / f.name)


def fingerprint(folder, flag: str) -> str:
    h = hashlib.md5(flag.encode())
    for f in sorted(folder.glob("*")):
        if f.suffix in (".onnx", ".json") and not f.name.endswith(".trained.json"):
            if flag == "1" or not f.name.startswith("hand_guitar"):
                h.update(f.name.encode() + f.read_bytes())
    for name in ("chcompanion/autochart/hand.py", "chcompanion/autochart/fretv2.py",
                 "chcompanion/autochart/pitched.py", "scripts/autochart/fret_diagnostics.py",
                 "scripts/autochart/eval_styles.py"):
        path = K.APP / name
        h.update(path.read_bytes() if path.is_file() else b"-")
    return h.hexdigest()


def prepare() -> None:
    if not (BASE / V2_MODEL).is_file():
        raise SystemExit(f"{BASE / V2_MODEL} is missing: run frets_v2_all.bat first")
    copy_arm(BASE, NEW_ARM)
    (OUT / "hand").mkdir(parents=True, exist_ok=True)
    cached = {name: len(list((K.CACHE / name).glob("*.fret*-guitar.npz"))) for name in ("corpus", "corpus_extra")}
    if not cached["corpus"]:
        raise SystemExit("no cached guitar fret examples in work/cache/corpus: run train_generator first")
    # the training step runs again when the data, the choice of data or the fret model changes
    K.write_json(OUT / "hand" / "data.txt", {**cached, "v2": md5(BASE / V2_MODEL),
                                             "extra": os.environ.get("CHC_AC_FRETS_V2_EXTRA") or "auto"})
    K.log(f"arm copied from {BASE.name}; cached guitar fret files: {cached}")


def score(arm: str, kind: str, script: list) -> dict:
    """Run an evaluation with one arm's files; reused while they and the code are unchanged."""
    folder, flag = ARMS[arm]
    path, mark = OUT / "hand" / f"{arm}_{kind}.json", OUT / "hand" / f"{arm}_{kind}.models"
    stamp = fingerprint(folder, flag)
    if path.is_file() and mark.is_file() and mark.read_text() == stamp:
        return json.loads(path.read_text(encoding="utf-8"))
    from evaluate import run
    env = dict(os.environ, CHC_AUTOCHART_NETS=str(folder), CHC_AUTOCHART_HAND=flag, CHC_AUTOCHART_FRETS_V2="1",
               CHC_AC_COMMUNITY="0", CHC_AC_OFFICIAL_EXTRA="0",
               CHC_AUTOCHART_CONVENTIONS=str(folder / "conventions.json"),
               WINKIT_REDUCER=str(folder / "reducer.json"), WINKIT_HOPO=str(folder / "hopo.json"),
               WINKIT_STARPOWER=str(folder / "starpower.json"), WINKIT_DENSITY_REF=str(folder / "density_ref.json"))
    env.pop("CHC_AC_OUT", None)         # an evaluation writes nothing into the arms
    K.status(step=f"A/B hand: {arm} {kind}")
    run([str(K.HERE / "eval_one.py"), "sep", *script, "--json", str(path)], env)
    mark.write_text(stamp)
    return json.loads(path.read_text(encoding="utf-8"))


def report(outcome: dict, songs: int, trained: dict, tuned: dict, diags: dict) -> str:
    lines = [f"== lead guitar: fret v2 alone vs with the hand position step, dev, separated stems "
             f"({time.strftime('%Y-%m-%d %H:%M')})",
             f"songs: {songs}; hand training: {trained or 'no record'}",
             "tuned setting: " + ", ".join(f"{k} {tuned[k]}" for k in GRID if k in tuned)
             + f" ({tuned.get('allowed', '?')} of {tuned.get('tried', '?')} settings within the guard)",
             f"\n{'Expert, full generator':34}{'v2':>9}{'+hand':>9}{'change':>9}"]

    def table(rows):
        for label, a, b in rows:
            lines.append(f"{label:34}{a:9.3f}{b:9.3f}{b - a:+9.3f}")

    for part in ("accuracy", "style"):
        table((k, a, outcome[part]["hand"][k]) for k, a in outcome[part]["v2"].items())
    for mode, title in (("full", "full generator"), ("chart", "official notes given")):
        a, b = (diags[arm]["modes"][mode]["expert"] for arm in ARMS)
        if mode == "chart":
            lines.append(f"\n{'Expert, ' + title:34}")
            table((k, a[k], b[k]) for k in ("exact", "root", "contour", "chord_shape", "hand_error"))
        table([(f"hand bias ({title})", a["hand_bias"], b["hand_bias"])])
    lines += [f"\ngrammar violations (with hand): {outcome['violations']}",
              "gains: " + (", ".join(outcome["gains"]) or "none"),
              "down by more than 0.005: " + (", ".join(f"{k} {v:+.4f}" for k, v in outcome["fell"].items())
                                             or "none"),
              "overcharting: " + ("; ".join(outcome["over"]) or "none"),
              "drift: " + ("; ".join(outcome["drifted"]) or "none"),
              f"\nVERDICT: {outcome['verdict']}"]
    return "\n".join(lines)


def compare() -> None:
    if not (NEW_ARM / MODEL).is_file() or not (NEW_ARM / "hand_guitar.trained.json").is_file():
        raise SystemExit(f"{NEW_ARM / MODEL} was not trained")
    import fret_diagnostics as FD
    results = {}
    for arm in ARMS:
        styles = score(arm, "styles", ["eval_styles", "dev", "--mode", "sep", "--styles", "hybrid",
                                       "--instruments", "guitar"])
        results[arm] = (styles, score(arm, "diagnostics", ["fret_diagnostics", "dev"]))
    diags = {a: r[1] for a, r in results.items()}
    songs = {arm: d["songs"] for arm, d in diags.items()}
    if songs["v2"] != songs["hand"] or not songs["v2"]:
        raise SystemExit(f"the arms were not scored on the same songs: {songs}")
    if [(d["fret_model"], d["hand_model"]) for d in (diags["v2"], diags["hand"])] != [("v2", False), ("v2", True)]:
        raise SystemExit("an arm did not use its models; see the log")
    outcome = judge(results["v2"], results["hand"])
    trained = json.loads((NEW_ARM / "hand_guitar.trained.json").read_text())
    tuned = json.loads((NEW_ARM / "hand_guitar.json").read_text())
    text = report(outcome, songs["v2"], trained, tuned, diags)
    text += "".join(f"\n\n[{arm}]\n{FD.summary(diags[arm])}" for arm in ARMS)
    K.write_json(OUT / "compare_hand.json", {**outcome, "songs": songs["v2"], "trained": trained,
                                             "tuned": tuned, "diagnostics": diags})
    (OUT / "compare_hand.txt").write_text(text + "\n", encoding="utf-8")
    print(text, flush=True)
    K.log(f"wrote ab_out/compare_hand.txt: {outcome['verdict']}")


def main(argv: list | None = None) -> None:
    mode = (argv if argv is not None else sys.argv[1:] or ["compare"])[0]
    K.environment(os.environ.get("CHC_AC_DEVICE") or "cuda")
    if mode == "tune":          # this process runs the models itself: point it at the new arm first
        os.environ.update(CHC_AC_OUT=str(NEW_ARM), CHC_AUTOCHART_NETS=str(NEW_ARM),
                          CHC_AUTOCHART_CONVENTIONS=str(NEW_ARM / "conventions.json"))
    K.import_app()
    if mode == "prepare":
        prepare()
    elif mode == "tune":
        tune()
    elif mode == "compare":
        compare()
    else:
        raise SystemExit("prepare, tune or compare")


if __name__ == "__main__":
    main()
