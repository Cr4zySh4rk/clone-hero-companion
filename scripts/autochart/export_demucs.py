#!/usr/bin/env python3
"""Export the pretrained `htdemucs` model (demucs v4, MIT) to the ONNX file the app downloads.

Run in its own environment, never the app's (torch is not an app dependency):

    python -m venv ../demucs-export && . ../demucs-export/bin/activate
    pip install torch==2.16.0 torchaudio --index-url https://download.pytorch.org/whl/cpu
    pip install demucs==4.1.0 onnx==1.24.0 onnxruntime==1.32.0
    python scripts/autochart/export_demucs.py --out ../models --check song.ogg

The graph takes one 7.8 s segment (`mix`, 1x2x343980) and its complex-as-channels spectrogram (`mag`,
1x4x2048x336, made by autochart.separate.spec/magnitude) and returns the frequency branch before the
inverse STFT (`freq`, 1x4x4x2048x336) and the time branch (`time`, 1x4x2x343980).

--format: fp32, fp16 (default: weights stored as float16 and cast back to float32 when the model is loaded,
so it runs exactly as fast as fp32 at half the download) or int8 (dynamic quantisation).
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from chcompanion.autochart import separate as sep  # noqa: E402

NAMES = {"fp32": "htdemucs-v1-fp32.onnx", "fp16": "htdemucs-v1-fp16.onnx", "int8": "htdemucs-v1-int8.onnx"}


def load_torch():
    import torch
    from demucs.pretrained import get_model

    bag = get_model("htdemucs")
    assert len(bag.models) == 1 and list(bag.sources) == list(sep.SOURCES)
    model = bag.models[0].eval()
    assert int(model.segment * model.samplerate) == sep.SEGMENT and model.cac
    assert (model.nfft, model.hop_length) == (sep.N_FFT, sep.HOP)
    torch.backends.mha.set_fastpath_enabled(False)       # the fused attention op has no ONNX form
    return model


def attention_by_head(model):
    """Swap each attention layer's forward for the same maths done one head at a time. As exported
    otherwise, every layer holds several 8 x 2688 x 2688 matrices and ONNX Runtime peaks at 2.4-5 GB."""
    import torch
    import torch.nn.functional as F

    def forward(self, query, key, value, attn_mask=None, key_padding_mask=None, need_weights=False, **_):
        assert self.batch_first and self._qkv_same_embed_dim and attn_mask is None and key_padding_mask is None
        e, h = self.embed_dim, self.num_heads
        d = e // h
        w, b = self.in_proj_weight, self.in_proj_bias
        q = F.linear(query, w[:e], b[:e])
        k = F.linear(key, w[e:2 * e], b[e:2 * e])
        v = F.linear(value, w[2 * e:], b[2 * e:])
        heads = []
        for i in range(h):
            part = slice(i * d, (i + 1) * d)
            a = torch.matmul(q[..., part] * d ** -0.5, k[..., part].transpose(-1, -2)).softmax(-1)
            heads.append(torch.matmul(a, v[..., part]))
        return self.out_proj(torch.cat(heads, dim=-1)), None

    for m in model.modules():
        if isinstance(m, torch.nn.MultiheadAttention):
            m.forward = forward.__get__(m)


def make_wrapper(model):
    """HTDemucs.forward with _spec/_magnitude and _mask/_ispec taken out."""
    import torch

    class Core(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.model = model

        def forward(self, mix, mag):
            m = self.model
            x = mag
            B, _, Fq, T = x.shape
            mean = x.mean(dim=(1, 2, 3), keepdim=True)
            std = x.std(dim=(1, 2, 3), keepdim=True)
            x = (x - mean) / (1e-5 + std)
            xt = mix
            meant = xt.mean(dim=(1, 2), keepdim=True)
            stdt = xt.std(dim=(1, 2), keepdim=True)
            xt = (xt - meant) / (1e-5 + stdt)
            saved, saved_t, lengths, lengths_t = [], [], [], []
            for idx, encode in enumerate(m.encoder):
                lengths.append(x.shape[-1])
                inject = None
                if idx < len(m.tencoder):
                    lengths_t.append(xt.shape[-1])
                    tenc = m.tencoder[idx]
                    xt = tenc(xt)
                    if not tenc.empty:
                        saved_t.append(xt)
                    else:
                        inject = xt
                x = encode(x, inject)
                if idx == 0 and m.freq_emb is not None:
                    frs = torch.arange(x.shape[-2], device=x.device)
                    emb = m.freq_emb(frs).t()[None, :, :, None].expand_as(x)
                    x = x + m.freq_emb_scale * emb
                saved.append(x)
            if m.crosstransformer:
                if m.bottom_channels:
                    b, c, f, t = x.shape
                    x = m.channel_upsampler(x.reshape(b, c, f * t))
                    x = x.reshape(b, x.shape[1], f, t)
                    xt = m.channel_upsampler_t(xt)
                x, xt = m.crosstransformer(x, xt)
                if m.bottom_channels:
                    b, c, f, t = x.shape
                    x = m.channel_downsampler(x.reshape(b, c, f * t))
                    x = x.reshape(b, x.shape[1], f, t)
                    xt = m.channel_downsampler_t(xt)
            for idx, decode in enumerate(m.decoder):
                skip = saved.pop(-1)
                x, pre = decode(x, skip, lengths.pop(-1))
                offset = m.depth - len(m.tdecoder)
                if idx >= offset:
                    tdec = m.tdecoder[idx - offset]
                    length_t = lengths_t.pop(-1)
                    if tdec.empty:
                        pre = pre[:, :, 0]
                        xt, _ = tdec(pre, None, length_t)
                    else:
                        xt, _ = tdec(xt, saved_t.pop(-1), length_t)
            S = len(m.sources)
            x = x.view(B, S, -1, Fq, T)
            x = x * std[:, None] + mean[:, None]
            xt = xt.view(B, S, -1, sep.SEGMENT)
            xt = xt * stdt[:, None] + meant[:, None]
            return x, xt

    return Core().eval()


def export_fp32(model, out: Path):
    """Note: patches `model`'s attention layers (same results)."""
    import torch

    attention_by_head(model)
    mix = torch.randn(1, 2, sep.SEGMENT) * 0.1
    mag = torch.from_numpy(sep.magnitude(sep.spec(mix[0].numpy())))[None]
    with torch.no_grad():
        torch.onnx.export(make_wrapper(model), (mix, mag), str(out), input_names=["mix", "mag"],
                          output_names=["freq", "time"], opset_version=17, do_constant_folding=True,
                          dynamo=False)


