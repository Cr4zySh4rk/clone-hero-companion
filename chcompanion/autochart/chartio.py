"""Read and write Clone Hero charts (notes.mid in Rock Band layout, Moonscraper notes.chart).

Data model
----------
``Chart.parts[(instrument, difficulty)]`` is a tick-sorted list of :class:`Note`, one per tick.

* guitar/bass lanes: 0-4 = green..orange, ``OPEN`` (7) = open note.
  Flags: ``"hopo"`` / ``"strum"`` (forced to that state), ``"tap"``.
* drums lanes: 0 = kick, 1 = red, 2 = yellow, 3 = blue, 4 = green (4-lane pro layout).
  Flags: ``"cym2"``/``"cym3"``/``"cym4"`` (that lane is a cymbal), ``"double"`` (2x kick),
  ``"accent<lane>"``/``"ghost<lane>"`` (.chart only, round-tripped).

Five-lane (Guitar Hero) drum charts are converted on reading, the way Clone Hero shows them on a
pro kit: yellow cymbal, blue tom, orange -> green cymbal, green -> green tom (orange + green
together: blue cymbal + green tom). Merging back into such a file converts the other way.

``length`` is the sustain in ticks (0 = no sustain; drums are always 0). Forced states are
absolute; the .chart "flip" flag (N 5) is translated using the natural HOPO rule.
"""
from __future__ import annotations

import configparser
import re
import struct
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from ..midi import TempoMap, assemble, build_track, encode_varlen, split_chunks

INSTRUMENTS = ("guitar", "bass", "drums")
DIFFICULTIES = ("easy", "medium", "hard", "expert")
OPEN = 7
KICK = 0
CHART_RESOLUTION = 192

MID_BASE = {"easy": 60, "medium": 72, "hard": 84, "expert": 96}
MID_TRACKS = {"guitar": ("PART GUITAR", "T1 GEMS"), "bass": ("PART BASS",), "drums": ("PART DRUMS", "PART DRUM")}
CHART_SUFFIX = {"guitar": "Single", "bass": "DoubleBass", "drums": "Drums"}
SP_NOTE, SOLO_NOTE, TAP_NOTE = 116, 103, 104
TOM_MARKERS = {110: 2, 111: 3, 112: 4}
SYSEX_OPEN, SYSEX_TAP = 1, 4


@dataclass(frozen=True)
class Note:
    tick: int
    length: int = 0
    lanes: tuple = ()
    flags: frozenset = frozenset()

    def __post_init__(self):
        object.__setattr__(self, "lanes", tuple(sorted(set(self.lanes))))
        object.__setattr__(self, "flags", frozenset(self.flags))


@dataclass
class Chart:
    resolution: int = CHART_RESOLUTION
    tempos: list = field(default_factory=list)      # [(tick, bpm)]
    timesigs: list = field(default_factory=list)    # [(tick, numerator, denominator)]
    sections: list = field(default_factory=list)    # [(tick, name)]
    parts: dict = field(default_factory=dict)       # (instrument, difficulty) -> [Note]
    star_power: dict = field(default_factory=dict)  # instrument -> [(tick, length)]
    offset: float = 0.0                             # .chart [Song] Offset, seconds

    def tempo_map(self) -> TempoMap:
        return TempoMap(self.resolution, [(t, int(round(60e6 / b))) for t, b in self.tempos if b > 0])

    def seconds(self, tick: int) -> float:
        return self.tempo_map().seconds(tick)

    def ticks(self, seconds: float) -> int:
        return self.tempo_map().ticks(seconds)

    def difficulties(self, instrument: str) -> list:
        return [d for d in DIFFICULTIES if self.parts.get((instrument, d))]

    def rescaled(self, resolution: int) -> "Chart":
        if resolution == self.resolution:
            return self

        def s(t):
            return (t * resolution * 2 + self.resolution) // (self.resolution * 2)

        parts = {}
        for key, notes in self.parts.items():
            by_tick = {}
            for n in notes:
                m = Note(s(n.tick), s(n.tick + n.length) - s(n.tick) if n.length else 0, n.lanes, n.flags)
                o = by_tick.get(m.tick)
                if o:  # two notes collapsed onto one tick
                    m = Note(m.tick, max(m.length, o.length), m.lanes + o.lanes, m.flags | o.flags)
                by_tick[m.tick] = m
            parts[key] = [by_tick[t] for t in sorted(by_tick)]
        return Chart(resolution,
                     [(s(t), b) for t, b in self.tempos],
                     [(s(t), n, d) for t, n, d in self.timesigs],
                     [(s(t), n) for t, n in self.sections],
                     parts,
                     {k: [(s(t), s(t + l) - s(t)) for t, l in v] for k, v in self.star_power.items()},
                     self.offset)


