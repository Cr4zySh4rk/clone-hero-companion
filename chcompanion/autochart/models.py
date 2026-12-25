"""The separation model is not bundled: it is downloaded on first use into the app's data folder.

The file is made by scripts/autochart/export_demucs.py and published as a release asset. Downloads are
resumable (a .part file, continued with an HTTP Range request), verified against the SHA-256 below and only
then renamed into place, so path() either does not exist or is a complete, verified model.

For testing before the asset is published: CHC_AUTOCHART_MODEL_URL replaces the address (file:// works too).
"""
from __future__ import annotations

import hashlib
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path

from .. import cancel as _cancel
from .. import net
from ..paths import config_dir

MODEL_NAME = "htdemucs-v1-fp16.onnx"
MODEL_URL = ("https://github.com/Cr4zySh4rk/clone-hero-companion/releases/download/"
             "autochart-models-1/" + MODEL_NAME)
MODEL_SHA256 = "a36e9fbb8fe746b22494e6da49d4b198507fe8fc8857dbcd5f542ff0d3ef21ed"
MODEL_SIZE = 90753431

_CHUNK = 1 << 18
_LOCK = threading.Lock()         # one download at a time: they share the .part file


class ModelError(RuntimeError):
    pass


def model_dir() -> Path:
    return config_dir() / "models"


def path() -> Path:
    return model_dir() / MODEL_NAME


def _sha_of(p: Path, h=None):
    h = h or hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(1 << 20):
            _cancel.check()
            h.update(chunk)
    return h


def is_present(verify: bool = False) -> bool:
    """Whether the model is ready to use. verify=True re-hashes the whole file."""
    p = path()
    try:
        if not p.is_file() or p.stat().st_size != MODEL_SIZE:
            return False
        return not verify or _sha_of(p).hexdigest() == MODEL_SHA256
    except OSError:
        return False


def download(progress=None, cancel: threading.Event | None = None) -> Path:
    """Fetch the model unless it is already there; returns its path. progress(fraction 0..1).
    Raises ModelError, or cancel.Cancelled (the partial file is kept and continued next time)."""
    event = cancel or _cancel.current()
    with _cancel.bind(event):
        _cancel.acquire(_LOCK)
        try:
            return _download(progress)
        finally:
            _LOCK.release()


def _download(progress) -> Path:
    dest = path()
    if is_present():
        if progress:
            progress(1.0)
        return dest
    part = dest.with_name(dest.name + ".part")
    url = os.environ.get("CHC_AUTOCHART_MODEL_URL") or MODEL_URL
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        have = part.stat().st_size if part.exists() else 0
        if have > MODEL_SIZE:
            part.unlink()
            have = 0
        sha = _sha_of(part) if have else hashlib.sha256()
        if have < MODEL_SIZE:
            sha, have = _fetch(url, part, have, sha, progress)
    except urllib.error.HTTPError as e:
        raise ModelError(f"Couldn't download the separation model: HTTP {e.code}") from e
    except (OSError, ValueError) as e:                   # URLError, timeouts, disk errors
        raise ModelError(f"Couldn't download the separation model: {getattr(e, 'reason', None) or e}") from e
    if have < MODEL_SIZE:                                # connection dropped: keep what we have
        raise ModelError(f"The model download stopped early ({have} of {MODEL_SIZE} bytes); try again")
    if have != MODEL_SIZE or sha.hexdigest() != MODEL_SHA256:
        part.unlink(missing_ok=True)
        raise ModelError("The downloaded model is damaged (checksum mismatch)")
    os.replace(part, dest)
    if progress:
        progress(1.0)
    return dest


def _fetch(url: str, part: Path, have: int, sha, progress):
    req = urllib.request.Request(url, headers={"User-Agent": "CloneHeroCompanion"})
    if have:
        req.add_header("Range", f"bytes={have}-")
    with net.urlopen(req, timeout=30) as r:
        resumed = have and getattr(r, "status", None) == 206 \
            and (r.headers.get("Content-Range") or "").startswith(f"bytes {have}-")
        if have and not resumed:                         # the server sent the whole file again
            have, sha = 0, hashlib.sha256()
        with open(part, "ab" if resumed else "wb") as f:
            while True:
                _cancel.check()
                chunk = r.read(_CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                sha.update(chunk)
                have += len(chunk)
                if have > MODEL_SIZE:
                    break
                if progress:
                    progress(have / MODEL_SIZE)
    return sha, have
