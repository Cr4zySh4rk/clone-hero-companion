#!/usr/bin/env python3
"""Community charts (Chorus Encore, RhythmVerse) as extra TIMING and RHYTHM-WEAVING training data.

    python fetch_community.py enumerate [--max-pages N] [--sources encore,rhythmverse] [--refresh]
    python fetch_community.py select    [--target 2000] [--rhythm-quota 500] [--config filters.json]
    python fetch_community.py download  [--workers 4] [--max-gb 60] [--keep-free-gb 8]
    python fetch_community.py check

Everything goes to <CHC_AC_DATA>/community; every phase can be stopped and run again. Frets, chords,
sustains, the reducer and density keep learning from official charts only, and the official test songs
are excluded here so they stay an unseen referee.

THE BAR (owner's): a chart is viable only with >= 20 rating votes AND an average rating above 4.5 of 5.
As of December 2026 NEITHER SOURCE'S API HAS STAR RATINGS (RhythmVerse's "rating" field is the content
rating: ff / sr / nr), so with the default settings nothing qualifies; `select` says so and reports how
many charts would pass on likes instead. To accept that stand-in, put {"liked_by": "thanks"} in a
--config file: >= min_votes RhythmVerse "thanks" and enough downloads. Among charts that pass, the
ranking is a Wilson lower bound times log10(downloads). Encore has no ratings, likes or downloads, so an
Encore chart qualifies only if (a) the same song by the same charter passes the bar on RhythmVerse, or
(b) its charter has >= charter_min_voted charts that pass it (or is listed in "trusted_charters").

RhythmVerse's robots.txt disallows all automated access. It is checked at run time and the source is
skipped unless --rhythmverse-permission is given (only once the site's owners have agreed).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import urllib.robotparser
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import fetch_official as F                                    # noqa: E402  (.sng ranged reads through curl)
from chcompanion import favmatch, sng                         # noqa: E402
from chcompanion.net import urlopen                           # noqa: E402
from chcompanion.sources import encore, hosts, rhythmverse    # noqa: E402
from chcompanion.sources.install import _extract              # noqa: E402

CONFIG = {
    # the bar. liked_by: "rating" (star rating + votes) or "thanks" (RhythmVerse likes as votes; no stars)
    "liked_by": "rating",
    "min_votes": 20,
    "min_avg_rating": 4.5,            # strictly greater, on 0-5 stars
    "min_downloads": 100,             # both download bars must be met, where the source has downloads
    "min_downloads_percentile": 50,   # of all enumerated charts with downloads
    "charter_min_voted": 5,           # charts passing the bar that vouch for a charter's Encore charts
    "trusted_charters": [],           # extra charters accepted without vote data (your own judgement)
    # established charter: this many enumerated charts (or vouched for, above)
    "min_charter_charts": 10,
    "min_length": 60, "max_length": 720,
    # official / official-derived (matched against charter, pack and game source)
    "official_patterns": [r"harmonix", r"\bhmx\b", r"neversoft", r"rock\s*band", r"guitar\s*hero", r"\brb[1-4]\b",
                          r"\brbn\d?\b",            # Rock Band Network: semi-official, excluded too
                          r"\bgh(wt|wor|80s|[1-6])\b"],
    # machine-made: whole words in the charter credit
    "auto_charter_patterns": [r"\bauto\b", r"\bai\b", r"auto[\s_-]*chart", r"\bgenerator\b", r"\bgenerated\b"],
    # machine-made: phrases anywhere (charter, pack, title, album, loading phrase)
    "auto_text_patterns": [r"auto[\s_-]*chart", r"auto[\s_-]*generat", r"\bai[\s_-]*(chart|generated)",
                           r"chart[\s_-]*generator", r"clone\s*hero\s*companion", r"moonscraper\s*auto",
                           r"(fofix|frets\s*on\s*fire)\s*auto", r"harmonix\s*ripper", r"\bonyx\b"],
    # check phase: Expert rule breaks per note; only rules that matter for timing are counted
    "max_violation_rate": 0.05,
    "counted_rules": ["duplicate_tick", "too_close", "crowded", "three_hands", "chord_span", "open_chord"],
    "max_length_gap": 10.0,           # seconds between chart and audio
}
RESERVE = 0.5                         # extra ranked candidates kept for failed downloads and rejects
PARTS = ("guitar", "bass", "drums")
PERIOD = {"encore": 1.2, "rhythmverse": 2.0}       # seconds between API requests
PER_PAGE = 250
MAX_SONG_BYTES = 300 << 20
# Bulk listing identifies itself honestly as a script (never as a browser): if a site blocks it, that is its answer.
TRAINING_UA = "chc-training-fetch/1.0 (local research script; one request every few seconds)"
KEEP = re.compile(r"^(notes\.(mid|chart)|song\.ini|(guitar|rhythm|bass|drums(_\d)?|song|vocals(_\d)?|keys|crowd)"
                  r"\.(opus|ogg|mp3|wav))$", re.I)


def log(msg: str) -> None:
    F.log(msg)


def load_config(path: str | None) -> dict:
    cfg = dict(CONFIG)
    if path:
        extra = F.load(path)
        unknown = set(extra) - set(cfg)
        if unknown:
            raise SystemExit(f"unknown settings in {path}: {sorted(unknown)}")
        cfg.update(extra)
    if cfg["liked_by"] not in ("rating", "thanks"):
        raise SystemExit('liked_by must be "rating" or "thanks"')
    return cfg


# ---------------------------------------------------------------- polite HTTP

_next: dict = {}
_pace_lock = threading.Lock()


def pace(source: str, period: float | None = None) -> None:
    with _pace_lock:
        now = time.monotonic()
        at = max(now, _next.get(source, 0.0))
        _next[source] = at + (period or PERIOD.get(source, 1.0))
    time.sleep(max(0.0, at - now))


def polite(source: str, fn, tries: int = 6):
    """fn() at the source's pace; 429 / 5xx / network errors back off exponentially."""
    for attempt in range(tries):
        pace(source)
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            if attempt == tries - 1 or (code is not None and code != 429 and code < 500):
                raise
            retry = (getattr(e, "headers", None) or {}).get("Retry-After", "")
            delay = int(retry) if str(retry).isdigit() else min(300, 5 * 2 ** attempt)
            log(f"{source}: {e}; waiting {delay}s")
            time.sleep(delay)


