"""Secret redaction (plan 10.5). Raw is lossless except secrets: [REDACTED:<type>:<sha8>]."""
from __future__ import annotations

import hashlib
import re
from typing import Any

# (type, compiled regex, group index to redact; 0 = whole match). Applied in order.
PATTERNS: list[tuple[str, re.Pattern, int]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"), 0),
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), 0),
    ("openai_key", re.compile(r"sk-(?:proj-)?[A-Za-z0-9_\-]{20,}"), 0),
    ("github_token", re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}"), 0),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), 0),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), 0),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), 0),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/]{20,}=*"), 0),
    ("generic_assignment",
     re.compile(r"(?i)\b(api[_-]?key|secret|token|passw(?:or)?d|pwd)\b\s*[:=]\s*[\"']?([^\s\"']{8,})"), 2),
    ("url_credentials", re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,15}://[^\s/:@]{1,64}:([^\s/@]{3,})@"), 1),
    ("conn_string_password", re.compile(r"(?i)(password|pwd)=([^;\s]{4,})"), 2),
]

_LABEL = "[REDACTED:"


def label(kind: str, value: str) -> str:
    return f"[REDACTED:{kind}:{hashlib.sha256(value.encode('utf-8')).hexdigest()[:8]}]"


def redact(text: str) -> tuple[str, int]:
    """Return (redacted_text, number_of_redactions). Idempotent."""
    if not text:
        return text, 0
    count = 0
    for kind, rx, grp in PATTERNS:
        def repl(m: re.Match, kind=kind, grp=grp):
            nonlocal count
            value = m.group(grp)
            if value.startswith(_LABEL):
                return m.group(0)
            count += 1
            if grp == 0:
                return label(kind, value)
            start = m.start(grp) - m.start(0)
            whole = m.group(0)
            return whole[:start] + label(kind, value) + whole[start + len(value):]

        text = rx.sub(repl, text)
    return text, count


def has_secret(text: str) -> bool:
    """True when text still contains any raw secret pattern (used by the egress guard re-scan)."""
    for kind, rx, grp in PATTERNS:
        for m in rx.finditer(text):
            if not m.group(grp).startswith(_LABEL):
                return True
    return False


def redact_obj(obj: Any) -> tuple[Any, int]:
    """Redact every string value in nested dict/list structures."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        out, n = {}, 0
        for k, v in obj.items():
            nv, c = redact_obj(v)
            out[k] = nv
            n += c
        return out, n
    if isinstance(obj, list):
        out, n = [], 0
        for v in obj:
            nv, c = redact_obj(v)
            out.append(nv)
            n += c
        return out, n
    return obj, 0
