"""Thread-safe pub/sub for SSE (/v1/subscribe)."""
from __future__ import annotations

import asyncio
import threading


class EventBus:
    def __init__(self):
        self._subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue, object]] = []
        self._lock = threading.Lock()

    def subscribe(self, predicate=None):
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        entry = (loop, q, predicate)
        with self._lock:
            self._subs.append(entry)
        return q, entry

    def unsubscribe(self, entry) -> None:
        with self._lock:
            if entry in self._subs:
                self._subs.remove(entry)

    def publish(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for loop, q, pred in subs:
            if pred is not None and not pred(event):
                continue
            try:
                loop.call_soon_threadsafe(self._put, q, event)
            except RuntimeError:
                pass

    @staticmethod
    def _put(q: asyncio.Queue, ev: dict) -> None:
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:
            pass