def robots_allows(base: str, path: str) -> bool:
    """False also when robots.txt cannot be read (except 404/410: there is none)."""
    req = urllib.request.Request(base + "/robots.txt", headers={"User-Agent": TRAINING_UA})
    try:
        with urlopen(req, timeout=20) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return getattr(e, "code", None) in (404, 410)
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(text.splitlines())
    return rp.can_fetch("*", base + path)


def rhythmverse_ok(permission: bool) -> bool:
    if permission or robots_allows(rhythmverse.BASE, "/api/ch/songfiles/list"):
        return True
    log("RhythmVerse SKIPPED: its robots.txt disallows automated access. Ask the site's owners, then pass "
        "--rhythmverse-permission.")
    return False


# ---------------------------------------------------------------- enumerate

def encore_row(c: dict) -> dict:
    s = encore.normalize(c)
    return {"source": "encore", "id": s["id"], "md5": s["md5"], "artist": s["artist"], "name": s["name"],
            "album": s["album"], "charter": s["charter"], "length": s["length"], "diffs": s["difficulties"],
            "levels": s["levels"], "has_stems": None, "avg_rating": None, "votes": None, "thanks": None,
            "downloads": None, "uploaded": s["modified"], "pack": s["pack"] or "", "gamesource": "",
            "phrase": str(c.get("loading_phrase") or "")[:200],
            "url": s["downloadUrl"], "page": s["pageUrl"]}


def rhythmverse_row(song: dict) -> dict:
    s = rhythmverse.normalize(song)
    f = song.get("file") or {}
    num = rhythmverse._num
    return {"source": "rhythmverse", "id": s["id"], "md5": None, "artist": s["artist"], "name": s["name"],
            "album": s["album"], "charter": s["charter"], "length": s["length"], "diffs": s["difficulties"],
            "levels": s["levels"], "has_stems": {"stems": True, "multi": True, "single": False}.get(
                str(f.get("audio_type") or "").lower()),
            # no star rating in the API ("rating" there is the content rating)
            "avg_rating": None, "votes": None,
            "thanks": int(num(f.get("thanks")) or 0), "downloads": int(num(f.get("downloads")) or 0),
            "uploaded": f.get("upload_date"), "pack": "1" if f.get("pacchetto") in (1, "1") else "",
            "gamesource": str(f.get("gamesource") or ""), "phrase": "", "format": s["format"],
            "size": s["size"], "url": s["downloadUrl"], "page": s["pageUrl"]}


def encore_page(page: int) -> tuple[list, int]:
    # oldest first: new uploads are appended at the end, so earlier pages stay put between runs
    data = polite("encore", lambda: encore._post(
        {"search": "", "page": page, "per_page": PER_PAGE, "sort": {"type": "modifiedTime", "direction": "asc"}},
        retries=0))
    raw = data.get("data") or []
    return [encore_row(c) for c in raw], len(raw)


