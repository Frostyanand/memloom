"""Trust tier assignment (plan 9.3). S0 user-direct > S1 tool-verified > S2 agent-inferred > S3 external."""
from __future__ import annotations

import logging

log = logging.getLogger("memfab.trust")

TIER_ORDER = {"S0": 0, "S1": 1, "S2": 2, "S3": 3}

# Tools whose results are local and deterministic -> S1
S1_TOOLS = {
    "shell", "bash", "run_safe_command", "read", "write", "edit", "create_file", "apply_patch", "multiedit",
    "str_replace", "view", "cat", "delete", "rm", "mv", "git", "copy_to_workspace", "qa_env_control",
    "qa_api", "test", "glob", "grep", "ls", "list", "powershell", "run_task", "exec",
}
# Tools returning outside-world content -> S3
S3_TOOLS = {
    "web_fetch", "web_search", "deep_web_research", "qa_browser_cmd", "agent-browser", "agent_browser",
    "read_external", "find_external", "webfetch", "websearch", "browser", "fetch",
}
# Clients whose `meta.origin == "user"` is honoured even when they are not themselves user facing
ORIGIN_TRUSTED_CLIENTS = {"master", "cli-bridge"}


def best(*tiers: str) -> str:
    return min(tiers, key=lambda t: TIER_ORDER[t])


def worst(*tiers: str) -> str:
    return max(tiers, key=lambda t: TIER_ORDER[t])


def tier_for(role: str, kind: str, meta: dict | None, *, client_id: str = "", user_facing: bool = False,
             tool_name: str | None = None) -> str:
    meta = meta or {}
    tool = (tool_name or meta.get("tool_name") or "").lower()

    if role in ("user", "voice_user"):
        if user_facing or (meta.get("origin") == "user" and client_id in ORIGIN_TRUSTED_CLIENTS):
            return "S0"
        return "S2"
    if meta.get("origin") == "user" and (user_facing or client_id in ORIGIN_TRUSTED_CLIENTS):
        return "S0"

    if role in ("assistant", "voice_assistant", "subagent") or kind == "thinking":
        return "S2"

    if role in ("tool_result", "tool_call"):
        if meta.get("source_url"):
            return "S3"
        if tool in S3_TOOLS:
            return "S3"
        if role == "tool_call":
            return "S2"
        if tool in S1_TOOLS:
            return "S1"
        if tool.startswith("mcp__") or "." in tool:
            return "S3"  # third-party MCP tool
        if tool:
            log.warning("unknown tool %r -> S2", tool)
        return "S2"

    if role in ("status", "system"):
        return "S1"
    if meta.get("source_url"):
        return "S3"
    return "S2"
