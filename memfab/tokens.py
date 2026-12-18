"""Token counting. Uses a Qwen tokenizer.json when present, else a conservative estimate (plan 14.5)."""
from __future__ import annotations

import math
import re
from functools import lru_cache
from pathlib import Path

_WORD = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_tok = None
_tok_loaded = False


def _load():
    global _tok, _tok_loaded
    if _tok_loaded:
        return _tok
    _tok_loaded = True
    path = Path(__file__).resolve().parent.parent / "models" / "tokenizer" / "qwen" / "tokenizer.json"
    if path.is_file():
        try:
            from tokenizers import Tokenizer  # optional dependency

            _tok = Tokenizer.from_file(str(path))
        except Exception:
            _tok = None
    return _tok


def count(text: str) -> int:
    if not text:
        return 0
    tok = _load()
    if tok is not None:
        return len(tok.encode(text).ids)
    # Estimate: words/punctuation pieces, long words split ~4 chars/token. Slight overestimate by design.
    n = 0
    for m in _WORD.finditer(text):
        n += max(1, math.ceil(len(m.group()) / 4))
    return n


def truncate(text: str, max_tokens: int) -> str:
    if count(text) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if count(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]
