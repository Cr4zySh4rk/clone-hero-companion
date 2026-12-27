"""A/B of the whole generator: the official-only models against ones also trained on the extra official charts.

    python ab_extra.py preflight    before training the extra arm (nothing of the base arm is retrained)
    python ab_extra.py compare      both arms on dev (separated stems), the shipped "hybrid" style

Base arm: models_ab_official as it is (timing nets and tuned conventions of ab_community.bat; its other files).
It is evaluated from a copy, models_ab_extra_base; a file missing there is taken from models_new and said so.
Extra arm: models_ab_extra. models_new, models_ab_official and the shipped models are only read.
Output: ab_out/compare_extra.txt and .json.

Verdict (the owner's rules): "reject" for a grammar violation or for NPS / chord share / fret change rate /
big-jump share more than 20 % above the base arm; else "no accuracy gain" unless (mean Expert onset F up 0.005,
or mean exact lanes up 0.01, or mean reducer F up 0.01) with no accuracy figure down by more than 0.005; else
"accepted with drift" (listed) or "pass".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time

import common as K

INSTRUMENTS = ("drums", "bass", "guitar")
PITCHED = ("bass", "guitar")
DIFFS = ("expert", "hard", "medium", "easy")
NETS = ("beat", *INSTRUMENTS)
FILES = (*(f"{n}.onnx" for n in NETS), "conventions.json", "fret_bass.onnx", "fret_guitar.onnx", "reducer.json",
         "hopo.json", "starpower.json", "density_ref.json", "rhythm_weave.json")
EXTRA_STEPS = ("ox_conventions", "ox_beat", "ox_drums", "ox_bass", "ox_guitar", "ox_frets", "ox_reducer",
               "ox_hopo", "ox_starpower", "ox_density", "ox_tune")
GAINS = {"mean Expert onset F": 0.005, "mean exact lanes": 0.01, "mean reducer F": 0.01}
DROP = 0.005
OUT = K.ROOT / "ab_out"
BASE, EXTRA, SOURCE = K.ROOT / "models_ab_extra_base", K.ROOT / "models_ab_extra", K.ROOT / "models_ab_official"
STYLE = (("nps", "NPS"), ("chord", "chord share"), ("change", "fret change rate"), ("big", "big-jump share"),
         ("frets_2bar", "distinct frets per 2 bars"), ("open", "open share"), ("sus", "sustain share"))


# ---------------------------------------------------------------- preflight

def logged_args(log: str, step: str) -> list:
    """The arguments of the last run of ``step`` in a pipeline log (after the script), or []."""
    lines = re.findall(rf"^=== .*? {re.escape(step)}: (.*)$", log, re.M)
    if not lines:
        return []
    m = re.search(r"train_nets\.py\"?\s+(.*)$", lines[-1])
    return m.group(1).split() if m else []


def compose_base(source=None, new=None, shipped=None, dest=None) -> list:
    """Copy the base arm into ``dest`` -> notes on where its files come from."""
    source, new, shipped, dest = source or SOURCE, new or K.NEW, shipped or K.SHIPPED, dest or BASE
    dest.mkdir(parents=True, exist_ok=True)
    notes, same = [], []
    for name in FILES:
        net = name[:-5] if name.endswith(".onnx") and name[:-5] in NETS else None
        # an arm starts as a copy of the shipped models: a timing net without its checkpoint was never trained
        ok = (source / name).is_file() and (not net or (source / f"{net}.pt").is_file())
        path = source / name if ok else new / name
        if not ok:
            notes.append(f"base {name}: not in models_ab_official, taken from models_new")
            if not path.is_file():
                raise SystemExit(f"base {name}: neither in models_ab_official nor in models_new")
        shutil.copy2(path, dest / name)
        if (shipped / name).is_file() and (shipped / name).read_bytes() == path.read_bytes():
            same.append(name)
    if same:
        notes.append("base files identical to the shipped models: " + ", ".join(same))
    return notes


def preflight() -> None:
    notes = compose_base()
    cfg = json.loads((K.HERE / "commands.json").read_text(encoding="utf-8"))
    log = K.LOGS / "ab_community.log"
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    steps = {s["name"]: s for s in cfg["jobs"]["ab_official_extra"]}
    for net in NETS:
        then = logged_args(text, f"ab_official_{net}")
        if not then:
            notes.append(f"no logged command of ab_official_{net}: settings not verified")
            continue
        tokens = steps[f"ox_{net}"]["cmd"]
        now = []
        for t in tokens[tokens.index("{app}/scripts/autochart/train_nets.py") + 1:]:
            if t == "{EXTRA_TRAIN}":
                now += K.knob("EXTRA_TRAIN").split()
            else:
                now.append(re.sub(r"\{(\w+)\}", lambda m: str(K.knob(m.group(1))), t))
        if now != then:
            raise SystemExit(f"{net}: the base arm was trained with {then}, the extra arm would use {now}. "
                             "Make settings.bat match and run again.")
    songs = re.findall(r"^beat: (\d+) training songs", text, re.M)
    have = sum(not p.stem.startswith("com-") for p in (K.CACHE / "corpus").glob("*.json"))
    if songs and int(songs[0]) != have:
        notes.append(f"the official cache has {have} songs now; the base beat net started with {songs[0]}")
    if not (K.DATA / "official_extra" / "manifest.json").is_file():
        raise SystemExit("no data/official_extra/manifest.json: run fetch_official_extra.py first")
    OUT.mkdir(parents=True, exist_ok=True)
    K.write_json(OUT / "compare_extra_notes.json", notes)
    for n in notes:
        K.log(n)


# ---------------------------------------------------------------- the rules (pure)

def accuracy(gen: dict, styles: dict) -> dict:
    """label -> accuracy figure of one arm. ``gen``: eval_generate, ``styles``: eval_styles (hybrid)."""
    out = {}
    for inst in INSTRUMENTS:
        key = f"hybrid-vs-all {inst} expert"
        if key not in styles["parts"]:
            raise ValueError(f"no {inst} result in one arm: cannot judge")
        out[f"onset F {inst} expert"] = styles["parts"][key]["F"]
        out[f"lanes {inst}"] = styles["parts"][key]["lanes"]
        for diff in DIFFS[1:]:
            row = gen.get(f"all/{inst}-{diff}-from-official-expert")
            if row:
                out[f"reducer F {inst} {diff}"] = row["onset_F"]
    return out


def violations(gen: dict, styles: dict) -> int:
    broken = sum(v for k, counts in styles["violations"].items() if k.startswith("hybrid ") and k.endswith(" out")
                 for name, v in counts.items() if name != "notes")
    return broken + gen.get("violations", {}).get("output", 0)


def guard(base: dict, extra: dict) -> dict:
    """label -> (base, extra) of the style measures: NPS at every difficulty, the rest on Expert."""
    out = {}
    for inst in INSTRUMENTS:
        for diff in DIFFS:
            key = f"hybrid-vs-all {inst} {diff}"
            a, b = base["parts"].get(key), extra["parts"].get(key)
            if not a or not b:
                continue
            for name, label in STYLE:
                if name in a and name in b and (diff == "expert" or name == "nps"):
                    out[(inst, diff, label)] = (a[name], b[name])
    return out


def judge(base: tuple, extra: tuple) -> dict:
    """``base`` / ``extra``: (eval_generate result, eval_styles result)."""
    import style_guard as SG
    a, b = accuracy(*base), accuracy(*extra)
    if set(a) != set(b):
        raise ValueError("the arms have different results: cannot judge")
    means = {}
    for label, prefix, names in (("mean Expert onset F", "onset", ("expert",)), ("mean exact lanes", "lanes", PITCHED),
                                 ("mean reducer F", "reducer", DIFFS[1:])):
        if prefix == "onset":
            va, vb = ([f[f"onset F {i} expert"] for i in INSTRUMENTS] for f in (a, b))
        elif prefix == "lanes":
            va, vb = ([f[f"lanes {i}"] for i in names] for f in (a, b))
        else:
            va, vb = ([v for k, v in sorted(f.items()) if k.startswith("reducer")] for f in (a, b))
        means[label] = round(sum(vb) / max(len(vb), 1) - sum(va) / max(len(va), 1), 4)
    gains = [k for k, v in means.items() if v >= GAINS[k] - 1e-9]
    fell = {k: round(b[k] - a[k], 4) for k in a if b[k] - a[k] < -DROP - 1e-9}
    over, drifted = [], []
    for (inst, diff, label), (x, y) in guard(base[1], extra[1]).items():
        state = SG.drift(label, x, y)
        if state != "ok":
            (over if state == "over" else drifted).append(f"{inst} {diff} {label} {x:.3f} -> {y:.3f}")
    broken = violations(*extra)
    if broken:
        over.append(f"{broken} grammar violations")
    status = SG.REJECT if over else SG.NO_GAIN if not gains or fell else SG.DRIFT if drifted else SG.PASS
    return {"verdict": status, "adopt": status in SG.ACCEPTED, "mean_change": means, "gains": gains,
            "fell": fell, "over": over, "drifted": drifted, "violations": broken}


# ---------------------------------------------------------------- compare

def fingerprint(folder) -> str:
    h = hashlib.md5()
    for name in FILES:
        h.update((folder / name).read_bytes() if (folder / name).is_file() else b"-")
    return h.hexdigest()


def score(folder, arm: str, kind: str, script: list) -> dict:
    """Run an evaluation with one arm's files; reused while they are unchanged."""
    path, mark = OUT / f"extra_{arm}_{kind}.json", OUT / f"extra_{arm}_{kind}.models"
    stamp = fingerprint(folder)
    if path.is_file() and mark.is_file() and mark.read_text() == stamp:
        return json.loads(path.read_text(encoding="utf-8"))
    from evaluate import run
    env = dict(os.environ, CHC_AC_OUT=str(folder), CHC_AUTOCHART_NETS=str(folder), CHC_AC_COMMUNITY="0",
               CHC_AC_OFFICIAL_EXTRA="0", CHC_AUTOCHART_CONVENTIONS=str(folder / "conventions.json"),
               WINKIT_REDUCER=str(folder / "reducer.json"), WINKIT_HOPO=str(folder / "hopo.json"),
               WINKIT_STARPOWER=str(folder / "starpower.json"), WINKIT_DENSITY_REF=str(folder / "density_ref.json"))
    K.status(step=f"A/B extra {arm} {kind}")
    run([str(K.HERE / "eval_one.py"), "sep", *script, "--json", str(path)], env)
    mark.write_text(stamp)
    return json.loads(path.read_text(encoding="utf-8"))


