"""The auto-chart pipeline: audio (or stems) -> a Chart with drums, bass and lead guitar.

    chart = generate(audio="song.mp3", style="harmonix", progress=print)
    write(folder / "notes.chart", chart, {"Name": ..., "Artist": ..., "MusicStream": "song.ogg"})

To add missing instruments to a song that already has a chart, pass it as ``timeline`` (and its
stems, or its audio): the new parts use its tempo map, so ``chartio.merge_into_file`` can add them.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import numpy as np

from .. import cancel as _cancel
from . import beats as _beats
from . import chartio, density, drums, features as F, grammar, hopo, hybridbass, pitched, reduce, rhythm, starpower
from .chartio import CHART_RESOLUTION, DIFFICULTIES, INSTRUMENTS, Chart, Note
from .conventions import STYLES, convention, style_for
from .separate import decode_audio

log = logging.getLogger(__name__)
STEM_SUFFIXES = (".opus", ".ogg", ".mp3", ".wav", ".flac", ".m4a")


def stems_from_folder(folder) -> dict:
    """role -> files for a song folder that ships multitrack stems (empty without them).

    In Clone Hero folders ``rhythm.*`` is the bass unless a ``bass.*`` also exists.
    """
    by = {}
    for p in sorted(Path(folder).iterdir()):
        if p.suffix.lower() in STEM_SUFFIXES:
            by.setdefault(p.stem.lower(), []).append(p)
    pick = lambda *names: [p for n in names for p in by.get(n, [])]
    out = {"drums": pick("drums", "drums_1", "drums_2", "drums_3", "drums_4"),
           "bass": pick("bass") or pick("rhythm"), "guitar": pick("guitar")}
    return {k: v for k, v in out.items() if v}


def _load(source) -> np.ndarray:
    """(2, n) float32 from a path, a list of paths or an array."""
    if isinstance(source, np.ndarray):
        return np.stack([source, source]) if source.ndim == 1 else source.astype(np.float32)
    return decode_audio(source)


def add_star_power(notes: list, resolution: int, style: str, instrument: str,
                   chart: Chart | None = None) -> list:
    """[(tick, length)]: phrases placed like official ones (see starpower.py), for the Expert ``notes``.

    ``chart`` supplies tempos, time signatures, sections, the phrases of instruments charted earlier and
    the easier difficulties (which share the phrases). Falls back to plain spacing if the model fails.
    """
    try:
        if chart is None:
            chart = Chart(resolution)
        others = [s for k, v in chart.star_power.items() if k != instrument for s in v]
        lower = [chart.parts[(instrument, d)] for d in DIFFICULTIES[:3] if (instrument, d) in chart.parts]
        return starpower.place(notes, chart, style, instrument, others, lower)
    except Exception:      # never lose a generated chart over star power
        log.warning("star power model failed; spacing phrases evenly", exc_info=True)
        return _spaced_star_power(notes, resolution, style, instrument)


def _spaced_star_power(notes: list, resolution: int, style: str, instrument: str) -> list:
    """Phrases of a fixed length at even note intervals."""
    c = convention(style, instrument)
    if len(notes) < 24:
        return []
    ticks = np.array([n.tick for n in notes])
    bar = 4 * resolution
    span = int(round(c["sp_beats"])) * resolution
    count = max(1, int(round(len(notes) / c["sp_every"])))
    out, free = [], 0
    for i in range(count):
        want = (i + 0.6) * len(notes) / count
        # bar-aligned windows near the wanted note, preferring a few notes over none or a flood
        k = int(np.clip(want, 0, len(notes) - 1))
        best = None
        for start in range((ticks[k] // bar - 3) * bar, (ticks[k] // bar + 4) * bar, bar):
            a, b = np.searchsorted(ticks, [start, start + span])
            if start < free or b - a < 4:
                continue
            cost = abs(a - want) / max(len(notes) / count, 1) + abs(np.log((b - a) / (span / resolution * 1.8)))
            if best is None or cost < best[0]:
                best = (cost, a, b)
        if best:
            _cost, a, b = best
            last = notes[b - 1]
            end = last.tick + max(last.length, resolution // 4)
            if b < len(notes):
                end = min(end, notes[b].tick)
            out.append((int(ticks[a]), int(end - ticks[a])))
            free = end + bar
    return out


def _retime(notes: list, resolution: int) -> list:
    """Grid notes are made at 192 ticks per beat; rescale them to the chart's resolution."""
    if resolution == CHART_RESOLUTION:
        return notes
    c = Chart(CHART_RESOLUTION, parts={("guitar", "expert"): notes})
    return c.rescaled(resolution).parts[("guitar", "expert")]


