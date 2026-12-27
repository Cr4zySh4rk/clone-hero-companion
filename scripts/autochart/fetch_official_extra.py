#!/usr/bin/env python3
"""Official (Harmonix / Neversoft) charts that are on Chorus Encore / RhythmVerse but not in our official set.

    python fetch_official_extra.py select
    python fetch_official_extra.py download [--workers 4] [--max-gb 80] [--keep-free-gb 75]
    python fetch_official_extra.py check

``select`` reads the listing that fetch_community.py enumerate left in <data>/community/enumerate (no new
listing). Everything written goes to <data>/official_extra; every phase can be run again. RhythmVerse charts are
only downloaded with --rhythmverse-permission or if its robots.txt allows it (as in fetch_community.py).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import fetch_community as FC                                  # noqa: E402
import fetch_official as F                                    # noqa: E402

PARTS = ("guitar", "bass", "drums")
LEVELS = ("expert", "hard", "medium", "easy")
H, N = "harmonix", "neversoft"
OUTLIER = 0.25          # Expert note count this far from the other uploads of the song
PEERS = 3
ALTERNATES = 4          # uploads of one song tried before it is given up
MIN_P99 = 0.002

# patterns run on normalised text: lower case, every other character a single space
EXCLUDE = (
    ("Smash Hits (Beenox)", r"\b(guitar hero|gh) (smash|greatest) hits\b|\bghsh\b|^smash hits$"),
    ("Van Halen (Underground Development)", r"\b(guitar hero|gh) van halen\b|\bghvh\b"),
    ("On Tour (Vicarious)", r"\b(guitar hero|gh) on tour\b|\bghot\b"),
    ("GH Live / TV (FreeStyleGames)", r"\b(guitar hero|gh) (live|tv)\b|\bghl\b|\bghtv\b"),
    ("DJ Hero", r"\bdj hero\b"),
    ("Rock Band Network", r"\brock band network\b|\brbn ?[12]?\b|\bugc\b"),
    ("Rock Band Unplugged", r"\brock band unplugged\b"),
    ("custom / fan made", r"\bcustoms?\b|\bc3\b|\bfan ?made\b|\bremake[sd]?\b|\bfan\b|\bstyle\b"),
)
GAMES = (            # first match wins: the specific names before the general ones
    ("Green Day: Rock Band", H, r"\bgreen day rock band\b|\brock band green day\b|\bgdrb\b"),
    ("The Beatles: Rock Band", H, r"\bbeatles rock band\b|\brock band beatles\b|\btbrb\b"),
    ("Lego Rock Band", H, r"\blego rock band\b|\blego ?rb\b|\blrb\b"),
    ("Rock Band Blitz", H, r"\brock band blitz\b|\brb ?blitz\b"),
    ("Rock Band Track Pack", H, r"\b(rock band|rb) .*track pack\b|\btrack pack\b.*\brock band\b|\bac dc live\b"),
    ("Rock Band 4", H, r"\brock band 4\b|\brb4(dlc)?\b"),
    ("Rock Band 3", H, r"\brock band 3\b|\brb3(dlc)?\b"),
    ("Rock Band 2", H, r"\brock band 2\b|\brb2(dlc)?\b"),
    ("Rock Band", H, r"\brock band\b|\brb1?\b|\brb1?dlc\b"),
    ("GH Rocks the 80s", H, r"\brocks the 80 ?s\b|\bgh ?80s?\b"),
    ("Guitar Hero III", N, r"\b(guitar hero|gh) (iii|3)\b|\blegends of rock\b|\bgh3(dlc)?\b"),
    ("Guitar Hero II", H, r"\b(guitar hero|gh) (ii|2)\b|\bgh2(dlc)?\b"),
    ("GH Aerosmith", N, r"\b(guitar hero|gh) aerosmith\b|\bgha\b"),
    ("GH World Tour", N, r"\b(guitar hero|gh) world tour\b|\bghwt(dlc)?\b|\bgh4\b"),
    ("GH Metallica", N, r"\b(guitar hero|gh) metallica\b|\bghm\b"),
    ("Guitar Hero 5", N, r"\b(guitar hero|gh) (5|v)\b|\bgh5(dlc)?\b"),
    ("Band Hero", N, r"\bband hero\b"),
    ("GH Warriors of Rock", N, r"\bwarriors of rock\b|\bghwor\b|\bgh wor\b|\bgh6\b"),
    ("Guitar Hero", H, r"\b(guitar hero|gh) (1|i)\b|\bgh1\b"),
)
STUDIOS = ((H, r"\bharmonix\b|\bhmx\b"), (N, r"\bneversoft\b"))
FILLER = {"music", "systems", "games", "game", "inc", "dlc", "guitar", "hero", "the", "and", "of", "official",
          "studios", "entertainment"}


def log(msg: str) -> None:
    F.log(msg)


def root_of(data: Path) -> Path:
    return data / "official_extra"


def norm(text) -> str:
    text = re.sub(r"<[^>]*>", "", str(text or "")).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def clean_charter(charter) -> bool:
    """True if the credit names nobody but the studio or the game."""
    text = norm(charter)
    for _name, _style, pattern in GAMES:
        text = re.sub(pattern, " ", text)
    for _style, pattern in STUDIOS:
        text = re.sub(pattern, " ", text)
    return not set(text.split()) - FILLER


def identify(row: dict) -> tuple[str | None, str | None, str]:
    """(game, style, why not). Style is None when the chart may not be used."""
    fields = {k: norm(row.get(k)) for k in ("gamesource", "pack", "charter", "album")}
    # an album is a music album unless it names a game series
    if not re.search(r"\b(guitar hero|rock band|band hero)\b", fields["album"]):
        fields["album"] = ""
    for label, pattern in EXCLUDE:
        if any(re.search(pattern, v) for k, v in fields.items() if k != "album" or label != "custom / fan made"):
            return None, None, f"excluded: {label}"
    found = []                                   # (game, style), most trusted field first
    for k in ("gamesource", "pack", "charter", "album"):
        hit = next(((g, s) for g, s, p in GAMES if re.search(p, fields[k])), None)
        if hit:
            found.append(hit)
    studios = {s for s, p in STUDIOS if re.search(p, fields["charter"])}
    styles = {s for _g, s in found} | studios
    if len(styles) > 1:
        return None, None, "conflicting studios"
    if fields["charter"] and not clean_charter(row.get("charter")):
        return None, None, "community name in the charter credit"
    if found:
        return found[0][0], found[0][1], ""
    if studios:
        style = studios.pop()
        return f"unknown ({style.title()} credit)", style, ""
    return None, None, "game not identified"


def complete(row: dict) -> bool:
    levels = row.get("levels") or {}
    return all(set(LEVELS) <= set(levels.get(i) or ()) for i in PARTS)


def preference(r: dict) -> tuple:
    return (not complete(r), r["source"] != "encore", not r.get("md5"),
            -sum(map(len, (r.get("levels") or {}).values())), r["id"])


def keys_of(artist: str, name: str) -> set:
    return {FC.song_key(artist or "", name or ""), F.song_key({"artist": artist or "", "name": name or ""})}


def known_songs(data: Path) -> set:
    """Song keys of the official set and of the library: what we already train (or test) on."""
    path = data / "official" / "manifest.json"
    if not path.is_file():
        raise SystemExit(f"missing {path}: run fetch.bat first")
    keys = set()
    for e in F.load(str(path)):
        keys |= keys_of(e.get("artist"), e.get("name"))
    for folder in (data / "charts").glob("*"):
        if folder.is_dir():
            ini = FC.read_ini(folder)
            keys |= keys_of(ini.get("artist"), ini.get("name"))
    return keys


def test_guard(data: Path):
    """has(artist, name, md5) for every test song. Aborts rather than leak one."""
    import community as CM
    import gen_data as G
    G.DATA = data
    tests = CM.TestSongs()
    lists = []
    for name in ("manifest.json", "manifest_rhythm.json"):
        lists += F.load(str(HERE / "winkit" / "data" / name))
    md5s = {str(e["md5"]).lower() for e in lists if e.get("md5")}
    keys = set()
    for e in lists:
        keys |= keys_of(e.get("artist"), e.get("name"))
    if not tests:
        raise SystemExit(f"no evaluation songs under {data / 'external'}: refusing to continue")

    def has(artist, name, md5=None) -> bool:
        return (str(md5 or "").lower() in md5s or bool(name) and bool(keys_of(artist, name) & keys)
                or tests.has(artist, name, md5))
    return has


# ---------------------------------------------------------------- select

def listing(data: Path) -> list:
    """Every row of the cached community listing, once."""
    rows = {}
    for sub in ("encore", "rhythmverse_by_downloads"):
        for page in sorted((data / "community" / "enumerate" / sub).glob("page_*.json")):
            for r in F.load(str(page))["rows"]:
                rows[r["id"]] = r
    if not rows:
        raise SystemExit(f"no cached listing under {data / 'community' / 'enumerate'}: "
                         "run fetch_community.py enumerate first")
    return list(rows.values())


def select(rows: list, known: set, is_test) -> dict:
    steps, games, unidentified = Counter(), {}, Counter()
    songs: dict = {}
    looks = [r for r in rows if FC.is_official(r, FC.CONFIG)]
    for r in looks:
        game, style, why = identify(r)
        if not style:
            steps[why] += 1
            if why in ("game not identified", "community name in the charter credit"):
                unidentified[" | ".join(str(r.get(k) or "") for k in ("charter", "pack", "gamesource"))] += 1
        elif is_test(r.get("artist"), r.get("name"), r.get("md5")):
            steps["test song"] += 1
        elif keys_of(r.get("artist"), r.get("name")) & known:
            steps["already in the official set"] += 1
        elif not r.get("url"):
            steps["no download link"] += 1
        elif not any("expert" in (r.get("levels") or {}).get(i, ()) for i in PARTS):
            steps["no Expert part"] += 1
        else:
            songs.setdefault(FC.song_key(r["artist"], r["name"]), []).append({**r, "game": game, "style": style})
    out = []
    for key in sorted(songs):
        candidates = sorted(songs[key], key=preference)
        steps["further uploads of a selected song"] += len(candidates) - 1
        out.append({"artist": candidates[0]["artist"], "name": candidates[0]["name"], "candidates": candidates})
    for s in out:
        first = s["candidates"][0]
        g = games.setdefault(first["game"], Counter())
        g["songs"] += 1
        g[first["source"]] += 1
        g["all three parts, all difficulties"] += complete(first)
    summary = {"listed": len(rows), "official_looking": len(looks), "removed": dict(steps), "songs": len(out),
               "by_style": dict(Counter(s["candidates"][0]["style"] for s in out)),
               "by_game": {k: dict(v) for k, v in sorted(games.items())},
               "most_common_unidentified (charter | pack | gamesource)": dict(unidentified.most_common(60))}
    return {"songs": out, "summary": summary}


def phase_select(data: Path) -> None:
    result = select(listing(data), known_songs(data), test_guard(data))
    F.dump(str(root_of(data) / "selected.json"), result)
    log("select: " + json.dumps(result["summary"]))
    if not result["songs"]:
        raise SystemExit("nothing selected: see the counts above")


# ---------------------------------------------------------------- fidelity

def rates_of(chart, style: str) -> dict:
    """"instrument-difficulty" -> counted rule breaks per note."""
    from chcompanion.autochart import grammar
    out = {}
    for (inst, diff), notes in chart.parts.items():
        if inst in PARTS and notes:
            found = grammar.violations(notes, inst, diff, style, chart.resolution)
            out[f"{inst}-{diff}"] = sum(found[k] for k in FC.CONFIG["counted_rules"]) / len(notes)
    return out


def percentile99(values: list) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(0.99 * len(values)))]


def official_reference(data: Path) -> dict:
    """99th percentile of the counted rule breaks per note over our real official charts (cached)."""
    from chcompanion.autochart import chartio
    path = root_of(data) / "official_reference.json"
    manifest = data / "official" / "manifest.json"
    stamp = hashlib.md5(manifest.read_bytes()).hexdigest()
    if path.is_file():
        saved = F.load(str(path))
        if saved.get("manifest") == stamp:
            return saved["p99"]
    log("measuring the official set (once)")
    found: dict = {}
    for row in F.load(str(manifest)):
        try:
            chart = chartio.read_chart(data / "official" / "charts" / row["md5"])
            for k, v in rates_of(chart, row["style"]).items():
                found.setdefault(k, []).append(v)
        except Exception:  # noqa: BLE001 - a missing or broken chart among thousands
            continue
    if not found:
        raise SystemExit("could not read any official chart: cannot set the fidelity bar")
    p99 = {k: percentile99(v) for k, v in found.items()}
    F.dump(str(path), {"manifest": stamp, "p99": p99, "charts": {k: len(v) for k, v in found.items()}})
    return p99


def expert_counts(chart) -> dict:
    return {i: len(chart.parts[(i, "expert")]) for i in PARTS if chart.parts.get((i, "expert"))}


def outlier(mine: dict, peers: list) -> str:
    """"" or the instrument whose Expert note count is far from the other uploads (needs two of them)."""
    for inst, n in mine.items():
        others = [p[inst] for p in peers if inst in p]
        if len(others) >= 2:
            middle = statistics.median(others)
            if middle and abs(n - middle) / middle > OUTLIER:
                return inst
    return ""


def peer_counts(root: Path, candidates: list, mine: dict) -> list:
    """Expert note counts of the other Encore uploads of the same song in the same style."""
    from chcompanion.autochart import chartio
    out = []
    for c in candidates:
        md5 = str(c.get("md5") or "")
        if c["source"] != "encore" or md5 == mine.get("md5") or c["style"] != mine["style"] \
                or c.get("game") != mine.get("game") or not re.fullmatch(r"[0-9a-f]{32}", md5):
            continue
        folder = root / "peers" / "charts" / md5
        if folder.is_dir():
            try:
                out.append(expert_counts(chartio.read_chart(folder)))
            except Exception:  # noqa: BLE001
                continue
    return out


def fetch_peers(root: Path, candidates: list, mine: dict) -> None:
    others = [c for c in candidates if c["source"] == "encore" and c.get("md5") and c["id"] != mine["id"]
              and c["style"] == mine["style"] and c.get("game") == mine.get("game")]
    for c in others[:PEERS]:
        try:
            FC.pace("files", 0.25)
            F.fetch_chart({"md5": c["md5"]}, str(root / "peers"))     # notes and song.ini only
        except Exception as e:  # noqa: BLE001 - a missing peer only weakens one check
            log(f"peer {c['md5']}: {e}")


def check_song(folder: Path, row: dict, p99: dict, is_test, peers: list = (),
               duration=FC.audio_seconds) -> tuple[dict | None, str]:
    """(manifest row, "") or (None, why)."""
    from chcompanion.autochart import chartio, service
    try:
        ini = chartio.read_song_ini(folder)
        if is_test(row.get("artist"), row.get("name"), row.get("md5")) or \
                is_test(ini.get("artist"), ini.get("name"), None):
            return None, "test song"
        if not clean_charter(ini.get("charter") or ini.get("frets") or ""):
            return None, "community name in the charter credit"
        chart = chartio.read_chart(folder)
        notes_file = next(folder / n for n in F.CHART_NAMES if (folder / n).is_file())
        levels = {}
        for (inst, diff), notes in chart.parts.items():
            if notes:
                levels.setdefault(inst, []).append(diff)
        for diff, notes in (service.read_rhythm(notes_file.read_bytes(), ini) or {}).items():
            if notes:
                levels.setdefault("rhythm", []).append(diff)
        charted = [i for i in PARTS if "expert" in levels.get(i, ())]
        if not {"guitar", "drums"} & set(charted):
            return None, "no Expert guitar or drums"
        if any(not set(LEVELS) <= set(levels[i]) for i in PARTS if i in levels):
            return None, "missing difficulties"
        rates = rates_of(chart, row["style"])
        worst = [k for k, v in rates.items() if v > max(p99.get(k, 0.0), MIN_P99) + 1e-12]
        if worst:
            return None, "more grammar violations than 99 % of the official set"
        counts = expert_counts(chart)
        if outlier(counts, list(peers)):
            return None, "note count far from the song's other uploads"
        try:
            delay = float(ini.get("delay", 0) or 0) / 1000
        except ValueError:
            delay = 0.0
        tempo = chart.tempo_map()
        last = max(tempo.seconds(n.tick + n.length) for i in charted for n in chart.parts[(i, "expert")]) \
            + delay - chart.offset
    except Exception as e:  # noqa: BLE001 - uploads are often malformed
        return None, f"unreadable: {type(e).__name__}"
    files = {p.name: p.stat().st_size for p in sorted(folder.iterdir()) if FC.KEEP.match(p.name)}
    audio = [n for n in files if Path(n).suffix.lower() in (".opus", ".ogg", ".mp3", ".wav")
             and Path(n).stem.lower() not in ("crowd", "preview")]
    lengths = [s for s in (duration(folder / n) for n in audio) if s]
    if not lengths:
        return None, "no audio"
    seconds = max(lengths)
    declared = row.get("length")
    gap = FC.CONFIG["max_length_gap"]
    if last > seconds + gap or (declared and abs(declared - seconds) > gap):
        return None, "chart and audio lengths differ"
    return {
        "md5": row.get("md5") or hashlib.md5(row["id"].encode()).hexdigest(), "style": row["style"],
        "artist": row["artist"], "name": row["name"], "charter": row["charter"],
        "song_length": int(seconds * 1000), "diffs": row.get("diffs") or {},
        "instruments": sorted(levels), "levels": levels, "files": files,
        "charts": [n for n in files if n in F.CHART_NAMES], "stems": audio,
        "id": row["id"], "dir": folder.name, "game": row["game"], "source": row["source"],
        "check": {"violation_rates": {k: round(v, 4) for k, v in rates.items()}, "last_note_s": round(last, 1),
                  "audio_s": round(seconds, 1), "other_uploads_compared": len(peers),
                  "expert_notes": counts},
    }, ""


# ---------------------------------------------------------------- download

def add_extractors() -> None:
    """7-Zip is usually not on PATH; Windows' own tar.exe (libarchive) opens many .rar / .7z files."""
    for p in (r"C:\Program Files\7-Zip", r"C:\Program Files (x86)\7-Zip"):
        if os.path.isfile(os.path.join(p, "7z.exe")):
            os.environ["PATH"] += os.pathsep + p
    base = FC._extract
    tar = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tar.exe")

    def extract(archive: Path, out: Path):
        try:
            base(archive, out)
        except Exception:
            if archive.suffix.lower() not in (".rar", ".7z") or not os.path.isfile(tar):
                raise
            out.mkdir(parents=True, exist_ok=True)
            if subprocess.run([tar, "-xf", str(archive), "-C", str(out)], capture_output=True).returncode:
                raise
    FC._extract = extract


