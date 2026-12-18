"""Gear-2 idle predicate (plan 15.4). Pure logic over snapshots, so it is exactly testable.

All of these must hold, continuously for `gear2.idle_hold_sec`, before a Gear-2 job may start:
  1. no Core lease except memory-fabric's own;
  2. no module with active_requests > 0 (other than memory-fabric);
  3. free VRAM >= model estimate + margin;
  4. the user has been idle >= sleep.idle_minutes, or local time is inside sleep.night_window.
"""
from __future__ import annotations

from dataclasses import dataclass, field

OWN_MODULE = "memory-fabric"


@dataclass
class Snapshot:
    leases: list[dict]
    services: list[dict]
    free_vram_mb: float | None
    user_idle_sec: float | None
    in_night: bool


@dataclass
class Verdict:
    idle: bool
    reasons: list[str] = field(default_factory=list)


def evaluate(snap: Snapshot, *, need_vram_mb: float, margin_mb: float, idle_minutes: float,
             own: str = OWN_MODULE) -> Verdict:
    why: list[str] = []
    others = [l for l in snap.leases if l.get("module") != own]
    if others:
        why.append("other_leases:" + ",".join(sorted({str(l.get("module")) for l in others})))
    busy = [s for s in snap.services if s.get("module", s.get("id")) != own and (s.get("active_requests") or 0) > 0]
    if busy:
        why.append("active_requests:" + ",".join(str(s.get("module", s.get("id"))) for s in busy))
    own_gpu = any(l.get("module") == own and ((l.get("actual_vram_mb") or 0) > 0 or
                                              (l.get("execution_mode") not in (None, "", "cpu_ram") and (l.get("vram_est_mb") or 0) > 0))
                  for l in snap.leases)       # real Core reports actual_vram_mb=0 until its next accounting pass
    if own_gpu:
        pass                                   # our own model holds the VRAM; do not stop ourselves for using it
    elif snap.free_vram_mb is None:
        why.append("vram_unknown")
    elif snap.free_vram_mb < need_vram_mb + margin_mb:
        why.append(f"vram_free_{int(snap.free_vram_mb)}<{int(need_vram_mb + margin_mb)}")
    user_ok = snap.in_night or (snap.user_idle_sec is not None and snap.user_idle_sec >= idle_minutes * 60)
    if not user_ok:
        why.append("user_active")
    return Verdict(not why, why)


class IdleTracker:
    """Turns instantaneous verdicts into 'has been idle for N seconds' (resets on any violation)."""

    def __init__(self):
        self.since: float | None = None
        self.last = Verdict(False, ["not_evaluated"])

    def update(self, v: Verdict, now: float) -> float:
        self.last = v
        if v.idle:
            if self.since is None:
                self.since = now
        else:
            self.since = None
        return self.idle_for(now)

    def idle_for(self, now: float) -> float:
        return 0.0 if self.since is None else now - self.since
