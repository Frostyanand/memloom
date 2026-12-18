"""Deterministic parsers for tool events: command signatures, error signatures, artifacts (plan 11.2-11.4)."""
from __future__ import annotations

import ntpath
import re

SHELL_TOOLS = {"shell", "bash", "run_safe_command", "qa_env_control", "powershell", "exec", "cmd", "run_command"}
_WRITE_TOOLS = {"write", "create_file", "copy_to_workspace"}
_EDIT_TOOLS = {"edit", "apply_patch", "multiedit", "str_replace", "str_replace_editor", "notebookedit"}
_READ_TOOLS = {"read", "view", "cat", "open_file"}
_DELETE_TOOLS = {"delete", "rm", "delete_file"}
_PATH_ARG_KEYS = ("path", "file_path", "filepath", "file", "filename", "target", "notebook_path")
_PY = {"python", "python3", "py", "python.exe", "python3.exe"}

_TEST_PREFIXES = ("pytest", "npm test", "npm run test", "pnpm test", "pnpm run test", "yarn test", "dotnet test",
                  "cargo test", "go test", "jest", "vitest", "mvn test", "gradle test", "qa-api suite", "ctest",
                  "unittest", "tox", "nose2")
_ERR = re.compile(r"(error|exception|traceback|failed|fatal|panic|assert)", re.I)
_STRONG_ERR = re.compile(r"(Traceback \(most recent call last\)|\berror\s+(?:CS|TS|C|LNK|E)\d+|\bFAILED\b|npm ERR!|"
                         r"\bFATAL\b|\bpanic:|Segmentation fault|\bAssertionError\b)")
_PATHLIKE = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][^\\/\s\"'<>:|*?]+)+")
_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b|\b[0-9a-f]{8,}\b")
_NUM = re.compile(r"\d+")
_SEG_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


def _basename(tok: str) -> str:
    tok = tok.strip("\"'")
    return ntpath.basename(tok.replace("/", "\\")) or tok


def _tokens(command: str) -> list[str]:
    seg = _SEG_SPLIT.split(command.strip(), maxsplit=1)[0]
    toks = []
    for m in re.finditer(r'"[^"]*"|\'[^\']*\'|\S+', seg):
        toks.append(m.group(0))
    return toks


def _pathlike(tok: str) -> bool:
    t = tok.strip("\"'")
    return "/" in t or "\\" in t or "." in t


def cmd_sig(command: str) -> str:
    """Normalized signature: exe + subcommand + non-flag args (paths -> basenames, numbers -> #)."""
    toks = _tokens(command or "")
    while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
        toks.pop(0)  # env assignments
    if not toks:
        return ""
    changed = True
    while changed and toks:
        changed = False
        exe = _basename(toks[0]).lower()
        if exe in _PY and len(toks) > 1 and toks[1] == "-m":
            toks = toks[2:]
            changed = True
        elif exe == "uv" and len(toks) > 1 and toks[1] == "run":
            toks = toks[2:]
            changed = True
        elif exe in ("npx", "pipx") and len(toks) > 1:
            toks = toks[1:]
            changed = True
    if not toks:
        return ""
    exe = _basename(toks[0]).lower()
    exe = re.sub(r"\.(exe|bat|cmd|ps1)$", "", exe)
    out = [exe]
    skip_next = False
    for t in toks[1:]:
        if t.startswith("-"):
            skip_next = "=" not in t
            continue
        if skip_next:
            skip_next = False
            if not _pathlike(t):
                continue
        if _pathlike(t):
            t = _basename(t)
        elif t.strip("\"'").lstrip("-").isdigit():
            t = "#"
        out.append(t.strip("\"'") if t != "#" else t)
    return " ".join(out)


def is_test_cmd(command: str) -> bool:
    sig = cmd_sig(command)
    return any(sig == p or sig.startswith(p + " ") for p in _TEST_PREFIXES)


def error_signature(line: str) -> str:
    s = _PATHLIKE.sub(lambda m: _basename(m.group(0)), line or "")
    s = _HEX.sub("\x00", s)
    s = _NUM.sub("#", s)
    s = s.replace("\x00", "0x#")
    return re.sub(r"\s+", " ", s).strip()[:300]


def first_error_line(text: str) -> str | None:
    if not text:
        return None
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if any("Traceback (most recent call last)" in ln for ln in lines):
        for ln in reversed(lines):
            if re.match(r"^\s*[\w.]*(Error|Exception|Exit|Interrupt)\b.*", ln) and not ln.startswith(" "):
                return ln.strip()[:300]
    for ln in lines:
        if _ERR.search(ln):
            return ln.strip()[:300]
    return None


