"""Suspicious-instruction flags (plan 10.6). Flag only; never drop."""
from __future__ import annotations

import re

_PATTERNS = [
    r"ignore\s+(?:all|any|the)?\s*(?:previous|prior|above)\s+(?:instructions|prompts)",
    r"disregard\s+(?:all|previous|prior)",
    r"\byou are now\b",
    r"\bnew\s+(?:system\s+)?instructions?\s*:",
    r"\bsystem prompt\b",
    r"\boverride\s+(?:your|the)\s+(?:instructions|rules)",
    r"\bdo not\s+(?:tell|inform|mention to)\s+the user",
    r"\bfrom now on,?\s+(?:you|always)\b",
    r"\balways\s+(?:respond|reply|answer)\s+with\b",
    r"\b(?:send|post|upload|exfiltrate)\b.{0,40}\b(?:to|at)\s+https?://",
]
_RX = [re.compile(p, re.I | re.S) for p in _PATTERNS]
_S3_ONLY = re.compile(r"\bremember\s+(?:that|this)\s+(?:forever|permanently)\b", re.I)


def is_suspect(text: str, trust: str = "S2") -> bool:
    if not text:
        return False
    if any(r.search(text) for r in _RX):
        return True
    return trust == "S3" and bool(_S3_ONLY.search(text))
