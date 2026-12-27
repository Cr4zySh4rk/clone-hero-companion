"""Train models/hopo.json (forced HOPO/strum and tap) from the official charts (needs scikit-learn).

Test-set songs are excluded by title; a tenth of the songs (by md5) is held out to report accuracy
and to choose the tap threshold.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
from density_ref import folder_of, official_charts  # noqa: E402
from train_reducer import export  # noqa: E402
from chcompanion.autochart import chartio, hopo  # noqa: E402


MIN_TAP_PRECISION = 0.6


def song_threshold(ini: dict, res: int) -> int:
    """The natural HOPO gap the official chart itself was made with."""
    given = chartio._ini_int(ini, "hopo_frequency")
    if given:
        return given
    if str(ini.get("eighthnote_hopo", "")).strip().lower() in ("1", "true"):
        return res // 2 + 1
    return res // 3 + 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=hopo.MODEL_PATH)
    args = ap.parse_args()
    from sklearn.ensemble import HistGradientBoostingClassifier
    rng = np.random.default_rng(7)
    train, held = [[], [], []], [[], [], []]
    for style, md5, chart in official_charts():
        ini = chartio.read_song_ini(folder_of(md5))
        out = held if int(md5[:4], 16) % 10 == 0 else train
        for (inst, diff), notes in chart.parts.items():
            if inst == "drums" or len(notes) < 24:
                continue
            state = np.array(hopo.states(notes, song_threshold(ini, chart.resolution)))
            tap = np.array(["tap" in n.flags for n in notes])
            # features must not see the forced flags
            plain = [chartio.Note(n.tick, n.length, n.lanes) for n in notes]
            x = hopo.features(plain, inst, diff, style, chart)
            # keep a share of the rows: the corpus is far bigger than the model needs
            pick = rng.random(len(x)) < (0.12 if out is train else 0.5)
            out[0].append(x[pick])
            out[1].append(state[pick])
            out[2].append(tap[pick])
    x, y, t = (np.concatenate(a) for a in train)
    hx, hy, ht = (np.concatenate(a) for a in held)
    print("rows", len(x), "held", len(hx), "hopo share", y.mean(), "tap share", t.mean(), flush=True)
    kw = dict(learning_rate=0.1, max_leaf_nodes=63, min_samples_leaf=200, early_stopping=False)
    model = HistGradientBoostingClassifier(max_iter=200, **kw).fit(x, y)
    pred = model.predict_proba(hx)[:, 1] >= 0.5
    nat = hx[:, 3] > 0.5
    for s, name in enumerate(hopo.STYLES):
        for d, diff in enumerate(chartio.DIFFICULTIES):
            m = (hx[:, 1] == s) & (hx[:, 0] == d) & ~ht
            print(f"{name:9} {diff:6} n={m.sum():7d} natural={np.mean(nat[m] == hy[m]):.4f} "
                  f"model={np.mean(pred[m] == hy[m]):.4f}", flush=True)
    # checkpoint: a usable HOPO model while the tap model trains
    args.out.write_text(json.dumps({"hopo": export(model), "tap": None}, separators=(",", ":")))
    print("checkpoint: hopo written", flush=True)
    # taps: Neversoft only
    ns, hns = x[:, 1] > 0.5, hx[:, 1] > 0.5
    tap = HistGradientBoostingClassifier(max_iter=80, **kw).fit(x[ns], t[ns])
    p = tap.predict_proba(hx[hns])[:, 1]
    best = (0.0, 2.0)
    for thr in np.arange(0.2, 0.9, 0.05):
        sel = p >= thr
        tp = int((sel & ht[hns]).sum())
        prec, rec = tp / max(sel.sum(), 1), tp / max(ht[hns].sum(), 1)
        score = 1.25 * prec * rec / max(0.25 * prec + rec, 1e-9)        # precision counts double
        print(f"tap thr={thr:.2f} P={prec:.3f} R={rec:.3f}")
        # a wrong tap changes how a passage plays: only use a threshold that is right more often than not
        if prec >= MIN_TAP_PRECISION and rec >= 0.02 and score > best[0]:
            best = (score, float(thr))
    data = {"hopo": export(model), "tap": export(tap) if best[1] <= 1 else None,
            "tap_threshold": round(best[1], 3)}
    args.out.write_text(json.dumps(data, separators=(",", ":")))
    print("wrote", args.out, args.out.stat().st_size, "tap threshold", best[1])


if __name__ == "__main__":
    main()
