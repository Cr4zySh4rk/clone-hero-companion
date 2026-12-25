"""Lead/rhythm split against official charts that have both PART GUITAR and PART RHYTHM.

    python eval_split.py --mode sep|true   # the external "rhythm" set: evaluation only, never tune on it

Both generated parts are compared with their official counterparts, next to the plain alternative of
writing the single guitar transcription for both.
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_generate as E  # noqa: E402
import gen_data as G  # noqa: E402
from chcompanion.autochart import chartio, guitarsplit, pitched  # noqa: E402
from chcompanion.autochart.separate import decode_audio  # noqa: E402


def read_rhythm(folder: Path) -> list:
    """The official Expert PART RHYTHM of a notes.mid (chartio itself only reads lead, bass, drums)."""
    data = (folder / "notes.mid").read_bytes()
    header, chunks = chartio.split_chunks(data)
    keep = []
    for i, c in enumerate(chunks):
        name = chartio._event_name(c)
        if i == 0:
            keep.append(c)
        elif name == "PART RHYTHM":
            keep.append(chartio.build_track("PART GUITAR", [(t, 1, r) for t, r in chartio.track_events(c)
                                                            if chartio._meta(r)[0] != 0x03]))
    chart = chartio.read_mid(chartio.assemble(header, keep), chartio.read_song_ini(folder))
    return chart.parts.get(("guitar", "expert"), [])


def main():
    mode = sys.argv[sys.argv.index("--mode") + 1] if "--mode" in sys.argv else "sep"
    totals = {k: Counter() for k in ("split lead", "split rhythm", "single lead", "single rhythm")}
    songs = differs = wide = 0
    for song in G.external_songs("rhythm"):
        if mode == "sep" and G.sep_dir(song) is None:
            continue
        d = E.SongData(song, mode, [])
        refs = {"lead": d.chart.parts.get(("guitar", "expert"), []), "rhythm": read_rhythm(song["folder"])}
        if not all(refs.values()):
            continue
        stem = decode_audio(G.sep_files(G.sep_dir(song))["guitar"] if mode == "sep"
                            else G.stem_groups(song["stems"])["guitar"])
        both = guitarsplit.parts(stem, d.grid, song["style"])
        single = pitched.transcribe("guitar", stem, d.grid, song["style"])
        songs += 1
        wide += both["width"] >= guitarsplit.MIN_WIDTH
        differs += [n.tick for n in refs["lead"]] != [n.tick for n in refs["rhythm"]]
        for name in ("lead", "rhythm"):
            d.score("guitar", both[name], totals[f"split {name}"], refs[name])
            d.score("guitar", single, totals[f"single {name}"], refs[name])
    print(f"{mode} stems: {songs} songs; official lead and rhythm differ in {differs}; stem wide enough to split in {wide}")
    for key, c in totals.items():
        r = E.row("guitar", c)
        print(f"{key:14}", " ".join(f"{k}={r[k]:.3f}" for k in
                                    ("onset_F", "nps_ratio", "lane_acc", "motion", "chord_rate", "chord_ref")))


if __name__ == "__main__":
    main()
