"""Deterministic synthetic coding-session generator with exact ledger gold (plan 25.5 A, task 1.14).

Gold is tracked by the generator itself (never by the code under test): files + actions in order, commands with
signatures/exit codes/is_test, and the set of error signatures still open at the end.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

from memfab.ledgers import extractors as ex  # used only to compute the *expected* normalized signature text

SCENARIOS = ["add_feature", "fix_failing_test", "refactor_module", "dependency_upgrade", "performance_fix",
             "config_migration", "flaky_test_hunt", "api_contract_change", "docs_update", "multi_day_restart"]
MODULES = ["ingest", "tap", "ledger", "scope", "views", "client", "recall", "pack"]
EXC = ["KeyError: 'offset'", "AssertionError: expected 3 got 4", "TypeError: NoneType is not iterable",
       "ValueError: bad cursor", "FileNotFoundError: spool.jsonl", "IndexError: list index out of range"]


@dataclass
class Gold:
    artifacts: list = field(default_factory=list)   # (path, action)
    commands: list = field(default_factory=list)    # (cmd_sig, exit_code, is_test)
    open_errors: set = field(default_factory=set)   # first_line strings still open at the end
    resolved: set = field(default_factory=set)
    secrets: list = field(default_factory=list)
    user_turns: int = 0


def generate(seed: int, turns: int = 120):
    rng = random.Random(seed)
    scenario = SCENARIOS[seed % len(SCENARIOS)]
    events: list[dict] = []
    gold = Gold()
    state = {"n": 0}
    seen_paths: set[str] = set()
    open_errs: dict[str, str] = {}  # first_line -> cmd_sig

    def ev(role, content="", kind=None, meta=None):
        state["n"] += 1
        events.append({"role": role, "kind": kind or ("tool_call" if role == "tool_call" else
                       "tool_result" if role == "tool_result" else "message"), "content": content,
                       "meta": meta or None, "idem_key": f"gen{seed}-{state['n']}"})

    def call(tool, args, **meta):
        ev("tool_call", "", meta={"tool_name": tool, "args": args, **meta})

    def sh(command, out, code):
        call("shell", {"command": command})
        ev("tool_result", out, meta={"tool_name": "shell", "exit_code": code})
        sig = ex.cmd_sig(command)
        is_test = ex.is_test_cmd(command)
        gold.commands.append((sig, code, is_test))
        if code != 0:
            line = next(ln for ln in out.splitlines() if ex._ERR.search(ln)) if "Traceback" not in out else out.strip().splitlines()[-1]
            open_errs[line.strip()] = sig
        else:
            for line, esig in list(open_errs.items()):
                tokens = set(sig.split())
                if esig == sig or (is_test and ex.is_test_cmd(esig) and set(esig.split()) <= tokens):
                    del open_errs[line]
                    gold.resolved.add(line)

    mod = rng.choice(MODULES)
    ev("user", f"Scenario {scenario}: work on the {mod} module. Priority: keep it durable.")
    gold.user_turns += 1
    i = 0
    while state["n"] < turns:
        i += 1
        act = rng.choices(["read", "edit", "write", "test_fail_fix", "test_pass", "rm", "mv", "chat", "search"],
                          weights=[4, 5, 2, 3, 2, 1, 1, 3, 2])[0]
        path = f"memfab/{rng.choice(MODULES)}_{rng.randint(1, 5)}.py"
        if act == "read":
            call("read", {"path": path})
            ev("tool_result", "x = 1\n" * rng.randint(3, 40), meta={"tool_name": "read"})
            gold.artifacts.append((path, "read")); seen_paths.add(path)
        elif act == "edit":
            call("edit", {"file_path": path, "old_string": "a", "new_string": "b"}, git_head=f"h{i:05d}")
            ev("tool_result", "ok", meta={"tool_name": "edit"})
            gold.artifacts.append((path, "modified")); seen_paths.add(path)
        elif act == "write":
            call("write", {"path": path})
            ev("tool_result", "written", meta={"tool_name": "write"})
            gold.artifacts.append((path, "modified" if path in seen_paths else "created")); seen_paths.add(path)
        elif act == "test_fail_fix":
            tf = f"tests/test_{mod}.py"
            exc = rng.choice(EXC)
            out = "Traceback (most recent call last):\n  File \"/p/%s.py\", line %d, in run\n    go()\n%s\n" % (mod, rng.randint(5, 90), exc)
            sh(f"pytest {tf} -x", out, 1)
            ev("assistant", f"The failure is {exc}; fixing {path}.")
            call("edit", {"file_path": path, "old_string": "x", "new_string": "y"}, git_head=f"h{i:05d}")
            ev("tool_result", "ok", meta={"tool_name": "edit"})
            gold.artifacts.append((path, "modified")); seen_paths.add(path)
            if rng.random() < 0.75:  # sometimes the fix is never verified -> error stays open
                sh(f"pytest {tf} -x", "1 passed", 0)
        elif act == "test_pass":
            sh("pytest -q", "12 passed in 0.4s", 0)
        elif act == "rm":
            call("shell", {"command": f"rm {path}"}); ev("tool_result", "", meta={"tool_name": "shell", "exit_code": 0})
            gold.artifacts.append((path, "deleted")); seen_paths.discard(path); gold.commands.append((ex.cmd_sig(f"rm {path}"), 0, False))
        elif act == "mv":
            dst = path.replace(".py", "_old.py")
            call("shell", {"command": f"git mv {path} {dst}"}); ev("tool_result", "", meta={"tool_name": "shell", "exit_code": 0})
            gold.artifacts.append((path, "renamed")); seen_paths.discard(path); seen_paths.add(dst); gold.commands.append((ex.cmd_sig(f"git mv {path} {dst}"), 0, False))
        elif act == "search":
            call("grep", {"path": "memfab", "pattern": "TODO"})
            ev("tool_result", "\n".join(f"memfab/a{k}.py:{k}: TODO" for k in range(30)), meta={"tool_name": "grep"})
        else:
            ev("assistant", f"Working on step {i}.")
            if rng.random() < 0.15:
                ev("user", "Also make sure it never loses data.")
                gold.user_turns += 1
        if i == 7:  # a secret appears in tool output once per session
            key = f"sk-ant-api03-{rng.randint(10**15, 10**16)}AbCdEfGhIjKlMn"
            ev("tool_result", f"ANTHROPIC_API_KEY={key}", meta={"tool_name": "shell", "exit_code": 0})
            call("shell", {"command": "echo done"})  # pairs with nothing; harmless
            ev("tool_result", "done", meta={"tool_name": "shell", "exit_code": 0})
            gold.commands.append(("echo done", 0, False))
            gold.secrets.append(key)
    gold.open_errors = set(open_errs)
    return events, gold
