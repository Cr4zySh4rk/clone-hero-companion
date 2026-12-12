"""How videos become VP8 WebM: the ffmpeg settings, and which hardware (if any) helps.

What can run on a GPU: DECODING the source (H.264/VP9/AV1 from YouTube) and SCALING it, through NVIDIA CUDA/NVDEC,
VideoToolbox (macOS), D3D11VA (Windows) or VAAPI (Linux Intel/AMD). The VP8 ENCODE itself is CPU (libvpx) almost
everywhere: NVENC, AMF, QSV and VideoToolbox have no VP8 encoder. The one exception is `vp8_vaapi` on some Intel
iGPUs under Linux, which is used only after it passed a self-test and each output is verified.

Everything is probed once per session through process.run, each path is self-tested on a 1-second clip, and
`plan()` returns the paths to try in order, always ending with the plain CPU path. A path that fails in a job is
switched off for the rest of the session (the job just continues with the next path).
"""
from __future__ import annotations

import logging
import os
import re
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .process import run as run_process

log = logging.getLogger(__name__)

# --------------------------------------------------------------- VP8 settings (CPU)
# Measured 2026-11-13 on a real 720p30 music video (60 s clip, 4 threads), same bitrate settings:
#   good/cpu-used 5/4 slices      15.1 s   SSIM 0.974   (2.3.1 - 2.10.2)
#   realtime/cpu-used 16/8 slices  9.2 s   SSIM 0.972   (now: 1.65x faster, same size, no visible change)
# Measured 2026-12-12 on an 8-core M1 Air (4P+4E), a 3:46 720p30 H.264 source (6780 frames), same settings:
#   1 encode x 4 threads (the old way)   22.8 s / 21.6 s
#   1 encode x 8 threads                 39.4 s   (more threads in ONE libvpx encode is worse)
#   2 chunks x 4 threads                 19.7 s
#   4 chunks x 2 threads                 15.0 s / 15.3 s   (now: ~1.5x faster, see plan_chunks)
#   VideoToolbox hardware decode         no gain
#   (M1, later runs: 1x4 22.2/21.2 s, 4x2 15.1/14.7 s, 4x1 15.2 s, 6x1 13.9 s, 8x1 13.6 s)
# libvpx with threads > 1 spin-waits, so it collapses when the CPU is oversubscribed (4-core Linux VM: 4 chunks x 2
# threads > 85 s, 8x2 112 s, single encode 30.7 s), while single-thread chunks degrade gracefully (4x1 21.7 s,
# 8x1 22.0 s). So every chunk is 1 thread and chunks = cpu cores (max 8) / running conversions.
# Chunks are cut at exact frame numbers and joined losslessly.
# No alt-ref/lag; token partitions (-slices, max 8) are what let libvpx VP8 use several threads in ffmpeg.
VP8_RATE = ("-b:v", "2500k", "-crf", "10")
VP8_SPEED = ("-deadline", "realtime", "-cpu-used", "16", "-auto-alt-ref", "0", "-lag-in-frames", "0", "-slices", "8")
MAX_HEIGHT = 720          # larger sources are scaled down; the source frame rate is kept


