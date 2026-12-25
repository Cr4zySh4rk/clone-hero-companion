"""Stage a: official (Harmonix / Neversoft) charts and audio stems, through fetch_official.py."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import common as K

KEEP = re.compile(r"^(notes\.(mid|chart)|song\.ini|(guitar|rhythm|bass|drums(_\d)?|song|vocals(_\d)?|keys|crowd)"
                  r"\.(opus|ogg|mp3|wav))$", re.I)


def age(folder) -> None:
    """corpus.py skips stems written in the last two minutes; ours are complete, so date them back."""
    past = time.time() - 600
    for f in folder.iterdir():
        os.utime(f, (past, past))


def run_parallel(fn, items, label: str, workers: int = 4) -> tuple[dict, int]:
    results, failed, bar = {}, 0, K.Progress(label, len(items))
    with ThreadPoolExecutor(workers) as ex:
        futures = {ex.submit(fn, c): c for c in items}
        for f in as_completed(futures):
            c = futures[f]
            try:
                results[c["md5"]] = f.result()
                bar.tick()
            except Exception as e:  # noqa: BLE001 - one song must not stop the fetch; a rerun retries it
                failed += 1
                K.log(f"FAIL {label} {c['md5']} {c.get('artist')} - {c.get('name')}: {e}")
                bar.tick(False)
    return results, failed


def fetch_test(F, entry: dict) -> None:
    """One evaluation song (dev / final / rhythm) with every stem; never trained on."""
    dest = K.DATA / "external" / entry["split"] / entry["md5"]
    if (dest / "meta.json").exists():
        return
    part = K.DATA / "partial" / entry["md5"]     # gen_data wants every dev folder to be complete
    part.mkdir(parents=True, exist_ok=True)
    mask, meta, files, _buf = F.read_header(entry["md5"])
    names = []
    for name, (size, off) in files.items():
        if not KEEP.match(name):
            continue
        low = name.lower()
        if not ((part / low).exists() and (part / low).stat().st_size == size):
            raw = F.fetch_range(entry["md5"], off, size)
            if len(raw) != size:
                raise IOError(f"short read of {name}")
            F.write_atomic(str(part / low), F.unmask(raw, mask))
        names.append(low)
    if not any(n.startswith("notes.") for n in names):
        raise ValueError("no chart in package")
    if "song.ini" not in names:
        F.write_atomic(str(part / "song.ini"),
                       "[song]\n" + "".join(f"{k} = {' '.join(v.splitlines())}\n" for k, v in meta.items()))
    F.write_atomic(str(part / "meta.json"), json.dumps(
        {"md5": entry["md5"], "style": entry["style"], "split": entry["split"], "artist": entry.get("artist"),
         "name": entry.get("name"), "files": sorted(names)}))
    age(part)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part, dest)


def run(limit: int, stem_gb: float, keep_free_gb: float) -> None:
    K.import_app()
    import fetch_official as F
    import gen_data as G

    F.log = K.log
    F.FREE_FLOOR = int(keep_free_gb * 1e9)
    if not shutil.which("curl"):
        raise RuntimeError("curl was not found (Windows 10 1803 and later ship C:\\Windows\\System32\\curl.exe)")
    out = K.DATA / "official"
    out.mkdir(parents=True, exist_ok=True)

    # --- evaluation songs
    tests = F.load(str(K.HERE / "data" / "manifest.json")) + F.load(str(K.HERE / "data" / "manifest_rhythm.json"))
    if limit:
        tests = [e for s in K.SPLITS for e in [x for x in tests if x["split"] == s][:limit]]
    _r, test_failed = run_parallel(lambda e: fetch_test(F, e), tests, "test songs")

    # --- training songs
    enum = out / "enumerated.json"
    if not enum.exists():
        K.status(step="search")
        charts, stats = F.enumerate_charts()
        if len(charts) < 100:
            raise RuntimeError(f"the chart search returned only {len(charts)} official charts")
        F.dump(str(enum), {"queries": stats, "charts": charts})
    charts = F.load(str(enum))["charts"]
    md5s, keys = F.test_songs(str(K.HERE / "data"))
    # the library's held-out songs are test songs too
    keys |= {(F.norm(s["ini"].get("artist", "")), F.norm(s["ini"].get("name", "")))
             for s in G.library_songs() if s["split"] == "held"}
    excluded, selected = F.select(charts, md5s, keys)
    F.dump(str(out / "excluded.json"), excluded)
    K.log(f"official {F.count(charts)}; test songs excluded {F.count(excluded)}; kept {F.count(selected)}")
    if limit:
        selected = F.diverse(selected)[:limit * 8]

    infos, chart_failed = run_parallel(lambda c: F.fetch_chart(c, str(out)), selected, "charts")
    eligible = [c for c in F.diverse([c for c in selected if c["md5"] in infos]) if F.eligible(c, infos[c["md5"]])]
    if limit:           # dry run: the shortest ones
        eligible = sorted(eligible, key=lambda c: sum(s for s, _ in F.stem_entries(infos[c["md5"]]).values()))[:limit]
    plan, used = [], 0
    for c in eligible:
        size = sum(s for s, _ in F.stem_entries(infos[c["md5"]]).values())
        if used + size > stem_gb * 1e9:
            continue
        used += size
        plan.append(c)
    K.log(f"songs with all stems: {len(eligible)}; planned {len(plan)} ({used / 1e9:.1f} GB)")
    todo = plan

    def stems(c):
        got = F.fetch_stems(c, infos[c["md5"]], str(out))
        if got is None:
            raise IOError("disk floor reached")
        age(out / "stems" / c["md5"])
        return got

    _r, stem_failed = run_parallel(stems, todo, "stems")
    F.dump(str(K.DATA / "plan.json"), [c["md5"] for c in plan])
    K.status(counts={"planned": len(plan), "tests": len(tests), "failed_tests": test_failed,
                     "failed_charts": chart_failed, "failed_stems": stem_failed})
    have = sum((K.DATA / "external" / e["split"] / e["md5"] / "meta.json").exists() for e in tests)
    K.log(f"fetch: {have}/{len(tests)} evaluation songs, {len(infos)}/{len(selected)} charts, "
          f"{len(todo) - stem_failed}/{len(todo)} songs with stems")
    if have < len(tests) * 0.75 or stem_failed > max(5, len(todo) * 0.25):
        raise SystemExit(f"too many downloads failed (evaluation songs {have}/{len(tests)}, stems failed "
                         f"{stem_failed}); run again to retry")


if __name__ == "__main__":
    K.environment(os.environ.get("CHC_AC_DEVICE") or "cpu")
    run(int(os.environ.get("WINKIT_LIMIT") or 0), K.knob("STEM_BUDGET_GB", float), K.knob("KEEP_FREE_GB", float))
