"""Chart density analytics and official reference statistics.

Definitions (one instrument x difficulty part; a "note" is one gem tick, so a chord counts once):

* Window: two bars, bar-aligned from the time signatures. Only the windows from the first note's to
  the last note's are used; empty windows inside that span count as 0 (rests are part of the shape).
* NPS: notes / seconds between the first and last note (at least one second).
* NPS curve: notes in each window / the window's length in seconds. ``peak_nps`` is its maximum.
* VPS, variability per second: sum |NPS[i+1] - NPS[i]| / total seconds of the windows, i.e. the total
  up-and-down movement of the NPS curve per second of music.
  ``vps_rel`` = VPS / mean window NPS, comparable between songs of different speed.
* CoV: standard deviation / mean of the window NPS values, each weighted by its duration.
* Section contrast (only with [Events] sections): CoV of the NPS of the sections (weighted by
  duration). ``chorus_verse``: NPS in "chorus" sections / NPS in "verse" sections.
* chord_share: share of notes with two or more gems. sustain_share: share of notes with a sustain.

``models/density_ref.json`` (written by scripts/autochart/density_ref.py) holds the distributions
over the official charts. Without it, the sustain limit uses the medians below.
"""
from __future__ import annotations

import bisect
import json
from functools import lru_cache
from pathlib import Path

import numpy as np

from .chartio import Chart, Note
from .conventions import style_for

REF_PATH = Path(__file__).parent / "models" / "density_ref.json"
WINDOW_BARS = 2
QUANTILES = (10, 25, 50, 75, 90)
LOWER = ("easy", "medium", "hard")
SUSTAIN_LIMITED = ("easy", "medium")      # on Hard the limit made dev sustain shares worse
# median sustain share over the official charts: (easy, medium, hard, expert)
SUSTAIN_MEDIANS = {
    "harmonix": {"guitar": (.0674, .0673, .1037, .1111), "bass": (.0284, .0354, .0826, .1153)},
    "neversoft": {"guitar": (.1901, .1785, .1507, .1296), "bass": (.1137, .1247, .1164, .1022)},
}


def windows(chart: Chart, first: int, last: int, bars: int = WINDOW_BARS) -> list:
    """Window edges in ticks, bar-aligned, covering first..last (both included)."""
    sigs = sorted(chart.timesigs) or [(0, 4, 4)]
    if sigs[0][0] > 0:
        sigs.insert(0, (0, 4, 4))
    edges = []
    for i, (t, num, den) in enumerate(sigs):
        stop = sigs[i + 1][0] if i + 1 < len(sigs) else last + 1
        step = max(1, int(chart.resolution * 4 * num / max(den, 1)) * bars)
        x = t
        while x < stop and x <= last:
            edges.append(x)
            x += step
    k = max(0, bisect.bisect_right(edges, first) - 1)
    edges = edges[k:]
    step = edges[-1] - edges[-2] if len(edges) > 1 else chart.resolution * 4 * bars
    edges.append(max(edges[-1] + step, last + 1))
    return edges


def curve(notes: list, chart: Chart, edges: list | None = None) -> tuple:
    """(NPS per window, window seconds, window edges)."""
    ticks = sorted(n.tick for n in notes)
    if not ticks:
        return np.zeros(0), np.zeros(0), []
    edges = edges or windows(chart, ticks[0], ticks[-1])
    tm = chart.tempo_map()
    dur = np.diff([tm.seconds(t) for t in edges])
    count = np.diff(np.searchsorted(ticks, edges))
    return count / np.maximum(dur, 1e-6), dur, edges


def _cov(x: np.ndarray, weight: np.ndarray) -> float:
    if not len(x) or weight.sum() <= 0:
        return 0.0
    mean = float(np.average(x, weights=weight))
    if mean <= 0:
        return 0.0
    return float(np.sqrt(np.average((x - mean) ** 2, weights=weight)) / mean)


