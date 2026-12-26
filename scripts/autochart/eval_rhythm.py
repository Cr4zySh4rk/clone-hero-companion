"""The woven rhythm guitar against official rhythm parts, beside the old "copy of the lead".

    python eval_rhythm.py [--mode chart|audio] [--model rhythm_weave.json] [--json out.json] [--splits ...]

Songs: rhythm_analysis.discover() (CHC_AC_DATA), splits rhythm-test, dev and final, Expert.

* chart: the official lead and bass are woven and compared with the official rhythm of the same chart.
* audio: the app's own lead and bass, from separated stems (CHC_AC_SEP, else <data>/sep), are woven; songs
  without separated stems are skipped.

Per variant ("weave", "lead" = copy of the lead): onset_F (chart mode: within 1/16 beat; audio: within 50 ms),
lanes (matched notes with identical lanes), chord share, nps_ratio (notes / official notes, median of songs),
class_agree (bars classed as the official bar is, against the official lead and bass: follows_lead,
follows_bass, both, own, rest; class_compatible also takes "both" for lead or bass), switches per playing bar,
and violations of the grammar. "official" shows the same for the official parts.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
import rhythm_analysis as R  # noqa: E402
from chcompanion.autochart import chartio, grammar, rhythm  # noqa: E402
from chcompanion.autochart.chartio import Note  # noqa: E402

AUDIO_TOL = 0.05        # seconds
FOLLOWING = {"follows_lead": "lead", "follows_bass": "bass", "own": "own"}


def switches(classes: list) -> tuple:
    """(changes of part, playing bars); "both" and rests keep the part before."""
    previous, changes, playing = None, 0, 0
    for c in classes:
        playing += c != "rest"
        state = FOLLOWING.get(c)
        if state:
            changes += previous is not None and state != previous
            previous = state
    return changes, playing


def classes(chart, lead: list, bass: list, part: list, tol_beats: float) -> dict:
    """bar start tick -> class of ``part`` in that bar."""
    if not (lead and bass and part):
        return {}
    rows, _m = R.analyse(chart, lead, bass, part, tol_beats=tol_beats, sp={})
    return {r["tick"]: r["class"] for r in rows}


def compare(c: Counter, chart, lead: list, bass: list, official: list, part: list, mode: str) -> None:
    """Add ``part`` (on ``chart``'s ticks) against the official rhythm part to the counts."""
    tol = chart.resolution / 16
    if mode == "chart":
        pairs = R.match(official, part, tol)
    else:
        import eval_generate as E
        tm = chart.tempo_map()
        pairs = E.match([tm.seconds(n.tick) for n in official], [tm.seconds(n.tick) for n in part], AUDIO_TOL)
    c["tp"] += len(pairs)
    c["ref"] += len(official)
    c["gen"] += len(part)
    c["exact"] += sum(official[i].lanes == part[j].lanes for i, j in pairs)
    c["chord"] += sum(len(n.lanes) > 1 for n in part)
    low = [n.lanes[0] for n in part if n.lanes[0] != chartio.OPEN]
    c["pairs"] += max(len(low) - 1, 0)
    c["moved"] += sum(a != b for a, b in zip(low, low[1:]))
    c["big"] += sum(abs(a - b) >= 2 for a, b in zip(low, low[1:]))
    beats = 1 / 16 if mode == "chart" else 1 / 8
    want = classes(chart, lead, bass, official, beats)
    got = classes(chart, lead, bass, part, beats)
    for tick, w in want.items():
        g = got.get(tick, "rest")
        c["bars"] += 1
        c["agree"] += g == w
        c["compatible"] += g == w or (g == "both" and w in ("follows_lead", "follows_bass")) \
            or (w == "both" and g in ("follows_lead", "follows_bass"))
    changes, playing = switches([got[t] for t in sorted(got)])
    c["switches"] += changes
    c["playing"] += playing


def summary(c: Counter, ratios: list) -> dict:
    p, r = c["tp"] / max(c["gen"], 1), c["tp"] / max(c["ref"], 1)
    return {"onset_F": round(2 * p * r / max(p + r, 1e-9), 4), "lanes": round(c["exact"] / max(c["tp"], 1), 4),
            "chord": round(c["chord"] / max(c["gen"], 1), 4),
            "nps_ratio": round(statistics.median(ratios), 4) if ratios else None,
            "class_agree": round(c["agree"] / max(c["bars"], 1), 4),
            "class_compatible": round(c["compatible"] / max(c["bars"], 1), 4),
            "switches_per_bar": round(c["switches"] / max(c["playing"], 1), 4),
            "fret_change": round(c["moved"] / max(c["pairs"], 1), 4),
            "big_jumps": round(c["big"] / max(c["pairs"], 1), 4),
            "violations": c["violations"], "notes": c["gen"]}


def official_parts(song: dict) -> tuple:
    """(chart, lead, bass, rhythm) Expert of a discovered song, or None when one is missing."""
    chart, parts = R.load_song(song["folder"])
    got = (chart.parts.get(("guitar", "expert"), []), chart.parts.get(("bass", "expert"), []),
           parts.get("expert", []))
    return (chart, *got) if all(len(p) >= R.MIN_NOTES for p in got) else None


def audio_parts(song: dict, chart) -> tuple | None:
    """(timeline, lead, bass) the app's generator makes from the song's separated stems, on its own grid."""
    import eval_generate as E
    import eval_styles as S
    split = song["source"]
    if split not in ("rhythm", "dev", "final"):
        return None
    entry = next((s for s in G.external_songs(split) if s["folder"].name == Path(song["folder"]).name), None)
    if entry is None or G.sep_dir(entry) is None:
        return None
    d = E.SongData(entry, "sep", ["guitar", "bass"])
    if not d.ok or "guitar" not in d.prob or "bass" not in d.prob:
        return None
    lead, bass = (S.build(d, inst, "hybrid").get("expert", []) for inst in ("guitar", "bass"))
    tempos, _first = d.grid.tempo_map()
    return chartio.Chart(192, tempos, [(0, d.grid.beats_per_bar, 4)]), lead, bass


def onto(notes: list, own, chart, delay: float) -> list:
    """Notes of the generated timeline ``own`` as ticks of the official ``chart``."""
    a, b = own.tempo_map(), chart.tempo_map()
    out = {}
    for n in notes:
        tick = b.ticks(max(0.0, a.seconds(n.tick) - delay))
        length = b.ticks(max(0.0, a.seconds(n.tick + n.length) - delay)) - tick if n.length else 0
        out[tick] = Note(tick, length, n.lanes, n.flags)
    return [out[t] for t in sorted(out)]


def evaluate(songs: list, mode: str, params: dict) -> dict:
    counts, ratios, per_song, skipped = defaultdict(Counter), defaultdict(list), [], Counter()
    for song in songs:
        try:
            found = official_parts(song)
            if found is None:
                skipped["no official expert lead, bass and rhythm"] += 1
                continue
            chart, lead, bass, official = found
            if mode == "chart":
                timeline, made_lead, made_bass = chart, lead, bass
            else:
                made = audio_parts(song, chart)
                if made is None:
                    skipped["no separated stems"] += 1
                    continue
                timeline, made_lead, made_bass = made
            parts = {"weave": rhythm.weave(made_lead, made_bass, timeline, params), "lead": made_lead}
        except Exception as e:  # noqa: BLE001 - one bad song must not stop the run
            skipped["failed"] += 1
            print("skipped", song["key"], song["name"], f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            continue
        row = {"song": song["name"], "split": song["split"]}
        parts["official"] = official
        for name, part in parts.items():
            c = Counter()
            if name != "official":
                c["violations"] = sum(grammar.violations(part, "guitar", "expert", "hybrid",
                                                         timeline.resolution).values())
                if mode == "audio":
                    part = onto(part, timeline, chart, G.delay_of({"ini": chartio.read_song_ini(song["folder"])}))
            compare(c, chart, lead, bass, official, part, mode)
            ratio = len(part) / len(official)
            for group in (song["split"], "all"):
                counts[(group, name)].update(c)
                ratios[(group, name)].append(ratio)
            row[name] = summary(c, [ratio])
        per_song.append(row)
        print(song["name"], json.dumps(row["weave"]), flush=True)
    groups = defaultdict(dict)
    for (group, name), c in counts.items():
        groups[group][name] = summary(c, ratios[(group, name)])
    return {"mode": mode, "model": params.get("source"), "songs": len(per_song), "skipped": dict(skipped),
            "summary": dict(groups), "per_song": per_song}


def main(argv: list | None = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", default="chart", choices=("chart", "audio"))
    ap.add_argument("--splits", nargs="+", default=["rhythm-test", "dev", "final"], choices=R.SPLITS)
    ap.add_argument("--model", type=Path, default=rhythm.MODEL_PATH)
    ap.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    songs = [s for s in R.discover(G.DATA) if s["split"] in a.splits]
    result = evaluate(songs, a.mode, rhythm.load_params(str(a.model)))
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(f"\n{a.mode} mode, {result['songs']} songs, skipped {result['skipped']}, model: {result['model']}")
    for group, parts in result["summary"].items():
        for name, row in parts.items():
            print(f"{group:12} {name:9}", " ".join(f"{k}={v}" for k, v in row.items()))
    return result


if __name__ == "__main__":
    main()