def hold_as(notes: list, sustained: list, expert: list, instrument: str, difficulty: str, style: str,
            resolution: int) -> list:
    """``notes`` (a finished part) held as the sustain style would hold them. ``sustained`` is the Expert
    part with that style's sustains; ``expert`` the grammar-cleaned version of it. Ticks, frets and flags
    stay: only lengths change, by the same steps as the reducer's (trim, limit, grammar)."""
    length = {n.tick: n.length for n in sustained}
    out = []
    for k, n in enumerate(notes):
        ln = length.get(n.tick, 0)
        if ln and difficulty != "expert" and k + 1 < len(notes):
            ln = reduce.trim_sustain(ln, notes[k + 1].tick - n.tick, resolution)
        out.append(Note(n.tick, ln, n.lanes, n.flags))
    if difficulty != "expert":
        out = density.limit_sustains(out, expert, instrument, difficulty, style)
    return grammar.clean(out, instrument, difficulty, style, resolution)


def build_levels(instrument: str, notes: list, sustained: list, chart: Chart, style: str,
                 difficulties=DIFFICULTIES, extra: dict | None = None) -> tuple:
    """(cleaned Expert in the note style, {difficulty: finished notes}) of one transcribed part.

    ``notes``, ``sustained`` and ``extra`` are what ``pitched.split_events`` returns (the same list twice
    for drums). Notes, reducer and HOPOs are the note style's; where the sustain style differs, only the
    lengths are then replaced (``hold_as``). ``extra`` (hybrid bass) changes frets, never ticks."""
    ns, res = style_for("notes", style), chart.resolution
    frets, midi = None, {}
    if extra:
        midi = {n.tick: m for n, m in zip(notes, extra["midi"])}
        frets = grammar.clean(extra["frets"], instrument, "expert", ns, res)
    notes = grammar.clean(notes, instrument, "expert", ns, res)
    if not notes:
        return [], {}
    out = {}
    if "expert" in difficulties:
        out["expert"] = notes if frets is None else frets
    lower = [d for d in DIFFICULTIES[:3] if d in difficulties]
    if lower:
        made = reduce.reduce_all(notes, instrument, chart, ns, tuple(lower), frets_from=frets)
        out.update({d: n for d, n in made.items() if n})
    # HOPO flags come last: the reducer reads the Expert flags
    out = {d: hopo.apply(grammar.clean(n, instrument, d, ns, res), chart, instrument, d, ns)
           for d, n in out.items()}
    if instrument != "drums" and style_for("sustain", style) != ns:
        held = grammar.clean(sustained, instrument, "expert", style, res)
        out = {d: hold_as(n, sustained, held, instrument, d, style, res) for d, n in out.items()}
    if frets is not None:
        out = {d: hybridbass.place_opens(n, midi, d, res) for d, n in out.items()}
    return notes, out