def natural_hopos(notes: list, threshold: int) -> list:
    """Whether each 5-fret note is a HOPO when nothing forces it."""
    out, prev = [], None
    for n in notes:
        out.append(bool(prev and len(n.lanes) == 1 and n.tick - prev.tick <= threshold
                        and n.lanes[0] not in prev.lanes))
        prev = n
    return out


def read_song_ini(folder) -> dict:
    p = Path(folder) / "song.ini"
    if not p.is_file():
        return {}
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        cp.read_string(p.read_text(encoding="utf-8-sig", errors="replace"))
    except configparser.Error:
        return {}
    for name in cp.sections():
        if name.lower() == "song":
            return dict(cp[name])
    return {}


def _ini_int(ini: dict, key: str) -> int | None:
    try:
        v = int(float(ini.get(key, "")))
    except (ValueError, OverflowError):
        return None
    return v if v > 0 else None


def read_chart(path) -> Chart:
    """Read a song folder, a notes.mid or a notes.chart (song.ini next to it is honoured)."""
    path = Path(path)
    if path.is_dir():
        for name in ("notes.mid", "notes.chart"):
            if (path / name).is_file():
                path = path / name
                break
        else:
            raise FileNotFoundError(f"no notes.mid or notes.chart in {path}")
    ini = read_song_ini(path.parent)
    data = path.read_bytes()
    chart = read_mid(data, ini) if data[:4] == b"MThd" else read_dot_chart(decode_text(data)[0], ini)
    return sanitize_timesigs(chart)


def sanitize_timesigs(chart: "Chart") -> "Chart":
    """Drop corrupt time signatures (seen in a few official rips: numerator 0 or 120, denominators like 2**93),
    which otherwise break bar arithmetic; keep a 4/4 at tick 0 if nothing valid is left there."""
    ok = [(t, n, d) for t, n, d in chart.timesigs
          if t >= 0 and 1 <= n <= 64 and d in (1, 2, 4, 8, 16, 32, 64)]
    if not ok or ok[0][0] != 0:
        ok.insert(0, (0, 4, 4))
    chart.timesigs = ok
    return chart


# ---------------------------------------------------------------- MIDI reading

def track_events(chunk: bytes) -> list:
    """Raw events of an MTrk chunk: [(tick, bytes-without-delta)] (running status expanded,
    end-of-track dropped)."""
    out, p, tick, status, end = [], 8, 0, 0, len(chunk)

    def varlen(p):
        v = 0
        while True:
            b = chunk[p]
            p += 1
            v = (v << 7) | (b & 0x7F)
            if not b & 0x80:
                return v, p

    try:
        while p < end:
            delta, p = varlen(p)
            tick += delta
            if chunk[p] & 0x80:
                status = chunk[p]
                p += 1
            start = p
            if status == 0xFF:
                mtype = chunk[p]
                length, p = varlen(p + 1)
                p += length
                if mtype == 0x2F:
                    break
            elif status in (0xF0, 0xF7):
                length, p = varlen(p)
                p += length
            else:
                p += 1 if status & 0xF0 in (0xC0, 0xD0) else 2
            if p > end:
                break
            out.append((tick, bytes([status]) + chunk[start:p]))
    except IndexError:
        pass  # truncated track: keep what we have
    return out


def _meta(raw: bytes):
    """(type, payload) for a meta event, else (None, b'')."""
    if raw[0] != 0xFF:
        return None, b""
    p = 2
    while raw[p] & 0x80:
        p += 1
    return raw[1], raw[p + 1:]


def _event_name(chunk: bytes) -> str:
    for _tick, raw in track_events(chunk):
        mtype, payload = _meta(raw)
        if mtype == 0x03:
            return payload.decode("latin-1").strip().upper()
    return ""