def to_fp16(src: Path, dst: Path):
    """Store the float weights as float16 behind a Cast; ONNX Runtime folds the Cast when it loads."""
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    model = onnx.load(str(src))
    graph = model.graph
    casts, inits = [], []
    for t in graph.initializer:
        a = numpy_helper.to_array(t) if t.data_type == TensorProto.FLOAT else None
        if a is None or a.size < 1024 or np.abs(a).max() > 60000:
            inits.append(t)
            continue
        half = numpy_helper.from_array(a.astype(np.float16), t.name + "_fp16")
        inits.append(half)
        casts.append(helper.make_node("Cast", [half.name], [t.name], to=TensorProto.FLOAT,
                                      name=t.name + "_cast"))
    del graph.initializer[:]
    graph.initializer.extend(inits)
    nodes = casts + list(graph.node)
    del graph.node[:]
    graph.node.extend(nodes)
    onnx.save(model, str(dst))


def set_sources(path: Path, sources):
    """Record the stem names in the model file (read back by autochart.separate.model_sources)."""
    import onnx
    from onnx import helper

    model = onnx.load(str(path))
    props = {p.key: p.value for p in model.metadata_props}
    props[sep.SOURCES_KEY] = ",".join(sources)
    helper.set_model_props(model, props)
    onnx.save(model, str(path))


def to_int8(src: Path, dst: Path):
    from onnxruntime.quantization import QuantType, quantize_dynamic

    quantize_dynamic(str(src), str(dst), weight_type=QuantType.QInt8)


def sdr(ref: np.ndarray, est: np.ndarray) -> float:
    ref, est = ref.astype(np.float64), est.astype(np.float64)
    return float(10 * np.log10((np.sum(ref ** 2) + 1e-9) / (np.sum((ref - est) ** 2) + 1e-9)))


def torch_separate(model, mix: np.ndarray) -> dict:
    """What demucs.separate does with shifts=0, for comparison."""
    import torch
    from demucs.apply import apply_model

    wav = torch.from_numpy(mix)
    ref = wav.mean(0)
    x = (wav - ref.mean()) / ref.std()
    with torch.no_grad():
        out = apply_model(model, x[None], shifts=0, split=True, overlap=0.25)[0]
    out = (out * ref.std() + ref.mean()).numpy()
    return dict(zip(sep.SOURCES, out))


def check(model, onnx_path: Path, song: Path, start: float, seconds: float):
    mix = sep.decode_audio(song)[:, int(start * sep.SR):int((start + seconds) * sep.SR)]
    want = torch_separate(model, mix)
    got = sep.separate(mix, onnx_path)
    print(f"{onnx_path.name} vs torch on {seconds:.0f} s of {song}:")
    for name in sep.SOURCES:
        print(f"  {name:7s} {sdr(want[name], got[name]):6.1f} dB")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True, help="folder for the model")
    ap.add_argument("--format", choices=list(NAMES), default="fp16")
    ap.add_argument("--check", type=Path, help="compare with torch on this audio file")
    ap.add_argument("--start", type=float, default=30.0)
    ap.add_argument("--seconds", type=float, default=30.0)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    model = load_torch()
    fp32 = args.out / NAMES["fp32"]
    export_fp32(model, fp32)
    target = args.out / NAMES[args.format]
    if args.format == "fp16":
        to_fp16(fp32, target)
    elif args.format == "int8":
        to_int8(fp32, target)
    if target != fp32:
        fp32.unlink()
    set_sources(target, sep.SOURCES)
    print(f"{target}\n  size   {target.stat().st_size}\n  sha256 {hashlib.sha256(target.read_bytes()).hexdigest()}")
    if args.check:
        check(model, target, args.check, args.start, args.seconds)


if __name__ == "__main__":
    main()
