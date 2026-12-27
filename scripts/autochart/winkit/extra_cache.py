"""Features of the extra official charts (CHC_AC_OFFICIAL_EXTRA=1 only), into work/cache/corpus_extra.

Full labels, as for official charts. A song with real drums, guitar and bass (or rhythm) stems is cached from
them plus a separated variant of its mix; any other song is cached from its separated mix. The separator is
the one the official corpus used (work/sep_model.txt). Songs already cached are skipped.
"""
from __future__ import annotations

import os
import shutil

import common as K
import community_cache as CC
import separate_gpu as SG

FILES = (".json", ".x.npy", ".s.npy", ".lab.npz", ".sepx.npy", ".seps.npy", ".seplv.npz",
         *(f".{kind}-{inst}.npz" for kind in ("fret", "sepfret") for inst in ("bass", "guitar")))


def cache_one(song: dict, dest, separator, separator_id: str) -> None:
    import community as CM
    import corpus as C
    from chcompanion.autochart.separate import decode_audio

    key = song["key"]
    for suffix in FILES:                            # half done, or made with another separator
        (dest / f"{key}{suffix}").unlink(missing_ok=True)
    info = {"separator": separator_id}
    groups = CM.audio_groups(song["stems"])
    roles = CC.roles_of(separator, decode_audio(groups["mix"]))
    if {"drums", "bass", "guitar"} <= set(groups):
        if C.build(song, dest, extra=info):
            C.build_sep(song, None, dest, stems=roles)
    else:
        C.build(song, dest, audio=roles, extra={**info, "separated_only": True})


def main() -> None:
    device = os.environ.get("CHC_AC_DEVICE") or "cuda"
    K.environment(device)
    K.import_app()
    import official_extra as OX
    if not OX.enabled():
        K.log("extra official charts are off (CHC_AC_OFFICIAL_EXTRA=0): nothing to cache")
        return
    songs = OX.songs()
    limit = int(os.environ.get("WINKIT_LIMIT") or 0)
    if limit:
        songs = songs[:limit]
    name = SG.chosen_model()
    mid = SG.model_id(name)
    record = K.WORK / "sep_model.txt"
    if not record.exists() or record.read_text() != mid:
        raise SystemExit(f"the official corpus was separated with "
                         f"{record.read_text() if record.exists() else 'nothing yet'}, not {mid}")
    dest = OX.cache_dir()
    dest.mkdir(parents=True, exist_ok=True)
    bad = K.WORK / "unusable_extra"
    bad.mkdir(parents=True, exist_ok=True)
    todo = [s for s in songs if not CC.cached(dest, s["key"], mid) and not (bad / s["key"]).exists()]
    K.log(f"extra official charts: {len(songs)}; to separate and cache: {len(todo)}")
    if not todo:
        return
    separator = SG.Separator(name, device, K.knob("SEP_BATCH", int), bool(K.knob("SEP_HALF", int)))
    bar = K.Progress("cache extra official songs", len(todo))
    failed = 0
    for song in todo:
        if shutil.disk_usage(K.ROOT).free < K.knob("KEEP_FREE_GB", float) * 1e9:
            raise SystemExit("disk floor reached")
        try:
            cache_one(song, dest, separator, mid)
            if not (dest / f"{song['key']}.json").exists():      # no usable notes, or too short
                (bad / song["key"]).write_text("no notes or too short")
            bar.tick()
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the job
            failed += 1
            K.log(f"FAIL {song['key']}: {type(e).__name__}: {str(e)[:300]}")
            bar.tick(False)
    K.log(f"extra cache: {len(list(dest.glob('*.json')))} songs, {failed} failed")
    if failed > max(5, len(todo) * 0.2):
        raise SystemExit(f"{failed} of {len(todo)} songs failed")


if __name__ == "__main__":
    main()
