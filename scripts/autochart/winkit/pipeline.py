"""Run the jobs of commands.json: one (a .bat per job) or all of them (run_all.bat). Resumable.

    python pipeline.py [--jobs fetch,separate,...|all] [--device cuda|cpu] [--force] [--limit N] [--sep-limit N]

Each job's output goes to the window and to logs/<job>.log; progress to status.json. Data jobs skip what
they already did. Training steps are skipped once they succeeded with the same command, settings and data
(--force runs them again). --limit N is a small dry run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback

import common as K


def single_instance():
    K.WORK.mkdir(parents=True, exist_ok=True)
    handle = open(K.WORK / "pipeline.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("A job is already running (another window). Nothing was started.")
    return handle


def keep_awake() -> None:
    if os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)   # no sleep while we run


def expand(cmd: list, values: dict) -> list:
    out = []
    for token in cmd:
        m = re.fullmatch(r"\{(EXTRA_\w+)\}", token)
        if m:                                   # zero or more extra arguments
            out += values.get(m.group(1), "").split()
        else:
            out.append(re.sub(r"\{(\w+)\}", lambda m: values[m.group(1)], token))
    return out


def data_signature() -> list:
    """What training steps learn from: a changed corpus or separator makes them run again."""
    corpus = K.CACHE / "corpus"
    record = K.WORK / "sep_model.txt"
    return [len(list(corpus.glob("*.json"))), len(list(corpus.glob("*.seplv.npz"))),
            record.read_text() if record.exists() else ""]


def community_signature(env: dict) -> list:
    """Extra inputs of a step that learns from community charts (CHC_AC_COMMUNITY=1 in its environment)."""
    path = K.DATA / "community" / "manifest.json"
    return [hashlib.md5(path.read_bytes()).hexdigest() if path.is_file() else "",
            len(list((K.CACHE / "corpus_community").glob("*.json"))),
            *(env.get(f"CHC_AC_COMMUNITY_{k}", "") for k in ("WEIGHT", "MAX_VIOL", "FRETS", "FRET_WEIGHT"))]


def extra_signature() -> list:
    """Extra inputs of a step that learns from the extra official charts (CHC_AC_OFFICIAL_EXTRA=1)."""
    path = K.DATA / "official_extra" / "manifest.json"
    return [hashlib.md5(path.read_bytes()).hexdigest() if path.is_file() else "",
            len(list((K.CACHE / "corpus_extra").glob("*.json")))]


def step_env(step: dict, values: dict) -> dict:
    env = dict(os.environ)
    env.update({k: expand([v], values)[0] for k, v in step.get("env", {}).items()})
    return env


def step_signature(step: dict, cfg: dict, values: dict, after: list) -> str:
    used = {k: values[k] for k in cfg["vars"] if f"{{{k}}}" in " ".join(step["cmd"])}
    parts = [step["cmd"], used, data_signature(), after]
    env = step_env(step, values)
    if env.get("CHC_AC_COMMUNITY") == "1":     # (left out otherwise, so official steps keep their hashes)
        parts.append(community_signature(env))
    if env.get("CHC_AC_OFFICIAL_EXTRA") == "1":
        parts.append(extra_signature())
    for path in expand(step.get("inputs", []), values):    # files whose content the step depends on
        parts.append(open(path, encoding="utf-8").read() if os.path.isfile(path) else "")
    return json.dumps(parts)


def run_command(job: str, step: dict, cmd: list, values: dict) -> bool:
    path = K.LOGS / f"{job}.log"
    K.log(f"[{job}] {step['name']}: {subprocess.list2cmdline(cmd)}")
    env = step_env(step, values)
    steps = int(cmd[cmd.index("--steps") + 1]) if "--steps" in cmd else 0
    tail: list = []
    with open(path, "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {step['name']}: {subprocess.list2cmdline(cmd)}\n")
        proc = subprocess.Popen(cmd, cwd=K.APP, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace")
        try:
            for line in proc.stdout:
                line = line.rstrip()
                log.write(line + "\n")
                log.flush()
                tail = (tail + [line])[-15:]
                try:
                    print(line, flush=True)
                except (OSError, UnicodeError):
                    pass
                m = re.match(r"step (\d+) .* (\d+)s$", line)
                if m and steps:
                    done, spent = int(m.group(1)), int(m.group(2))
                    K.status(eta_minutes=round(spent / done * (steps - done) / 60, 1),
                             counts={"train_step": done, "of": steps}, last_line=line[:300])
            code = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
    if code:
        K.log(f"[{job}] {step['name']} FAILED (exit code {code}); see logs/{job}.log. Last lines:")
        for line in tail:
            K.log("    " + line)
    return code == 0


def run_job(job: str, cfg: dict, values: dict, force: bool) -> list:
    """Returns the names of the steps that failed (optional ones excluded)."""
    state_path = K.WORK / "steps.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    hashes, failed = {}, []
    steps = [s for s in cfg["jobs"][job] if s.get("enabled", True)]
    for i, step in enumerate(steps, 1):
        name = step["name"]
        cmd = expand(step["cmd"], values)
        sig = step_signature(step, cfg, values, [hashes.get(d) for d in step.get("after", [])])
        hashes[name] = hashlib.md5(sig.encode()).hexdigest()
        if not step.get("always") and not force and state.get(name) == hashes[name]:
            K.log(f"[{job}] {name}: already done")
            continue
        K.status(stage=job, step=name, step_number=f"{i}/{len(steps)}")
        try:
            ok = run_command(job, step, cmd, values)
        except OSError as e:
            K.log(f"[{job}] {name}: {e}")
            ok = False
        if ok:
            state[name] = hashes[name]
            K.write_json(state_path, state)
            K.log(f"[{job}] {name}: done")
        else:
            if not step.get("optional"):
                failed.append(name)
            if step.get("required"):
                break
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", default="all")
    ap.add_argument("--device", default=os.environ.get("CHC_AC_DEVICE") or "cuda", choices=("cuda", "cpu"))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sep-limit", type=int, default=0)
    args, extra = ap.parse_known_args()
    cfg = json.loads((K.HERE / "commands.json").read_text(encoding="utf-8"))
    jobs = cfg["run_all"] if args.jobs == "all" else args.jobs.split(",")
    if set(jobs) - set(cfg["jobs"]):
        ap.error(f"jobs are {list(cfg['jobs'])}")
    lock = single_instance()  # noqa: F841 - held until exit
    keep_awake()
    K.environment(args.device)
    os.environ["WINKIT_LIMIT"] = str(args.limit or "")
    os.environ["WINKIT_SEP_LIMIT"] = str(args.sep_limit or "")
    values = {k: os.environ.get(k) or str(v) for k, v in cfg["vars"].items()}
    values.update(py=sys.executable, app=str(K.APP), kit=str(K.ROOT), winkit=str(K.HERE), data=str(K.DATA),
                  work=str(K.WORK), models=str(K.NEW), device=args.device, args=" ".join(extra),
                  EXTRA_args=" ".join(extra))
    os.environ.update({k: values[k] for k in cfg["vars"] if values[k]})
    K.log(f"=== start: {','.join(jobs)} on {args.device}")
    failed, current = [], ""
    try:
        for current in jobs:
            bad = run_job(current, cfg, values, args.force)
            failed += bad
            if bad and current in cfg["required_jobs"]:
                K.log(f"stopping: {current} is needed by what follows")
                break
        if args.jobs == "all" and "pack" not in [current]:
            run_job("pack", cfg, values, False)
    except KeyboardInterrupt:
        K.log("interrupted; the same .bat continues where this stopped")
        return 130
    except Exception as e:  # noqa: BLE001 - report
        K.log(f"FAIL in {current}: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        K.status(stage="failed", failed_in=current, error=str(e)[:500])
        return 1
    K.status(stage="finished with failures" if failed else "finished", failed_steps=failed, jobs=jobs)
    K.log(f"FAIL: steps {failed}" if failed else f"SUCCESS: {','.join(jobs)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
