"""Recompute models/density_ref.json from the official charts (test songs excluded by title)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_data as G  # noqa: E402
import official_extra as OX  # noqa: E402
from chcompanion.autochart import chartio, density  # noqa: E402


_folders: dict = {}


def folder_of(md5: str) -> Path:
    """The chart folder of an id that official_charts() yielded."""
    return _folders.get(md5) or G.DATA / "official" / "charts" / md5


def official_charts():
    """(style, md5, Chart) for every official chart outside the test sets."""
    test = set()
    for split in ("dev", "final"):
        test |= {s["title"] for s in G.external_songs(split)}
    root = G.DATA / "official"
    for row in json.loads((root / "manifest.json").read_text()):
        folder = root / "charts" / row["md5"]
        if not folder.is_dir() or (folder / "source.json").is_file() or G.title_key({"name": row["name"]}, row["md5"]) in test:
            continue
        try:
            yield row["style"], row["md5"], chartio.read_chart(folder)
        except (OSError, ValueError, KeyError, IndexError) as error:
            print("skipped", row["md5"], error, file=sys.stderr)
    for row, folder in OX.rows():                    # [] unless CHC_AC_OFFICIAL_EXTRA=1
        if G.title_key({"name": row["name"]}, row["md5"]) in test:
            continue
        _folders[OX.uid(row)] = folder
        try:
            yield row["style"], OX.uid(row), chartio.read_chart(folder)
        except (OSError, ValueError, KeyError, IndexError) as error:
            print("skipped", row["dir"], error, file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=density.REF_PATH)
    args = ap.parse_args()
    ref = density.summarise((s, c) for s, _k, c in official_charts())
    args.out.write_text(json.dumps(ref, separators=(",", ":")))
    for style, insts in ref.items():
        for inst, diffs in insts.items():
            for diff, m in diffs.items():
                print(style, inst, diff, m["nps"]["n"], " ".join(
                    f"{k}={m[k]['q'][2]}" for k in ("nps", "cov", "vps_rel", "chord_share", "sustain_share",
                                                    "notes_vs_expert", "contrast", "chorus_verse") if k in m))


if __name__ == "__main__":
    main()
