"""Music source separation with HTDemucs running in ONNX Runtime: drums / bass / other / vocals, or the
six-stem model's drums / bass / other / vocals / guitar / piano. Which one is read from the model file.

HTDemucs is Meta's demucs v4 (MIT licence). The exported graph (scripts/autochart/export_demucs.py) holds
only the neural network: the STFT in front of it and the inverse STFT behind it are done here in numpy,
exactly as demucs does them. Segmenting, overlap-add and normalisation follow demucs.apply.apply_model
(overlap 0.25, triangular weights, shifts=0). onnxruntime is imported only when a model is loaded.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

import numpy as np

from .. import cancel as _cancel
from ..process import run as run_process

SR = 44100
CHANNELS = 2
SOURCES = ("drums", "bass", "other", "vocals")
SOURCES_6 = SOURCES + ("guitar", "piano")        # htdemucs_6s order
SOURCES_KEY = "sources"          # ONNX metadata_props entry: the stem names, comma-separated, in output order
SEGMENT = 343980                 # 7.8 s, the length the model was trained on and was exported with
OVERLAP = 0.25
N_FFT = 4096
HOP = N_FFT // 4
BINS = N_FFT // 2                # the Nyquist bin is dropped before the network and zero after it

_WINDOW = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N_FFT) / N_FFT)).astype(np.float32)   # periodic Hann


class SeparationError(RuntimeError):
    pass


# ------------------------------------------------------------------ STFT, as in demucs
def _frames(length: int) -> int:
    return -(-length // HOP)


def spec(x: np.ndarray) -> np.ndarray:
    """HTDemucs._spec: (..., length) float32 -> (..., BINS, ceil(length / HOP)) complex64."""
    length = x.shape[-1]
    le = _frames(length)
    pad = HOP // 2 * 3
    width = [(0, 0)] * (x.ndim - 1)
    y = np.pad(x, width + [(pad, pad + le * HOP - length)], mode="reflect")
    y = np.pad(y, width + [(N_FFT // 2, N_FFT // 2)], mode="reflect")     # torch.stft(center=True)
    frames = np.lib.stride_tricks.sliding_window_view(y, N_FFT, axis=-1)[..., ::HOP, :]
    frames = frames[..., 2:2 + le, :]
    z = np.fft.rfft(frames * _WINDOW, axis=-1)[..., :BINS] * (N_FFT ** -0.5)
    return np.swapaxes(z, -1, -2).astype(np.complex64)


def ispec(z: np.ndarray, length: int) -> np.ndarray:
    """HTDemucs._ispec: (..., BINS, frames) complex -> (..., length) float32."""
    lead = z.shape[:-2]
    z = np.swapaxes(z, -1, -2).reshape((-1, z.shape[-1], BINS))           # (n, frames, bins)
    pad = HOP // 2 * 3
    total = HOP * _frames(length) + 2 * pad
    n_frames = z.shape[1] + 4                                             # two empty frames at each end
    size = N_FFT + HOP * (n_frames - 1)
    win2 = _WINDOW ** 2
    envelope = np.zeros(size, np.float32)
    for i in range(n_frames):
        envelope[i * HOP:i * HOP + N_FFT] += win2
    start = N_FFT // 2 + pad                                              # center=True trim, then demucs' pad
    stop = min(N_FFT // 2 + min(total, size - N_FFT), start + length)
    out = np.zeros((z.shape[0], length), np.float32)
    env = envelope[start:stop]
    nyquist = np.zeros((z.shape[1], 1), z.dtype)
    for c in range(z.shape[0]):
        frames = np.fft.irfft(np.concatenate([z[c], nyquist], axis=1), n=N_FFT, axis=-1)
        frames = frames.astype(np.float32) * (_WINDOW * N_FFT ** 0.5)
        y = np.zeros(size, np.float32)
        for i in range(z.shape[1]):
            j = (i + 2) * HOP
            y[j:j + N_FFT] += frames[i]
        out[c, :stop - start] = y[start:stop] / env
    return out.reshape(lead + (length,))


def magnitude(z: np.ndarray) -> np.ndarray:
    """Complex-as-channels: (C, F, T) complex -> (2C, F, T) float32 ordered c0.re, c0.im, c1.re, c1.im."""
    m = np.stack([z.real, z.imag], axis=1)
    return m.reshape((-1,) + z.shape[1:]).astype(np.float32)


def unmagnitude(m: np.ndarray) -> np.ndarray:
    """(S, 2C, F, T) real -> (S, C, F, T) complex (HTDemucs._mask with cac=True)."""
    s, c, f, t = m.shape
    m = m.reshape(s, c // 2, 2, f, t)
    z = np.empty((s, c // 2, f, t), np.complex64)
    z.real = m[:, :, 0]
    z.imag = m[:, :, 1]
    return z


# ------------------------------------------------------------------ stem names
def default_sources(count: int) -> tuple:
    """The stem names of a model that doesn't list them, from its number of outputs."""
    for names in (SOURCES, SOURCES_6):
        if len(names) == count:
            return names
    raise SeparationError(f"The separation model has {count} outputs; expected 4 or 6")


