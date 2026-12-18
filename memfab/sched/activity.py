"""Host activity signals for the scheduler (plan 15.4): user idle time and the night window."""
from __future__ import annotations

import os
import re
from datetime import datetime


def user_idle_seconds() -> float | None:
    """Seconds since the last keyboard/mouse input (Windows GetLastInputInfo); None when unknown."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return max(0.0, ((tick - info.dwTime) & 0xFFFFFFFF) / 1000.0)
    except Exception:  # noqa: BLE001
        return None


_WIN = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")


def in_night_window(local_now: datetime, spec: str) -> bool:
    """`spec` like "01:30-06:00" (may wrap midnight, e.g. "23:00-05:00")."""
    m = _WIN.match((spec or "").strip())
    if not m:
        return False
    a = int(m.group(1)) * 60 + int(m.group(2))
    b = int(m.group(3)) * 60 + int(m.group(4))
    t = local_now.hour * 60 + local_now.minute
    return a <= t < b if a <= b else (t >= a or t < b)
