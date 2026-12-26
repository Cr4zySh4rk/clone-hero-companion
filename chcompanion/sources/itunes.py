"""Song search and lookup through the public iTunes Search API (no key). Apple asks for about 20 requests a
minute at most, so answers are cached for an hour and calls over that rate are refused before they are made."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..i18n import _
from ..net import urlopen

SEARCH_URL = "https://itunes.apple.com/search"
LOOKUP_URL = "https://itunes.apple.com/lookup"
LIMIT, WINDOW = 20, 60.0
RESULTS = 25
CACHE_S = 3600
CACHE_MAX = 100

_cache: dict[str, tuple[float, list]] = {}
_calls: list[float] = []
_lock = threading.Lock()


class ItunesError(RuntimeError):
    pass


def reset() -> None:
    with _lock:
        _cache.clear()
        _calls.clear()


def _busy(seconds: float) -> ItunesError:
    return ItunesError(_("ac.err.search_busy", seconds=max(1, int(seconds + 0.999))))


def _get(url: str) -> list:
    now = time.monotonic()
    with _lock:
        hit = _cache.get(url)
        if hit and hit[0] > now:
            return hit[1]
        _calls[:] = [t for t in _calls if now - t < WINDOW]
        if len(_calls) >= LIMIT:
            raise _busy(_calls[0] + WINDOW - now)
        _calls.append(now)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CloneHeroCompanion"})
        with urlopen(req, timeout=15) as r:
            results = json.loads(r.read(4 * 1024 * 1024).decode("utf-8", "replace")).get("results") or []
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise _busy(WINDOW) from e
        raise ItunesError(_("ac.err.offline")) from e
    except (OSError, ValueError, AttributeError) as e:
        raise ItunesError(_("ac.err.offline")) from e
    with _lock:
        while len(_cache) >= CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[url] = (now + CACHE_S, results)
    return results


def _song(r: dict) -> dict | None:
    """One API result as {id, title, artist, album, year, duration (s), artUrl, thumb}; None if it is not a song."""
    if not isinstance(r, dict) or r.get("wrapperType", "track") != "track" or r.get("kind", "song") != "song":
        return None
    title, artist = (r.get("trackName") or "").strip(), (r.get("artistName") or "").strip()
    if not title or not artist:
        return None
    art = r.get("artworkUrl100") or ""
    year = str(r.get("releaseDate") or "")[:4]
    return {"id": str(r.get("trackId") or ""), "title": title, "artist": artist,
            "album": (r.get("collectionName") or "").strip(), "year": year if year.isdigit() else "",
            "duration": (r.get("trackTimeMillis") or 0) / 1000,
            "artUrl": art.replace("100x100", "600x600"), "thumb": art.replace("100x100", "300x300")}


def search(term: str) -> list[dict]:
    term = " ".join((term or "").split())[:200]
    if not term:
        return []
    url = SEARCH_URL + "?" + urllib.parse.urlencode({"term": term.lower(), "entity": "song", "limit": RESULTS})
    return [s for s in map(_song, _get(url)) if s]


def lookup(track_id: str, country: str = "") -> dict:
    q = {"id": track_id, **({"country": country} if country else {})}
    song = next((s for s in map(_song, _get(LOOKUP_URL + "?" + urllib.parse.urlencode(q))) if s), None)
    if song is None:
        raise ItunesError(_("ac.err.no_track"))
    return song
