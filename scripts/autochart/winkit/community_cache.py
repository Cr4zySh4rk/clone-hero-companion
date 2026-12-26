"""Features of the eligible community songs (CHC_AC_COMMUNITY=1 only).

Into work/cache/corpus_community, never the official corpus. A song with real drums, bass and guitar stems
is cached from them plus a separated variant; any other song is cached from its mix separated by the same
model the official corpus used (work/sep_model.txt). Labels hold onsets and beats only; fret examples for
ab_frets.bat are filed under their own names, without chord shapes. Songs already cached are skipped.
"""
from __future__ import annotations

import json
import os
import shutil
from collections import Counter

import common as K
import separate_gpu as SG

FILES = (".json", ".x.npy", ".s.npy", ".lab.npz", ".sepx.npy", ".seps.npy", ".seplv.npz",
         *(f".{kind}-{inst}.npz" for kind in ("cfret", "csepfret") for inst in ("bass", "guitar")))


def roles_of(separator, mix) -> dict:
    """role -> (2, n) audio, as the app would separate it."""
    import gen_data as G
    stems = SG.app_layout(separator(mix))
    return {role: sum(stems[n] for n in names) for role, names in G.sep_roles(stems).items()}


def cached(dest, key: str, separator_id: str) -> bool:
    try:
        meta = json.loads((dest / f"{key}.json").read_text())
    except (OSError, ValueError):
        return False
    complete = meta.get("separated_only") or (dest / f"{key}.seplv.npz").exists()
    return meta.get("separator") == separator_id and bool(complete)


def cache_one(song: dict, dest, separator, separator_id: str) -> bool:
    import community as CM
    import corpus as C
    from chcompanion.autochart.separate import decode_audio

    key = song["key"]
    for suffix in FILES:                            # half done, or made with another separator
        (dest / f"{key}{suffix}").unlink(missing_ok=True)
    info = {"separator": separator_id, "title": song["row"]["name"], "artist": song["row"]["artist"]}
    groups = CM.audio_groups(song["stems"])
    roles = roles_of(separator, decode_audio(groups["mix"]))
    if not CM.timing_stems(song["folder"]):
        return C.build(song, dest, audio=roles, community=True, extra={**info, "separated_only": True})
    true = {r: decode_audio(groups[r]) for r in ("drums", "bass", "guitar")}
    rest = [f for r in ("backing", "rhythmgtr", "vocals") for f in groups.get(r, [])]
    if rest:
        true["backing"] = decode_audio(rest)
    if not C.build(song, dest, audio=true, community=True, extra=info):
        return False
    C.build_sep(song, None, dest, stems=roles, community=True)
    return True


def main() -> None:
    device = os.environ.get("CHC_AC_DEVICE") or "cuda"
    K.environment(device)
    K.import_app()
    import community as CM
    if not CM.enabled():
        K.log("community charts are off (CHC_AC_COMMUNITY=0): nothing to cache")
        return
    dropped: Counter = Counter()
    songs = CM.eligible(dropped=dropped)
    K.log(f"community songs eligible: {len(songs)}; left out: {dict(dropped)}")
    if not songs:
        raise SystemExit("no eligible community song: run fetch_community.bat, then sync_check.py")
    limit = int(os.environ.get("WINKIT_LIMIT") or 0)
    if limit:
        songs = songs[:limit]
    name = SG.chosen_model()
    mid = SG.model_id(name)
    record = K.WORK / "sep_model.txt"
    if not record.exists() or record.read_text() != mid:
        raise SystemExit(f"the official corpus was separated with "
                         f"{record.read_text() if record.exists() else 'nothing yet'}, not {mid}: run separate.bat first")
    dest = CM.cache_dir()
    dest.mkdir(parents=True, exist_ok=True)
    todo = [s for s in songs if not cached(dest, s["key"], mid)]
    K.log(f"community songs to separate and cache: {len(todo)}")
    if not todo:
        return
    separator = SG.Separator(name, device, K.knob("SEP_BATCH", int), bool(K.knob("SEP_HALF", int)))
    bar = K.Progress("cache community songs", len(todo))
    failed = 0
    for song in todo:
        if shutil.disk_usage(K.ROOT).free < K.knob("KEEP_FREE_GB", float) * 1e9:
            raise SystemExit("disk floor reached")
        try:
            cache_one(song, dest, separator, mid)          # a chart too short to use is not a failure
            bar.tick()
        except Exception as e:  # noqa: BLE001 - one bad community file must not stop the job
            failed += 1
            K.log(f"FAIL {song['key']}: {type(e).__name__}: {str(e)[:300]}")
            bar.tick(False)
    K.log(f"community cache: {len(list(dest.glob('*.json')))} songs, {failed} failed")
    if failed > max(5, len(todo) * 0.2):
        raise SystemExit(f"{failed} of {len(todo)} songs failed")


if __name__ == "__main__":
    main()
