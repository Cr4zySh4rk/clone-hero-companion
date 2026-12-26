"""What a pasted song link points at (Spotify, Apple Music, YouTube Music or YouTube), and the artist and title
of a YouTube video."""
from __future__ import annotations

import re
import urllib.parse

from ..i18n import _

YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
SPOTIFY_HOSTS = ("open.spotify.com", "play.spotify.com")
APPLE_HOSTS = ("music.apple.com", "itunes.apple.com")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def _bad(key: str = "ac.err.link_bad") -> ValueError:
    return ValueError(_(key))


def parse(url: str) -> dict:
    """{"kind": "spotify", "url"} / {"kind": "apple", "id", "country"} / {"kind": "youtube", "videoId"}.
    Raises ValueError with a message for the user for anything else."""
    url = (url or "").strip()
    if url.startswith("spotify:"):
        return {"kind": "spotify", "url": url}
    if url and "://" not in url:
        url = "https://" + url
    try:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
    except ValueError:
        raise _bad() from None
    if u.scheme not in ("http", "https"):
        raise _bad()
    parts = [p for p in u.path.split("/") if p]
    query = urllib.parse.parse_qs(u.query)
    if host in SPOTIFY_HOSTS:
        return {"kind": "spotify", "url": url}
    if host in APPLE_HOSTS:
        country = parts[0].lower() if parts and re.fullmatch(r"[A-Za-z]{2}", parts[0]) else ""
        rest = parts[1:] if country else parts
        track = None
        if rest[:1] == ["album"]:
            track = (query.get("i") or [""])[0]
        elif rest[:1] == ["song"] and len(rest) > 1:
            track = rest[-1].removeprefix("id")
        if track and re.fullmatch(r"\d{1,20}", track):
            return {"kind": "apple", "id": track, "country": country}
        raise _bad("ac.err.link_collection" if rest[:1] in (["album"], ["playlist"], ["artist"]) else "ac.err.link_bad")
    video = None
    if host == "youtu.be":
        video = parts[0] if parts else ""
    elif host in YOUTUBE_HOSTS:
        if parts == ["watch"]:
            video = (query.get("v") or [""])[0]
        elif len(parts) == 2 and parts[0] == "shorts":
            video = parts[1]
        elif parts[:1] == ["playlist"]:
            raise _bad("ac.err.link_collection")
    if video and VIDEO_ID.fullmatch(video):
        return {"kind": "youtube", "videoId": video}      # playlist / radio parameters are dropped here
    raise _bad()


_NOISE = re.compile(r"\s*[\(\[][^\(\)\[\]]*\b(?:official|video|audio|lyrics?|visuali[sz]er|hd|hq|4k|mv|m/v)\b"
                    r"[^\(\)\[\]]*[\)\]]", re.I)
_TOPIC = re.compile(r"\s+-\s+Topic$", re.I)
_DASH = re.compile(r"\s+[-\u2013\u2014]\s+")


def video_meta(info: dict) -> dict:
    """{artist, title, album, duration} of a yt-dlp info dict: the music fields when YouTube gives them, else
    "Artist - Title" from the video title, else the channel's name."""
    duration = float(info.get("duration") or 0)
    album = str(info.get("album") or "").strip()
    channel = str(info.get("channel") or info.get("uploader") or "").strip()
    artists = info.get("artists")
    artist = str(artists[0] if isinstance(artists, list) and artists else info.get("artist") or "").strip()
    track = str(info.get("track") or "").strip()
    if track and artist:
        return {"artist": artist, "title": track, "album": album, "duration": duration}
    raw = str(info.get("title") or "").strip()
    title = _NOISE.sub("", raw).strip() or raw
    split = None if _TOPIC.search(channel) else _DASH.split(title, maxsplit=1)
    if split and len(split) == 2 and all(split):
        artist, title = split
    else:
        artist = artist or re.sub(r"\s*VEVO$", "", _TOPIC.sub("", channel)).strip()
    return {"artist": artist.strip(), "title": (track or title).strip().strip('"\u201c\u201d'), "album": album,
            "duration": duration}
