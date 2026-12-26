"""Official-only against official+community, judged on official test songs.

    python ab_compare.py dev            timing nets: both arms on dev (separated stems); writes the verdict
    python ab_compare.py final          only after a dev verdict, once: the same on the final set
    python ab_compare.py separator      the dev SDR of the two separator fine-tunes
    python ab_compare.py frets-prepare  both fret arms start from the timing A/B's winning nets
    python ab_compare.py frets          fret nets: accuracy and the style guard, per instrument

Arms: models_ab_official / models_ab_community and models_ab_frets_official / ..._community. Neither
models_new nor the shipped models are touched. Output: ab_out/compare.json and compare.txt (timing, with the
fret section appended), compare_frets.json, compare_separator.json, compare_final.json.

Timing verdict: "community better" only if the mean Expert onset F of drums, bass and guitar rises by at
least 0.005 and no instrument falls by more than 0.005.

Fret verdict, per instrument (see style_guard.py): "reject" for a grammar violation in the hybrid output, or
NPS / chord share / fret change rate / big-jump share more than 20 % above the official-only model's; else
"no accuracy gain" unless exact-lane agreement with the official dev charts (Expert) is up by 0.01; else
"accepted with drift" (the drifted measures listed) or "pass".
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time

import common as K

ARMS = ("official", "community")
INSTRUMENTS = ("drums", "bass", "guitar")
PITCHED = ("bass", "guitar")
NETS = ("beat", *INSTRUMENTS)
GAIN, DROP = 0.005, 0.005
LANE_GAIN = 0.01
STYLE = (("chord", "chord share"), ("change", "fret change rate"), ("big", "big-jump share"),
         ("frets_2bar", "distinct frets per 2 bars"), ("nps", "NPS"), ("open", "open share"))
OUT = K.ROOT / "ab_out"
FRET_MARK = "== fret networks"


def arm_dir(arm: str):
    return K.ROOT / f"models_ab_{arm}"


# ---------------------------------------------------------------- the rules (pure)

def verdict(official: dict, community: dict, gain: float = GAIN, drop: float = DROP) -> dict:
    """``official`` / ``community``: eval_generate results."""
    delta = {}
    for inst in INSTRUMENTS:
        key = f"all/{inst}"
        if key not in official or key not in community:
            raise ValueError(f"no {inst} result in one arm: cannot judge")
        delta[inst] = community[key]["onset_F"] - official[key]["onset_F"]
    mean = sum(delta.values()) / len(delta)
    better = mean >= gain - 1e-9 and min(delta.values()) >= -drop - 1e-9
    return {"community_better": better, "verdict": "community better" if better else "not better",
            "mean_expert_onset_F_change": round(mean, 4), "change": {k: round(v, 4) for k, v in delta.items()},
            "rule": f"mean Expert onset F up >= {gain} and no instrument down > {drop}"}


def fret_verdict(official: dict, community: dict) -> dict:
    """``official`` / ``community``: eval_styles results for --styles hybrid. -> {instrument: outcome}."""
    import style_guard as SG
    out = {}
    for inst in PITCHED:
        key = f"hybrid-vs-all {inst} expert"
        if key not in official["parts"] or key not in community["parts"]:
            raise ValueError(f"no {inst} result in one arm: cannot judge")
        a, b = official["parts"][key], community["parts"][key]
        measures = {label: (a[name], b[name]) for name, label in STYLE if name != "open" or inst == "bass"}
        broken = sum(v for k, counts in community["violations"].items()
                     if k.startswith(f"hybrid {inst} ") and k.endswith(" out")
                     for name, v in counts.items() if name != "notes")
        result = SG.judge(measures, broken, b["lanes"] - a["lanes"] >= LANE_GAIN - 1e-9)
        result["lanes"] = {"official": a["lanes"], "community": b["lanes"]}
        result["violations"] = broken
        result["adopt"] = result["status"] in SG.ACCEPTED
        out[inst] = result
    return out


def fret_lines(outcome: dict) -> list:
    lines = []
    for inst, r in outcome.items():
        lines.append(f"\n{inst + ' (Expert)':34}{'official':>10}{'community':>11}{'change':>10}")
        rows = {"exact lane accuracy": {**r["lanes"], "drift": ""}, **r["checks"]}
        for label, c in rows.items():
            a, b = c["official"], c["community"]
            relative = f"{(b - a) / abs(a):+9.1%}" if a else f"{b - a:+9.3f}"
            mark = {"over": "OVERCHARTING", "drift": "drift"}.get(c["drift"], "")
            lines.append(f"{label:34}{a:10.3f}{b:11.3f}{relative:>10}  {mark}".rstrip())
        lines.append(f"grammar violations (community): {r['violations']}")
        why = r["over"] if r["status"] == "reject" else r["drifted"] if r["status"] == "accepted with drift" else []
        lines.append(f"VERDICT {inst} frets: {r['status']}" + (f"  ({', '.join(why)})" if why else ""))
    return lines


# ---------------------------------------------------------------- shared

def rows_of(results: dict) -> list:
    """(label, row, metric) of the timing table."""
    out = [("beat F", "all/beat", "beat_F"), ("downbeat F", "all/beat", "downbeat_F"),
           ("tempo accuracy", "all/beat", "tempo_acc")]
    for inst in INSTRUMENTS:
        for diff in ("expert", "hard", "medium", "easy"):
            key = f"all/{inst}" if diff == "expert" else f"all/{inst}-{diff}"
            out.append((f"{inst} {diff} onset F", key, "onset_F"))
        out.append((f"{inst} expert NPS vs official", f"all/{inst}", "nps_ratio"))
        if inst != "drums":
            out.append((f"{inst} expert lane accuracy", f"all/{inst}", "lane_acc"))
        else:
            out.append(("drums expert exact pads", "all/drums", "exact_pads"))
    return [r for r in out if all(r[2] in results[a].get(r[1], {}) for a in ARMS)]


def table(results: dict) -> tuple:
    metrics, lines = {}, [f"{'':34}{'official':>10}{'community':>11}{'change':>9}"]
    for label, key, name in rows_of(results):
        a, b = (results[arm][key][name] for arm in ARMS)
        metrics[label] = {"official": round(a, 4), "community": round(b, 4), "change": round(b - a, 4)}
        lines.append(f"{label:34}{a:10.3f}{b:11.3f}{b - a:+9.3f}")
    return metrics, lines


def fingerprint(arm: str) -> str:
    h = hashlib.md5()
    for name in (*(f"{n}.onnx" for n in NETS), "conventions.json", "fret_bass.onnx", "fret_guitar.onnx",
                 "reducer.json"):
        path = arm_dir(arm) / name
        h.update(path.read_bytes() if path.is_file() else b"-")
    return h.hexdigest()


def check_trained() -> None:
    """An arm starts as a copy of the shipped models: never judge one that was not trained."""
    for arm in ARMS:
        missing = [n for n in NETS if not (arm_dir(arm) / f"{n}.pt").is_file()]
        if missing:
            raise SystemExit(f"{arm_dir(arm).name}: {', '.join(missing)} not trained; run ab_community.bat")


def score(arm: str, name: str, script: list) -> dict:
    """Run an evaluation script with an arm's models; reused if the models are the same."""
    path = OUT / f"{name}.json"
    mark = OUT / f"{name}.models"
    stamp = fingerprint(arm)
    if path.is_file() and mark.is_file() and mark.read_text() == stamp:
        return json.loads(path.read_text(encoding="utf-8"))
    from evaluate import run
    models = arm_dir(arm)
    env = dict(os.environ, CHC_AC_OUT=str(models), CHC_AUTOCHART_NETS=str(models), CHC_AC_COMMUNITY="0",
               CHC_AUTOCHART_CONVENTIONS=str(models / "conventions.json"),
               WINKIT_REDUCER=str(models / "reducer.json"))
    K.status(step=f"A/B {name}")
    run([str(K.HERE / "eval_one.py"), "sep", *script, "--json", str(path)], env)
    mark.write_text(stamp)
    return json.loads(path.read_text(encoding="utf-8"))


