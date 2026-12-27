#!/usr/bin/env python3
"""Are a community chart's notes on the music? Writes timing_ok into <data>/community/manifest.json.

    python sync_check.py [--workers 6] [--redo]

The onset envelope of the song's audio (rise of the log spectrum, 5 ms steps) is cross-correlated with a
pulse train of the chart's Expert notes. The best lag within +-150 ms must be at most --max-lag-ms (40) off
zero, and the peak must be clear: correlation >= --min-r and >= --min-contrast above the typical lag within
+-500 ms. A much stronger peak outside +-150 ms (a chart off by an 8th or a beat) also fails, as does a third
of the song with a clear peak more than 60 ms off (tempo drift).

"Zero" is measured first: the median lag of official charts with stems (--calibrate N songs, 0 = assume 0),
which also shows how many known-good charts these thresholds would reject. Check that number before
trusting the thresholds; they were set on synthetic audio only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import community as CM  # noqa: E402
import gen_data as G  # noqa: E402
from chcompanion.autochart import chartio  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402

VERSION = 1
OUTSIDE = 1.25               # a peak beyond the search window this much higher means a large offset
SR, HOP, WIN = 44100, 220, 1024
DT = HOP / SR
SEARCH, BASE = 0.150, 0.500          # lags searched / lags the peak is compared with (seconds)
DEFAULTS = {"max_lag_ms": 40.0, "min_r": 0.08, "min_contrast": 0.05, "drift_ms": 60.0, "min_notes": 30}


def envelope(mono: np.ndarray) -> np.ndarray:
    """Onset strength every DT seconds; index i is time i * DT."""
    x = np.pad(np.asarray(mono, np.float32), (WIN // 2, WIN // 2))
    frames = np.lib.stride_tricks.sliding_window_view(x, WIN)[::HOP]
    window = np.hanning(WIN).astype(np.float32)
    out = np.zeros(len(frames), np.float32)
    previous = None
    for a in range(0, len(frames), 4096):
        mag = np.log1p(100 * np.abs(np.fft.rfft(frames[a:a + 4096] * window, axis=1)) / WIN)
        if previous is None:
            previous = mag[:1]
        rise = np.diff(np.concatenate([previous, mag]), axis=0)
        out[a:a + len(mag)] = np.maximum(rise, 0).sum(axis=1)
        previous = mag[-1:]
    local = int(0.25 / DT)              # minus the local average, so loud passages don't dominate
    mean = np.convolve(out, np.ones(2 * local + 1) / (2 * local + 1))[local:local + len(out)]
    return np.maximum(out - mean, 0)


def pulses(times: np.ndarray, n: int, sigma: float = 0.010) -> np.ndarray:
    y = np.zeros(n, np.float32)
    i = np.round(np.asarray(times) / DT).astype(int)
    y[i[(i >= 0) & (i < n)]] = 1
    k = np.arange(-4, 5) * DT
    return np.convolve(y, np.exp(-0.5 * (k / sigma) ** 2))[4:4 + n]


def correlate(env: np.ndarray, times: np.ndarray) -> dict | None:
    """{"lag_ms" (positive: the audio is later than the chart), "r", "contrast"} over the notes' stretch."""
    reach = int(round(BASE / DT))
    a = max(0, int((times.min() - 1) / DT))
    b = min(len(env), int((times.max() + 1) / DT) + 1)
    if b - a < 4 * reach:
        return None
    ref = pulses(times, len(env))[a:b].astype(np.float64)
    ref -= ref.mean()
    if not ref.any():
        return None
    padded = np.pad(env.astype(np.float64), (reach, reach))
    lags = np.arange(-reach, reach + 1)
    r = np.zeros(len(lags))
    for k, lag in enumerate(lags):
        part = padded[a + reach + lag:b + reach + lag]
        part = part - part.mean()
        norm = np.sqrt((part ** 2).sum() * (ref ** 2).sum())
        r[k] = (part * ref).sum() / norm if norm else 0.0
    near = np.flatnonzero(np.abs(lags * DT) <= SEARCH + 1e-9)
    best = near[np.argmax(r[near])]
    shift = 0.0
    if 0 < best < len(r) - 1:          # parabola through the three points around the peak
        d = r[best - 1] - 2 * r[best] + r[best + 1]
        if d < 0:
            shift = float(np.clip(0.5 * (r[best - 1] - r[best + 1]) / d, -0.5, 0.5))
    return {"outside": round(float(np.delete(r, near).max()), 4),
            "lag_ms": round(float((lags[best] + shift) * DT * 1000), 1), "r": round(float(r[best]), 4),
            "contrast": round(float(r[best] - np.median(r)), 4)}