def encode_slots() -> int:
    """How many encodes run at once: few big ones beat many small ones (each is multithreaded)."""
    return max(1, min(4, (os.cpu_count() or 2) // 4))


def encode_threads() -> int:
    """Threads per encode. ffmpeg's default for libvpx is half the cores, so be explicit."""
    return max(2, min(8, (os.cpu_count() or 2) // encode_slots()))


def target_size(w: int, h: int, max_height: int = MAX_HEIGHT) -> tuple[int, int] | None:
    """(w, h) to scale down to (even numbers), None when the source is not taller than max_height."""
    if not w or not h or h <= max_height:
        return None
    return int(round(w * max_height / h / 2)) * 2, max_height


def _pad_filter(pad: float, pad_frames: int | None = None) -> list[str]:
    if pad_frames is not None:             # chunk 0 of a chunked encode: an exact number of black frames
        return [f"tpad=start={pad_frames}:color=black"] if pad_frames > 0 else []
    return [f"tpad=start_duration={pad:.3f}:color=black"] if pad > 0.001 else []


def vp8_args(threads: int | None = None, pad: float = 0.0, max_height: int = MAX_HEIGHT,
             pad_frames: int | None = None) -> list[str]:
    """CPU path output arguments: no audio, at most `max_height` high, source fps, and `pad` seconds of black in
    front (the same single encode)."""
    vf = _pad_filter(pad, pad_frames) + [f"scale=-2:'min({max_height},ih)'"]
    return ["-map", "0:v:0", "-vf", ",".join(vf), "-c:v", "libvpx", "-pix_fmt", "yuv420p", *VP8_RATE, *VP8_SPEED,
            "-threads", str(threads or encode_threads())]


# --------------------------------------------------------------- chunked encodes
# One libvpx encode scales badly past ~4 threads, so a long video is cut into time chunks that encode in parallel
# (1 thread each) and are joined with the concat demuxer, no re-encode. The cuts are frame-exact for constant
# frame rate sources: chunk i seeks (accurately) to half a frame before its first frame and stops after its frame
# count. Anything that is not clearly CFR is encoded the old way.
CHUNK_THREADS = 1
MIN_CHUNK_SECS = 20.0         # every chunk covers at least this much video
MIN_CHUNKED_SECS = 40.0       # shorter videos are one encode
_active = 0
_active_lock = threading.Lock()


def lanes() -> int:
    """How many single-thread chunks all conversions together may encode at once."""
    return max(1, min(8, os.cpu_count() or 2))


@contextmanager
def conversion():
    """Wrap one whole video conversion; yields how many conversions run now, this one included."""
    global _active
    with _active_lock:
        _active += 1
        n = _active
    try:
        yield n
    finally:
        with _active_lock:
            _active -= 1


def plan_chunks(secs: float, active: int = 1, lanes_: int | None = None) -> int:
    """Chunks for a video of `secs` seconds when `active` conversions (this one included) run."""
    if secs < MIN_CHUNKED_SECS:
        return 1
    n = (lanes() if lanes_ is None else max(1, lanes_)) // max(1, active)
    return max(1, min(n, int(secs // MIN_CHUNK_SECS)))


@dataclass(frozen=True)
class Chunk:
    index: int
    start: int                # first source frame
    count: int | None         # source frames in it (None: to the end)
    seek: float               # input -ss in seconds (0 = none)
    limit: int | None         # -frames:v (None: to the end); chunk 0 includes the pad frames
    pad_frames: int | None    # black frames in front (chunk 0 only)


def plan_frames(frames: int, fps: float, chunks: int, pad_frames: int = 0) -> list[Chunk]:
    """Frame-exact chunks of a CFR source with `frames` frames. Boundaries k_i = round(i * frames / chunks)."""
    chunks = max(1, min(chunks, frames))
    k = [round(i * frames / chunks) for i in range(chunks + 1)]
    out = []
    for i in range(chunks):
        last = i == chunks - 1
        count = k[i + 1] - k[i]
        limit = None if last else count + (pad_frames if i == 0 else 0)
        out.append(Chunk(i, k[i], None if last else count, 0.0 if i == 0 else round((k[i] - 0.5) / fps, 6),
                         limit, (pad_frames if pad_frames else None) if i == 0 else None))
    return out


_FPS_SNAP = (24000 / 1001, 30000 / 1001, 60000 / 1001, 48000 / 1001, 120000 / 1001)


def parse_fps(err: str) -> float:
    """The constant frame rate from `ffmpeg -i` text; 0 when unknown or when the stream looks variable (the
    average fps and the "tbr" guess of the base rate disagree). NTSC rates are snapped to their exact fractions."""
    m = re.search(r"Video:.*?,\s*([\d.]+)\s*fps", err or "")
    t = re.search(r"Video:.*?,\s*([\d.]+)(k?)\s*tbr", err or "")
    if not m:
        return 0.0
    fps = float(m.group(1))
    if t:
        tbr = float(t.group(1)) * (1000 if t.group(2) else 1)
        if abs(tbr - fps) > 0.01 * fps:
            return 0.0
    if fps <= 0:
        return 0.0
    for s in _FPS_SNAP:
        if abs(fps - s) < 0.01:
            return s
    return fps


def probe_fps(ff: str, p: Path) -> float:
    try:
        err = run_process([ff, "-hide_banner", "-i", str(p)], capture_output=True, text=True, timeout=30).stderr
    except Exception:
        return 0.0
    return parse_fps(err)


def count_packets(ff: str, p: Path) -> int:
    """Video frames (packets) in a file without decoding it; 0 when it can't be read."""
    try:
        r = run_process([ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(p), "-map", "0:v:0",
                         "-c", "copy", "-f", "framecrc", "-"], capture_output=True, text=True, timeout=300)
    except Exception:
        return 0
    if r.returncode != 0:
        return 0
    return sum(1 for line in (r.stdout or "").splitlines() if line and not line.startswith("#"))


# --------------------------------------------------------------- paths
@dataclass(frozen=True)
class HwPath:
    key: str                    # cpu | cuda | videotoolbox | d3d11va | vaapi | vaapi_enc
    decode: str                 # label of the decoder ("" = CPU)
    encode: str                 # label of the encoder ("" = CPU libvpx)
    device: str = ""            # VAAPI render node
    gpu_scale: bool = False     # scale on the GPU when the source is taller than 720p and nothing is padded
    rank: int = 0               # lower = preferred


CPU = HwPath("cpu", "", "")

_DECODE_NAMES = {"cuda": "NVIDIA", "videotoolbox": "VideoToolbox", "d3d11va": "Direct3D 11", "vaapi": "VAAPI"}


def build(path: HwPath, w: int = 0, h: int = 0, pad: float = 0.0, threads: int | None = None,
          pad_frames: int | None = None) -> tuple[list[str], list[str]]:
    """(arguments before -i, arguments after it) for this path. Source size (w, h) decides on GPU scaling.
    pad_frames (chunked encodes) replaces `pad` with an exact number of black frames."""
    if pad_frames is not None:
        pad = pad_frames / 1000.0 if pad_frames > 0 else 0.0     # only "is there padding" matters below
    if path.key == "cpu":
        return [], vp8_args(threads, pad, pad_frames=pad_frames)
    size = target_size(w, h)
    gpu_frames = bool(size) and path.gpu_scale and not pad     # scale on the GPU, only without padding
    if path.key == "vaapi_enc":
        pre = ["-vaapi_device", path.device]
        if not pad:
            pre = ["-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi", *pre]
            vf = [f"scale_vaapi=w={size[0]}:h={size[1]}:format=nv12"] if size else ["scale_vaapi=format=nv12"]
        else:                    # padding is a software filter: decode on the GPU, pad+scale, upload, encode
            pre = ["-hwaccel", "vaapi", *pre]
            vf = _pad_filter(pad, pad_frames) + ([f"scale={size[0]}:{size[1]}"] if size else []) + ["format=nv12", "hwupload"]
        return pre, ["-map", "0:v:0", "-vf", ",".join(vf), "-c:v", "vp8_vaapi", *VP8_RATE[:2]]
    # GPU decode, libvpx encode
    out = ["-map", "0:v:0", "-c:v", "libvpx", "-pix_fmt", "yuv420p", *VP8_RATE, *VP8_SPEED,
           "-threads", str(threads or encode_threads())]
    if gpu_frames and path.key == "cuda":
        pre = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        vf = [f"scale_cuda={size[0]}:{size[1]}", "hwdownload", "format=nv12"]
    elif gpu_frames and path.key == "vaapi":
        pre = ["-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi", "-vaapi_device", path.device]
        vf = [f"scale_vaapi=w={size[0]}:h={size[1]}:format=nv12", "hwdownload", "format=nv12"]
    else:                        # decode on the GPU, frames come back to memory; scale/pad on the CPU
        pre = ["-hwaccel", path.key]
        if path.key == "vaapi":
            pre += ["-vaapi_device", path.device]
        vf = _pad_filter(pad, pad_frames) + [f"scale=-2:'min({MAX_HEIGHT},ih)'"]
    return pre, [*out[:2], "-vf", ",".join(vf), *out[2:]]


# --------------------------------------------------------------- probing
def parse_hwaccels(text: str) -> set[str]:
    out, on = set(), False
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("hardware acceleration methods"):
            on = True
        elif on and re.fullmatch(r"[a-z0-9_]+", line):
            out.add(line)
    return out


def parse_encoders(text: str) -> set[str]:
    return {m.group(1) for line in text.splitlines()
            if (m := re.match(r"\s*V[A-Z.]{5}\s+(\S+)\s", line))}


def render_nodes() -> list[tuple[str, str]]:
    """[(device path, vendor id)] of the DRM render nodes (Linux)."""
    out = []
    try:
        for p in sorted(Path("/dev/dri").glob("renderD*")):
            try:
                vendor = (Path("/sys/class/drm") / p.name / "device" / "vendor").read_text().strip()
            except OSError:
                vendor = ""
            out.append((str(p), vendor))
    except OSError:
        pass
    return out


def _vaapi_rank(vendor: str) -> int:
    return 5 if vendor == "0x8086" else 2      # an Intel iGPU is the integrated one; AMD (0x1002) counts as discrete


@dataclass
class Caps:
    paths: list[HwPath] = field(default_factory=list)      # working hardware paths, best first
    note: str = ""


_lock = threading.Lock()
_caps: Caps | None = None
_disabled: set[str] = set()


def _ff() -> str | None:
    from .align import ffmpeg_path
    return ffmpeg_path()


def _try(ff: str, args: list[str], timeout: int = 60) -> tuple[bool, str]:
    try:
        r = run_process([ff, "-hide_banner", "-nostdin", "-loglevel", "error", *args], capture_output=True,
                        text=True, timeout=timeout)
    except Exception as e:
        return False, str(e)
    return r.returncode == 0, (r.stderr or "")[-300:]


def count_frames(ff: str, p: Path) -> int:
    """Video frames in a file (decoded to nowhere); 0 when it can't be read."""
    try:
        r = run_process([ff, "-hide_banner", "-nostdin", "-i", str(p), "-map", "0:v:0", "-f", "null", "-"],
                        capture_output=True, text=True, timeout=600)
    except Exception:
        return 0
    n = re.findall(r"frame=\s*(\d+)", (r.stderr or "").replace("\r", "\n"))
    return int(n[-1]) if n and r.returncode == 0 else 0


def codec_of(ff: str, p: Path) -> str:
    try:
        err = run_process([ff, "-hide_banner", "-i", str(p)], capture_output=True, text=True, timeout=30).stderr
    except Exception:
        return ""
    m = re.search(r"Video:\s*([A-Za-z0-9_]+)", err or "")
    return m.group(1).lower() if m else ""


def verify_output(ff: str, out: Path, expect_frames: int) -> bool:
    """A hardware-made file must be VP8 and have (about) all the frames of the source."""
    if codec_of(ff, out) != "vp8":
        return False
    n = count_frames(ff, out)
    return n > 0 and (not expect_frames or n >= expect_frames * 0.98)


def probe(ff: str | None = None) -> Caps:
    """Find the working hardware paths: lists what ffmpeg offers, then self-tests each on a 1-second clip."""
    ff = ff or _ff()
    caps = Caps()
    if not ff:
        return caps
    try:
        r = run_process([ff, "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=30)
        accels = parse_hwaccels((r.stdout or "") + (r.stderr or ""))
        r = run_process([ff, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30)
        encoders = parse_encoders((r.stdout or "") + (r.stderr or ""))
    except Exception as e:
        caps.note = str(e)
        return caps
    cands: list[HwPath] = []
    plat = sys.platform
    nodes = render_nodes() if plat.startswith("linux") else []
    if "cuda" in accels and (plat.startswith("linux") or plat == "win32"):
        cands.append(HwPath("cuda", _DECODE_NAMES["cuda"], "", gpu_scale=True, rank=1))
    if plat == "darwin" and "videotoolbox" in accels:
        cands.append(HwPath("videotoolbox", _DECODE_NAMES["videotoolbox"], "", rank=3))
    if plat == "win32" and "d3d11va" in accels:
        cands.append(HwPath("d3d11va", _DECODE_NAMES["d3d11va"], "", rank=3))
    if "vaapi" in accels:
        for dev, vendor in nodes:
            rank = _vaapi_rank(vendor)
            if "vp8_vaapi" in encoders:
                cands.append(HwPath("vaapi_enc", "VAAPI", "VAAPI", dev, gpu_scale=True, rank=rank - 10))
            cands.append(HwPath("vaapi", _DECODE_NAMES["vaapi"], "", dev, gpu_scale=True, rank=rank))
    if not cands:
        return caps
    with tempfile.TemporaryDirectory(prefix="chc-hw-") as td:
        clip = Path(td) / "t.mp4"
        ok, _err = _try(ff, ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=1", "-c:v", "libx264",
                             "-pix_fmt", "yuv420p", "-y", str(clip)])
        if not ok:
            return caps
        for c in sorted(cands, key=lambda c: c.rank):
            got = _selftest(ff, c, clip, Path(td))
            if got:
                caps.paths.append(got)
            else:
                log.info("Video path %s is not usable here", c.key)
    return caps


def _selftest(ff: str, c: HwPath, clip: Path, td: Path) -> HwPath | None:
    """The path, or None if it does not work. GPU scaling is tested separately (the test clip is 640x360, so a
    "1080p" source makes it scale to 1280x720): when only that fails, the path stays but scales on the CPU."""
    out = td / f"hw_{c.key}.webm"
    pre, post = build(c, 640, 360, 0.0, 2)
    ok, _err = _try(ff, [*pre, "-i", str(clip), *post, "-t", "1", "-y", str(out)])
    if not ok or (c.encode and not verify_output(ff, out, 29)):
        return None
    if c.gpu_scale:
        pre, post = build(c, 1920, 1080, 0.0, 2)
        ok, _err = _try(ff, [*pre, "-i", str(clip), *post, "-t", "1", "-y", str(out)])
        if not ok:
            c = replace(c, gpu_scale=False)
    return c


def capabilities() -> Caps:
    global _caps
    with _lock:
        if _caps is None:
            try:
                _caps = probe()
            except Exception as e:                    # never let probing break a conversion
                log.warning("Hardware video probe failed: %s", e)
                _caps = Caps(note=str(e))
            first = True
        else:
            first = False
        caps = _caps
    if first:
        log.info("Video conversion: %s", describe_text())
    return caps


def plan() -> list[HwPath]:
    """Paths to try, best first, always ending with the CPU. GPU encoders first (whole pipeline on the GPU), then
    GPU decode + libvpx (a discrete GPU before an integrated one), then the CPU."""
    paths = [p for p in capabilities().paths if p.key not in _disabled]
    paths.sort(key=lambda p: (p.encode == "", p.rank))
    return paths + [CPU]


def note_failed(path: HwPath, why: str) -> None:
    if path.key != "cpu":
        _disabled.add(path.key)
        log.warning("Video path %s failed (%s); using the next one", path.key, why[:200])


def best() -> HwPath:
    return plan()[0]


def describe_text(path: HwPath | None = None) -> str:
    """English, for the log (the app and doctor translate it: see describe())."""
    p = path or best()
    return f"{p.decode or 'CPU'} decode + {p.encode or 'CPU'} VP8 encode"


def describe(path: HwPath | None = None) -> str:
    """'Video conversion: NVIDIA decode + CPU VP8 encode' in the current language."""
    from .i18n import _
    p = path or best()
    if p.key == "cpu":
        return _("hw.line_cpu", threads=encode_threads())
    return _("hw.line", decode=p.decode or _("hw.cpu"), encode=p.encode or _("hw.cpu"))


def reset() -> None:
    """Forget the probe results (tests)."""
    global _caps
    with _lock:
        _caps = None
    _disabled.clear()
