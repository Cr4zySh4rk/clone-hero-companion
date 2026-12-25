"""Paths, logging and status for the Windows training kit. Everything lives inside the kit folder."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("WINKIT_ROOT") or HERE.parent).resolve()
APP = Path(os.environ.get("WINKIT_APP") or ROOT / "app").resolve()
DATA = ROOT / "data"
WORK = ROOT / "work"
CACHE = WORK / "cache"
LOGS = ROOT / "logs"
OUT = ROOT / "winkit_out"
SHIPPED = APP / "chcompanion" / "autochart" / "models"      # the models the app has today: never written
NEW = ROOT / "models_new"                                   # everything trained here goes here
SEPARATOR = ROOT / "models_shipped" / "htdemucs-v1-fp16.onnx"
STATUS = ROOT / "status.json"

_lock = threading.Lock()


def environment(device: str) -> dict:
    """Environment for this process and every script it starts."""
    env = {
        "CHC_AC_DATA": DATA, "AC_DATA": DATA, "CHC_AC_CACHE": CACHE, "AC_CACHE": CACHE,
        "CHC_AC_OUT": NEW, "CHC_AC_DEVICE": device,
        "TORCH_HOME": ROOT / "cache" / "torch", "HF_HOME": ROOT / "cache" / "huggingface",
        "HF_HUB_DISABLE_XET": "1", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "WINKIT_ROOT": ROOT, "WINKIT_APP": APP,
        "TEMP": WORK / "tmp", "TMP": WORK / "tmp",
    }
    env = {k: str(v) for k, v in env.items()}
    name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    ff = ROOT / "tools" / "ffmpeg" / "bin" / name
    found = str(ff) if ff.is_file() else shutil.which("ffmpeg")
    if found:
        env["CHC_FFMPEG"] = found
        env["PATH"] = str(Path(found).parent) + os.pathsep + os.environ.get("PATH", "")
    os.environ.update(env)
    for d in (CACHE, LOGS, WORK / "tmp", DATA / "charts", DATA / "official", *(DATA / "external" / s for s in SPLITS)):
        d.mkdir(parents=True, exist_ok=True)
    return env


SPLITS = ("dev", "final", "rhythm")


def knob(name: str, cast=str):
    """A setting: the environment (settings.bat) first, then "vars" in commands.json."""
    value = os.environ.get(name)
    if value is None or value == "":
        value = json.loads((HERE / "commands.json").read_text(encoding="utf-8"))["vars"][name]
    return cast(value)


def import_app():
    """Make the repo's scripts importable (after environment(): gen_data reads it on import)."""
    for p in (APP, APP / "scripts" / "autochart"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    with _lock:
        try:
            print(line, flush=True)
        except (OSError, UnicodeError):
            pass
        with open(ROOT / "pipeline.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")


def write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:       # Windows: someone is reading the old file right now
            time.sleep(0.25)


def status(**kw) -> None:
    """Merge into status.json (shared by the orchestrator and the job it runs). stage= starts a fresh record."""
    with _lock:
        record = {}
        if "stage" not in kw:
            try:
                record = json.loads(STATUS.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        else:
            record["stage_started"] = time.strftime("%Y-%m-%d %H:%M:%S")
        record.update(kw)
        record["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        record["disk_free_gb"] = round(shutil.disk_usage(ROOT).free / 1e9, 1)
        try:
            write_json(STATUS, record)
        except OSError:
            pass


class Progress:
    def __init__(self, label: str, total: int, every: int = 25):
        self.label, self.total, self.every = label, total, every
        self.done = self.failed = 0
        self.t0 = time.time()
        status(counts={"total": total, "done": 0, "failed": 0}, step=label)

    def tick(self, ok: bool = True) -> None:
        self.done += 1
        self.failed += not ok
        eta = (time.time() - self.t0) / self.done * (self.total - self.done)
        status(counts={"total": self.total, "done": self.done, "failed": self.failed},
               eta_minutes=round(eta / 60, 1))
        if self.done % self.every == 0 or self.done == self.total:
            log(f"{self.label} {self.done}/{self.total} failed={self.failed} eta={eta / 60:.0f}min")