def sections(notes: list, chart: Chart) -> dict:
    """{"contrast", "chorus_verse"} from the chart's sections; empty without (enough) of them."""
    ticks = sorted(n.tick for n in notes)
    if not ticks or len(chart.sections) < 3:
        return {}
    tm = chart.tempo_map()
    starts = sorted(chart.sections)
    rows = []
    for k, (t, name) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else ticks[-1] + 1
        a, b = max(t, ticks[0]), min(end, ticks[-1] + 1)
        if b <= a:
            continue
        secs = tm.seconds(b) - tm.seconds(a)
        if secs < 2:
            continue
        rows.append((name.lower(), bisect.bisect_left(ticks, b) - bisect.bisect_left(ticks, a), secs))
    if len(rows) < 3:
        return {}
    dur = np.array([r[2] for r in rows])
    out = {"contrast": _cov(np.array([r[1] / r[2] for r in rows]), dur)}
    nps = {}
    for key in ("chorus", "verse"):
        sel = [r for r in rows if key in r[0] and "pre" not in r[0]]
        if sel:
            nps[key] = sum(r[1] for r in sel) / sum(r[2] for r in sel)
    if len(nps) == 2 and nps["verse"] > 0:
        out["chorus_verse"] = nps["chorus"] / nps["verse"]
    return out


def metrics(notes: list, chart: Chart) -> dict:
    """All density metrics of one part ({} with fewer than two notes)."""
    if len(notes) < 2:
        return {}
    tm = chart.tempo_map()
    ticks = sorted(n.tick for n in notes)
    nps, dur, _edges = curve(notes, chart)
    mean = float(np.average(nps, weights=dur))
    vps = float(np.abs(np.diff(nps)).sum() / dur.sum())
    return {"notes": len(notes),
            "nps": len(notes) / max(tm.seconds(ticks[-1]) - tm.seconds(ticks[0]), 1.0),
            "peak_nps": float(nps.max()), "cov": _cov(nps, dur), "vps": vps, "vps_rel": vps / max(mean, 1e-9),
            "chord_share": sum(len(n.lanes) > 1 for n in notes) / len(notes),
            "sustain_share": sum(n.length > 0 for n in notes) / len(notes),
            **sections(notes, chart)}


def chart_metrics(chart: Chart) -> dict:
    """(instrument, difficulty) -> metrics for every part."""
    return {key: metrics(notes, chart) for key, notes in chart.parts.items() if len(notes) > 1}


def compare(gen: list, gen_chart: Chart, ref: list, ref_chart: Chart, delay: float = 0.0) -> dict:
    """Generated against official part. Both NPS curves are measured over the official windows
    (by time, so the two tempo maps may differ); ``delay`` is the reference audio's offset."""
    a, b = metrics(gen, gen_chart), metrics(ref, ref_chart)
    if not a or not b:
        return {}
    nps_ref, dur, edges = curve(ref, ref_chart)
    tm, gm = ref_chart.tempo_map(), gen_chart.tempo_map()
    at = [tm.seconds(t) + delay for t in edges]
    # generated onsets may be a few ms early: shift the edges a little so downbeats fall inside
    secs = np.array(sorted(gm.seconds(n.tick) for n in gen))
    nps_gen = np.diff(np.searchsorted(secs, np.array(at) - 0.05)) / np.maximum(dur, 1e-6)
    cov_gen = _cov(nps_gen, dur)
    vps_gen = float(np.abs(np.diff(nps_gen)).sum() / dur.sum())
    corr = float(np.corrcoef(nps_gen, nps_ref)[0, 1]) if len(nps_ref) > 2 and nps_gen.std() > 0 \
        and nps_ref.std() > 0 else 0.0
    return {"nps_ratio": a["nps"] / max(b["nps"], 1e-9), "cov_diff": cov_gen - b["cov"],
            "cov_abs": abs(cov_gen - b["cov"]), "vps_diff": vps_gen - b["vps"],
            "vps_abs": abs(vps_gen - b["vps"]), "nps_corr": corr,
            "chord_diff": a["chord_share"] - b["chord_share"],
            "sus_diff": a["sustain_share"] - b["sustain_share"]}


# ---------------------------------------------------------------- reference statistics

