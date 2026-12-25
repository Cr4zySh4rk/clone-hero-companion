"""Export the fine-tuned 6-stem separator to ONNX, the way scripts/autochart/export_demucs.py does it
(STFT/iSTFT outside the graph, fp16 weights), check it against torch (> 40 dB) and write winkit_out/.
"""
from __future__ import annotations

import hashlib
import os
import sys

import numpy as np

import common as K
import separate_gpu as SG

NAME = "htdemucs6s-ft-v1"
MIN_SDR = 40.0


def main() -> None:
    K.environment("cpu")
    K.import_app()
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model
    import export_demucs as E
    from chcompanion.autochart import separate as sep

    best = SG.FT / "best.pt"
    if not best.is_file():
        raise SystemExit("no fine-tuned checkpoint yet: run finetune_demucs.bat first")
    state = torch.load(best, map_location="cpu", weights_only=True)

    def load():
        model = get_model("htdemucs_6s").models[0]
        model.load_state_dict(state["model"])
        assert tuple(model.sources) == sep.SOURCES_6 and model.cac
        assert int(model.segment * model.samplerate) == sep.SEGMENT
        assert (model.nfft, model.hop_length) == (sep.N_FFT, sep.HOP)
        torch.backends.mha.set_fastpath_enabled(False)
        return model.eval()

    K.OUT.mkdir(parents=True, exist_ok=True)
    fp32, target = K.WORK / "tmp" / f"{NAME}-fp32.onnx", K.OUT / f"{NAME}-fp16.onnx"
    K.status(step="exporting")
    E.export_fp32(load(), fp32)              # (patches that instance's attention layers)
    E.to_fp16(fp32, target)
    fp32.unlink()
    E.set_sources(target, sep.SOURCES_6)     # before the size and sha256 below

    K.status(step="checking against torch")
    songs = sorted(p for p in (K.DATA / "external" / "dev").glob("*") if (p / "meta.json").exists())
    if not songs:
        raise SystemExit("no dev songs to check with: run fetch.bat first")
    mix = sep.decode_audio(SG.stems_of(songs[0]))[:, 30 * sep.SR:60 * sep.SR]
    ref = mix.mean(axis=0)
    mean, std = float(ref.mean()), float(ref.std(ddof=1)) or 1.0
    x = ((mix - mean) / std).astype(np.float32)
    model = load()
    with torch.no_grad():
        want = apply_model(model, torch.from_numpy(x)[None], shifts=0, split=True, overlap=sep.OVERLAP)[0].numpy()
    onnx_model = sep.OnnxModel(target)
    assert onnx_model.sources == tuple(model.sources), onnx_model.sources
    got = sep.apply_model(x, onnx_model, sources=len(model.sources))
    result = {}
    for i, name in enumerate(model.sources):
        silent = float(np.mean(want[i] ** 2)) < 1e-5
        result[name] = None if silent else round(E.sdr(want[i], got[i]), 1)
    K.log(f"ONNX against torch (dB): {result}")
    ok = all(v is None or v > MIN_SDR for v in result.values()) and any(v is not None for v in result.values())
    info = {"file": target.name, "size": target.stat().st_size, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            "sources": list(model.sources), "segment": sep.SEGMENT, "best_step": state["best_step"],
            "onnx_vs_torch_db": result, "validated": ok}
    K.write_json(K.OUT / f"{NAME}.json", info)
    K.log(f"{target.name}: {info['size']} bytes, sha256 {info['sha256']}")
    if not ok:
        os.replace(target, target.with_suffix(".onnx.FAILED"))
        raise SystemExit(f"the export does not match torch (need > {MIN_SDR} dB)")
    if state["best_step"] == 0:
        K.log("note: fine-tuning never beat the pretrained weights; this file is plain htdemucs_6s")


if __name__ == "__main__":
    sys.exit(main())