def _note_pairs(events: list) -> list:
    """[(on, off, pitch)] from raw events."""
    out, held = [], {}
    for tick, raw in events:
        hi = raw[0] & 0xF0
        if hi not in (0x80, 0x90):
            continue
        pitch = raw[1]
        if pitch in held:
            out.append((held.pop(pitch), tick, pitch))
        if hi == 0x90 and raw[2] > 0:
            held[pitch] = tick
    out.extend((on, on, pitch) for pitch, on in held.items())
    out.sort()
    return out


def _ps_sysex(raw: bytes):
    """(difficulty byte, phrase id, value) of a Phase Shift sysex event, else None."""
    if raw[0] != 0xF0:
        return None
    i = raw.find(b"PS\x00")
    if i < 0 or len(raw) < i + 7 or raw[i + 3] != 0:
        return None
    return raw[i + 4], raw[i + 5], raw[i + 6]


def _sysex_spans(events: list) -> dict:
    """(difficulty index, phrase id) -> [(start, end)]."""
    spans, held = defaultdict(list), {}
    for tick, raw in events:
        ps = _ps_sysex(raw)
        if not ps:
            continue
        diff, pid, value = ps
        for d in (range(4) if diff == 0xFF else (diff,)):
            if value:
                held.setdefault((d, pid), tick)
            elif (d, pid) in held:
                spans[(d, pid)].append((held.pop((d, pid)), tick))
    return spans


def _within(tick: int, spans: list) -> bool:
    return any(a <= tick < max(b, a + 1) for a, b in spans)


def _disco_spans(events: list, diff_index: int) -> list:
    """Tick spans where 'disco flip' swaps red and yellow cymbal for a difficulty."""
    spans, start = [], None
    for tick, raw in events:
        mtype, payload = _meta(raw)
        if mtype is None:
            continue
        m = re.match(rb"\[?mix[ _](\d)[ _]drums\d([a-z]*)\]?", payload.strip())
        if not m or int(m[1]) != diff_index:
            continue
        if m[2] == b"d":
            start = tick if start is None else start
        elif start is not None:
            spans.append((start, tick))
            start = None
    if start is not None:
        spans.append((start, 1 << 60))
    return spans


def _flip_disco(lanes: set, flags: set) -> tuple:
    has_red, has_yellow = 1 in lanes, 2 in lanes
    lanes = lanes - {1, 2}
    flags = flags - {"cym2"}
    if has_red:
        lanes.add(2)
        flags.add("cym2")
    if has_yellow:
        lanes.add(1)
    return lanes, flags


def _five_lane(ini: dict, pitches) -> bool:
    """Guitar Hero drums: the ini says so, or a fifth pad note (base+5) is used."""
    flag = str(ini.get("five_lane_drums", "")).strip().lower()
    if flag in ("1", "true"):
        return True
    return flag not in ("0", "false") and any(base + 5 in pitches for base in MID_BASE.values())


def _from_five(values: set) -> tuple:
    """(lanes, flags) for five-lane values 0 = kick, 1 = red, 2 = yellow, 3 = blue, 4 = orange, 5 = green."""
    lanes = {v for v in values if 0 <= v <= 3}
    flags = {"cym2"} if 2 in values else set()
    if 5 in values:
        lanes.add(4)
    if 4 in values:
        lane = 3 if 5 in values else 4
        lanes.add(lane)
        flags.add(f"cym{lane}")
    return lanes, flags


def _to_five(lanes: set, flags: set) -> set:
    """Five-lane values for 4-lane pro lanes."""
    out = set()
    for lane in sorted(lanes):
        cym = f"cym{lane}" in flags
        value = {0: 0, 1: 1, 2: 2, 3: 4 if cym else 3, 4: 4 if cym else 5}[lane]
        if value in out:  # two pads that share a five-lane colour
            value = {2: 3, 3: 2, 4: 5, 5: 4}.get(value, value)
        out.add(value)
    return out


