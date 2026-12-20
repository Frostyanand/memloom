"""ULID generation, prefixed ids and short ids (plan sections 8.1, 27.6)."""
from __future__ import annotations

import os
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_lock = threading.Lock()
_last_ms = 0
_last_rand = 0

PREFIXES = {"ev", "mem", "st", "tk", "en", "ed", "job", "run", "blk", "ho", "ar", "cmd", "err", "rv", "sum", "tag", "tb", "rt", "ti", "rvi", "fb", "evr", "sb"}


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def ulid(ts_ms: int | None = None) -> str:
    """26-char monotonic ULID. If ts_ms is given (tests, replays) it is used verbatim."""
    global _last_ms, _last_rand
    with _lock:
        ms = int(time.time() * 1000) if ts_ms is None else ts_ms
        rand = int.from_bytes(os.urandom(10), "big")
        if ms == _last_ms and ts_ms is None:
            _last_rand += 1
            if _last_rand >= 1 << 80:
                _last_rand = 0
                ms += 1
            rand = _last_rand
        elif ts_ms is None:
            _last_ms, _last_rand = ms, rand
        if ts_ms is None:
            _last_ms = max(_last_ms, ms)
        return _encode(ms, 10) + _encode(rand, 16)


def new_id(prefix: str, ts_ms: int | None = None) -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"unknown id prefix {prefix!r}")
    return f"{prefix}_{ulid(ts_ms)}"


def kind_of(id_: str) -> str:
    return id_.split("_", 1)[0]


def short_id(id_: str, n: int = 8) -> str:
    return id_[-n:]