def rhythmverse_page(page: int) -> tuple[list, int]:
    body = [("data_type", "full"), ("records", str(PER_PAGE)), ("page", str(page)),
            ("sort[0][sort_by]", "downloads"), ("sort[0][sort_order]", "DESC")]   # most played first: the API pages only so far

    def call():
        req = urllib.request.Request(
            f"{rhythmverse.BASE}/api/ch/songfiles/list", data=urllib.parse.urlencode(body).encode(), headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest", "Accept": "application/json", "User-Agent": TRAINING_UA})
        with urlopen(req, timeout=60) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("status") != "success":
            raise RuntimeError("RhythmVerse API error")
        return (d.get("data") or {}).get("songs") or []

    raw = polite("rhythmverse", call)
    return [rhythmverse_row(x) for x in raw], len(raw)


def enumerate_source(source: str, fetch_page, root: Path, max_pages: int = 0) -> list:
    """All rows of one source, one file per page so a rerun continues where it stopped."""
    d = root / "enumerate" / (source + ("_by_downloads" if source == "rhythmverse" else ""))
    d.mkdir(parents=True, exist_ok=True)
    rows, page, last, seen = [], 1, None, set()
    while not max_pages or page <= max_pages:
        path = d / f"page_{page:05d}.json"
        if path.exists():
            got = F.load(str(path))
        else:
            try:
                batch, n = fetch_page(page)
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                if code in (401, 403, 429):     # blocked or still limited after backing off: stop, keep what we have
                    log(f"{source}: stopped at page {page} ({e}); keeping the {len(rows)} charts listed so far")
                    break
                raise
            got = {"count": n, "rows": batch}
            if n:
                F.dump(str(path), got)
                log(f"{source} page {page}: {n} charts")
        if not got["count"]:            # only an empty page ends it: Encore's pages aren't exactly PER_PAGE long
            # the last page may have grown since: drop it so the next run asks again
            if last:
                last.unlink(missing_ok=True)
            break
        fresh = [r for r in got["rows"] if r["id"] not in seen]
        if got["rows"] and len(fresh) < len(got["rows"]) / 2:
            # RhythmVerse stops paging after a fixed number of pages and then sends the same pages again
            log(f"{source}: page {page} repeats earlier pages; the listing ends here")
            path.unlink(missing_ok=True)
            break
        seen.update(r["id"] for r in fresh)
        rows += fresh
        last, page = path, page + 1
    return rows


def phase_enumerate(root: Path, sources: list, max_pages: int, permission: bool, refresh: bool) -> None:
    if refresh:
        shutil.rmtree(root / "enumerate", ignore_errors=True)
    rows = []
    for source in sources:
        if source == "rhythmverse" and not rhythmverse_ok(permission):
            continue
        fetch = encore_page if source == "encore" else rhythmverse_page
        got = enumerate_source(source, fetch, root, max_pages)
        log(f"{source}: {len(got)} charts")
        rows += got
    unique = list({r["id"]: r for r in rows}.values())
    F.dump(str(root / "enumerated.json"), unique)
    log(f"enumerated {len(unique)} charts -> enumerated.json")


# ---------------------------------------------------------------- exclusions

def song_key(artist: str, name: str) -> tuple[str, str]:
    return (favmatch.artist_key(artist).replace(" ", ""),
            favmatch.title_base(name).replace(" ", "") or favmatch.fold(name).replace(" ", ""))


def read_ini(folder: Path) -> dict:
    from chcompanion.autochart.chartio import read_song_ini
    return read_song_ini(folder)


def test_and_official(data: Path, repo_lists: Path = HERE / "winkit" / "data") -> tuple[set, set]:
    """(md5s, song keys) of every test song and official chart. Aborts rather than leak a test song."""
    md5s, keys = set(), set()

    def add(e):
        if e.get("md5"):
            md5s.add(str(e["md5"]).lower())
        if e.get("name"):
            keys.add(song_key(e.get("artist") or "", e["name"]))

    for path in (repo_lists / "manifest.json", repo_lists / "manifest_rhythm.json",
                 data / "official" / "manifest.json"):
        if not path.is_file():
            raise SystemExit(f"missing {path}: without it test/official songs could leak into training")
        for e in F.load(str(path)):
            add(e)
    if (data / "official" / "enumerated.json").is_file():
        for e in F.load(str(data / "official" / "enumerated.json"))["charts"]:
            add(e)
    for folder in [*(data / "external").glob("*/*"), *(data / "charts").glob("*")]:
        if not folder.is_dir():
            continue
        ini = read_ini(folder)
        add({"artist": ini.get("artist"), "name": ini.get("name")})
        if (folder / "meta.json").is_file():
            add(F.load(str(folder / "meta.json")))
    return md5s, keys


def _hit(patterns: list, text: str) -> bool:
    return any(re.search(p, text, re.I) for p in patterns)


def is_official(r: dict, cfg: dict) -> bool:
    return any(_hit(cfg["official_patterns"], str(r.get(k) or "")) for k in ("charter", "pack", "gamesource"))


def is_auto(r: dict, cfg: dict) -> bool:
    text = " | ".join(str(r.get(k) or "") for k in ("charter", "pack", "name", "album", "phrase"))
    return _hit(cfg["auto_charter_patterns"], r.get("charter") or "") or _hit(cfg["auto_text_patterns"], text)


def has_expert(r: dict) -> bool:
    return any("expert" in (r.get("levels") or {}).get(i, ()) for i in PARTS)


def has_rhythm(r: dict) -> bool:
    return "rhythm" in (r.get("levels") or {})


# ---------------------------------------------------------------- liked

def wilson(positive: float, total: int, z: float = 1.96) -> float:
    """Lower bound of the 95% interval for the share of positive trials."""
    if total <= 0:
        return 0.0
    p = min(positive, total) / total
    return (p + z * z / (2 * total) - z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total)) / (1 + z * z / total)