def fetch_candidate(r: dict, root: Path) -> Path:
    dest = root / "charts" / FC.dir_name(r)
    if (dest / "extra.json").exists():
        return dest
    part = root / "partial" / FC.dir_name(r)
    part.mkdir(parents=True, exist_ok=True)
    (FC.fetch_encore if r["source"] == "encore" else FC.fetch_rhythmverse)(r, part)
    if not any((part / n).is_file() for n in F.CHART_NAMES):
        raise ValueError("no notes.mid / notes.chart")
    F.dump(str(part / "extra.json"), r)          # not source.json: that marks a community chart
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part, dest)
    return dest


def get_song(song: dict, root: Path, p99: dict, is_test, allow_rv: bool, fetch=fetch_candidate,
             peers=fetch_peers, check=check_song) -> tuple[str, int]:
    """Try the song's uploads, best first, until one passes. -> (result, bytes added)."""
    tried, why = 0, "only on RhythmVerse (not permitted)"
    for r in song["candidates"]:
        if r["source"] == "rhythmverse" and not allow_rv:
            continue
        if tried >= ALTERNATES:
            break
        tried += 1
        dest = root / "charts" / FC.dir_name(r)
        if (dest / "rejected.json").exists():
            why = F.load(str(dest / "rejected.json"))["why"]
            continue
        resumed = (dest / "extra.json").exists()
        try:
            dest = fetch(r, root)
            peers(root, song["candidates"], r)
            row, why = check(dest, r, p99, is_test, peer_counts(root, song["candidates"], r))
        except Exception as e:  # noqa: BLE001 - one upload must not stop the job; a rerun retries it
            why = f"download failed: {type(e).__name__}: {str(e)[:200]}"
            continue
        if row:
            return "ok", 0 if resumed else FC.tree_bytes(dest)
        F.dump(str(dest / "rejected.json"), {"why": why})
        for f in dest.iterdir():                 # our own download: keep the notes, free the audio
            if f.suffix.lower() in (".opus", ".ogg", ".mp3", ".wav"):
                f.unlink()
    return why, 0