def generate(audio=None, stems: dict | None = None, instruments=INSTRUMENTS, style: str = "harmonix",
             difficulties=DIFFICULTIES, split_guitar: bool = False, timeline: Chart | None = None,
             delay: float = 0.0, sections: bool = False, progress=None,
             cancel: threading.Event | None = None, separation_model=None) -> Chart:
    """Chart a song.

    audio: path / list of paths / (2, n) array of the whole song. stems: {"drums", "bass",
    "guitar" or "other": path(s) or array}; instruments without a stem are separated from ``audio``
    (or from the sum of the stems). "other" is taken as the guitar only when there is no "guitar"; any
    further stems ("vocals", "piano") are not charted. progress(fraction, message). The result's ``rhythm`` attribute
    holds {difficulty: notes} of a rhythm guitar when ``split_guitar`` is set and the lead guitar is charted: a
    weave of lead and bass (rhythm.py; the bass is transcribed for it even when it is not asked for).
    """
    if style not in STYLES:
        raise ValueError(f"style must be one of {STYLES}")
    bad = [i for i in instruments if i not in INSTRUMENTS]
    if bad:
        raise ValueError(f"unknown instrument {bad[0]!r}")
    if audio is None and not stems:
        raise ValueError("need audio or stems")
    event = cancel or _cancel.current()

    def step(fraction, message):
        if event is not None and event.is_set():
            raise _cancel.Cancelled()
        if progress:
            progress(fraction, message)

    with _cancel.bind(event):
        step(0.0, "Reading audio")
        given = {k: _load(v) for k, v in (stems or {}).items()}
        if "other" in given and "guitar" not in given:
            given["guitar"] = given.pop("other")
        mix = _load(audio) if audio is not None else None
        asked = tuple(instruments)
        weave = split_guitar and "guitar" in asked
        if weave and "bass" not in asked:
            instruments = (*asked, "bass")
        missing = [i for i in instruments if i not in given]
        if missing:
            from .separate import separate
            if mix is None:
                length = max(a.shape[1] for a in given.values())
                mix = sum(np.pad(a, ((0, 0), (0, length - a.shape[1]))) for a in given.values())
            step(0.02, "Separating instruments")
            out = separate(mix, separation_model, cancel=event,
                           progress=lambda f: step(0.02 + 0.7 * f, "Separating instruments"))
            for inst in missing:
                # a six-stem model has a guitar stem; with four, the guitar is in "other"
                given[inst] = out["other" if inst == "guitar" and "guitar" not in out else inst]
        if mix is None:
            length = max(a.shape[1] for a in given.values())
            mix = sum(np.pad(a, ((0, 0), (0, length - a.shape[1]))) for a in given.values())

        step(0.74, "Finding the beat")
        duration = mix.shape[1] / F.SR
        if timeline is not None:
            grid = _beats.from_chart(timeline, duration, delay)
            chart = Chart(timeline.resolution, list(timeline.tempos), list(timeline.timesigs),
                          list(timeline.sections), offset=timeline.offset)
        else:
            grid = _beats.analyse(mix)
            tempos, _first = grid.tempo_map()
            chart = Chart(CHART_RESOLUTION, tempos, [(0, grid.beats_per_bar, 4)])
        chart.rhythm = {}

        expert = {}
        for i, inst in enumerate(instruments):
            step(0.78 + 0.16 * i / max(len(instruments), 1), f"Charting {inst}")
            if inst == "drums":
                hits = drums.transcribe(given[inst], grid, style)
                expert[inst] = (hits, hits, None)
            else:
                shaping = {"shape_beta": density.SEPARATED_BETA[inst]} if inst in missing else None
                if style_for("notes", style) == style:
                    hits = pitched.transcribe(inst, given[inst], grid, style, params=shaping)
                    expert[inst] = (hits, hits, None)
                else:
                    expert[inst] = pitched.transcribe_split(inst, given[inst], grid, style, params=shaping)

        step(0.95, "Making easier difficulties")
        notes_style = style_for("notes", style)

        def all_levels(inst, split, levels=difficulties):
            notes, sustained = (_retime(p, chart.resolution) for p in split[:2])
            extra = split[2] and {**split[2], "frets": _retime(split[2]["frets"], chart.resolution)}
            return build_levels(inst, notes, sustained, chart, style, levels, extra)

        sources = {}                  # the finished Expert lead and bass the rhythm guitar is woven from
        for inst, split in expert.items():
            wanted = difficulties
            if weave and inst in ("guitar", "bass"):
                wanted = tuple(d for d in DIFFICULTIES if d in difficulties or d == "expert") \
                    if inst in asked else ("expert",)
            notes, levels = all_levels(inst, split, wanted)
            if not notes:
                continue
            sources[inst] = levels.get("expert", [])
            if inst not in asked:
                continue
            levels = {d: n for d, n in levels.items() if d in difficulties}
            for diff, n in levels.items():
                chart.parts[(inst, diff)] = n
            sp = add_star_power(notes, chart.resolution, notes_style, inst, chart)
            sp = grammar.clean_star_power(sp, notes)
            if sp:
                chart.star_power[inst] = sp
        if weave and sources.get("guitar"):
            chart.rhythm = rhythm.build(sources["guitar"], sources.get("bass", []), chart, difficulties, style)

        if sections and timeline is None:
            bar = 4 * chart.resolution
            last = max((n.tick for p in chart.parts.values() for n in p), default=0)
            chart.sections = [(t, f"Part {i + 1}") for i, t in enumerate(range(0, last + 1, 8 * bar))]
        step(1.0, "Done")
        return chart


def chart_text(chart: Chart, meta: dict | None = None) -> str:
    """notes.chart text, including a second guitar as [<Difficulty>DoubleRhythm] sections."""
    text = chartio.chart_text(chart, meta)
    rhythm = getattr(chart, "rhythm", None)
    if rhythm:
        for diff in reversed(DIFFICULTIES):
            if rhythm.get(diff):
                part = Chart(chart.resolution, parts={("guitar", diff): rhythm[diff]})
                block = chartio.chart_text(part)
                name = f"[{diff.title()}Single]"
                text += f"[{diff.title()}DoubleRhythm]" + block[block.index(name) + len(name):]
    return text


def write(path, chart: Chart, meta: dict | None = None) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(chart_text(chart, meta).encode("utf-8"))
    os.replace(tmp, path)