def download_bar(rows: list, cfg: dict) -> int:
    values = sorted(r["downloads"] for r in rows if r.get("downloads"))
    if not values:
        return cfg["min_downloads"]
    at = values[min(len(values) - 1, int(len(values) * cfg["min_downloads_percentile"] / 100))]
    return max(at, cfg["min_downloads"])


def passes_bar(r: dict, cfg: dict, bar: int) -> bool:
    """The hard threshold, on the chart's own numbers. A chart without the numbers never passes."""
    if cfg["liked_by"] == "rating":
        if r.get("avg_rating") is None or (r.get("votes") or 0) < cfg["min_votes"] \
                or not r["avg_rating"] > cfg["min_avg_rating"]:
            return False
    elif (r.get("thanks") or 0) < cfg["min_votes"]:
        return False
    return r.get("downloads") is None or r["downloads"] >= bar


def like_score(r: dict, cfg: dict) -> float:
    """For ranking charts that passed the bar."""
    downloads = r.get("downloads")
    if cfg["liked_by"] == "rating":
        share = wilson((r["avg_rating"] - 1) / 4 * r["votes"], r["votes"])     # 1..5 stars -> 0..1
    else:
        share = wilson(r["thanks"], max(downloads or 0, r["thanks"]))
    return share * (math.log10(1 + downloads) if downloads else 1.0)


def charter_set(r: dict) -> set:
    return favmatch.charters(r.get("charter") or "")


def reputation(rows: list, cfg: dict, bar: int) -> tuple[dict, dict]:
    """(charter -> scores of their charts that pass the bar, (song, charter) -> best score)."""
    by_charter, by_chart = {}, {}
    for r in rows:
        if not passes_bar(r, cfg, bar) or is_official(r, cfg) or is_auto(r, cfg):
            continue
        s = like_score(r, cfg)
        for c in charter_set(r):
            by_charter.setdefault(c, []).append(s)
            k = (song_key(r["artist"], r["name"]), c)
            by_chart[k] = max(s, by_chart.get(k, 0.0))
    return by_charter, by_chart


def thresholds_report(rows: list, cfg: dict, bar: int) -> dict:
    """What passes at other bars, to tune by (before the other filters)."""
    rv = [r for r in rows if r["source"] == "rhythmverse"]
    table = {f"thanks>={v}": {f"downloads>={d}": sum((r["thanks"] or 0) >= v and r["downloads"] >= d for r in rv)
                              for d in (0, 100, 500, 1000, 5000)} for v in (1, 3, 5, 10, 20, 50)}
    per = Counter()
    for r in rv:
        if passes_bar(r, {**cfg, "liked_by": "thanks"}, bar):
            per.update(charter_set(r))
    return {"rhythmverse_charts": len(rv),
            "charts_with_a_star_rating": sum(r.get("avg_rating") is not None for r in rows),
            "thanks_and_downloads": table,
            "charters_vouched_for_on_thanks_by_min_charts":
                {str(n): sum(v >= n for v in per.values()) for n in (1, 3, 5, 10, 20)}}


# ---------------------------------------------------------------- select

