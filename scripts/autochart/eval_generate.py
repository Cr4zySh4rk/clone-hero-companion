"""Compare generated Expert parts with the official ones.

    python eval_generate.py dev [--mode true|sep] [--instruments drums bass guitar] [--oracle-beats]
    python eval_generate.py held|final|rhythm ...

``--mode true`` feeds the official stems to the generator, ``sep`` the Demucs-separated stems of the
mix (what the app has for a user's MP3; songs whose separated stems have not arrived are skipped).
Beats are estimated from the mix unless --oracle-beats. Numbers are pooled over songs, per style.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
from chcompanion.autochart import beats as B  # noqa: E402
from chcompanion.autochart import grammar, hopo  # noqa: E402
from chcompanion.autochart import chartio, density, drums, net, pitched, reduce  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402
from chcompanion.autochart import starpower  # noqa: E402

TOL = 0.05


def match(a: np.ndarray, b: np.ndarray, tol: float = TOL) -> list:
    """Greedy one-to-one pairing of two sorted time lists -> [(i, j)]."""
    i = j = 0
    out = []
    while i < len(a) and j < len(b):
        d = a[i] - b[j]
        if abs(d) <= tol:
            out.append((i, j))
            i, j = i + 1, j + 1
        elif d < 0:
            i += 1
        else:
            j += 1
    return out


def f1(c: Counter, key: str = "") -> tuple:
    p = c[key + "tp"] / max(c[key + "gen"], 1)
    r = c[key + "tp"] / max(c[key + "ref"], 1)
    return p, r, 2 * p * r / max(p + r, 1e-9)


def score_beats(c: Counter, song: dict, chart, grid: B.BeatGrid):
    ref, down, scored = G.beat_grid(song, chart)
    lo, hi = ref[scored][0] - 0.1, ref[scored][-1] + 0.1
    est = grid.beats[(grid.beats >= lo) & (grid.beats <= hi)]
    c["tp"] += len(match(ref[scored], est, 0.07))
    c["ref"] += int(scored.sum())
    c["gen"] += len(est)
    estd = grid.beats[grid.downbeat::grid.beats_per_bar]
    estd = estd[(estd >= lo) & (estd <= hi)]
    refd = ref[scored & down]
    c["dtp"] += len(match(refd, estd, 0.07))
    c["dref"] += len(refd)
    c["dgen"] += len(estd)
    if len(est) > 1 and scored.sum() > 1:       # tempo: typical beat length within 4 % of the official one
        c["tempo_n"] += 1
        c["tempo_ok"] += tempo_matches(ref[scored], est)


def tempo_matches(ref: np.ndarray, est: np.ndarray, tol: float = 0.04) -> bool:
    return bool(abs(np.median(np.diff(est)) / np.median(np.diff(ref)) - 1) <= tol)


def score_notes(c: Counter, inst: str, ref: list, ref_t: np.ndarray, gen: list, gen_t: np.ndarray):
    pairs = match(ref_t, gen_t)
    c["tp"] += len(pairs)
    c["ref"] += len(ref)
    c["gen"] += len(gen)
    if inst == "drums":
        for cls, (lane, cym) in enumerate(drums.CLASSES):
            pick = lambda ns, ts: np.array([t for n, t in zip(ns, ts) if lane in n.lanes
                                            and (lane < 2 or (f"cym{lane}" in n.flags) == cym)])
            a, b = pick(ref, ref_t), pick(gen, gen_t)
            c[f"{cls}tp"] += len(match(a, b))
            c[f"{cls}ref"] += len(a)
            c[f"{cls}gen"] += len(b)
        for lane in range(5):            # by pad, cymbal or tom
            a = np.array([t for n, t in zip(ref, ref_t) if lane in n.lanes])
            b = np.array([t for n, t in zip(gen, gen_t) if lane in n.lanes])
            c[f"p{lane}tp"] += len(match(a, b))
            c[f"p{lane}ref"] += len(a)
            c[f"p{lane}gen"] += len(b)
        pro = any(f.startswith("cym") for n in ref for f in n.flags)
        for i, j in pairs:
            c["exact"] += ref[i].lanes == gen[j].lanes
            for lane in (2, 3, 4):
                if pro and lane in ref[i].lanes and lane in gen[j].lanes:
                    c["cym_n"] += 1
                    c["cym_ok"] += (f"cym{lane}" in ref[i].flags) == (f"cym{lane}" in gen[j].flags)
        return
    for i, j in pairs:
        c["exact"] += ref[i].lanes == gen[j].lanes
        c["root"] += ref[i].lanes[0] == gen[j].lanes[0]
        c["near"] += abs(ref[i].lanes[0] - gen[j].lanes[0]) <= 1
    for (i, j), (k, l) in zip(pairs, pairs[1:]):
        if k == i + 1 and l == j + 1:
            a = np.sign(ref[k].lanes[0] % 7 - ref[i].lanes[0] % 7)
            b = np.sign(gen[l].lanes[0] % 7 - gen[j].lanes[0] % 7)
            c["motion_n"] += 1
            c["motion_ok"] += a == b
            if a != 0:
                c["move_n"] += 1
                c["move_ok"] += a == b
    c["ref_chord"] += sum(len(n.lanes) > 1 for n in ref)
    c["gen_chord"] += sum(len(n.lanes) > 1 for n in gen)
    c["ref_sus"] += sum(n.length > 0 for n in ref)
    c["gen_sus"] += sum(n.length > 0 for n in gen)
    c["ref_open"] += sum(n.lanes[0] == 7 for n in ref)
    c["gen_open"] += sum(n.lanes[0] == 7 for n in gen)


def row(inst: str, c: Counter) -> dict:
    if inst == "beat":
        p, r, f = f1(c)
        d = f1(c, "d")
        return {"beat_F": f, "beat_P": p, "beat_R": r, "downbeat_F": d[2],
                "tempo_acc": c["tempo_ok"] / max(c["tempo_n"], 1)}
    p, r, f = f1(c)
    out = {"onset_F": f, "P": p, "R": r, "nps_ratio": c["gen"] / max(c["ref"], 1)}
    n = max(c["tp"], 1)
    if inst == "drums":
        for lane, name in enumerate(("kick", "snare", "yellow", "blue", "green")):
            out[f"{name}_F"] = f1(c, f"p{lane}")[2]
        for cls, name in enumerate(drums.NAMES[2:], 2):
            out[f"{name}_F"] = f1(c, str(cls))[2]
        out["cymbal_acc"] = c["cym_ok"] / max(c["cym_n"], 1)
        out["exact_pads"] = c["exact"] / n
    else:
        out.update(lane_acc=c["exact"] / n, root_acc=c["root"] / n, within1=c["near"] / n,
                   motion=c["motion_ok"] / max(c["motion_n"], 1), motion_moving=c["move_ok"] / max(c["move_n"], 1),
                   chord_rate=c["gen_chord"] / max(c["gen"], 1), chord_ref=c["ref_chord"] / max(c["ref"], 1),
                   sus_rate=c["gen_sus"] / max(c["gen"], 1), sus_ref=c["ref_sus"] / max(c["ref"], 1),
                   open_rate=c["gen_open"] / max(c["gen"], 1), open_ref=c["ref_open"] / max(c["ref"], 1))
    return out


def gen_chart(grid: B.BeatGrid) -> chartio.Chart:
    """An empty chart on the estimated beat grid."""
    tempos, _first = grid.tempo_map()
    return chartio.Chart(192, tempos, [(0, grid.beats_per_bar, 4)])


def score_density(rows: list, d: "SongData", gen: list, ref: list):
    m = density.compare(gen, gen_chart(d.grid), ref, d.chart, G.delay_of(d.song))
    if m:
        rows.append(m)


def density_row(rows: list) -> dict:
    """Means over songs of density.compare()."""
    return {f"d_{k}": float(np.mean([r[k] for r in rows])) for k in rows[0]} if rows else {}


def score_hopo(c: Counter, d: "SongData", inst: str, gen: list, ref: list, diff: str):
    """HOPO/strum state of the generated part against the official one, on the notes both have."""
    if inst == "drums" or not gen or not ref:
        return
    ini, res = d.song["ini"], d.chart.resolution
    given = chartio._ini_int(ini, "hopo_frequency")
    eighth = str(ini.get("eighthnote_hopo", "")).strip().lower() in ("1", "true")
    official = hopo.states(ref, given or (res // 2 + 1 if eighth else res // 3 + 1))
    out = gen_chart(d.grid)
    made = hopo.states(hopo.apply(gen, out, inst, diff, d.song["style"]), hopo.threshold(out.resolution))
    plain = chartio.natural_hopos(gen, hopo.threshold(out.resolution))
    ref_t = G.times(d.chart, [n.tick for n in ref], G.delay_of(d.song))
    for i, j in match(ref_t, G.times(out, [n.tick for n in gen])):
        c["n"] += 1
        c["ok"] += made[j] == official[i]
        c["natural_ok"] += plain[j] == official[i]


def hopo_row(c: Counter) -> dict:
    return {"hopo_agree": c["ok"] / max(c["n"], 1), "hopo_agree_natural": c["natural_ok"] / max(c["n"], 1)}


def count_violations(c: Counter, key: str, notes: list, inst: str, diff: str, style: str):
    """Grammar rules broken by a part, under ``key``."""
    c[key] += sum(grammar.violations(notes, inst, diff, style, 192).values())
    c[key + "_notes"] += len(notes)


def songs_of(split: str) -> list:
    if split in ("train", "held"):
        return [s for s in G.library_songs() if s["split"] == split]
    return G.external_songs(split)


class SongData:
    """Everything that does not depend on the decoding thresholds, computed once per song."""

    def __init__(self, song: dict, mode: str, instruments: list, oracle: bool = False):
        self.song, self.ok = song, False
        separated = self.separated = mode == "sep"
        path = G.cache_path(song, separated)
        # cached features if there are any; otherwise made in memory (nothing is written: disk is small)
        self.z = dict(np.load(path)) if path.exists() else G.song_features(song, separated)
        if self.z is None:
            return
        self.ok = True
        self.chart = G.chart_of(song)
        if oracle:
            ref, down, _s = G.beat_grid(song, self.chart)
            self.grid = B.BeatGrid(ref, int(np.argmax(down)))
        else:
            prob = net.run("beat", mel=self.z["mix.mel"].astype(np.float32)) if net.available("beat") else None
            if prob is None:
                raise SystemExit("models/beat.onnx is missing")
            self.grid = B.from_activation(prob[:, 0] + prob[:, 1], prob[:, 1],
                                          duration=len(self.z["mix.mel"]) / 100)
        self.prob, self.audio = {}, {}
        groups = G.stem_groups(song["stems"])
        for inst in instruments:
            if f"{inst}.mel" not in self.z or (inst, "expert") not in self.chart.parts:
                continue
            mel = self.z[f"{inst}.mel"].astype(np.float32)
            if inst == "drums":
                self.prob[inst] = drums.activations(np.zeros(1), self.grid, mel)
                continue
            self.prob[inst] = pitched.onset_frames(inst, np.zeros(1), self.grid, mel,
                                                   self.z[f"{inst}.semi"].astype(np.float32))
            files = groups[inst] if mode == "true" else \
                G.sep_files(G.sep_dir(song))[inst]
            self.audio[inst] = decode_audio(files).mean(axis=0).astype(np.float16)   # half the memory

    def generate(self, inst: str, params: dict | None = None, frets: bool = True) -> list:
        style = self.song["style"]
        if inst == "drums":
            return drums.decode(self.prob[inst], self.grid, style, params)
        if getattr(self, "separated", False):      # as generate() does for stems it separated itself
            params = {"shape_beta": density.SEPARATED_BETA[inst], **(params or {})}
        ev = pitched.events(self.prob[inst], self.grid, inst, style, params)
        if not frets:
            return [chartio.Note(int(t), int(l), (0, 1) if ch else (0,))
                    for t, l, ch in zip(ev["ticks"], ev["length"], ev["chord"])]
        return pitched.notes_from_events(inst, self.audio[inst], ev, style)

    def score(self, inst: str, gen: list, c: Counter, ref: list | None = None):
        ref = ref if ref is not None else self.chart.parts[(inst, "expert")]
        ref_t = G.times(self.chart, [n.tick for n in ref], G.delay_of(self.song))
        tempos, _first = self.grid.tempo_map()
        out = chartio.Chart(192, tempos)
        gen_t = G.times(out, [n.tick for n in gen])
        score_notes(c, inst, ref, ref_t, gen, gen_t)


def chain(d: "SongData", inst: str, expert: list, total: dict, dens: dict | None = None,
          hopos: dict | None = None, viols: Counter | None = None):
    """audio -> Expert -> reduce, each lower difficulty against the official one; and, as the yardstick,
    the reducer fed the official Expert."""
    style = d.song["style"]
    tempos, _first = d.grid.tempo_map()
    made = reduce.reduce_all(expert, inst, chartio.Chart(192, tempos, [(0, d.grid.beats_per_bar, 4)]), style)
    official = d.chart.parts[(inst, "expert")]
    given = reduce.reduce_all(official, inst, d.chart, style)
    for diff in ("expert", "hard", "medium", "easy"):
        ref = d.chart.parts.get((inst, diff))
        if not ref:
            continue
        c = Counter()
        gen = expert if diff == "expert" else made[diff]
        d.score(inst, gen, c, ref)
        if dens is not None:
            for key in (f"{style}/{inst}-{diff}", f"all/{inst}-{diff}"):
                score_density(dens[key], d, gen, ref)
        if viols is not None and diff != "expert":
            count_violations(viols, "output", gen, inst, diff, style)
        if hopos is not None:
            score_hopo(hopos[f"all/{inst}-{diff}"], d, inst, gen, ref, diff)
        if inst != "drums":
            for name, notes in (("gen", gen), ("ref", ref)):
                for fret in (3, 4):          # blue and orange
                    c[f"{name}_f{fret}"] += sum(fret in n.lanes for n in notes)
        for key in (f"{style}/{inst}-{diff}", f"all/{inst}-{diff}"):
            total[key].update(c)
        if diff != "expert":
            o = Counter()
            ref_t = G.times(d.chart, [n.tick for n in ref], G.delay_of(d.song))
            score_notes(o, inst, ref, ref_t, given[diff], G.times(d.chart, [n.tick for n in given[diff]],
                                                                  G.delay_of(d.song)))
            total[f"all/{inst}-{diff}-from-official-expert"].update(o)


def evaluate(split: str, mode: str, instruments: list, oracle: bool = False, per_song: bool = False,
             songs: list | None = None, chained: bool = False) -> dict:
    total = defaultdict(Counter)
    levels = defaultdict(Counter)
    dens = defaultdict(list)
    hopos = defaultdict(Counter)
    viols = Counter()
    for song in songs or songs_of(split):
        d = SongData(song, mode, instruments, oracle)
        if not d.ok:
            continue
        c = Counter()
        score_beats(c, song, d.chart, d.grid)
        total[(song["style"], "beat")].update(c)
        total[("all", "beat")].update(c)
        line = f"{song['key']} {song['style'][:4]} beatF={f1(c)[2]:.2f}"
        for inst in instruments:
            if inst not in d.prob:
                continue
            c = Counter()
            raw = d.generate(inst)
            count_violations(viols, "raw_expert", raw, inst, "expert", song["style"])
            expert = grammar.clean(raw, inst, "expert", song["style"])
            count_violations(viols, "output", expert, inst, "expert", song["style"])
            d.score(inst, expert, c)
            starpower.eval_hook(d, inst, expert)      # pooled report printed on exit
            ref = d.chart.parts[(inst, "expert")]
            score_density(dens[f"{song['style']}/{inst}"], d, expert, ref)
            score_density(dens[f"all/{inst}"], d, expert, ref)
            score_hopo(hopos[f"all/{inst}"], d, inst, expert, ref, "expert")
            if chained:
                chain(d, inst, expert, levels, dens, hopos, viols)
            total[(song["style"], inst)].update(c)
            total[("all", inst)].update(c)
            total[("songs", inst)]["n"] += 1
            line += f" {inst}={f1(c)[2]:.2f}"
        if per_song:
            print(line, flush=True)
    out = {f"{style}/{inst}": row(inst, c) for (style, inst), c in total.items() if style != "songs"}
    for key, c in levels.items():
        inst = key.split("/")[1].split("-")[0]
        r = row(inst, c)
        if inst != "drums" and "from-official" not in key:
            for name, notes in (("", "gen"), ("_ref", "ref")):
                for fret, colour in ((3, "blue"), (4, "orange")):
                    r[f"{colour}_share{name}"] = c[f"{notes}_f{fret}"] / max(c[notes], 1)
        out[key] = r
    for key, rows in dens.items():
        if key in out:
            out[key] |= density_row(rows)
    for key, c in hopos.items():
        if key in out and c["n"]:
            out[key] |= hopo_row(c)
    out["violations"] = dict(viols)
    return out | {"songs": {inst: c["n"] for (style, inst), c in total.items() if style == "songs"}}


def show(result: dict):
    for key in sorted(k for k in result if k != "songs"):
        print(f"{key:40}", " ".join(f"{k}={v:.3f}" for k, v in result[key].items()))
    print("songs", result.get("songs"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("split", choices=("train", "held", "dev", "final"))
    ap.add_argument("--mode", default="true", choices=("true", "sep"))
    ap.add_argument("--instruments", nargs="*", default=["drums", "bass", "guitar"])
    ap.add_argument("--oracle-beats", action="store_true")
    ap.add_argument("--per-song", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--chain", action="store_true", help="also score Hard/Medium/Easy from the reducer")
    args = ap.parse_args()
    result = evaluate(args.split, args.mode, args.instruments, args.oracle_beats, args.per_song, chained=args.chain)
    print(f"== {args.split} / {args.mode} stems{' / official beats' if args.oracle_beats else ''}")
    show(result)
    if args.json:
        sp = {inst: starpower.summary(c) for inst, c in starpower._POOL.items()}    # pooled by eval_hook
        Path(args.json).write_text(json.dumps(result | {"starpower": sp}, indent=1))


if __name__ == "__main__":
    main()
