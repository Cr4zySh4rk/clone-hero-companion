"""Charting conventions per style ("harmonix" | "neversoft") and instrument.

Defaults come from counting official charts; ``models/conventions.json`` (written by the training and
tuning scripts) overrides them.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

PATH = Path(__file__).parent / "models" / "conventions.json"

DEFAULTS = {
    "onset_threshold": 0.5, "chord_threshold": 0.5, "open_threshold": 0.5, "sustain_threshold": 0.5,
    "sustain_min": 0.375,      # beats; shorter held notes are written as plain notes
    "sustain_gap": 0.25,       # beats left free before the next note
    "motion_weight": 0.0,      # extra weight for frets moving like the pitch does
    "allow_open": 0,
    "shape_bias": [1.0, 1.0, 1.0, 1.0],   # chord shapes: frets one, two, three apart; three notes
    "fret_bias": [1.0, 1.0, 1.0, 1.0, 1.0],   # weight per fret, green..orange
    "open_percentile": 2.0,    # pitches this low (or half a semitone above) become open notes
    "sp_beats": 4.0,           # length of a star power phrase
    "sp_every": 75.0,          # notes per phrase
    "shape_beta": 0.0,         # density shaping of the onset curve (density.activity_gain)
}
STYLE_DEFAULTS = {
    "harmonix": {"*": {}},
    "neversoft": {"*": {"sustain_gap": 0.0, "sustain_min": 0.45, "sp_beats": 8.0, "sp_every": 105.0},
                  "bass": {"allow_open": 1}},
}


@lru_cache(maxsize=4)
def _learned(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def convention(style: str, instrument: str) -> dict:
    out = dict(DEFAULTS)
    table = STYLE_DEFAULTS.get(style, {})
    out.update(table.get("*", {}))
    out.update(table.get(instrument, {}))
    learned = _learned(os.environ.get("CHC_AUTOCHART_CONVENTIONS") or str(PATH))
    out.update(learned.get(style, {}).get(instrument, {}))
    return out
