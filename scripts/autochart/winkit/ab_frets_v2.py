"""A/B of the lead guitar fret model: v1 against the v2 sequence model, everything else identical.

    python ab_frets_v2.py prepare      copy the arms from models_ab_official (which is only read)
    python ab_frets_v2.py diagnose     fret_diagnostics of the base arm (before anything is trained)
    python ab_frets_v2.py compare      both arms on dev (separated stems), the shipped "hybrid" style

Arms: models_ab_frets_v2_base (CHC_AUTOCHART_FRETS_V2=0) and models_ab_frets_v2 (=1). Output:
ab_out/compare_frets_v2.txt and .json.

Verdict (the owner's rules), lead guitar Expert: "reject" only for a grammar violation or NPS / chord share /
fret change rate / big-jump share more than 20 % above the base arm; else "no accuracy gain" unless (exact
lane up 0.01 or contour agreement up 0.02) with no accuracy measure down by more than 0.005; else "accepted
with drift" (listed) or "pass".
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time

import common as K

BASE, NEW_ARM, SOURCE = (K.ROOT / "models_ab_frets_v2_base", K.ROOT / "models_ab_frets_v2",
                         K.ROOT / "models_ab_official")
OUT = K.ROOT / "ab_out"
MODEL = "fret_guitar_v2.onnx"
ARMS = {"base": (BASE, "0"), "v2": (NEW_ARM, "1")}
KEY = "hybrid-vs-all guitar expert"
LANES, CONTOUR, DROP = 0.01, 0.02, 0.005
STYLE = (("nps", "NPS"), ("chord", "chord share"), ("change", "fret change rate"), ("big", "big-jump share"),
         ("frets_2bar", "distinct frets per 2 bars"))
# label -> +1 if higher is better, -1 if lower is
ACCURACY = {"exact lane": 1, "chord-shape agreement": 1, "contour agreement": 1, "hand-position error": -1,
            "onset F": 1}


def measures(styles: dict, diag: dict) -> tuple:
    """(accuracy, style) figures of one arm, lead guitar Expert."""
    if KEY not in styles.get("parts", {}) or "expert" not in diag.get("modes", {}).get("full", {}):
        raise ValueError("no lead guitar result in one arm: cannot judge")
    row, full = styles["parts"][KEY], diag["modes"]["full"]["expert"]
    accuracy = {"exact lane": row["lanes"], "chord-shape agreement": full["chord_shape"],
                "contour agreement": full["contour"], "hand-position error": full["hand_error"],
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
    gains = [k for k, need in (("exact lane", LANES), ("contour agreement", CONTOUR)) if change[k] >= need - 1e-9]
    result = SG.judge({k: (style_a[k], style_b[k]) for k in style_a}, violations(new[0]),
                      bool(gains) and not fell)
    return {"verdict": result["status"], "adopt": result["status"] in SG.ACCEPTED, "change": change,
            "gains": gains, "fell": fell, "over": result["over"], "drifted": result["drifted"],
            "violations": violations(new[0]), "accuracy": {"base": a, "v2": b},
            "style": {"base": style_a, "v2": style_b}}


# ---------------------------------------------------------------- arms

def copy_arm(source, dest) -> None:
    """``dest`` := the models and tables of ``source``, without any trained v2 (our own folders only)."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in source.iterdir():
        if f.suffix in (".onnx", ".json") and not f.name.endswith(".trained.json") and f.name != MODEL:
            shutil.copy2(f, dest / f.name)


def fingerprint(folder, flag: str) -> str:
    h = hashlib.md5(flag.encode())
    for f in sorted(folder.glob("*")):
        if f.suffix in (".onnx", ".json") and not f.name.endswith(".trained.json"):
            if flag == "1" or f.name != MODEL:
                h.update(f.name.encode() + f.read_bytes())
    for name in ("fretv2.py", "pitched.py"):
        path = K.APP / "chcompanion" / "autochart" / name
        h.update(path.read_bytes() if path.is_file() else b"-")
    return h.hexdigest()


def prepare() -> None:
    if not (SOURCE / "guitar.pt").is_file():
        raise SystemExit(f"{SOURCE} has no trained guitar net: run ab_community.bat first")
    copy_arm(SOURCE, BASE)
    copy_arm(BASE, NEW_ARM)
    (OUT / "frets_v2").mkdir(parents=True, exist_ok=True)
    cached = {name: len(list((K.CACHE / name).glob("*.fret*-guitar.npz"))) for name in ("corpus", "corpus_extra")}
    if not cached["corpus"]:
        raise SystemExit("no cached guitar fret examples in work/cache/corpus: run train_generator first")
    # the training step runs again when the data or the choice of data changes
    K.write_json(OUT / "frets_v2" / "data.txt",
                 {**cached, "extra": os.environ.get("CHC_AC_FRETS_V2_EXTRA") or "auto"})
    K.log(f"arms copied from {SOURCE.name}; cached guitar fret files: {cached}")


