"""The owner's style guard for anything community charts changed (fret networks, rhythm weave).

Slight drift is fine. Only overcharting is turned down:
* any grammar violation (overlap, crowding, ...) -> "reject";
* NPS, chord share, fret change rate or big-jump share UP by more than 20 % against the official-only
  value -> "reject";
* anything else more than 10 % off (those four up by 10-20 % or down, or any other measure moving) is
  kept, but listed: "accepted with drift";
* everything within 10 % -> "pass".
Where the change also has to be more accurate and is not: "no accuracy gain".
"""
from __future__ import annotations

PASS, DRIFT, REJECT, NO_GAIN = "pass", "accepted with drift", "reject", "no accuracy gain"
ACCEPTED = (PASS, DRIFT)
OVERCHARTING = ("NPS", "chord share", "fret change rate", "big-jump share")
BAND, LIMIT = 0.10, 0.20
TINY = 0.005            # an absolute change this small is never drift (shares near zero swing wildly)


def drift(label: str, base: float, value: float) -> str:
    """"ok", "drift" or "over" for one measure."""
    change = value - base
    if abs(change) <= max(BAND * abs(base), TINY) + 1e-9:
        return "ok"
    if label in OVERCHARTING and change > max(LIMIT * abs(base), TINY) + 1e-9:
        return "over"
    return "drift"


def judge(measures: dict, violations: int = 0, gain_ok: bool = True) -> dict:
    """``measures``: label -> (official-only value, new value). -> {"status", "drifted", "over", "checks"}."""
    checks = {label: {"official": a, "community": b, "drift": drift(label, a, b)}
              for label, (a, b) in measures.items()}
    over = [k for k, c in checks.items() if c["drift"] == "over"]
    moved = [k for k, c in checks.items() if c["drift"] == "drift"]
    if violations:
        over.append(f"{violations} grammar violations")
    status = REJECT if over else NO_GAIN if not gain_ok else DRIFT if moved else PASS
    return {"status": status, "over": over, "drifted": moved, "checks": checks}


def describe(label: str, check: dict) -> str:
    a, b = check["official"], check["community"]
    change = f"{(b - a) / abs(a):+.1%}" if a else f"{b - a:+.3f}"
    return f"{label} {a:.3f} -> {b:.3f} ({change})"