@lru_cache(maxsize=2)
def load_reference(path: str = str(REF_PATH)) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def reference(style: str, instrument: str, difficulty: str, metric: str, q: int = 50,
              default: float | None = None) -> float | None:
    """A quantile (10, 25, 50, 75, 90) of a metric over the official charts."""
    row = load_reference(str(REF_PATH)).get(style, {}).get(instrument, {}).get(difficulty, {}).get(metric)
    return default if not row else row["q"][QUANTILES.index(q)]


def summarise(charts) -> dict:
    """style -> instrument -> difficulty -> metric -> {"mean", "q", "n"} from (style, Chart) pairs."""
    found: dict = {}
    for style, chart in charts:
        m = chart_metrics(chart)
        for (inst, diff), row in m.items():
            if row["notes"] < 24:
                continue
            row = dict(row)
            top = m.get((inst, "expert"))
            if diff != "expert" and top:
                for k in ("notes", "cov", "vps", "chord_share", "sustain_share", "peak_nps"):
                    if top[k] > 0:
                        row[f"{k}_vs_expert"] = row[k] / top[k]
            for k, v in row.items():
                found.setdefault(style, {}).setdefault(inst, {}).setdefault(diff, {}).setdefault(k, []).append(v)
    for style in found.values():
        for inst in style.values():
            for diff in inst.values():
                for k, v in diff.items():
                    diff[k] = {"mean": round(float(np.mean(v)), 4), "n": len(v),
                               "q": [round(float(x), 4) for x in np.percentile(v, QUANTILES)]}
    return found


# ---------------------------------------------------------------- shaping

GAIN_LIMITS = (0.6, 1.6)
# beta for stems separated from a mix (tuned on the separated dev set; on true stems it did not help):
# separation blurs the guitar's busy and quiet passages together. Bass had -0.3 for the four-stem model;
# with the fine-tuned six-stem one it costs onset F, so it is off
SEPARATED_BETA = {"guitar": 0.25, "bass": 0.0}


def activity_gain(curve: np.ndarray, threshold: float, frame_beats: np.ndarray, beta: float,
                  bars: int = WINDOW_BARS, beats_per_bar: int = 4) -> np.ndarray:
    """Factor per frame for an onset curve before peak picking: (local activity / average)^beta.

    Activity is the summed strength of the curve's peaks (each counted up to 1 x threshold) within a
    sliding window of ``bars`` bars. beta > 0 makes busy passages busier and quiet ones emptier (more
    variation), beta < 0 evens the chart out, 0 changes nothing.
    """
    n = len(curve)
    if not beta or n < 3:
        return np.ones(n)
    peak = np.zeros(n, bool)
    peak[1:-1] = (curve[1:-1] >= curve[:-2]) & (curve[1:-1] > curve[2:])
    peak &= curve >= 0.25 * threshold
    at = frame_beats[peak]
    total = np.concatenate([[0.0], np.cumsum(np.minimum(curve[peak] / max(threshold, 1e-6), 1.0))])
    half = bars * beats_per_bar / 2
    local = total[np.searchsorted(at, frame_beats + half)] - total[np.searchsorted(at, frame_beats - half)]
    busy = local > 0
    if not busy.any():
        return np.ones(n)
    # the average over the frames that have anything at all: silences do not move it
    return np.clip((np.maximum(local, 1e-9) / local[busy].mean()) ** beta, *GAIN_LIMITS)


def limit_sustains(notes: list, expert: list, instrument: str, difficulty: str, style: str) -> list:
    """Drop the shortest sustains of an Easy or Medium part until its sustain share stands to Expert's as
    in the official charts (official median ratio). Never adds sustains."""
    table = SUSTAIN_MEDIANS.get(style_for("sustain", style), {}).get(instrument)
    if not table or difficulty not in SUSTAIN_LIMITED or not notes or not expert:
        return list(notes)
    share = sum(n.length > 0 for n in expert) / len(expert)
    allowed = int(round(len(notes) * share * table[LOWER.index(difficulty)] / table[3]))
    held = sorted((i for i, n in enumerate(notes) if n.length > 0), key=lambda i: (-notes[i].length, i))
    drop = set(held[allowed:])
    return [Note(n.tick, 0, n.lanes, n.flags) if i in drop else n for i, n in enumerate(notes)]