def publish(result: dict, name: str, summary: str) -> None:
    text = result.pop("text")
    K.write_json(OUT / f"{name}.json", result)
    (OUT / f"{name}.txt").write_text(text + "\n", encoding="utf-8")
    print(text, flush=True)
    K.log(f"wrote ab_out/{name}.txt: {summary}")


# ---------------------------------------------------------------- timing

def compare(split: str) -> dict:
    results = {arm: score(arm, f"{arm}_{split}", ["eval_generate", split, "--mode", "sep", "--chain"])
               for arm in ARMS}
    songs = {arm: results[arm].get("songs", {}) for arm in ARMS}
    if songs["official"] != songs["community"] or not all(songs["official"].get(i) for i in INSTRUMENTS):
        raise SystemExit(f"the arms were not scored on the same songs (or on none): {songs}")
    outcome = verdict(results["official"], results["community"])
    metrics, lines = table(results)
    head = f"== {split}: official only vs official+community, separated stems ({time.strftime('%Y-%m-%d %H:%M')})"
    last = f"VERDICT ({split}): {outcome['verdict']}  [{outcome['rule']}; mean change " \
           f"{outcome['mean_expert_onset_F_change']:+.4f}, " \
           + ", ".join(f"{k} {v:+.4f}" for k, v in outcome["change"].items()) + "]"
    beat = metrics.get("beat F", {}).get("change", 0)
    if beat < -DROP:
        lines.append(f"WARNING: beat F fell by {-beat:.3f} (not part of the rule; look before adopting)")
    for inst in INSTRUMENTS:
        m = metrics.get(f"{inst} expert NPS vs official")
        if m and m["community"] > 1.2 * m["official"]:
            lines.append(f"WARNING: {inst} charts over 20 % more notes with community data (overcharting?)")
    return {"split": split, **outcome, "songs": songs["official"], "metrics": metrics,
            "models": {arm: fingerprint(arm) for arm in ARMS},
            "text": "\n".join([head, f"songs: {songs['official']}", *lines, "", last])}


