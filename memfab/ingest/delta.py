"""text_delta assembly (plan 10.2 step 3)."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

FLUSH_AFTER_SEC = 3.0
MAX_BYTES = 64 * 1024


@dataclass
class _Buf:
    stream_id: str
    message_id: str
    role: str
    parts: list[str] = field(default_factory=list)
    size: int = 0
    last: float = 0.0
    first_ts: str | None = None
    meta: dict = field(default_factory=dict)
    module: str = ""
    user_facing: bool = False


class DeltaAssembler:
    def __init__(self, clock=time.monotonic):
        self._buf: dict[tuple[str, str], _Buf] = {}
        self._seq: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()
        self._clock = clock

    def add(self, stream_id: str, message_id: str, role: str, content: str, ts: str | None, meta: dict | None,
            module: str = "", user_facing: bool = False) -> dict | None:
        """Buffer a delta. Returns an assembled event dict if the 64 KB cap triggered a flush."""
        with self._lock:
            key = (stream_id, message_id)
            b = self._buf.get(key)
            if b is None:
                b = self._buf[key] = _Buf(stream_id, message_id, role, first_ts=ts, meta=dict(meta or {}),
                                          module=module, user_facing=user_facing)
            b.parts.append(content)
            b.size += len(content.encode("utf-8"))
            b.last = self._clock()
            if b.size >= MAX_BYTES:
                return self._pop(key)
        return None

    def _pop(self, key) -> dict:
        b = self._buf.pop(key)
        idx = self._seq.get(key, 0)
        self._seq[key] = idx + 1
        meta = dict(b.meta)
        meta["message_id"] = b.message_id
        meta["assembled_from_deltas"] = True
        if idx > 0:
            meta["delta_chunk"] = idx
        idem = f"delta:{b.message_id}" if idx == 0 else f"delta:{b.message_id}:{idx}"
        return {"stream_id": b.stream_id, "role": b.role, "kind": "message", "content": "".join(b.parts),
                "ts": b.first_ts, "meta": meta, "idem_key": idem, "module": b.module,
                "_user_facing": b.user_facing}

    def flush_stream(self, stream_id: str) -> list[dict]:
        with self._lock:
            keys = [k for k in self._buf if k[0] == stream_id]
            return [self._pop(k) for k in keys]

    def flush_expired(self) -> list[dict]:
        now = self._clock()
        with self._lock:
            keys = [k for k, b in self._buf.items() if now - b.last >= FLUSH_AFTER_SEC]
            return [self._pop(k) for k in keys]

    def flush_all(self) -> list[dict]:
        with self._lock:
            return [self._pop(k) for k in list(self._buf)]

    def pending(self) -> int:
        with self._lock:
            return len(self._buf)
