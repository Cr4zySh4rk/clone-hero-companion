"""The separation model is not bundled: it is downloaded on first use into the app's data folder.

REGISTRY lists the models; CURRENT names the one to download. The files are made by
scripts/autochart/export_demucs.py (four stems) and winkit/export6s.py (six) and published as release assets. Downloads are
resumable (a .part file, continued with an HTTP Range request), verified against the SHA-256 below and only
then renamed into place, so path() either does not exist or is a complete, verified model. An older model
that is already downloaded stays in use until the current one has been fetched (see available()); its
owner is offered the current one once (upgrade_offer(), decline_upgrade()).

For testing before the asset is published: CHC_AUTOCHART_MODEL_URL replaces the address (file:// works too).
"""
from __future__ import annotations

import hashlib
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

from .. import cancel as _cancel
from .. import net
from ..paths import config_dir
from .separate import SOURCES, SOURCES_6

_RELEASES = "https://github.com/Cr4zySh4rk/clone-hero-companion/releases/download/"


class Model(NamedTuple):
    name: str           # file name, both in the release and in model_dir()
    url: str
    sha256: str         # empty (and size 0) until the file is published
    size: int
    sources: tuple      # stem names, in output order


REGISTRY = {
    "htdemucs": Model(
        "htdemucs-v1-fp16.onnx", _RELEASES + "autochart-models-1/htdemucs-v1-fp16.onnx",
        "a36e9fbb8fe746b22494e6da49d4b198507fe8fc8857dbcd5f542ff0d3ef21ed", 90753431, SOURCES),
    "htdemucs6s": Model(
        "htdemucs6s-ft-v1-fp16.onnx", _RELEASES + "autochart-models-2/htdemucs6s-ft-v1-fp16.onnx",
        "d6d443adb13ab3c103763e21c2e6b71cbb1a95796b874769c2d02922cfa2f781", 60144878, SOURCES_6),
}
CURRENT = "htdemucs6s"

_CHUNK = 1 << 18
_LOCK = threading.Lock()         # one download at a time: they share the .part file


class ModelError(RuntimeError):
    pass


def model_dir() -> Path:
    return config_dir() / "models"


def current() -> Model:
    return REGISTRY[CURRENT]


def path(model: Model | None = None) -> Path:
    return model_dir() / (model or current()).name


def _sha_of(p: Path, h=None):
    h = h or hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(1 << 20):
            _cancel.check()
            h.update(chunk)
    return h


def is_present(verify: bool = False, model: Model | None = None) -> bool:
    """Whether the (current) model is ready to use. verify=True re-hashes the whole file."""
    model = model or current()
    p = path(model)
    try:
        if not p.is_file() or p.stat().st_size != model.size:
            return False
        return not verify or _sha_of(p).hexdigest() == model.sha256
    except OSError:
        return False


def available() -> Path | None:
    """The model file to separate with: the current one, else another one downloaded earlier, else None."""
    for model in (current(), *REGISTRY.values()):
        if is_present(model=model):
            return path(model)
    return None


def _declined() -> Path:
    return path().with_name(current().name + ".declined")


def upgrade_offer() -> bool:
    """Whether to ask about the current model: an older one is in use and the user has not said no."""
    older = any(is_present(model=m) for m in REGISTRY.values() if m != current())
    return older and not is_present() and not _declined().exists()


def decline_upgrade() -> None:
    """Keep the older model and don't ask about this one again."""
    try:
        _declined().touch()
    except OSError:
        pass                    # it will just be asked again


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
    model = current()
    dest = path(model)
    if is_present():
        if progress:
            progress(1.0)
        return dest
    part = dest.with_name(dest.name + ".part")
    url = os.environ.get("CHC_AUTOCHART_MODEL_URL") or model.url
    if not model.size:
        raise ModelError(f"The separation model {model.name} has not been published yet")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        have = part.stat().st_size if part.exists() else 0
        if have > model.size:
            part.unlink()
            have = 0
        sha = _sha_of(part) if have else hashlib.sha256()
        if have < model.size:
            sha, have = _fetch(url, part, have, sha, progress, model.size)
    except urllib.error.HTTPError as e:
        raise ModelError(f"Couldn't download the separation model: HTTP {e.code}") from e
    except (OSError, ValueError) as e:                   # URLError, timeouts, disk errors
        raise ModelError(f"Couldn't download the separation model: {getattr(e, 'reason', None) or e}") from e
    if have < model.size:                                # connection dropped: keep what we have
        raise ModelError(f"The model download stopped early ({have} of {model.size} bytes); try again")
    if have != model.size or sha.hexdigest() != model.sha256:
        part.unlink(missing_ok=True)
        raise ModelError("The downloaded model is damaged (checksum mismatch)")
    os.replace(part, dest)
    if progress:
        progress(1.0)
    return dest


def _fetch(url: str, part: Path, have: int, sha, progress, size: int):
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
                if have > size:
                    break
                if progress:
                    progress(have / size)
    return sha, have