def dev_verdict() -> dict:
    path = OUT / "compare.json"
    if not path.is_file():
        raise SystemExit("no dev verdict yet (ab_out/compare.json): run ab_community.bat first")
    dev = json.loads(path.read_text(encoding="utf-8"))
    if dev["models"] != {arm: fingerprint(arm) for arm in ARMS}:
        raise SystemExit("the models changed since the dev verdict: run ab_community.bat again")
    return dev


def final() -> None:
    dev = dev_verdict()
    if not dev["community_better"] and os.environ.get("AB_FINAL_ANYWAY") != "1":
        raise SystemExit("the dev verdict is 'not better': nothing to ship, so the final set stays unused "
                         "(set AB_FINAL_ANYWAY=1 to look anyway)")
    if (OUT / "compare_final.txt").is_file():
        raise SystemExit("the final set was already used for this A/B: see ab_out/compare_final.txt")
    result = compare("final")
    result["text"] += "\n(Final set: report only. Change nothing because of it; it has been looked at before.)"
    publish(result, "compare_final", result["verdict"])


def separator() -> None:
    tables = {}
    for arm in ARMS:
        path = K.WORK / f"finetune_ab_{arm}" / "done.json"
        if not path.is_file():
            raise SystemExit(f"no {path}: run ab_separator.bat")
        tables[arm] = json.loads(path.read_text())["dev_sdr"]
    stems = sorted(set(tables["official"].get("finetuned", {})) & set(tables["community"].get("finetuned", {})))
    if not stems:
        raise SystemExit("a fine-tune produced no scored checkpoint")
    lines = [f"== separator fine-tune, dev SDR (dB)\n{'':16}{'official':>10}{'community':>11}{'change':>9}"]
    metrics = {}
    for stem in stems:
        a, b = (tables[arm]["finetuned"][stem] for arm in ARMS)
        metrics[stem] = {"official": a, "community": b, "change": round(b - a, 2)}
        lines.append(f"{stem:16}{a:10.2f}{b:11.2f}{b - a:+9.2f}")
    result = "community better" if metrics["charted_mean"]["change"] > 0 else "not better"
    publish({"verdict": result, "metrics": metrics, "text": "\n".join(lines)}, "compare_separator", result)