def select(rows: list, excluded_md5: set, excluded_keys: set, cfg: dict, target: int = 2000,
           rhythm_quota: int = 500) -> dict:
    """-> {"selected": [...], "reserve": [...], "summary": {...}}."""
    bar = download_bar(rows, cfg)
    by_charter, by_chart = reputation(rows, cfg, bar)
    per_charter = Counter(c for r in rows for c in charter_set(r))
    trusted = {favmatch.fold(c) for c in cfg["trusted_charters"]}
    steps: Counter = Counter()
    keep = []
    for r in rows:
        mine = charter_set(r)
        if is_official(r, cfg):
            steps["official"] += 1
        elif is_auto(r, cfg):
            steps["machine_made"] += 1
        elif (r.get("md5") or "").lower() in excluded_md5 or song_key(r["artist"], r["name"]) in excluded_keys:
            steps["test_or_official_song"] += 1
        elif not r.get("url"):
            steps["no_download_link"] += 1
        elif not has_expert(r):
            steps["no_expert_part"] += 1
        elif not r.get("length") or not cfg["min_length"] <= r["length"] <= cfg["max_length"]:
            steps["length"] += 1
        else:
            vouched = sorted((by_charter[c] for c in mine if len(by_charter.get(c, ())) >= cfg["charter_min_voted"]),
                             key=len, reverse=True)
            if not (vouched or mine & trusted or any(per_charter[c] >= cfg["min_charter_charts"] for c in mine)):
                steps["charter_not_established"] += 1
                continue
            same = max((by_chart.get((song_key(r["artist"], r["name"]), c), 0.0) for c in mine), default=0.0)
            if passes_bar(r, cfg, bar):
                score, why = like_score(r, cfg), "passes the bar itself"
            elif r["source"] == "rhythmverse":
                steps["below_the_bar"] += 1
                continue
            elif same:
                score, why = same, "the same chart passes the bar on RhythmVerse"
            elif vouched:
                score, why = 0.8 * statistics.median(vouched[0]), f"charter has {len(vouched[0])} charts over the bar"
            elif mine & trusted:
                score, why = 0.0, "trusted charter"
            else:
                steps["no_like_evidence"] += 1
                continue
            bonus = (1.15 if r.get("has_stems") else 1.0) * (1.1 if has_rhythm(r) else 1.0)
            keep.append({**r, "score": round(score * bonus, 6), "reason": why})
    steps["passed_filters"] = len(keep)
    keep.sort(key=lambda r: (-r["score"], not r.get("has_stems"), not has_rhythm(r), r["source"] != "encore", r["id"]))

    best: dict = {}
    for r in keep:                       # best first; a rhythm part wins over a higher score without one
        k = song_key(r["artist"], r["name"])
        if k not in best or (has_rhythm(r) and not has_rhythm(best[k])):
            best[k] = r
    ranked = sorted(best.values(), key=lambda r: (-r["score"], r["id"]))
    steps["duplicates"] = len(keep) - len(ranked)

    chosen = [r for r in ranked if has_rhythm(r)][:min(rhythm_quota, target)]
    ids = {r["id"] for r in chosen}
    for r in ranked:
        if len(chosen) >= target:
            break
        if r["id"] not in ids:
            chosen.append(r)
            ids.add(r["id"])
    reserve = [r for r in ranked if r["id"] not in ids][:int(target * RESERVE)]
    summary = {"enumerated": len(rows), "removed": dict(steps), "liked_by": cfg["liked_by"], "download_bar": bar,
               "selected": len(chosen), "selected_with_rhythm": sum(map(has_rhythm, chosen)),
               "selected_by_source": dict(Counter(r["source"] for r in chosen)),
               "thresholds": thresholds_report(rows, cfg, bar)}
    return {"selected": chosen, "reserve": reserve, "summary": summary}


def phase_select(root: Path, data: Path, cfg: dict, target: int, quota: int) -> None:
    rows = F.load(str(root / "enumerated.json"))
    result = select(rows, *test_and_official(data), cfg, target, quota)
    result["target"] = target
    F.dump(str(root / "selected.json"), result)
    log("select: " + json.dumps(result["summary"]))
    if not result["selected"]:
        why = "no enumerated chart has a star rating, so none can be above the bar" \
            if cfg["liked_by"] == "rating" and not result["summary"]["thresholds"]["charts_with_a_star_rating"] \
            else "see the counts above"
        log(f"NOTHING SELECTED: {why}. Options in a --config file: \"liked_by\": \"thanks\" (needs RhythmVerse "
            "data) or \"trusted_charters\". The most prolific Encore charters are: " + ", ".join(
                c for c, _n in Counter(c for r in rows if r["source"] == "encore" and not is_official(r, cfg)
                                   for c in charter_set(r)).most_common(30)))


# ---------------------------------------------------------------- download

def dir_name(r: dict) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", r["id"].replace("encore:", "encore-").replace("rv:", "rv-"))