def has_strong_error(text: str) -> bool:
    return bool(text and _STRONG_ERR.search(text))


def command_of(tool_name: str | None, args: dict | None, content: str | None, meta: dict | None = None) -> str | None:
    meta = meta or {}
    if meta.get("command"):
        return str(meta["command"])
    if isinstance(args, dict):
        for k in ("command", "cmd", "script", "input"):
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                return v
            if isinstance(v, list) and v:
                return " ".join(str(x) for x in v)
    if tool_name and tool_name.lower() in SHELL_TOOLS and content and "\n" not in content.strip():
        return content.strip()
    return None


def _paths_from_args(args: dict | None, meta: dict | None) -> list[str]:
    out: list[str] = []
    meta = meta or {}
    for p in meta.get("paths") or []:
        if isinstance(p, str):
            out.append(p)
    if isinstance(args, dict):
        for k in _PATH_ARG_KEYS:
            v = args.get(k)
            if isinstance(v, str) and v:
                out.append(v)
        for k in ("paths", "files"):
            v = args.get(k)
            if isinstance(v, list):
                out += [x for x in v if isinstance(x, str)]
    return out


def norm_path(p: str) -> str:
    return p.strip().strip("\"'").replace("\\", "/")


_PATCH_HDR = re.compile(r"^\+\+\+ (?:b/)?(\S+)", re.M)
_SH_RM = re.compile(r"^(?:rm|del|erase|remove-item|git\s+rm)\b(.*)$", re.I)
_SH_MV = re.compile(r"^(?:mv|move|git\s+mv|ren|rename)\b(.*)$", re.I)
_SH_CAT = re.compile(r"^(?:cat|type|head|tail|get-content|less|more)\b(.*)$", re.I)


def _shell_paths(rest: str) -> list[str]:
    return [norm_path(t) for t in re.findall(r'"[^"]*"|\'[^\']*\'|\S+', rest) if not t.startswith("-")]


def extract_artifacts(tool_name: str | None, args: dict | None, meta: dict | None, content: str | None
                      ) -> list[tuple[str, str, str | None]]:
    """Return [(path, action, rename_to)] using the plan 11.2 table. Unknown tools without paths -> []."""
    meta = meta or {}
    tool = (tool_name or "").lower()
    res: list[tuple[str, str, str | None]] = []
    if meta.get("path_action") and meta.get("paths"):
        return [(norm_path(p), meta["path_action"], None) for p in meta["paths"]]
    if tool in _WRITE_TOOLS:
        action = "created" if meta.get("existed") is not True else "modified"
        if meta.get("existed") is None:
            action = "created?"  # resolved against ledger history by the caller
        res = [(norm_path(p), action, None) for p in _paths_from_args(args, meta)[:1]]
    elif tool in _EDIT_TOOLS:
        paths = _paths_from_args(args, meta)
        patch = ""
        if isinstance(args, dict):
            patch = str(args.get("patch") or args.get("input") or "")
        paths += _PATCH_HDR.findall(patch or "")
        seen = []
        for p in paths:
            if p not in seen and p != "/dev/null":
                seen.append(p)
        res = [(norm_path(p), "modified", None) for p in seen]
    elif tool in _READ_TOOLS:
        res = [(norm_path(p), "read", None) for p in _paths_from_args(args, meta)[:1]]
    elif tool in _DELETE_TOOLS:
        res = [(norm_path(p), "deleted", None) for p in _paths_from_args(args, meta)]
    elif tool in SHELL_TOOLS:
        cmd = command_of(tool, args, content, meta) or ""
        seg = _SEG_SPLIT.split(cmd.strip(), maxsplit=1)[0]
        if (m := _SH_RM.match(seg)):
            res = [(p, "deleted", None) for p in _shell_paths(m.group(1))]
        elif (m := _SH_MV.match(seg)):
            ps = _shell_paths(m.group(1))
            if len(ps) >= 2:
                res = [(ps[0], "renamed", ps[1])]
        elif (m := _SH_CAT.match(seg)):
            res = [(p, "read", None) for p in _shell_paths(m.group(1))[:1]]
    elif meta.get("paths"):
        res = [(norm_path(p), "modified", None) for p in meta["paths"] if isinstance(p, str)]
    return res