def phase_download(data: Path, workers: int, max_gb: float, keep_free: float, permission: bool) -> None:
    root = root_of(data)
    songs = F.load(str(root / "selected.json"))["songs"]
    if not shutil.which("curl"):
        raise SystemExit("curl was not found (Windows 10 1803 and later ship it)")
    allow_rv = any(c["source"] == "rhythmverse" for s in songs for c in s["candidates"]) \
        and FC.rhythmverse_ok(permission)
    add_extractors()
    p99, is_test = official_reference(data), test_guard(data)
    (root / "charts").mkdir(parents=True, exist_ok=True)
    used = FC.tree_bytes(root / "charts")
    results, stopped, at = Counter(), "", 0
    with ThreadPoolExecutor(workers) as ex:
        while at < len(songs) and not stopped:
            if used >= max_gb * 1e9:
                stopped = "disk budget (--max-gb) used up"
            elif shutil.disk_usage(root).free < keep_free * 1e9:
                stopped = "disk floor reached (--keep-free-gb)"
            if stopped:
                break
            batch = songs[at:at + workers * 4]
            at += len(batch)
            for f in as_completed([ex.submit(get_song, s, root, p99, is_test, allow_rv) for s in batch]):
                what, size = f.result()
                used += size
                results[what.split(":")[0] if what.startswith("download failed") else what] += 1
                if what.startswith("download failed"):
                    log(what)
            log(f"download {at}/{len(songs)}: {results['ok']} ok, {used / 1e9:.1f} GB")
    report = {"songs": len(songs), "tried": at, "results": dict(results), "bytes": used, "stopped": stopped,
              "rhythmverse_allowed": allow_rv}
    F.dump(str(root / "download_report.json"), report)
    log("download: " + json.dumps(report))
    if not results["ok"]:
        raise SystemExit("no song downloaded and passed")


