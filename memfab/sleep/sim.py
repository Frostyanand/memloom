"""Time-travel for tests and what-if runs (plan 4.7): advance a simulated clock night by night and run the sleep pipeline.

Offline only: it opens the workspace itself, shifts this process's clock and runs the nightly jobs (model jobs answer NOOP
unless an `llm` is given). The tier / retention changes it makes persist, so run it on a copy of a real workspace.
"""
from __future__ import annotations

from datetime import timedelta

from memfab import timeutil

NULL_ANSWER = {"ops": [{"op": "NOOP"}]}


def null_llm(work: dict) -> dict:
    return {"results": []} if work.get("kind") == "sleep_fidelity" else NULL_ANSWER


def advance(svc, days: int, *, llm=None, jobs=None, step_days: int = 1) -> list[dict]:
    """Move the clock forward `days` (in `step_days` nights), running a sleep night after each. Returns per-night results."""
    base = timeutil.now()
    prev = timeutil._clock                         # restore whatever clock the caller had (a test lab, or real time)
    out = []
    try:
        for n in range(step_days, days + 1, step_days):
            t = base + timedelta(days=n)
            timeutil.set_clock(lambda t=t: t)
            res = svc.sleep.run_inline(llm or null_llm, jobs=jobs, backup=False)
            res["day"] = n
            out.append(res)
    finally:
        timeutil.set_clock(prev)
    return out
