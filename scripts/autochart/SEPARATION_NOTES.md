# Source separation: HTDemucs in ONNX Runtime

Model: Meta's `htdemucs` (demucs v4, MIT), default 4 stems: drums, bass, other (guitars, keys, ...), vocals.
Export: `scripts/autochart/export_demucs.py` (torch 2.16.0 CPU, demucs 4.1.0, onnx 1.24.0, opset 17).
App code: `chcompanion/autochart/separate.py` (decode, STFT, segmenting, inference, stem files) and
`models.py` (download on first use).

| | |
|---|---|
| File | `htdemucs-v1-fp16.onnx` |
| Size | 90,753,431 bytes (91 MB) |
| SHA-256 | `a36e9fbb8fe746b22494e6da49d4b198507fe8fc8857dbcd5f542ff0d3ef21ed` |
| Publish as | asset of release tag `autochart-models-1` (not published yet) |

Until the asset exists, set `CHC_AUTOCHART_MODEL_URL=file:///path/to/htdemucs-v1-fp16.onnx`.

A new export must get a new file name (and its sha256 and size in `models.REGISTRY`).
The stem names are stored in the file (`metadata_props["sources"]`); without them the app goes by the number of
outputs (4 or 6). To switch to the six-stem model: publish `winkit/export6s.py`'s file, fill in the `htdemucs6s`
entry and set `models.CURRENT`. People who already have the old model keep using it until the new one is
downloaded (`models.available()`), which the app does not do on its own.

## Design of the export
torch.stft/istft are not exported: the graph takes the segment and its spectrogram (numpy, same padding and
normalisation as `HTDemucs._spec`) and returns the frequency branch before `_ispec` plus the time branch.
Attention is computed one head at a time in the export (same result): otherwise each self-attention layer
holds several 231 MB matrices.

## ONNX + numpy against torch
30 s of a real track (`demucs.apply.apply_model`, shifts=0, overlap 0.25), SDR in dB of ours against torch's:

| model | drums | bass | other | vocals |
|---|---|---|---|---|
| fp32 | 68.5 | 48.3 | 98.1 | 82.2 |
| fp16 (shipped) | 52.9 | 44.3 | 85.9 | 73.2 |

The excerpt is from a backing track with almost no drums or bass in it, so those two columns compare very
quiet signals and are the pessimistic ones.

## fp32 vs fp16 vs int8
Six Harmonix multitracks (Nightmare, It's My Life, Miss Murder, Back in Black live, Livin' on a Prayer,
Bad Medicine), 30 s from 1:00, mix = sum of all stems. Truth: drums = drums_*, bass = rhythm,
vocals = vocals, other = guitar + song + keys + crowd. SDR in dB, mean / median over songs:

| model | size | drums | bass | other | vocals | vs fp32 output (median; drums/bass) |
|---|---|---|---|---|---|---|
| fp32 | 174 MB | 5.69 / 5.67 | 6.24 / 7.30 | 5.18 / 4.99 | 5.23 / 5.18 | - |
| fp16 | 91 MB | 5.69 / 5.67 | 6.24 / 7.30 | 5.18 / 4.99 | 5.23 / 5.18 | 76.7 / 93.1 |
| int8 MatMul+Gemm only | 80 MB | 5.70 / 5.67 | 6.24 / 7.30 | 5.19 / 4.99 | 5.23 / 5.18 | 36.5 / 34.7 |
| int8 all (QUInt8) | 54 MB | 2.27 / 2.06 | 5.97 / 7.22 | 3.84 / 3.82 | 3.88 / 3.81 | 4.1 / 19.8 |

For scale, the untouched mix scored against each stem is between -12 and +1 dB. Per song (fp32), drums are
4.7 to 7.0; bass 6.4 to 10.2 except Miss Murder (-1.1).

fp16 (weights stored as float16, cast back when loaded) is as good as fp32 at about half the size. Fully
int8 loses 3.4 dB on drums. int8 on the transformer only saves just 10 MB more than fp16.

## Speed and memory (2 CPU cores, `threads=2`)
The test machine was shared with other CPU-bound jobs, so timings are rough and probably pessimistic.

* One 7.8 s segment (advances 5.85 s of song): 4.4-6 s at best, 8-10 s with one competing process,
  15-20 s with two. A 4 minute song is 42 segments: roughly 4-7 minutes on two free-ish cores.
* fp32, fp16 and the int8 variants run at about the same speed (differences were within the noise;
  int8-all was never faster).
* numpy STFT + iSTFT add about 0.2 s per segment.
* Peak process memory: about 2.0-2.1 GB. With ONNX Runtime's defaults (memory arena, memory pattern, all
  graph optimisations) it was 3.8 GB, and 5.4 GB before the per-head attention; `OnnxModel` turns those off.
  torch needs about 1.0 GB for the same segment. **A machine with 4 GB of RAM will struggle**, and the
  caller should not run two separations at once.
* The stems of a whole song also sit in memory: about 85 MB per minute of audio (4 x stereo float32).
* Cancel is checked between segments, so it takes up to one segment to act.

## onnxruntime packaging (proposal; build.yml is not changed)

PyPI wheels for cp312 (the version build.yml uses):

| version | macOS | Windows x64 | Linux x64 |
|---|---|---|---|
| 1.19.2 | **universal2, macOS 11+** | yes | manylinux 2.27 |
| 1.20.x - 1.22.x | universal2, macOS **13**+ | yes | manylinux 2.27 |
| 1.23.x | separate arm64 and x86_64, macOS 13+ | yes | manylinux 2.27 |
| 1.24 and later | **arm64 only** (no Intel Mac) | yes | manylinux 2.27 / 2.28 |

**Recommendation: onnxruntime==1.19.2 on all three.** It is the only line that keeps both Intel Macs and the
advertised "macOS 11 or newer", needs no wheel fusing, and runs this model correctly (on Linux with Python
3.12 its output matched 1.32.0 at 71 dB or better on every stem, and it was not slower). If macOS 11/12
could be dropped, 1.22.1 is the newest single universal2 wheel. 1.19.2 has no wheel for Python 3.13.
Not tried: the macOS and Windows builds themselves.

`requirements.txt`:

```
onnxruntime==1.19.2; python_version < "3.13"
onnxruntime>=1.20; python_version >= "3.13"
```

`build.yml`, macOS job: add *after* `pip install wheels/fused/*.whl` (earlier, pip would pull a
single-architecture numpy as a dependency):

```
pip install onnxruntime==1.19.2
```

and, after the build, check both architectures next to the numpy check:

```
echo "onnxruntime:"; lipo -archs "$(find "$APP" -name 'onnxruntime_pybind11_state*.so' | head -1)"
```

Windows and Linux jobs get it from `requirements.txt`. All three `pyinstaller` commands: onnxruntime 1.19
declares coloredlogs and sympy as dependencies that inference never uses, so add

```
--exclude-module sympy --exclude-module onnxruntime.quantization \
--exclude-module onnxruntime.transformers --exclude-module onnxruntime.tools
```

(PyInstaller finds the lazy `import onnxruntime` by itself.) Worth adding before release: a `doctor` line
that imports onnxruntime and prints its version, grepped by each smoke test. On Windows this also catches a
missing Visual C++ runtime DLL. Add onnxruntime's and demucs' MIT notices to `packaging/licenses`.

Bundle size added (from the wheels' native libraries):

| | installed | in the download (compressed) |
|---|---|---|
| macOS universal2 | ~58 MB | ~17 MB |
| Windows x64 | ~29 MB | ~11 MB |
| Linux x64 | ~34 MB | ~13 MB |

plus the 91 MB model, downloaded on first use.
