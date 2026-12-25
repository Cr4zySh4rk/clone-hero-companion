"""Run the generator's small ONNX networks (chcompanion/autochart/models/*.onnx)."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import numpy as np

MODEL_DIR = Path(__file__).parent / "models"
CHUNK, CONTEXT = 3000, 200          # frames; the context covers the widest receptive field


def model_path(name: str) -> Path:
    return Path(os.environ.get("CHC_AUTOCHART_NETS") or MODEL_DIR) / f"{name}.onnx"


def available(name: str) -> bool:
    if not model_path(name).is_file():
        return False
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return False
    return True


@lru_cache(maxsize=8)
def _session(path: str):
    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])


def run(name: str, **inputs) -> np.ndarray:
    """inputs: name -> (frames, channels). Returns (frames, outputs) probabilities.

    Long songs are processed in overlapping chunks so memory stays flat.
    """
    sess = _session(str(model_path(name)))
    wanted = [i.name for i in sess.get_inputs()]
    total = min(len(inputs[k]) for k in wanted)
    out = []
    for a in range(0, total, CHUNK):
        lo, hi = max(0, a - CONTEXT), min(total, a + CHUNK + CONTEXT)
        feed = {k: np.ascontiguousarray(inputs[k][lo:hi].T[None], dtype=np.float32) for k in wanted}
        prob = sess.run(["prob"], feed)[0][0].T
        out.append(prob[a - lo:a - lo + min(CHUNK, total - a)])
    return np.concatenate(out) if out else np.zeros((0, 1), np.float32)


def run_rows(name: str, x: np.ndarray, batch: int = 4096) -> np.ndarray:
    """A row-wise model: (rows, features) -> (rows, outputs)."""
    sess = _session(str(model_path(name)))
    out = [sess.run(["prob"], {"x": np.ascontiguousarray(x[a:a + batch], dtype=np.float32)})[0]
           for a in range(0, len(x), batch)]
    return np.concatenate(out)
