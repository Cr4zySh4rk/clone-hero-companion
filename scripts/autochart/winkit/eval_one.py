"""Run a repo evaluation script against a chosen folder of separated stems and reducer.

    python eval_one.py <sep folder under data/> <eval_generate|eval_split|eval_styles|tune> [their arguments]
"""
from __future__ import annotations

import importlib
import os
import runpy
import sys
from pathlib import Path

import common as K

sep_name, script, *rest = sys.argv[1:]
K.import_app()
import gen_data as G  # noqa: E402
from chcompanion.autochart import reduce as R  # noqa: E402


def sep_dir(song: dict):
    d = K.DATA / sep_name / song["key"]
    return d if (d / "done").exists() and ((d / "guitar.opus").exists() or (d / "other.opus").exists()) else None


G.sep_dir = sep_dir
if sep_name != "sep":            # gen_data.py may have cached features of the other separator
    G.CACHE = K.WORK / f"cache_{sep_name}"
if os.environ.get("WINKIT_REDUCER"):
    R.MODEL_PATH = Path(os.environ["WINKIT_REDUCER"])
for variable, module, attribute in (("WINKIT_HOPO", "hopo", "MODEL_PATH"),
                                    ("WINKIT_STARPOWER", "starpower", "MODEL_PATH"),
                                    ("WINKIT_DENSITY_REF", "density", "REF_PATH")):
    if os.environ.get(variable):
        setattr(importlib.import_module(f"chcompanion.autochart.{module}"), attribute, Path(os.environ[variable]))
sys.argv = [script, *rest]
runpy.run_path(str(K.APP / "scripts" / "autochart" / f"{script}.py"), run_name="__main__")