def _ini_text(meta: dict) -> str:
    one = lambda s: re.sub(r"[\r\n]+", " ", str(s))
    return "[song]\n" + "".join(f"{one(k)} = {one(v)}\n" for k, v in meta.items())


def fetch_encore(r: dict, dest: Path) -> None:
    """Chart, song.ini and audio only, by HTTP range: videos and images are never downloaded."""
    md5 = r["md5"]
    if not re.fullmatch(r"[0-9a-f]{32}", md5 or ""):
        raise ValueError("bad md5")
    pace("files", 0.25)
    mask, meta, files, buf = F.read_header(md5)
    wanted = {n: e for n, e in files.items() if KEEP.match(n)}
    if sum(s for s, _ in wanted.values()) > MAX_SONG_BYTES:
        raise ValueError("song too large")
    for name, (size, off) in wanted.items():
        low = name.lower()
        if (dest / low).exists() and (dest / low).stat().st_size == size:
            continue
        raw = buf[off:off + size] if off + size <= len(buf) else None
        if raw is None:
            pace("files", 0.25)
            raw = F.fetch_range(md5, off, size)
        if len(raw) != size:
            raise IOError(f"short read of {name}")
        F.write_atomic(str(dest / low), F.unmask(raw, mask))
    if not (dest / "song.ini").exists():
        F.write_atomic(str(dest / "song.ini"), _ini_text(meta))


class TooBig(Exception):
    pass


def unpack_song(files: list, work: Path, dest: Path, r: dict) -> None:
    """Copy chart and audio of the wanted song out of downloaded archives / .sng / loose files."""
    out = work / "out"
    out.mkdir(exist_ok=True)
    for i, f in enumerate(files):
        low = f.name.lower()
        if low.endswith((".zip", ".7z", ".rar")):
            _extract(f, out / f"a{i}")
        elif low.endswith(".sng"):
            src = sng.open_sng(str(f))
            d = out / f"s{i}"
            d.mkdir()
            for name in src.files:
                if KEEP.match(name):
                    (d / name.lower()).write_bytes(src.read(name))
            if not (d / "song.ini").exists():
                (d / "song.ini").write_text(_ini_text(src.metadata), encoding="utf-8")
        else:
            (out / "loose").mkdir(exist_ok=True)
            shutil.copy2(f, out / "loose" / f.name)
    songs = sorted({p.parent for p in out.rglob("*") if p.name.lower() in F.CHART_NAMES and not p.is_symlink()})
    if len(songs) > 1:                              # a pack: only the song that was asked for
        key = song_key(r["artist"], r["name"])
        songs = [d for d in songs
                 if song_key(read_ini(d).get("artist", ""), read_ini(d).get("name", "")) == key]
    if len(songs) != 1:
        raise ValueError("no chart for this song in the download" if not songs else "ambiguous pack")
    for p in songs[0].iterdir():
        if p.is_file() and not p.is_symlink() and KEEP.match(p.name):
            shutil.move(str(p), dest / p.name.lower())


def fetch_rhythmverse(r: dict, dest: Path) -> None:
    if (r.get("size") or 0) > MAX_SONG_BYTES:
        raise ValueError("song too large")

    def progress(done, total):
        if max(done, total) > MAX_SONG_BYTES:
            raise TooBig("song too large")

    with tempfile.TemporaryDirectory(prefix="chc-com-") as tmp:
        work = Path(tmp)
        pace("rhythmverse")
        files = hosts.download(r["url"], work / "in", progress)
        unpack_song(files, work, dest, r)


def fetch_one(r: dict, out: Path) -> Path:
    dest = out / dir_name(r)
    if (dest / "source.json").exists():
        return dest
    part = out.parent / "partial" / dir_name(r)
    part.mkdir(parents=True, exist_ok=True)
    (fetch_encore if r["source"] == "encore" else fetch_rhythmverse)(r, part)
    if not any((part / n).is_file() for n in F.CHART_NAMES):
        raise ValueError("no notes.mid / notes.chart")
    F.dump(str(part / "source.json"), r)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part, dest)
    return dest


def tree_bytes(d: Path) -> int:
    return sum(p.stat().st_size for p in d.rglob("*") if p.is_file())