def score(arm: str, kind: str, script: list) -> dict:
    """Run an evaluation with one arm's files; reused while they and the code are unchanged."""
    folder, flag = ARMS[arm]
    path, mark = OUT / "frets_v2" / f"{arm}_{kind}.json", OUT / "frets_v2" / f"{arm}_{kind}.models"
    stamp = fingerprint(folder, flag)
    if path.is_file() and mark.is_file() and mark.read_text() == stamp:
        return json.loads(path.read_text(encoding="utf-8"))
    from evaluate import run
    env = dict(os.environ, CHC_AC_OUT=str(folder), CHC_AUTOCHART_NETS=str(folder), CHC_AUTOCHART_FRETS_V2=flag,
               CHC_AC_COMMUNITY="0", CHC_AC_OFFICIAL_EXTRA="0",
               CHC_AUTOCHART_CONVENTIONS=str(folder / "conventions.json"),
               WINKIT_REDUCER=str(folder / "reducer.json"), WINKIT_HOPO=str(folder / "hopo.json"),
               WINKIT_STARPOWER=str(folder / "starpower.json"), WINKIT_DENSITY_REF=str(folder / "density_ref.json"))
    K.status(step=f"A/B frets v2: {arm} {kind}")
    run([str(K.HERE / "eval_one.py"), "sep", *script, "--json", str(path)], env)
    mark.write_text(stamp)
    return json.loads(path.read_text(encoding="utf-8"))


def diagnostics(arm: str) -> dict:
    result = score(arm, "diagnostics", ["fret_diagnostics", "dev"])
    import fret_diagnostics as FD
    print(f"\n[{arm}]\n{FD.summary(result)}", flush=True)
    return result


def report(outcome: dict, songs: int, trained: dict) -> str:
    lines = [f"== lead guitar frets: v1 (base) vs v2, dev, separated stems ({time.strftime('%Y-%m-%d %H:%M')})",
             f"songs: {songs}; v2 training: {trained or 'no record'}",
             f"\n{'Expert':34}{'base':>9}{'v2':>9}{'change':>9}"]
    for table in ("accuracy", "style"):
        for label, a in outcome[table]["base"].items():
            b = outcome[table]["v2"][label]
            lines.append(f"{label:34}{a:9.3f}{b:9.3f}{b - a:+9.3f}")
    lines += [f"\ngrammar violations (v2): {outcome['violations']}",
              "gains: " + (", ".join(outcome["gains"]) or "none"),
              "down by more than 0.005: " + (", ".join(f"{k} {v:+.4f}" for k, v in outcome["fell"].items())
                                             or "none"),
              "overcharting: " + ("; ".join(outcome["over"]) or "none"),
              "drift: " + ("; ".join(outcome["drifted"]) or "none"),
              f"\nVERDICT: {outcome['verdict']}"]
    return "\n".join(lines)


def compare() -> None:
    if not (NEW_ARM / MODEL).is_file() or not (NEW_ARM / "fret_guitar_v2.trained.json").is_file():
        raise SystemExit(f"{NEW_ARM / MODEL} was not trained")
    results = {}
    for arm in ARMS:
        styles = score(arm, "styles", ["eval_styles", "dev", "--mode", "sep", "--styles", "hybrid",
                                       "--instruments", "guitar"])
        results[arm] = (styles, diagnostics(arm))
    songs = {arm: r[1]["songs"] for arm, r in results.items()}
    if songs["base"] != songs["v2"] or not songs["base"]:
        raise SystemExit(f"the arms were not scored on the same songs: {songs}")
    if (results["base"][1]["fret_model"], results["v2"][1]["fret_model"]) != ("v1", "v2"):
        raise SystemExit("an arm did not use its fret model; see the log")
    outcome = judge(results["base"], results["v2"])
    trained = json.loads((NEW_ARM / "fret_guitar_v2.trained.json").read_text())
    text = report(outcome, songs["base"], trained)
    import fret_diagnostics as FD
    text += "".join(f"\n\n[{arm}]\n{FD.summary(results[arm][1])}" for arm in ARMS)
    K.write_json(OUT / "compare_frets_v2.json", {**outcome, "songs": songs["base"], "trained": trained,
                                                 "diagnostics": {a: r[1] for a, r in results.items()}})
    (OUT / "compare_frets_v2.txt").write_text(text + "\n", encoding="utf-8")
    print(text, flush=True)
    K.log(f"wrote ab_out/compare_frets_v2.txt: {outcome['verdict']}")


def main(argv: list | None = None) -> None:
    mode = (argv if argv is not None else sys.argv[1:] or ["compare"])[0]
    K.environment(os.environ.get("CHC_AC_DEVICE") or "cuda")
    K.import_app()
    if mode == "prepare":
        prepare()
    elif mode == "diagnose":
        diagnostics("base")
    elif mode == "compare":
        compare()
    else:
        raise SystemExit("prepare, diagnose or compare")


if __name__ == "__main__":
    main()
