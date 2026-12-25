"""Score the new models against the shipped ones and print a comparison.

    evaluate.bat            dev songs (use these while iterating)
    evaluate.bat final      the final set: once per model you intend to ship
    evaluate.bat rhythm     lead/rhythm split (evaluation only)

"shipped" = the baseline models (git tag autochart-baseline-1, in models_baseline/) on stems from the app's
current separator (htdemucs); "new" = models_new/ on stems from the separator chosen by the separate job;
"untuned" = new nets with the thresholds from before tune.py (keep the tuned ones only if they beat these).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import common as K

KEYS = ("beat_F", "downbeat_F", "onset_F", "lane_acc", "motion", "exact_pads", "cymbal_acc")
SIDES = ("shipped", "new")
BASELINE = K.ROOT / "models_baseline" if (K.ROOT / "models_baseline").is_dir() else K.SHIPPED
UNTUNED = K.NEW / "conventions.before-tune.json"


def env_of(side: str) -> dict:
    env = dict(os.environ)
    models = BASELINE if side == "shipped" else K.NEW
    if side == "shipped":
        env.pop("CHC_AC_OUT", None)
    else:
        env["CHC_AC_OUT"] = str(K.NEW)
    env.update(CHC_AUTOCHART_NETS=str(models), WINKIT_REDUCER=str(models / "reducer.json"),
               CHC_AUTOCHART_CONVENTIONS=str(UNTUNED if side == "untuned" else models / "conventions.json"))
    return env


def run(cmd: list, env: dict) -> str:
    r = subprocess.run([sys.executable, "-u", *cmd], env=env, cwd=K.APP, capture_output=True, encoding="utf-8",
                       errors="replace")
    if r.returncode:
        K.log(f"FAIL {' '.join(cmd)}\n{r.stdout[-1500:]}\n{r.stderr[-3000:]}")
        raise SystemExit("an evaluation run failed")
    return r.stdout


def main() -> None:
    split = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("EVAL_SPLIT") or "dev"
    K.environment(os.environ.get("CHC_AC_DEVICE") or "cuda")
    K.import_app()
    import gen_data  # noqa: F401  - creates models_new from the shipped models on first use
    folder = K.WORK / "eval" / split
    folder.mkdir(parents=True, exist_ok=True)
    lines = [f"== {split}: shipped vs new ({time.strftime('%Y-%m-%d %H:%M')})"]
    sepdir = {"shipped": "sep_shipped", "new": "sep", "untuned": "sep"}
    if split == "rhythm":
        for mode in ("true", "sep"):
            for side in SIDES:
                K.status(step=f"rhythm {side} {mode}")
                out = run([str(K.HERE / "eval_one.py"), sepdir[side], "eval_split", "--mode", mode], env_of(side))
                lines += [f"\n-- {side}, {mode} stems", out.strip()]
    else:
        for mode in ("true", "sep"):
            results = {}
            sides = list(SIDES)
            if UNTUNED.is_file() and UNTUNED.read_text() != (K.NEW / "conventions.json").read_text():
                sides.append("untuned")
            for side in sides:
                K.status(step=f"{split} {side} {mode} stems")
                out = folder / f"{side}_{mode}.json"
                run([str(K.HERE / "eval_one.py"), sepdir[side], "eval_generate", split, "--mode", mode, "--chain",
                     "--json", str(out)], env_of(side))
                results[side] = json.loads(out.read_text())
            lines += [f"\n-- {mode} stems (songs: {results['new'].get('songs')})",
                      f"{'':42}" + "".join(f"{s:>9}" for s in sides) + "  new-shipped"]
            for row in sorted(k for k in results["new"] if k != "songs"):
                for key in KEYS:
                    values = [results[s].get(row, {}).get(key) for s in sides]
                    if values[0] is None or values[1] is None:
                        continue
                    lines.append(f"{row + ' ' + key:42}" + "".join(f"{v:9.3f}" if v is not None else f"{'-':>9}"
                                                                   for v in values) + f"{values[1] - values[0]:+13.3f}")
        # the difficulty reducer on its own (official Expert in, scored against official lower levels)
        ext = str(K.DATA / "external")
        script = str(K.APP / "scripts" / "autochart" / "train_reducer.py")
        for side in SIDES:
            K.status(step=f"reducer {side}")
            model = (BASELINE if side == "shipped" else K.NEW) / "reducer.json"
            cmd = [script, str(K.DATA / "charts"), "--external", ext, "--out", str(model),
                   "--work", str(folder / f"reducer_{side}"), "--final" if split == "final" else "--reuse"]
            try:
                lines += [f"\n-- reducer alone, {side}", run(cmd, env_of(side)).strip()]
            except SystemExit:
                lines.append("(reducer evaluation failed; see the log)")
    text = "\n".join(lines)
    print(text, flush=True)
    K.OUT.mkdir(parents=True, exist_ok=True)
    (K.OUT / f"compare_{split}.txt").write_text(text + "\n", encoding="utf-8")
    K.log(f"wrote winkit_out/compare_{split}.txt")


if __name__ == "__main__":
    main()