def measure(mono: np.ndarray, times: np.ndarray, min_notes: int = DEFAULTS["min_notes"]) -> dict | None:
    """The whole song and each third of its notes."""
    times = np.unique(np.round(np.asarray(times, float), 3))
    if len(times) < min_notes:
        return None
    env = envelope(mono)
    whole = correlate(env, times)
    if whole is None:
        return None
    thirds = [correlate(env, part) for part in np.array_split(times, 3) if len(part) >= max(10, min_notes // 3)]
    return {**whole, "thirds": [t for t in thirds if t]}


def judge(m: dict | None, zero_ms: float = 0.0, limits: dict = DEFAULTS) -> str:
    """"" when the chart is in sync, else why not."""
    if m is None:
        return "too_short"
    clear = lambda x: x["r"] >= limits["min_r"] and x["contrast"] >= limits["min_contrast"]
    if not clear(m):
        return "weak_peak"
    if abs(m["lag_ms"] - zero_ms) > limits["max_lag_ms"] or m["outside"] > OUTSIDE * m["r"]:
        return "offset"
    if any(clear(t) and abs(t["lag_ms"] - zero_ms) > limits["drift_ms"] for t in m.get("thirds", [])):
        return "drift"
    return ""


def note_times(folder: Path) -> np.ndarray:
    """Audio times of every Expert drum, bass and guitar note."""
    ini = chartio.read_song_ini(folder)
    chart = chartio.read_chart(folder)
    ticks = sorted({n.tick for i in ("drums", "bass", "guitar") for n in chart.parts.get((i, "expert"), [])})
    return G.times(chart, ticks, G.delay_of({"ini": ini})) - chart.offset


def measure_song(chart_folder: str, audio_folder: str) -> dict | None:
    mix = CM.audio_groups(Path(audio_folder)).get("mix")
    if not mix:
        raise ValueError("no audio")
    return measure(decode_audio(mix).mean(axis=0), note_times(Path(chart_folder)))


def run_all(songs: dict, workers: int):
    """name -> (chart folder, audio folder); yields (name, measurement or exception) as they finish."""
    if workers <= 1:
        for name, (chart, audio) in songs.items():
            try:
                yield name, measure_song(str(chart), str(audio))
            except Exception as e:  # noqa: BLE001 - one bad song must not stop the check
                yield name, e
        return
    with ProcessPoolExecutor(workers) as ex:
        jobs = {ex.submit(measure_song, str(c), str(a)): n for n, (c, a) in songs.items()}
        for job in as_completed(jobs):
            yield jobs[job], job.exception() or job.result()


def calibrate(count: int, workers: int, limits: dict) -> dict:
    """The lag of official charts (their median is "zero"), and how many of them the limits would reject."""
    import corpus as C
    found = [s for s in C.official_charts(extra=False) if s["stems"].is_dir()]
    found.sort(key=lambda s: hashlib.md5(s["key"].encode()).hexdigest())
    results = []
    for key, m in run_all({s["key"]: (s["folder"], s["stems"]) for s in found[:count]}, workers):
        if isinstance(m, BaseException):
            print("calibration skipped", key, m, flush=True)
        else:
            results.append(m)
    lags = [m["lag_ms"] for m in results if m and m["r"] >= limits["min_r"]]
    zero = float(np.clip(np.median(lags), -30, 30)) if len(lags) >= 10 else 0.0
    why = Counter(judge(m, zero, limits) or "ok" for m in results)
    out = {"songs": len(results), "zero_ms": round(zero, 1), "official_verdicts": dict(why),
           "rejected_share": round(1 - why["ok"] / max(len(results), 1), 3),
           "lag_ms_percentiles": {str(p): round(float(np.percentile(lags, p)), 1) for p in (5, 25, 50, 75, 95)}
           if lags else {}}
    print("calibration on official charts: " + json.dumps(out), flush=True)
    return out


def save(path: Path, rows: list) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def check_manifest(limits: dict = DEFAULTS, zero_ms: float = 0.0, workers: int = 1, redo: bool = False) -> dict:
    path = CM.manifest_path()
    if not path.is_file():
        raise SystemExit(f"no {path}: run fetch_community.bat first")
    rows = CM.manifest()
    basis = {"version": VERSION, "zero_ms": zero_ms, **limits}
    todo = {r["dir"]: (CM.root() / "charts" / r["dir"],) * 2 for r in rows
            if redo or r.get("timing_ok") is None or r.get("sync", {}).get("basis") != basis}
    by_dir = {r["dir"]: r for r in rows}
    print(f"sync check: {len(todo)} of {len(rows)} songs", flush=True)
    for n, (name, m) in enumerate(run_all(todo, workers), 1):
        if isinstance(m, BaseException):
            why, m = f"unreadable: {type(m).__name__}", None
        else:
            why = judge(m, zero_ms, limits)
        row = by_dir[name]
        row["timing_ok"] = not why
        row["sync"] = {**({k: m[k] for k in ("lag_ms", "r", "contrast", "outside")} if m else {}), "reason": why,
                       "basis": basis}
        if n % 50 == 0:
            save(path, rows)
            print(f"sync check {n}/{len(todo)}", flush=True)
    if todo:
        save(path, rows)
    verdicts = Counter((r.get("sync", {}).get("reason") or "ok").split(":")[0] for r in rows)
    return {"songs": len(rows), "timing_ok": sum(r.get("timing_ok") is True for r in rows),
            "verdicts": dict(verdicts)}


def main(argv: list | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workers", type=int, default=max(1, min(8, (os.cpu_count() or 4) - 2)))
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--calibrate", type=int, default=100, help="official songs that set zero (0: assume 0 ms)")
    for key, value in DEFAULTS.items():
        ap.add_argument("--" + key.replace("_", "-"), type=type(value), default=value)
    a = ap.parse_args(argv)
    limits = {k: getattr(a, k) for k in DEFAULTS}
    record = CM.root() / "sync_calibration.json"
    key = {"version": VERSION, "songs_asked": a.calibrate, **limits}
    old = json.loads(record.read_text(encoding="utf-8")) if record.is_file() else {}
    if old.get("key") == key and not a.redo:
        calibration = old
    else:
        calibration = calibrate(a.calibrate, a.workers, limits) if a.calibrate else {"zero_ms": 0.0}
        calibration["key"] = key
        CM.root().mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(calibration, indent=1), encoding="utf-8")
    report = check_manifest(limits, calibration["zero_ms"], a.workers, a.redo)
    report["calibration"] = calibration
    (CM.root() / "sync_report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print("sync check: " + json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