def download(ranked: list, out: Path, target: int, workers: int = 4, max_gb: float = 60.0,
             keep_free_gb: float = 8.0, fetch=None) -> dict:
    """Walk the ranked list until `target` songs are on disk, or the disk budget / floor is reached."""
    fetch = fetch or fetch_one
    out.mkdir(parents=True, exist_ok=True)
    used, have, failed = tree_bytes(out), 0, {}
    queue = iter(ranked)
    running: dict = {}
    stopped = ""
    with ThreadPoolExecutor(workers) as ex:
        while True:
            while not stopped and len(running) < workers and have + len(running) < target:
                r = next(queue, None)
                if r is None:
                    break
                if (out / dir_name(r) / "source.json").exists():
                    have += 1
                    continue
                if used >= max_gb * 1e9:
                    stopped = "disk budget (--max-gb) used up"
                elif shutil.disk_usage(out).free < keep_free_gb * 1e9 + workers * MAX_SONG_BYTES:
                    stopped = "disk floor reached"
                else:
                    running[ex.submit(fetch, r, out)] = r
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for f in done:
                r = running.pop(f)
                try:
                    used += tree_bytes(f.result())
                    have += 1
                    if have % 25 == 0:
                        log(f"download {have}/{target} ({used / 1e9:.1f} GB, failed {len(failed)})")
                except Exception as e:  # noqa: BLE001 - one song must not stop the fetch; a rerun retries it
                    failed[r["id"]] = f"{r['artist']} - {r['name']}: {e}"
                    log(f"FAIL {r['id']} {failed[r['id']]}")
    if stopped:
        log(f"download stopped: {stopped}")
    return {"downloaded": have, "bytes": used, "failed": failed, "stopped": stopped}


def phase_download(root: Path, workers: int, max_gb: float, keep_free: float, permission: bool) -> None:
    sel = F.load(str(root / "selected.json"))
    ranked = sel["selected"] + sel["reserve"]
    if any(r["source"] == "rhythmverse" for r in ranked) and not rhythmverse_ok(permission):
        ranked = [r for r in ranked if r["source"] != "rhythmverse"]
    if ranked and not shutil.which("curl"):
        raise SystemExit("curl was not found (Windows 10 1803 and later ship it)")
    report = download(ranked, root / "charts", sel["target"], workers, max_gb, keep_free)
    F.dump(str(root / "download_report.json"), report)
    log(f"downloaded {report['downloaded']}, {report['bytes'] / 1e9:.1f} GB, failed {len(report['failed'])}")


# ---------------------------------------------------------------- check