# ---------------------------------------------------------------- check

def phase_check(data: Path) -> None:
    root = root_of(data)
    songs = F.load(str(root / "selected.json"))["songs"]
    p99, is_test = official_reference(data), test_guard(data)
    known = known_songs(data)
    rows, dropped, seen = [], Counter(), set()
    for i, song in enumerate(songs, 1):
        passed, whys = [], []
        for r in song["candidates"]:
            folder = root / "charts" / FC.dir_name(r)
            if (folder / "rejected.json").exists():
                whys.append(F.load(str(folder / "rejected.json"))["why"])
            elif (folder / "extra.json").exists():
                row, why = check_song(folder, r, p99, is_test, peer_counts(root, song["candidates"], r))
                if row:
                    passed.append(row)
                else:
                    whys.append(why)
        keys = keys_of(song["artist"], song["name"])
        if keys & known:
            dropped["already in the official set"] += 1
        elif keys & seen:
            dropped["duplicate"] += 1
        elif passed:                             # the fewest rule breaks of the uploads that passed
            rows.append(min(passed, key=lambda x: (sum(x["check"]["violation_rates"].values()), x["id"])))
            seen |= keys
        else:
            dropped[whys[0] if whys else "not downloaded"] += 1
        if i % 200 == 0:
            log(f"check {i}/{len(songs)}")
    F.dump(str(root / "manifest.json"), rows)
    report = {"songs": len(songs), "kept": len(rows), "by_style": dict(Counter(r["style"] for r in rows)),
              "by_game": dict(Counter(r["game"] for r in rows)),
              "by_source": dict(Counter(r["source"] for r in rows)), "dropped": dict(dropped),
              "official_p99_violation_rate": p99}
    F.dump(str(root / "check_report.json"), report)
    log("check: " + json.dumps(report))
    if not rows:
        raise SystemExit("no extra chart passed")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("select", "download", "check"))
    ap.add_argument("--data", default=os.environ.get("CHC_AC_DATA") or "/home/claude/acdata")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-gb", type=float, default=80.0)
    ap.add_argument("--keep-free-gb", type=float, default=75.0, help="leave room for the feature cache")
    ap.add_argument("--rhythmverse-permission", action="store_true",
                    help="the RhythmVerse owners have allowed this crawl")
    a = ap.parse_args(argv)
    data = Path(a.data)
    os.environ["CHC_AC_DATA"] = str(data)
    root = root_of(data)
    root.mkdir(parents=True, exist_ok=True)
    F._log_file = open(root / "fetch.log", "a", encoding="utf-8")
    try:
        log(f"== {a.phase}")
        if a.phase == "select":
            phase_select(data)
        elif a.phase == "download":
            phase_download(data, a.workers, a.max_gb, a.keep_free_gb, a.rhythmverse_permission)
        else:
            phase_check(data)
    finally:
        F._log_file.close()
        F._log_file = None


if __name__ == "__main__":
    main()