def read_mid(data: bytes, ini: dict | None = None) -> Chart:
    if data[:4] != b"MThd":
        raise ValueError("not a MIDI file")
    ini = ini or {}
    header, chunks = split_chunks(data)
    res = struct.unpack(">H", header[12:14])[0]
    if res & 0x8000:
        raise ValueError("SMPTE time division not supported")
    chart = Chart(resolution=res)
    tracks = {}
    for i, chunk in enumerate(chunks):
        if chunk[:4] != b"MTrk":
            continue
        events = track_events(chunk)
        name = ""
        for tick, raw in events:
            mtype, payload = _meta(raw)
            if mtype == 0x03 and not name:
                name = payload.decode("latin-1").strip().upper()
            elif mtype == 0x51 and len(payload) == 3:
                chart.tempos.append((tick, 60e6 / int.from_bytes(payload, "big")))
            elif mtype == 0x58 and len(payload) >= 2:
                chart.timesigs.append((tick, payload[0], 2 ** payload[1]))
            elif mtype in (0x01, 0x05) and name == "EVENTS":
                text = payload.decode("utf-8", "replace").strip()
                m = re.match(r"\[(?:section |prc_)(.*)\]$", text)
                if m:
                    chart.sections.append((tick, m[1]))
        if name and (i > 0 or len(chunks) == 1):
            tracks.setdefault(name, events)
    chart.tempos.sort()
    chart.timesigs.sort()
    cutoff = _ini_int(ini, "sustain_cutoff_threshold") or res // 3 + 1
    sp_note = _ini_int(ini, "multiplier_note") or _ini_int(ini, "star_power_note") or SP_NOTE
    pro_ini = str(ini.get("pro_drums", "")).strip().lower() in ("1", "true")
    for inst, names in MID_TRACKS.items():
        events = next((tracks[n] for n in names if n in tracks), None)
        if events is None:
            continue
        by_pitch = defaultdict(list)
        for on, off, pitch in _note_pairs(events):
            by_pitch[pitch].append((on, off))
        sp = [(a, b - a) for a, b in by_pitch.get(sp_note, [])]
        if sp:
            chart.star_power[inst] = sp
        sysex = _sysex_spans(events)
        enhanced = any(b"ENHANCED_OPENS" in _meta(r)[1] for _t, r in events)
        pro = pro_ini or any(p in by_pitch for p in TOM_MARKERS)
        for di, diff in enumerate(DIFFICULTIES):
            base = MID_BASE[diff]
            found = defaultdict(lambda: [set(), set(), 0])   # tick -> lanes, flags, length
            if inst == "drums" and _five_lane(ini, by_pitch):
                pads = defaultdict(set)
                for value in range(6):
                    for on, _off_tick in by_pitch.get(base + value, []):
                        pads[on].add(value)
                if diff == "expert":
                    for on, _off_tick in by_pitch.get(95, []):
                        pads[on].add(0)
                double = {on for on, _off_tick in by_pitch.get(95, [])} if diff == "expert" else set()
                for tick, values in pads.items():
                    lanes, flags = _from_five(values)
                    found[tick] = [lanes, flags | ({"double"} if tick in double else set()), 0]
            elif inst == "drums":
                disco = _disco_spans(events, di) if pro else []
                lanes_of = {base + i: i for i in range(5)}
                if diff == "expert":
                    lanes_of[95] = KICK
                for pitch, lane in lanes_of.items():
                    for on, _off_tick in by_pitch.get(pitch, []):
                        cell = found[on]
                        cell[0].add(lane)
                        if pitch == 95:
                            cell[1].add("double")
                        if pro and lane >= 2 and not _within(on, by_pitch.get(108 + lane, [])):
                            cell[1].add(f"cym{lane}")
                if disco:
                    for tick, cell in found.items():
                        if _within(tick, disco):
                            cell[0], cell[1] = _flip_disco(cell[0], cell[1])
            else:
                offsets = list(range(5))
                if enhanced:
                    offsets.append(-1)
                for offset in offsets:
                    for on, off in by_pitch.get(base + offset, []):
                        lane = OPEN if offset < 0 or (offset == 0 and
                                                      _within(on, sysex.get((di, SYSEX_OPEN), []))) else offset
                        cell = found[on]
                        cell[0].add(lane)
                        cell[2] = max(cell[2], off - on if off - on >= cutoff else 0)
                for tick, cell in found.items():
                    if _within(tick, by_pitch.get(base + 5, [])):
                        cell[1].add("hopo")
                    elif _within(tick, by_pitch.get(base + 6, [])):
                        cell[1].add("strum")
                    if _within(tick, by_pitch.get(TAP_NOTE, [])) or _within(tick, sysex.get((di, SYSEX_TAP), [])):
                        cell[1].add("tap")
            if found:
                chart.parts[(inst, diff)] = [Note(t, c[2], c[0], c[1]) for t, c in sorted(found.items())]
    return chart