def model_sources(session) -> tuple | None:
    """Stem names of a loaded ONNX Runtime session: its "sources" metadata, else from the output shape.
    None when neither says (our exports have symbolic output shapes): then the first output decides."""
    text = session.get_modelmeta().custom_metadata_map.get(SOURCES_KEY, "")
    names = tuple(n.strip() for n in text.split(",") if n.strip())
    if names:
        return names
    for out in session.get_outputs():          # freq and time are both (batch, stems, ...)
        if len(out.shape) > 1 and isinstance(out.shape[1], int):
            return default_sources(out.shape[1])
    return None


# ------------------------------------------------------------------ segmenting
def _weights(segment: int) -> np.ndarray:
    w = np.concatenate([np.arange(1, segment // 2 + 1), np.arange(segment - segment // 2, 0, -1)])
    return (w / w.max()).astype(np.float32)


def _padded_chunk(mix: np.ndarray, offset: int, length: int, segment: int) -> np.ndarray:
    """demucs' TensorChunk.padded: centre the chunk in a full segment, using real audio around it where
    there is some and zeros outside the song."""
    delta = segment - length
    start = offset - delta // 2
    end = start + segment
    lo, hi = max(0, start), min(mix.shape[-1], end)
    return np.pad(mix[:, lo:hi], ((0, 0), (lo - start, end - hi)))


def apply_model(mix: np.ndarray, model, progress=None, cancel: threading.Event | None = None,
                segment: int = SEGMENT, overlap: float = OVERLAP, sources: int | None = None) -> np.ndarray:
    """Run model((channels, segment)) -> (sources, channels, segment) over a whole song, overlap-added.
    Returns (sources, channels, samples) float32. sources: checked against the model's output if given."""
    cancel = cancel or _cancel.current()
    channels, length = mix.shape
    out = None                                  # sized by the model's first answer
    total = np.zeros(length, np.float32)
    weight = _weights(segment)
    stride = max(1, int((1 - overlap) * segment))
    offsets = range(0, length, stride)
    if progress:
        progress(0.0)
    for i, offset in enumerate(offsets):
        if cancel is not None and cancel.is_set():
            raise _cancel.Cancelled()
        n = min(segment, length - offset)
        y = model(_padded_chunk(mix, offset, n, segment))
        if out is None:
            if sources is not None and len(y) != sources:
                raise SeparationError(f"The separation model gave {len(y)} stems, expected {sources}")
            out = np.zeros((len(y), channels, length), np.float32)
        trim = (segment - n) // 2
        out[..., offset:offset + n] += y[..., trim:trim + n] * weight[:n]
        total[offset:offset + n] += weight[:n]
        if progress:
            progress((i + 1) / len(offsets))
    if cancel is not None and cancel.is_set():
        raise _cancel.Cancelled()
    out /= total
    return out


def separate_array(mix: np.ndarray, model, progress=None, cancel=None, **kw) -> dict[str, np.ndarray]:
    """mix (2, n) at 44.1 kHz -> {source: (2, n)}. Normalises the song as demucs.separate does.
    The names are model.sources, or the standard four or six by the number of outputs."""
    mix = np.asarray(mix, np.float32)
    if mix.ndim != 2 or mix.shape[0] != CHANNELS or not mix.shape[1]:
        raise SeparationError(f"expected audio shaped (2, n), got {mix.shape}")
    ref = mix.mean(axis=0)
    mean, std = float(ref.mean()), float(ref.std(ddof=1)) if ref.size > 1 else 0.0
    std = std or 1.0
    out = apply_model((mix - mean) / std, model, progress, cancel, **kw)
    out *= std
    out += mean
    names = getattr(model, "sources", None) or default_sources(len(out))
    if len(names) != len(out):
        raise SeparationError(f"The separation model names {len(names)} stems but gave {len(out)}")
    return {name: out[i] for i, name in enumerate(names)}


# ------------------------------------------------------------------ the ONNX model
class OnnxModel:
    """One exported segment model: call it with (2, SEGMENT) audio, get (stems, 2, SEGMENT) back."""

    sources: tuple | None = None          # stem names; None: named by the number of outputs

    def __init__(self, path: str | os.PathLike, threads: int | None = None):
        try:
            import onnxruntime as ort
        except ImportError as e:
            raise SeparationError(f"Auto-charting needs the onnxruntime package, which couldn't be loaded: {e}") from e
        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = int(threads)     # 0 / None = one per physical core
        opts.inter_op_num_threads = 1
        # Memory over a few percent of speed: with these three at their defaults ONNX Runtime peaks near
        # 3.8 GB on this model, without them near 1.9 GB (scripts/autochart/SEPARATION_NOTES.md).
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
        try:
            self.session = ort.InferenceSession(os.fspath(path), opts, providers=["CPUExecutionProvider"])
        except Exception as e:                            # noqa: BLE001 - ORT raises its own types
            raise SeparationError(f"Couldn't load the separation model {path}: {e}") from e
        self.sources = model_sources(self.session)

    def __call__(self, segment: np.ndarray) -> np.ndarray:
        mag = magnitude(spec(segment))
        freq, wave = self.session.run(["freq", "time"], {"mix": segment[None].astype(np.float32),
                                                        "mag": mag[None]})
        out = ispec(unmagnitude(freq[0]), segment.shape[-1])
        out += wave[0]
        return out


# ------------------------------------------------------------------ files
def _ffmpeg() -> str:
    from ..align import ffmpeg_path
    ff = ffmpeg_path()
    if not ff:
        raise SeparationError("ffmpeg not available")
    return ff


def _ffmpeg_error(r) -> str:
    return r.stderr.decode(errors="replace")[-300:]


def decode_audio(paths) -> np.ndarray:
    """Any audio file (or several stems of one song, which are summed) -> (2, n) float32 at 44.1 kHz."""
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    for p in paths:
        cmd += ["-i", os.fspath(p)]
    if len(paths) > 1:
        cmd += ["-filter_complex", f"amix=inputs={len(paths)}:normalize=0:duration=longest"]
    cmd += ["-vn", "-ac", str(CHANNELS), "-ar", str(SR), "-f", "f32le", "-"]
    r = run_process(cmd, capture_output=True, timeout=600)
    if r.returncode != 0:
        raise SeparationError(f"Couldn't read the audio: {_ffmpeg_error(r)}")
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if not x.size:
        raise SeparationError("The file holds no audio")
    return x.reshape(-1, CHANNELS).T.copy()


_CODECS = {"ogg": ["-c:a", "libvorbis", "-q:a", "6", "-f", "ogg"],
           "opus": ["-c:a", "libopus", "-b:a", "160k", "-f", "opus"]}


def write_stems(stems: dict[str, np.ndarray], out_dir: str | os.PathLike, fmt: str = "ogg",
                names: dict[str, str] | None = None) -> dict[str, Path]:
    """Encode stems to out_dir/<name>.<fmt>. `names` renames them, e.g. {"bass": "rhythm", "other": "guitar"}.
    Each file appears only when complete."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ff = _ffmpeg()
    written = {}
    for source, audio in stems.items():
        dest = out_dir / f"{(names or {}).get(source, source)}.{fmt}"
        part = dest.with_name(dest.name + ".part")
        data = np.ascontiguousarray(np.clip(audio, -1.0, 1.0).T, dtype="<f4").tobytes()
        cmd = [ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "f32le", "-ar", str(SR),
               "-ac", str(CHANNELS), "-i", "-", *_CODECS[fmt], str(part)]
        try:
            r = run_process(cmd, input=data, capture_output=True, timeout=600)
            if r.returncode != 0:
                raise SeparationError(f"Couldn't write {dest.name}: {_ffmpeg_error(r)}")
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)
        written[source] = dest
    return written


def separate(audio, model_path: str | os.PathLike | None = None, progress=None,
             cancel: threading.Event | None = None, threads: int | None = None) -> dict[str, np.ndarray]:
    """Split a song into the model's stems: drums, bass, other and vocals; the six-stem model also gives
    guitar and piano (its "other" then holds neither).

    audio: a path, a list of stem paths to sum, or a (2, n) float array at 44.1 kHz.
    progress(fraction 0..1) is called after every segment. Setting `cancel` (or the current job's cancel
    event, see chcompanion.cancel) raises cancel.Cancelled. The model must already be downloaded
    (see autochart.models) unless model_path is given.
    """
    if model_path is None:
        from . import models
        model_path = models.available()
        if model_path is None:
            raise SeparationError("The separation model has not been downloaded yet")
    event = cancel or _cancel.current()
    with _cancel.bind(event):                       # also stops the ffmpeg runs
        _cancel.check()
        mix = audio if isinstance(audio, np.ndarray) else decode_audio(audio)
        model = OnnxModel(model_path, threads)
        _cancel.check()
        return separate_array(mix, model, progress, event)
