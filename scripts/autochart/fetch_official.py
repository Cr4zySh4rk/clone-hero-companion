#!/usr/bin/env python3
"""Fetch official (Harmonix / Neversoft) charts from Chorus Encore as auto-charting training data.

  python3 -I fetch_official.py [--out /home/claude/acdata/official] [--test /home/claude/acdata/external] [--stem-gb 9]

Stages: enumerate -> exclude test songs -> de-duplicate -> chart-only fetch (HTTP Range into the
.sng) -> audio stems for a subset. Resumable: rerun to continue (--refresh re-queries the search).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed

API = "https://api.enchor.us/search"
FILES = "https://files.enchor.us"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
STYLES = ("harmonix", "neversoft")
QUERIES = ("harmonix", "neversoft", "Rock Band", "Guitar Hero")
WORKERS = 4
HEAD = 64 * 1024
CHART_NAMES = ("notes.mid", "notes.chart")
STEM_RE = re.compile(r"^(guitar|rhythm|bass|drums(_[1-4])?|song|vocals(_[12])?|keys)\.(opus|ogg|mp3|wav)$")
FREE_FLOOR = 6 * 1024 ** 3

_log_lock = threading.Lock()
_log_file = None


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    with _log_lock:
        print(line, flush=True)
        if _log_file:
            _log_file.write(line + "\n")
            _log_file.flush()


class Gone(Exception):
    pass


def curl(url: str, extra: list[str], tries: int = 5) -> bytes:
    """GET/POST through curl (files.enchor.us refuses urllib). Retries with exponential backoff."""
    ranged = "-r" in extra
    err = ""
    for attempt in range(tries):
        p = subprocess.run(["curl", "-sS", "-A", UA, "--connect-timeout", "20", "--speed-limit", "1000",
                            "--speed-time", "60", "--max-time", "900", "-w", "\n%{http_code}", *extra, url],
                           capture_output=True)
        body, _, code = p.stdout.rpartition(b"\n")
        code = code.decode(errors="replace")
        if p.returncode == 0 and code in (("206",) if ranged else ("200", "201")):
            return body
        if code in ("404", "410"):
            raise Gone(f"HTTP {code}")
        err = f"curl {p.returncode} HTTP {code} {p.stderr.decode(errors='replace').strip()[:200]}"
        if attempt < tries - 1:
            time.sleep(min(60, (5 if code in ("429", "503") else 1) * 2 ** attempt) + random.random())
    raise IOError(err)


def fetch_range(md5: str, start: int, length: int, limit: int | None = None) -> bytes:
    # --max-filesize guards against a server that ignores Range and sends the whole package
    return curl(f"{FILES}/{md5}.sng", ["-r", f"{start}-{start + length - 1}", "--max-filesize",
                                        str(limit or max(length, 1) + 1024)])


def unmask(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    key = bytes(mask[i & 15] ^ i for i in range(256))
    full = (key * (len(data) // 256 + 1))[:len(data)]
    return (int.from_bytes(data, "little") ^ int.from_bytes(full, "little")).to_bytes(len(data), "little")


class Short(Exception):
    pass


def parse_header(buf: bytes):
    """-> (mask, metadata, {name: (size, offset)}); raises Short if buf ends before the index does."""
    pos = 0

    def take(n: int) -> bytes:
        nonlocal pos
        if n < 0 or n > 1 << 22:
            raise ValueError("implausible length in SNG header")
        if pos + n > len(buf):
            raise Short()
        pos += n
        return buf[pos - n:pos]

    head = take(26)
    if head[:6] != b"SNGPKG":
        raise ValueError("not an SNG file")
    mask = head[10:26]
    _, count = struct.unpack("<QQ", take(16))
    meta = {}
    for _i in range(count):
        k = take(struct.unpack("<i", take(4))[0]).decode("utf-8", "replace")
        meta[k.lower()] = take(struct.unpack("<i", take(4))[0]).decode("utf-8", "replace")
    _, count = struct.unpack("<QQ", take(16))
    files = {}
    for _i in range(count):
        name = take(take(1)[0]).decode("utf-8", "replace")
        size, off = struct.unpack("<QQ", take(16))
        files[name] = (size, off)
    return mask, meta, files


def read_header(md5: str):
    want = HEAD
    while True:
        buf = fetch_range(md5, 0, want)
        try:
            return (*parse_header(buf), buf)
        except Short:
            if len(buf) < want or want >= 8 << 20:
                raise ValueError("truncated SNG header")
            want *= 4


def write_atomic(path: str, data: bytes | str) -> None:
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)
    os.replace(tmp, path)


def dump(path: str, obj) -> None:
    write_atomic(path, json.dumps(obj, indent=1, ensure_ascii=False))


def load(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def clean(s) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", "", str(s or ""))).strip()


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", clean(s)).lower().replace("&", " and ")
    s = "".join(c for c in s if not unicodedata.combining(c))
    stripped = re.sub(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}", " ", s)
    out = "".join(c for c in re.sub(r"^\s*the\s+", "", stripped) if c.isalnum())
    return out or "".join(c for c in s if c.isalnum())


def song_key(c: dict) -> tuple[str, str]:
    return norm(c["artist"]), norm(c["name"])


# ---------------------------------------------------------------- enumerate

def search(text: str, page: int) -> dict:
    body = json.dumps({"search": text, "page": page, "per_page": 250})
    return json.loads(curl(API, ["-H", "Content-Type: application/json", "--data-raw", body]))


def enumerate_charts() -> tuple[list[dict], dict]:
    found, stats = {}, {}
    for q in QUERIES:
        page, hits, new = 1, 0, 0
        while True:
            d = search(q, page)
            data = d.get("data") or []
            if not data:
                break
            hits += len(data)
            for c in data:
                style = clean(c.get("charter")).lower()
                md5 = str(c.get("md5") or "")
                if style not in STYLES or md5 in found or not re.fullmatch(r"[0-9a-f]{32}", md5):
                    continue
                nd = c.get("notesData") or {}
                levels: dict = {}
                for n in nd.get("noteCounts") or []:
                    if (n.get("count") or 0) > 0:
                        levels.setdefault(n.get("instrument"), []).append(n.get("difficulty"))
                found[md5] = {
                    "md5": md5, "style": style, "artist": clean(c.get("artist")), "name": clean(c.get("name")),
                    "charter": c.get("charter"), "album": c.get("album"), "year": c.get("year"),
                    "song_length": c.get("song_length"),
                    "diffs": {k: v for k, v in c.items() if k.startswith("diff_")},
                    "instruments": sorted(set(nd.get("instruments") or []) | set(levels)),
                    "levels": levels, "modified": c.get("modifiedTime"), "pack": c.get("packName"),
                }
                new += 1
            log(f"search {q!r} page {page}: {len(data)} of {d.get('found')} (official so far {len(found)})")
            page += 1
            time.sleep(0.3)
        stats[q] = {"results": hits, "new_official": new}
    return list(found.values()), stats


def test_songs(test_dir: str) -> tuple[set, set]:
    md5s, keys = set(), set()
    for fn in ("manifest.json", "manifest_rhythm.json"):
        for e in load(os.path.join(test_dir, fn)):   # a missing file must abort, not leak test songs
            md5s.add(e["md5"])
            keys.add(song_key(e))
    return md5s, keys


def select(charts: list[dict], md5s: set, keys: set):
    excluded, best = [], {}
    for c in charts:
        why = "md5" if c["md5"] in md5s else "artist+title" if song_key(c) in keys else None
        if why:
            excluded.append({k: c[k] for k in ("md5", "style", "artist", "name")} | {"reason": why})
            continue
        k = (*song_key(c), c["style"])
        rank = (len(c["instruments"]), sum(map(len, c["levels"].values())), c.get("modified") or "", c["md5"])
        if k not in best or rank > best[k][0]:
            best[k] = (rank, c)
    return excluded, sorted((c for _, c in best.values()), key=lambda c: (c["style"], c["artist"], c["name"]))


# ---------------------------------------------------------------- charts

def fetch_chart(c: dict, out: str) -> dict:
    d = os.path.join(out, "charts", c["md5"])
    info_path = os.path.join(d, "info.json")
    if os.path.exists(info_path):
        return load(info_path)
    mask, meta, files, buf = read_header(c["md5"])
    os.makedirs(d, exist_ok=True)
    got = []
    for name, (size, off) in files.items():
        low = name.lower()
        if low not in CHART_NAMES:
            continue
        if size > 32 << 20:
            raise ValueError(f"{name} implausibly large ({size})")
        raw = buf[off:off + size] if off + size <= len(buf) else fetch_range(c["md5"], off, size)
        if len(raw) != size:
            raise IOError(f"short read of {name}: {len(raw)}/{size}")
        write_atomic(os.path.join(d, low), unmask(raw, mask))
        got.append(low)
    if not got:
        raise ValueError("no notes.mid / notes.chart in package")
    one_line = lambda s: re.sub(r"[\r\n]+", " ", s)
    write_atomic(os.path.join(d, "song.ini"),
                 "[song]\n" + "".join(f"{one_line(k)} = {one_line(v)}\n" for k, v in meta.items()))
    info = {"mask": mask.hex(), "files": {n: [s, o] for n, (s, o) in files.items()}, "charts": got}
    dump(info_path, info)
    return info


# ---------------------------------------------------------------- stems

def stem_entries(info: dict) -> dict:
    return {n.lower(): (s, o) for n, (s, o) in info["files"].items() if STEM_RE.match(n.lower()) and s > 0}


def eligible(c: dict, info: dict) -> bool:
    if not {"guitar", "bass", "drums"} <= set(c["instruments"]):
        return False
    stems = {n.rsplit(".", 1)[0] for n in stem_entries(info)}
    return "guitar" in stems and bool(stems & {"rhythm", "bass"}) and any(s.startswith("drums") for s in stems)


def diverse(charts: list[dict]) -> list[dict]:
    """Round-robin over artists, so a budget cut still spans as many artists as possible."""
    rng = random.Random(1234)
    by: dict = {}
    for c in sorted(charts, key=lambda c: c["md5"]):
        by.setdefault(norm(c["artist"]), []).append(c)
    queues = [by[a] for a in sorted(by)]
    rng.shuffle(queues)
    out = []
    while queues:
        out += [q.pop() for q in queues]
        queues = [q for q in queues if q]
    return out


def plan_stems(charts, infos, budget: int, neversoft_share: float):
    """Neversoft first (scarcer), up to its share of the budget, then Harmonix; any leftover
    goes back to Neversoft."""
    size = {c["md5"]: sum(s for s, _ in stem_entries(infos[c["md5"]]).values())
            for c in charts if c["md5"] in infos}
    pool = {s: diverse([c for c in charts if c["md5"] in infos and c["style"] == s and eligible(c, infos[c["md5"]])])
            for s in STYLES}
    plan, used, seen = [], 0, set()

    def take(style: str, cap: float, skip_shared: bool):
        nonlocal used
        for c in pool[style]:
            k = song_key(c)
            if c["md5"] in seen or (skip_shared and k in {song_key(p) for p in plan}):
                continue
            if used + size[c["md5"]] <= cap:
                plan.append(c)
                seen.add(c["md5"])
                used += size[c["md5"]]

    take("neversoft", budget * neversoft_share, False)
    take("harmonix", budget, True)
    take("neversoft", budget, False)
    return plan, {s: len(v) for s, v in pool.items()}, {s: sum(size[c["md5"]] for c in v) for s, v in pool.items()}


_disk_lock = threading.Lock()
_reserved = 0


def fetch_stems(c: dict, info: dict, out: str) -> list[str] | None:
    global _reserved
    d = os.path.join(out, "stems", c["md5"])
    entries = stem_entries(info)
    todo = {n: e for n, e in entries.items()
            if not (os.path.exists(os.path.join(d, n)) and os.path.getsize(os.path.join(d, n)) == e[0])}
    need = sum(s for s, _ in todo.values())
    with _disk_lock:
        if shutil.disk_usage(out).free - _reserved - need < FREE_FLOOR:
            log(f"disk floor reached, skipping {c['artist']} - {c['name']}")
            return None
        _reserved += need
    try:
        os.makedirs(d, exist_ok=True)
        mask = bytes.fromhex(info["mask"])
        for name, (size, off) in todo.items():
            if size > 200 << 20:
                raise ValueError(f"{name} implausibly large ({size})")
            raw = fetch_range(c["md5"], off, size)
            if len(raw) != size:
                raise IOError(f"short read of {name}: {len(raw)}/{size}")
            write_atomic(os.path.join(d, name), unmask(raw, mask))
    finally:
        with _disk_lock:
            _reserved -= need
    return sorted(entries)


def parallel(fn, items, label: str):
    results, failed = {}, {}
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(fn, c): c for c in items}
        for i, f in enumerate(as_completed(futs), 1):
            c = futs[f]
            try:
                r = f.result()
                if r is not None:
                    results[c["md5"]] = r
            except Exception as e:
                failed[c["md5"]] = {"artist": c["artist"], "name": c["name"], "style": c["style"], "error": str(e)}
                log(f"FAIL {label} {c['md5']} {c['artist']} - {c['name']}: {e}")
            if i % 50 == 0 or i == len(items):
                log(f"{label} {i}/{len(items)} ok={len(results)} failed={len(failed)}")
    return results, failed


def count(charts) -> dict:
    return {s: sum(c["style"] == s for c in charts) for s in STYLES} | {"total": len(charts)}


def main() -> None:
    global _log_file
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="/home/claude/acdata/official")
    ap.add_argument("--test", default="/home/claude/acdata/external")
    ap.add_argument("--stem-gb", type=float, default=9.0)
    ap.add_argument("--neversoft-share", type=float, default=0.5,
                    help="max fraction of the stem budget Neversoft takes before Harmonix gets a turn")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--no-stems", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    _log_file = open(os.path.join(a.out, "fetch.log"), "a", encoding="utf-8")

    enum_path = os.path.join(a.out, "enumerated.json")
    if a.refresh or not os.path.exists(enum_path):
        charts, stats = enumerate_charts()
        dump(enum_path, {"queries": stats, "charts": charts})
    else:
        charts = load(enum_path)["charts"]
    log(f"enumerated {count(charts)}")

    excluded, selected = select(charts, *test_songs(a.test))
    dump(os.path.join(a.out, "excluded.json"), excluded)
    log(f"excluded (test songs) {count(excluded)}")
    log(f"after de-duplication {count(selected)}")

    infos, chart_failed = parallel(lambda c: fetch_chart(c, a.out), selected, "charts")

    def manifest(stems: dict):
        rows = []
        for c in selected:
            info = infos.get(c["md5"])
            if not info:
                continue
            rows.append({k: c[k] for k in ("md5", "style", "artist", "name", "charter", "song_length",
                                           "diffs", "instruments", "levels")}
                        | {"files": {n: s for n, (s, _) in info["files"].items()},
                           "charts": info["charts"], "stems": stems.get(c["md5"], [])})
        dump(os.path.join(a.out, "manifest.json"), rows)
        return rows

    manifest({})
    log(f"charts fetched {count([c for c in selected if c['md5'] in infos])}")

    stems, stem_failed = {}, {}
    if not a.no_stems:
        plan, pool, pool_bytes = plan_stems(selected, infos, int(a.stem_gb * 1e9), a.neversoft_share)
        log(f"stem-eligible {pool} bytes {pool_bytes}; planned {count(plan)}")
        stems, stem_failed = parallel(lambda c: fetch_stems(c, infos[c["md5"]], a.out), plan, "stems")
    rows = manifest(stems)

    def du(sub):
        return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(os.path.join(a.out, sub)) for f in fs)

    report = {
        "enumerated": count(charts), "excluded": count(excluded), "deduped": count(selected),
        "charts_fetched": count(rows), "songs_with_stems": count([r for r in rows if r["stems"]]),
        "chart_bytes": du("charts"), "stem_bytes": du("stems"),
        "disk_free_bytes": shutil.disk_usage(a.out).free,
        "failed_charts": chart_failed, "failed_stems": stem_failed,
    }
    dump(os.path.join(a.out, "report.json"), report)
    log("DONE " + json.dumps({k: v for k, v in report.items() if not k.startswith("failed")}))


if __name__ == "__main__":
    sys.exit(main())