def table(base: tuple, extra: tuple) -> list:
    lines = [f"{'':44}{'base':>9}{'extra':>9}{'change':>9}"]

    def row(label, x, y):
        lines.append(f"{label:44}{x:9.3f}{y:9.3f}{y - x:+9.3f}")

    def block(title, a, b, keys):
        lines.append(f"\n-- {title}")
        for key, name, label in keys:
            x, y = a.get(key, {}).get(name), b.get(key, {}).get(name)
            if x is not None and y is not None:
                row(label, x, y)

    styles = (base[1]["parts"], extra[1]["parts"])
    parts = [(i, d) for i in INSTRUMENTS for d in DIFFS]
    block("onset F (hybrid)", *styles, [(f"hybrid-vs-all {i} {d}", "F", f"{i} {d}") for i, d in parts])
    block("exact lanes (hybrid)", *styles, [(f"hybrid-vs-all {i} {d}", "lanes", f"{i} {d}") for i, d in parts])
    block("reducer F (official Expert in)", base[0], extra[0],
          [(f"all/{i}-{d}-from-official-expert", "onset_F", f"{i} {d}") for i, d in parts if d != "expert"])
    block("beats", base[0], extra[0], [("all/beat", n, n) for n in ("beat_F", "downbeat_F", "tempo_acc")])
    block("star power (Expert)", base[0].get("starpower", {}), extra[0].get("starpower", {}),
          [(i, n, f"{i} {n}") for i in INSTRUMENTS for n in ("sp_gain", "sp_gain_ref", "count_ratio", "IoU")])
    block("sustains (hybrid)", *styles,
          [(f"hybrid-vs-all {i} {d}", n, f"{i} {d} {n}") for i in PITCHED for d in DIFFS
           for n in ("sus", "sus_len", "sus_P", "sus_R", "sus_F")])
    block("style (hybrid)", *styles,
          [(f"hybrid-vs-all {i} {d}", n, f"{i} {d} {label}") for i, d in parts for n, label in STYLE if n != "sus"])
    return lines