def audio_seconds(path: Path) -> float | None:
    ff = os.environ.get("CHC_FFMPEG") or shutil.which("ffmpeg")
    if not ff:
        raise SystemExit("ffmpeg not found: set CHC_FFMPEG")
    p = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True)
    m = re.search(rb"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def check_song(folder: Path, cfg: dict, excluded: tuple, duration=audio_seconds) -> tuple[dict | None, dict]:
    """(manifest row or None, {"reason", "rates", "rules"})."""
    from chcompanion.autochart import chartio, grammar, service
    info: dict = {"reason": "", "rates": {}, "rules": Counter()}

    def drop(why):
        info["reason"] = why
        return None, info

    src = F.load(str(folder / "source.json"))
    ini = chartio.read_song_ini(folder)
    md5s, keys = excluded
    # the file's own metadata may differ from the site's: exclude test songs again
    if (src.get("md5") or "") in md5s or song_key(ini.get("artist", ""), ini.get("name", "")) in keys:
        return drop("test_or_official_song")
    text = {"charter": ini.get("charter") or ini.get("frets") or "", "name": ini.get("name"),
            "album": ini.get("album"), "phrase": ini.get("loading_phrase")}
    if is_official(text, cfg):
        return drop("official")
    if is_auto(text, cfg):
        return drop("machine_made")
    try:
        chart = chartio.read_chart(folder)
        notes_file = next(folder / n for n in F.CHART_NAMES if (folder / n).is_file())
        rhythm = service.read_rhythm(notes_file.read_bytes(), ini)
        parts = {i: chart.parts[(i, "expert")] for i in PARTS if chart.parts.get((i, "expert"))}
        if not parts:
            return drop("no_expert_part")
        if rhythm.get("expert"):
            parts["rhythm"] = rhythm["expert"]
        for part, notes in parts.items():
            found = grammar.violations(notes, "guitar" if part == "rhythm" else part, "expert",
                                       resolution=chart.resolution)
            info["rules"] += found
            info["rates"][part] = sum(found[k] for k in cfg["counted_rules"]) / len(notes)
        try:
            delay = float(ini.get("delay", 0) or 0) / 1000
        except ValueError:
            delay = 0.0
        tempo = chart.tempo_map()
        last = max(tempo.seconds(n.tick + n.length) for notes in parts.values() for n in notes) + delay - chart.offset
    except Exception as e:  # noqa: BLE001 - community files are often malformed
        return drop(f"unreadable: {type(e).__name__}")
    if max(info["rates"].values()) > cfg["max_violation_rate"]:
        return drop("violations")
    files = {p.name: p.stat().st_size for p in sorted(folder.iterdir()) if p.name != "source.json"}
    audio = [n for n in files if Path(n).suffix in (".opus", ".ogg", ".mp3", ".wav")]
    lengths = [s for s in (duration(folder / n) for n in audio) if s]
    if not lengths:
        return drop("no_audio")
    seconds = max(lengths)
    declared = src.get("length")
    if last > seconds + cfg["max_length_gap"] or (declared and abs(declared - seconds) > cfg["max_length_gap"]):
        return drop("length_mismatch")
    stems = [n for n in audio if Path(n).stem not in ("song", "crowd")]
    return {
        "md5": src.get("md5"), "id": src["id"], "dir": folder.name, "style": "community", "source": src["source"],
        "artist": src["artist"], "name": src["name"], "charter": src["charter"],
        "song_length": int(seconds * 1000), "diffs": src["diffs"],
        "instruments": sorted(src["levels"]), "levels": src["levels"], "files": files,
        "charts": [n for n in files if n in F.CHART_NAMES], "stems": stems,
        "rating": {k: src.get(k) for k in ("avg_rating", "votes", "thanks", "downloads", "score", "reason")},
        "has_stems": bool(stems), "has_rhythm": "rhythm" in parts,
        "violations": {k: round(v, 4) for k, v in info["rates"].items()},
        "timing_ok": None,          # the real audio-sync check belongs to the training step
        "use_for": ["timing"] + (["rhythm"] if "rhythm" in parts else []),
    }, info


def phase_check(root: Path, data: Path, cfg: dict) -> None:
    excluded = test_and_official(data)
    folders = sorted(p for p in (root / "charts").glob("*") if (p / "source.json").is_file())
    rows, dropped, rules, worst, seen = [], Counter(), Counter(), Counter(), set()
    for i, folder in enumerate(folders, 1):
        row, info = check_song(folder, cfg, excluded)
        rules += info["rules"]
        if info["rates"]:
            r = max(info["rates"].values())
            worst[next((f"<={b:g}" for b in (0.0, 0.01, 0.02, 0.05, 0.1, 0.2) if r <= b), ">0.2")] += 1
        if row and song_key(row["artist"], row["name"]) in seen:
            row, info["reason"] = None, "duplicate"
        if row:
            seen.add(song_key(row["artist"], row["name"]))
            rows.append(row)
        else:
            dropped[info["reason"]] += 1
        if i % 100 == 0:
            log(f"check {i}/{len(folders)}")
    F.dump(str(root / "manifest.json"), rows)
    report = {"checked": len(folders), "kept": len(rows), "with_rhythm": sum(r["has_rhythm"] for r in rows),
              "with_stems": sum(r["has_stems"] for r in rows), "dropped": dict(dropped),
              "worst_part_violation_rate": dict(worst), "rule_counts": dict(rules)}
    F.dump(str(root / "check_report.json"), report)
    log("check: " + json.dumps(report))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("enumerate", "select", "download", "check"))
    ap.add_argument("--data", default=os.environ.get("CHC_AC_DATA") or "/home/claude/acdata")
    ap.add_argument("--config", help="JSON file overriding any of the filter settings")
    ap.add_argument("--sources", default="encore,rhythmverse")
    ap.add_argument("--max-pages", type=int, default=0, help="per source (0 = all)")
    ap.add_argument("--refresh", action="store_true", help="enumerate again from page 1")
    ap.add_argument("--rhythmverse-permission", action="store_true",
                    help="the RhythmVerse owners have allowed this crawl")
    ap.add_argument("--target", type=int, default=2000)
    ap.add_argument("--rhythm-quota", type=int, default=500)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-gb", type=float, default=60.0)
    ap.add_argument("--keep-free-gb", type=float, default=8.0)
    a = ap.parse_args(argv)
    data = Path(a.data)
    root = data / "community"
    root.mkdir(parents=True, exist_ok=True)
    cfg = load_config(a.config)
    F._log_file = open(root / "fetch.log", "a", encoding="utf-8")
    try:
        log(f"== {a.phase}")
        if a.phase == "enumerate":
            phase_enumerate(root, a.sources.split(","), a.max_pages, a.rhythmverse_permission, a.refresh)
        elif a.phase == "select":
            phase_select(root, data, cfg, a.target, a.rhythm_quota)
        elif a.phase == "download":
            phase_download(root, a.workers, a.max_gb, a.keep_free_gb, a.rhythmverse_permission)
        else:
            phase_check(root, data, cfg)
    finally:
        F._log_file.close()
        F._log_file = None


if __name__ == "__main__":
    main()
