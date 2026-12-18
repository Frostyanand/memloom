"""In-memory rolling latency histograms (plan 23.1)."""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class Metrics:
    def __init__(self, window_sec: int = 3600):
        self.window = window_sec
        self._lat: dict[str, deque] = defaultdict(deque)
        self._count: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def record(self, name: str, ms: float) -> None:
        now = time.time()
        with self._lock:
            d = self._lat[name]
            d.append((now, ms))
            self._count[name] += 1
            while d and now - d[0][0] > self.window:
                d.popleft()

    def incr(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._count[name] += n

    def summary(self) -> dict:
        out = {}
        with self._lock:
            for name, d in self._lat.items():
                xs = sorted(m for _, m in d)
                if not xs:
                    continue

                def pct(p):
                    return round(xs[min(len(xs) - 1, int(len(xs) * p))], 2)

                out[name] = {"n": len(xs), "p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99), "total": self._count[name]}
            counters = {k: v for k, v in self._count.items() if k not in self._lat}
        return {"latency_ms": out, "counters": counters}
