"""Printed into setup.log: versions, the GPU, and a tiny CUDA computation."""
import shutil
import sys

import demucs  # noqa: F401
import numpy
import onnx
import onnxruntime
import sklearn
import soundfile  # noqa: F401
import torch
import torchaudio

print(f"python {sys.version.split()[0]} torch {torch.__version__} torchaudio {torchaudio.__version__} "
      f"numpy {numpy.__version__} onnx {onnx.__version__} onnxruntime {onnxruntime.__version__} "
      f"sklearn {sklearn.__version__}")
if not torch.cuda.is_available():
    sys.exit("FAIL: torch.cuda.is_available() is False (update the NVIDIA driver)")
x = torch.randn(512, 512, device="cuda")
assert torch.isfinite(x @ x).all()
print(f"GPU: {torch.cuda.get_device_name(0)}, "
      f"{torch.cuda.get_device_properties(0).total_memory / 1e9:.1f} GB, CUDA {torch.version.cuda}")
print(f"free disk here: {shutil.disk_usage('.').free / 1e9:.0f} GB")
