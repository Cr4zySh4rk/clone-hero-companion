"""Collect what goes back: new models, checkpoints, logs, metrics -> winkit_out/ and winkit_out.zip."""
from __future__ import annotations

import shutil

import common as K


def main() -> None:
    out = K.OUT
    ft = K.WORK / "finetune"
    for sub, src, pattern in (("models", K.NEW, "*.onnx"), ("models", K.NEW, "*.json"), ("models_baseline", K.ROOT / "models_baseline", "*.json"), ("checkpoints", K.NEW, "*.pt"),
                              ("checkpoints", ft, "best.pt"), ("logs", K.LOGS, "*.log"),
                              ("metrics", K.WORK / "eval", "**/*.json"), ("metrics", ft, "*.json"),
                              ("metrics/reducer", K.WORK / "reducer", "*.json"), (".", K.ROOT, "*.log"),
                              (".", K.ROOT, "status.json"), (".", K.ROOT, "settings.bat"),
                              (".", K.WORK, "steps.json"), (".", K.WORK, "sep_model.txt"),
                              (".", K.HERE, "commands.json"), ("ab_out", K.ROOT / "ab_out", "*")):
        (out / sub).mkdir(parents=True, exist_ok=True)
        for f in src.glob(pattern):
            name = f.relative_to(src).as_posix().replace("/", "_")
            if f.name == "best.pt":
                name = "htdemucs6s_best.pt"
            shutil.copy2(f, out / sub / name)
    shutil.make_archive(str(K.ROOT / "winkit_out"), "zip", out)
    K.log(f"packed {out} and winkit_out.zip ({(K.ROOT / 'winkit_out.zip').stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    K.environment("cpu")
    main()