# ---------------------------------------------------------------- frets

def frets_prepare() -> None:
    """Both fret arms get the same timing nets and conventions: the timing A/B's winner."""
    winner = "community" if dev_verdict()["community_better"] else "official"
    base = f"{winner} {fingerprint(winner)}"
    stamp = OUT / "frets_base.txt"
    if stamp.is_file() and stamp.read_text().split("\n")[0] == base \
            and all(arm_dir(f"frets_{a}").is_dir() for a in ARMS):
        K.log(f"fret arms already start from the {winner} timing nets")
        return
    for arm in ARMS:
        dest = arm_dir(f"frets_{arm}")
        shutil.rmtree(dest, ignore_errors=True)         # our own folder
        dest.mkdir(parents=True)
        for f in arm_dir(winner).iterdir():
            if f.suffix in (".onnx", ".json") and not f.name.endswith(".trained.json"):
                shutil.copy2(f, dest / f.name)
    stamp.write_text(f"{base}\n{time.time()}")            # new content: the fret steps run again
    K.log(f"fret arms start from the {winner} timing nets")


def frets() -> None:
    for arm in ARMS:
        for inst in PITCHED:
            mark = arm_dir(f"frets_{arm}") / f"fret_{inst}.trained.json"
            if not mark.is_file() or bool(json.loads(mark.read_text())["community"]) != (arm == "community"):
                raise SystemExit(f"{mark} is missing or wrong: run ab_frets.bat (with --force if it says done)")
    script = ["eval_styles", "dev", "--mode", "sep", "--styles", "hybrid", "--instruments", *PITCHED]
    results = {arm: score(f"frets_{arm}", f"frets_{arm}_dev", script) for arm in ARMS}
    outcome = fret_verdict(results["official"], results["community"])
    weight = os.environ.get("CHC_AC_COMMUNITY_FRET_WEIGHT") or 0.3
    text = "\n".join([f"{FRET_MARK}: official only vs +community (weight {weight}), hybrid output, dev, "
                      f"separated stems ({time.strftime('%Y-%m-%d %H:%M')})", *fret_lines(outcome)])
    whole = OUT / "compare.txt"
    before = whole.read_text(encoding="utf-8").split(FRET_MARK)[0].rstrip() + "\n\n" if whole.is_file() else ""
    whole.write_text(before + text + "\n", encoding="utf-8")
    publish({"instruments": outcome, "text": text}, "compare_frets",
            ", ".join(f"{i}: {r['status']}" for i, r in outcome.items()))


def main(argv: list | None = None) -> None:
    mode = (argv if argv is not None else sys.argv[1:] or ["dev"])[0]
    K.environment(os.environ.get("CHC_AC_DEVICE") or "cuda")
    K.import_app()
    OUT.mkdir(parents=True, exist_ok=True)
    if mode == "dev":
        check_trained()
        result = compare("dev")
        publish(result, "compare", result["verdict"])
    elif mode in ("final", "separator", "frets", "frets-prepare"):
        {"final": final, "separator": separator, "frets": frets, "frets-prepare": frets_prepare}[mode]()
    else:
        raise SystemExit("dev, final, separator, frets-prepare or frets")


if __name__ == "__main__":
    main()
