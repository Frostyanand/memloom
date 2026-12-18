"""Filtered text for the Observer: stubbing of large tool output (plan 10.4)."""
from __future__ import annotations

import hashlib
import json
import re

FULL_LIMIT = 1500
STUB_LIMIT = 1200
BLOB_THRESHOLD = 16 * 1024
BLOB_PREVIEW = 2048

_ERR = re.compile(r"(error|exception|traceback|failed|fatal|panic|assert)", re.I)
_PATH_KEYS = {"path", "file_path", "filepath", "paths", "file", "filename", "cwd", "dir", "directory", "src",
              "dst", "dest", "target", "old_path", "new_path"}
_EXIT = re.compile(r"(?:exit(?:ed)?(?: with)?(?: code)?[:\s]+|returncode[:=\s]+)(-?\d+)", re.I)


def sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8]


def parse_exit_code(text: str, meta: dict | None = None) -> int | None:
    if meta and meta.get("exit_code") is not None:
        try:
            return int(meta["exit_code"])
        except (TypeError, ValueError):
            pass
    m = _EXIT.search(text or "")
    return int(m.group(1)) if m else None


def _clip(line: str, n: int = 160) -> str:
    return line if len(line) <= n else line[: n - 1] + "…"


def stub(content: str, tool_name: str | None, exit_code: int | None, blob_sha8: str | None = None) -> str:
    lines = content.splitlines()
    total = len(lines)
    head = f"[tool_result {tool_name or '?'} | {total} lines | exit {exit_code if exit_code is not None else '?'}"
    head += f" | blob:{blob_sha8 or sha8(content)}]"
    first = lines[:10]
    last = lines[-5:] if total > 15 else []
    mid_start = len(first)
    mid_end = total - len(last)
    omitted = max(0, mid_end - mid_start)
    err = []
    for i in range(mid_start, mid_end):
        if _ERR.search(lines[i]):
            err.append(f"{i + 1}: {_clip(lines[i])}")
            if len(err) >= 10:
                break
    parts = [head] + [_clip(x) for x in first]
    if omitted:
        parts.append(f"… ({omitted} lines omitted) …")
    parts += err
    parts += [_clip(x) for x in last]
    out = "\n".join(parts)
    if len(out) > STUB_LIMIT:
        out = out[: STUB_LIMIT - 1] + "…"
    return out


def compact_args(tool_name: str | None, args: dict | None) -> str:
    """`[tool_call <name>] <compact args>` - args <= 400 chars, file paths always kept in full."""
    if not args:
        return f"[tool_call {tool_name or '?'}]"
    keep, rest = [], []
    for k, v in args.items():
        if k.lower() in _PATH_KEYS:
            keep.append(f"{k}={json.dumps(v, ensure_ascii=False)}")
        else:
            s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            rest.append(f"{k}={json.dumps(_clip(s, 120), ensure_ascii=False)}")
    budget = 400
    body = " ".join(rest)
    if len(body) > budget:
        body = body[: budget - 1] + "…"
    return f"[tool_call {tool_name or '?'}] " + " ".join(keep + ([body] if body else []))


def filtered_text(role: str, kind: str, content: str, meta: dict | None, *, include_thinking: bool = False,
                  blob_sha8: str | None = None) -> tuple[str, bool]:
    """Return (filtered_text, stubbed)."""
    meta = meta or {}
    content = content or ""
    if kind == "thinking":
        return (content, False) if include_thinking else ("", False)
    if role == "tool_call" or kind == "tool_call":
        args = meta.get("args") if isinstance(meta.get("args"), dict) else None
        if args or not content.strip():
            return compact_args(meta.get("tool_name"), args), False
        c = content.strip().replace("\n", " ")
        return f"[tool_call {meta.get('tool_name') or '?'}] {c[:400]}", False
    if role in ("status",) or kind in ("status", "diagnostic"):
        return f"[status] {content.strip()[:200]}", False
    if role == "tool_result" or kind in ("tool_result", "completed", "error"):
        if len(content) <= FULL_LIMIT:
            return content, False
        return stub(content, meta.get("tool_name"), parse_exit_code(content, meta), blob_sha8), True
    return content, False