def check_trained() -> None:
    """The extra arm starts as a copy of the shipped models: never judge a file that was not trained."""
    path = K.WORK / "steps.json"
    state = json.loads(path.read_text()) if path.is_file() else {}
    missing = [s for s in EXTRA_STEPS if s not in state]
    missing += [f"{n}.pt" for n in NETS if not (EXTRA / f"{n}.pt").is_file()]
    if missing:
        raise SystemExit(f"the extra arm is not fully trained: {', '.join(missing)}")


def compare() -> None:
    check_trained()
    results = {}
    for arm, folder in (("base", BASE), ("extra", EXTRA)):
        gen = score(folder, arm, "generate", ["eval_generate", "dev", "--mode", "sep", "--chain"])
        styles = score(folder, arm, "styles", ["eval_styles", "dev", "--mode", "sep", "--styles", "hybrid",
                                               "--instruments", *INSTRUMENTS])
        results[arm] = (gen, styles)
    songs = {arm: r[0].get("songs") for arm, r in results.items()}
    if songs["base"] != songs["extra"]:
        raise SystemExit(f"the arms were not scored on the same songs: {songs}")
    outcome = judge(results["base"], results["extra"])
    notes_path = OUT / "compare_extra_notes.json"
    notes = json.loads(notes_path.read_text(encoding="utf-8")) if notes_path.is_file() else []
    report = K.DATA / "official_extra" / "check_report.json"
    data = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
    lines = [f"== official only (base) vs + extra official charts, dev, separated stems "
             f"({time.strftime('%Y-%m-%d %H:%M')})",
             f"songs: {songs['base']}; extra charts: {data.get('kept')} {data.get('by_style', '')}",
             *(f"note: {n}" for n in notes), *table(*(results[a] for a in ("base", "extra"))),
             f"\ngrammar violations (extra arm): {outcome['violations']}",
             "mean changes: " + ", ".join(f"{k} {v:+.4f}" for k, v in outcome["mean_change"].items()),
             "down by more than 0.005: " + (", ".join(f"{k} {v:+.4f}" for k, v in outcome["fell"].items()) or "none"),
             "overcharting: " + ("; ".join(outcome["over"]) or "none"),
             "drift: " + ("; ".join(outcome["drifted"]) or "none"),
             f"\nVERDICT: {outcome['verdict']}"]
    text = "\n".join(lines)
    K.write_json(OUT / "compare_extra.json", {**outcome, "notes": notes, "songs": songs["base"],
                                              "base": results["base"], "extra": results["extra"]})
    (OUT / "compare_extra.txt").write_text(text + "\n", encoding="utf-8")
    print(text, flush=True)
    K.log(f"wrote ab_out/compare_extra.txt: {outcome['verdict']}")


def main(argv: list | None = None) -> None:
    mode = (argv if argv is not None else sys.argv[1:] or ["compare"])[0]
    K.environment(os.environ.get("CHC_AC_DEVICE") or "cuda")
    K.import_app()
    if mode not in ("preflight", "compare"):
        raise SystemExit("preflight or compare")
    {"preflight": preflight, "compare": compare}[mode]()


if __name__ == "__main__":
    main()