# -------------------------------------------------------------- .chart reading

def decode_text(data: bytes) -> tuple:
    """(text, encoding) so a merge can write the file back the way it came."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16"), "utf-16"
    if data[:3] == b"\xef\xbb\xbf":
        return data.decode("utf-8-sig", "replace"), "utf-8-sig"
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    raise AssertionError("latin-1 decodes anything")


_SECTION_RE = re.compile(r"^[ \t]*\[([^\]\r\n]+)\][ \t]*\r?\n[ \t]*\{(.*?)^[ \t]*\}[ \t]*(?:\r?\n|\Z)",
                         re.M | re.S)


def _section_lines(body: str):
    for line in body.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            yield key.strip(), value.strip()


def read_dot_chart(text: str, ini: dict | None = None) -> Chart:
    ini = ini or {}
    text = text.lstrip("\ufeff")
    blocks = {m[1]: m[2] for m in _SECTION_RE.finditer(text)}
    if "Song" not in blocks:
        raise ValueError("not a .chart file")
    song = dict(_section_lines(blocks["Song"]))
    res = int(float(song.get("Resolution", CHART_RESOLUTION)))
    chart = Chart(resolution=res, offset=float(song.get("Offset", 0) or 0))
    for key, value in _section_lines(blocks.get("SyncTrack", "")):
        f = value.split()
        if f[:1] == ["B"]:
            chart.tempos.append((int(key), int(f[1]) / 1000))
        elif f[:1] == ["TS"]:
            chart.timesigs.append((int(key), int(f[1]), 2 ** int(f[2]) if len(f) > 2 else 4))
    for key, value in _section_lines(blocks.get("Events", "")):
        m = re.match(r'E\s+"(?:section |prc_)(.*)"$', value)
        if m:
            chart.sections.append((int(key), m[1]))
    threshold = _ini_int(ini, "hopo_frequency") or 65 * res // 192
    for inst, suffix in CHART_SUFFIX.items():
        for diff in DIFFICULTIES:   # easy..expert, so star power ends up from the highest
            body = blocks.get(diff.title() + suffix)
            if body is None:
                continue
            raw, sp = defaultdict(list), []
            for key, value in _section_lines(body):
                f = value.split()
                if len(f) >= 3 and f[0] == "N":
                    raw[int(key)].append((int(f[1]), int(f[2])))
                elif len(f) >= 3 and f[0] == "S" and f[1] == "2":
                    sp.append((int(key), int(f[2])))
            if sp:
                chart.star_power[inst] = sorted(sp)
            notes = _drum_notes(raw) if inst == "drums" else _fret_notes(raw, threshold)
            if notes:
                chart.parts[(inst, diff)] = notes
    return chart


def _drum_notes(raw: dict) -> list:
    five = any(v == 5 for vals in raw.values() for v, _l in vals)
    out = []
    for tick, vals in sorted(raw.items()):
        lanes, flags = set(), set()
        values = {v for v, _l in vals}
        if five:
            pads, extra = _from_five({v for v in values if 0 <= v <= 5})
            lanes |= pads
            flags |= extra
        for v in values:
            if v == 32:
                lanes.add(KICK)
                flags.add("double")
            elif 0 <= v <= 4 and not five:
                lanes.add(v)
        for v in values:
            if v in (66, 67, 68) and v - 64 in lanes:
                flags.add(f"cym{v - 64}")
            elif 34 <= v <= 38 and v - 33 in lanes:
                flags.add(f"accent{v - 33}")
            elif 40 <= v <= 44 and v - 39 in lanes:
                flags.add(f"ghost{v - 39}")
        if lanes:
            out.append(Note(tick, 0, lanes, flags))
    return out


def _fret_notes(raw: dict, threshold: int) -> list:
    out, flips = [], []
    for tick, vals in sorted(raw.items()):
        lanes, length, mods = set(), 0, set()
        for v, l in vals:
            if 0 <= v <= 4 or v == OPEN:
                lanes.add(v)
                length = max(length, l)
            else:
                mods.add(v)
        if not lanes:
            continue
        out.append(Note(tick, length, lanes, {"tap"} if 6 in mods else ()))
        flips.append(5 in mods)
    natural = natural_hopos(out, threshold)
    return [Note(n.tick, n.length, n.lanes, n.flags | {"strum" if nat else "hopo"}) if flip else n
            for n, nat, flip in zip(out, natural, flips)]


# -------------------------------------------------------------- .chart writing

def _chart_part_lines(instrument: str, notes: list, star_power: list, threshold: int,
                      five: bool = False) -> list:
    lines = [(t, 1, 2, f"S 2 {l}") for t, l in star_power]
    natural = natural_hopos(notes, threshold) if instrument != "drums" else [False] * len(notes)
    for n, nat in zip(notes, natural):
        values = []
        if instrument == "drums" and five:
            values = [(32 if v == 0 and "double" in n.flags else v, 0) for v in _to_five(set(n.lanes), n.flags)]
        elif instrument == "drums":
            for lane in n.lanes:
                values.append((32 if lane == KICK and "double" in n.flags else lane, 0))
                if f"cym{lane}" in n.flags and 2 <= lane <= 4:
                    values.append((64 + lane, 0))
                if f"accent{lane}" in n.flags:
                    values.append((33 + lane, 0))
                if f"ghost{lane}" in n.flags:
                    values.append((39 + lane, 0))
        else:
            values = [(lane, n.length) for lane in n.lanes]
            if ("hopo" in n.flags and not nat) or ("strum" in n.flags and nat):
                values.append((5, 0))
            if "tap" in n.flags:
                values.append((6, 0))
        lines.extend((n.tick, 2, v, f"N {v} {l}") for v, l in values)
    return [f"  {t} = {s}" for t, _o, _v, s in sorted(lines)]


def _block(name: str, lines: list, eol: str = "\r\n") -> str:
    return eol.join([f"[{name}]", "{", *lines, "}"]) + eol


def chart_text(chart: Chart, meta: dict | None = None, resolution: int = CHART_RESOLUTION,
               hopo_threshold: int | None = None) -> str:
    """A complete notes.chart. ``meta`` adds [Song] fields (Name, Artist, MusicStream, ...)."""
    c = chart.rescaled(resolution)
    threshold = hopo_threshold or 65 * resolution // 192
    song = {"Offset": f"{c.offset:g}", "Resolution": str(resolution)}
    for key, value in (meta or {}).items():
        if key not in song:
            text = str(value).replace('"', "'").replace("\n", " ").replace("\r", "")
            song[key] = text if isinstance(value, (int, float)) else f'"{text}"'
    out = _block("Song", [f"  {k} = {v}" for k, v in song.items()])
    sigs = {t: (n, d) for t, n, d in c.timesigs}
    sigs.setdefault(0, (4, 4))
    tempos = dict(c.tempos)
    tempos.setdefault(0, 120.0)
    sync = [(t, 0, f"TS {n}" if d == 4 else f"TS {n} {d.bit_length() - 1}") for t, (n, d) in sigs.items()]
    sync += [(t, 1, f"B {int(round(b * 1000))}") for t, b in tempos.items()]
    out += _block("SyncTrack", [f"  {t} = {s}" for t, _o, s in sorted(sync)])
    events = []
    for t, name in sorted(c.sections):
        clean = name.replace('"', "'")
        events.append(f'  {t} = E "section {clean}"')
    out += _block("Events", events)
    for inst in INSTRUMENTS:
        for diff in reversed(DIFFICULTIES):
            notes = c.parts.get((inst, diff))
            if notes:
                out += _block(diff.title() + CHART_SUFFIX[inst],
                              _chart_part_lines(inst, notes, c.star_power.get(inst, []), threshold))
    return out


def write_chart(path, chart: Chart, meta: dict | None = None, **kw) -> None:
    Path(path).write_bytes(chart_text(chart, meta, **kw).encode("utf-8"))


def merge_into_chart(data: bytes, chart: Chart, ini: dict | None = None) -> bytes:
    """Add or replace the sections for every part in ``chart``; everything else is kept as is.

    ``chart`` must be on the same timeline as the file (ticks are rescaled to its resolution).
    """
    text, encoding = decode_text(data)
    old = read_dot_chart(text, ini)
    new = chart.rescaled(old.resolution)
    threshold = _ini_int(ini or {}, "hopo_frequency") or 65 * old.resolution // 192
    eol = "\r\n" if "\r\n" in text else "\n"
    five = any(re.search(r"=\s*N\s+5\s", m[2]) for m in _SECTION_RE.finditer(text) if m[1].endswith("Drums"))
    for (inst, diff), notes in new.parts.items():
        if not notes:
            continue
        name = diff.title() + CHART_SUFFIX[inst]
        sp = old.star_power.get(inst) or new.star_power.get(inst, [])
        block = _block(name, _chart_part_lines(inst, notes, sp, threshold, five and inst == "drums"), eol)
        for m in _SECTION_RE.finditer(text):
            if m[1] == name:
                text = text[:m.start()] + block + text[m.end():]
                break
        else:
            if text and not text.endswith("\n"):
                text += eol
            text += block
    return text.encode(encoding)


# ---------------------------------------------------------------- MIDI merging

def _on(pitch: int) -> bytes:
    return bytes([0x90, pitch, 100])


def _off(pitch: int) -> bytes:
    return bytes([0x80, pitch, 0])


def _sysex(diff_index: int, phrase: int, value: int) -> bytes:
    body = b"PS\x00" + bytes([0, diff_index, phrase, value]) + b"\xf7"
    return b"\xf0" + encode_varlen(len(body)) + body


def _span(events: list, a: int, b: int, pitch: int) -> None:
    events.append((a, 3, _on(pitch)))
    events.append((max(b, a + 1), 0, _off(pitch)))


def _part_events(instrument: str, diff: str, notes: list, res: int, disco: list, five: bool = False) -> list:
    """(tick, order, raw) events for one difficulty (not counting drum tom markers)."""
    base, di, events = MID_BASE[diff], DIFFICULTIES.index(diff), []
    default_len = max(1, res // 4)
    for i, n in enumerate(notes):
        room = notes[i + 1].tick - n.tick if i + 1 < len(notes) else default_len
        short = max(1, min(default_len, room))
        if instrument == "drums":
            lanes, flags = set(n.lanes), set(n.flags)
            if _within(n.tick, disco):
                lanes, flags = _flip_disco(lanes, flags)
            for lane in sorted(_to_five(lanes, flags) if five else lanes):
                pitch = 95 if lane == KICK and diff == "expert" and "double" in flags else base + lane
                _span(events, n.tick, n.tick + short, pitch)
            continue
        end = n.tick + (n.length or short)
        for lane in n.lanes:
            _span(events, n.tick, end, base + (0 if lane == OPEN else lane))
        if OPEN in n.lanes:
            events.append((n.tick, 2, _sysex(di, SYSEX_OPEN, 1)))
            events.append((n.tick + 1, 1, _sysex(di, SYSEX_OPEN, 0)))
        if "hopo" in n.flags:
            _span(events, n.tick, n.tick + 1, base + 5)
        elif "strum" in n.flags:
            _span(events, n.tick, n.tick + 1, base + 6)
        if "tap" in n.flags:
            events.append((n.tick, 2, _sysex(di, SYSEX_TAP, 1)))
            events.append((n.tick + 1, 1, _sysex(di, SYSEX_TAP, 0)))
    return events


def _difficulty_pitches(instrument: str, diff: str, enhanced: bool) -> set:
    base = MID_BASE[diff]
    if instrument == "drums":
        pitches = set(range(base, base + 6))
        if diff == "expert":
            pitches.add(95)
    else:
        pitches = set(range(base, base + 7))
        if enhanced:
            pitches.add(base - 1)
    return pitches


def _merge_part(instrument: str, name: str, events: list, parts: dict, star_power: list, res: int,
                pro_ini: bool = False, ini: dict | None = None) -> bytes:
    """Rebuild one PART track: drop the replaced difficulties, keep every other event."""
    enhanced = any(b"ENHANCED_OPENS" in _meta(r)[1] for _t, r in events)
    drop, replaced = set(), set()
    for diff in parts:
        drop |= _difficulty_pitches(instrument, diff, enhanced)
        replaced.add(DIFFICULTIES.index(diff))
    kept_notes = [(a, b, p) for a, b, p in _note_pairs(events) if p not in drop]
    remaining = [(i, d) for i, d in enumerate(DIFFICULTIES) if d not in parts
                 and any(MID_BASE[d] <= p < MID_BASE[d] + 5 for _a, _b, p in kept_notes)]
    if instrument == "drums" and not remaining:  # no old notes left that depend on the markers
        drop |= set(TOM_MARKERS)
        kept_notes = [n for n in kept_notes if n[2] not in TOM_MARKERS]
    five = instrument == "drums" and _five_lane(ini or {}, {p for _a, _b, p in _note_pairs(events)})
    out = []
    for tick, raw in events:
        hi = raw[0] & 0xF0
        if hi in (0x80, 0x90) and raw[1] in drop:
            continue
        ps = _ps_sysex(raw)
        if ps and ps[0] in replaced:
            continue
        if _meta(raw)[0] == 0x03:
            continue  # build_track writes the name
        is_off = hi == 0x80 or (hi == 0x90 and raw[2] == 0)
        out.append((tick, 0 if is_off else 1, raw))
    disco = {d: _disco_spans(events, DIFFICULTIES.index(d)) for d in parts} if instrument == "drums" else {}
    for diff, notes in parts.items():
        out += _part_events(instrument, diff, notes, res, disco.get(diff, []), five)
    if instrument == "drums" and not five:
        # Tom markers are shared by all difficulties: never add one over a surviving cymbal.
        locked = {(a, p - MID_BASE[d]) for _i, d in remaining for a, _b, p in kept_notes
                  if MID_BASE[d] <= p < MID_BASE[d] + 5}
        wanted = {}
        # An existing non-pro track (no markers, no cymbals) must not turn into a pro one.
        non_pro = (remaining and not pro_ini and not any(p in TOM_MARKERS for _a, _b, p in kept_notes)
                   and not any(f.startswith("cym") for ns in parts.values() for n in ns for f in n.flags))
        for diff in [] if non_pro else reversed(DIFFICULTIES):  # expert decides conflicts
            for n in parts.get(diff, []):
                for lane in n.lanes:
                    if lane >= 2:
                        wanted.setdefault((n.tick, lane), f"cym{lane}" not in n.flags)
        for (tick, lane), tom in wanted.items():
            marker = 108 + lane
            if tom and (tick, lane) not in locked and \
                    not _within(tick, [(a, b) for a, b, p in kept_notes if p == marker]):
                _span(out, tick, tick + 1, marker)
    if star_power and not any(p == SP_NOTE for _a, _b, p in kept_notes):
        for t, length in star_power:
            _span(out, t, t + length, SP_NOTE)
    return build_track(name, out)


def merge_into_mid(data: bytes, chart: Chart, ini: dict | None = None) -> bytes:
    """Add or replace difficulties from ``chart`` in an existing notes.mid.

    Tracks for instruments not in ``chart`` stay byte-identical; inside a rewritten PART track
    only the replaced difficulties change (other difficulties, animations, solos stay).
    ``chart`` must be on the file's timeline (ticks are rescaled to its resolution).
    """
    if data[:4] != b"MThd":
        raise ValueError("not a MIDI file")
    header, chunks = split_chunks(data)
    res = struct.unpack(">H", header[12:14])[0]
    new = chart.rescaled(res)
    pro_ini = str((ini or {}).get("pro_drums", "")).strip().lower() in ("1", "true")
    for inst in INSTRUMENTS:
        parts = {d: new.parts[(inst, d)] for d in DIFFICULTIES if new.parts.get((inst, d))}
        if not parts:
            continue
        names = [_event_name(c) if c[:4] == b"MTrk" else "" for c in chunks]
        index = next((names.index(n) for n in MID_TRACKS[inst] if n in names), None)
        events = track_events(chunks[index]) if index is not None else []
        name = MID_TRACKS[inst][0] if index is None else names[index]
        track = _merge_part(inst, name, events, parts, new.star_power.get(inst, []), res, pro_ini, ini or {})
        if index is None:
            chunks.append(track)
        else:
            chunks[index] = track
    return assemble(header, chunks)


def merge_into_file(path, chart: Chart) -> None:
    """Merge ``chart``'s parts into an existing notes.mid / notes.chart, in place."""
    path = Path(path)
    data = path.read_bytes()
    merge = merge_into_mid if data[:4] == b"MThd" else merge_into_chart
    out = merge(data, chart, read_song_ini(path.parent))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(out)
    tmp.replace(path)
