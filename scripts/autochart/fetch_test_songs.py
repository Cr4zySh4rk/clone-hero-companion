#!/usr/bin/env python3
"""Rebuild acdata/external/{dev,final,rhythm}/<md5>/ from the two test manifests. Resumable."""
import json, os, re, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_official as F

DATA = os.environ.get("CHC_AC_DATA") or os.path.expanduser("~/acdata")
ROOT = os.path.join(DATA, "external")
PART = os.path.join(DATA, "partial")
KEEP = re.compile(r"^(notes\.(mid|chart)|(guitar|rhythm|bass|drums(_\d)?|song|vocals(_\d)?|keys)\.(opus|ogg|mp3|wav))$", re.I)


def one(e):
    md5 = e["md5"]
    assert re.fullmatch(r"[0-9a-f]{32}", md5) and e["split"] in ("dev", "final", "rhythm")
    dest = os.path.join(ROOT, e["split"], md5)
    if os.path.exists(os.path.join(dest, "meta.json")):
        return []
    part = os.path.join(PART, md5)
    os.makedirs(part, exist_ok=True)
    mask, meta, files, _ = F.read_header(md5)
    names = []
    for name, (size, off) in files.items():
        if not KEEP.match(name):
            continue
        low = name.lower()
        path = os.path.join(part, low)
        if not (os.path.exists(path) and os.path.getsize(path) == size):
            if size > 200 << 20 or shutil.disk_usage(PART).free - size < F.FREE_FLOOR:
                raise IOError(f"{low}: too large or disk floor reached")
            raw = F.fetch_range(md5, off, size)
            if len(raw) != size:
                raise IOError(f"short read of {low}")
            F.write_atomic(path, F.unmask(raw, mask))
        names.append(low)
    if not any(n.startswith("notes.") for n in names):
        raise ValueError("no chart in package")
    one_line = lambda s: re.sub(r"[\r\n]+", " ", s)
    F.write_atomic(os.path.join(part, "song.ini"),
                   "[song]\n" + "".join(f"{one_line(k)} = {one_line(v)}\n" for k, v in meta.items()))
    F.write_atomic(os.path.join(part, "meta.json"), json.dumps(
        {k: e.get(k) for k in ("md5", "style", "split", "artist", "name")} | {"files": sorted(names + ["song.ini"])}))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.replace(part, dest)
    missing = sorted({f.lower() for f in e.get("files", []) if KEEP.match(f)} - set(names))
    return missing


songs = F.load(os.path.join(ROOT, "manifest.json")) + F.load(os.path.join(ROOT, "manifest_rhythm.json"))
res, failed = F.parallel(one, songs, "test-songs")
gaps = {k: v for k, v in res.items() if v}
F.log(f"DONE songs={len(songs)} ok={len(res)} failed={json.dumps(failed)} missing_files={json.dumps(gaps)}")
