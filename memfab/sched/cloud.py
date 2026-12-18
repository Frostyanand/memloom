"""Gear-3 client: normal-privacy jobs through the Jarvis cloud-router (plan 15.2, 15.5).

Every call is approved by the API-side EgressGuard first (hash-bound to the exact payload). Nothing here reads the
databases. A `PrivateStr` anywhere in the payload is refused before the guard is even asked.
"""
from __future__ import annotations

import json
import re
import time

import httpx

from memfab.sched.egress import EgressDenied, contains_private, payload_sha
from memfab.sched.llm import LlmBadOutput, LlmError, LlmResult, LlmTimeout


def resolve_router_url(configured: str, fabric_root) -> str:
    """`auto` (the default) follows the router's own port file (modules.json: logs/cloud_router.port) - on the owner's
    machine the router listens on 11438 although its README says 11437."""
    from pathlib import Path

    if configured and configured != "auto":
        return configured
    if fabric_root is not None:
        pf = Path(fabric_root) / "modules" / "cloud-router" / "logs" / "cloud_router.port"
        try:
            port = int(pf.read_text(encoding="utf-8").strip())
            return f"http://127.0.0.1:{port}"
        except (OSError, ValueError):
            pass
    return "http://127.0.0.1:11437"


def with_schema(messages: list[dict], schema: dict | None) -> list[dict]:
    """Providers differ in structured-output support, so the schema travels in the prompt too."""
    if not schema:
        return messages
    note = ("Respond with ONE JSON object only (no prose, no code fences) that validates against this JSON schema:\n"
            + json.dumps(schema, ensure_ascii=False))
    return list(messages) + [{"role": "user", "content": note}]


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def parse_json_text(raw: str) -> dict:
    t = _FENCE.sub("", (raw or "").strip())
    try:
        return json.loads(t)
    except ValueError:
        a, b = t.find("{"), t.rfind("}")
        if a >= 0 and b > a:
            return json.loads(t[a:b + 1])
        raise


class CloudClient:
    _missing: dict[tuple[str, str], float] = {}          # (router, slug) -> when the router said 404 (remembered 10 min)

    def __init__(self, router_url: str, slug: str, fallback_slug: str, guard, *, transport=None):
        """`guard(job_id, kind, messages) -> dict` raises EgressDenied; in the worker it calls the API."""
        self.base, self.slug, self.fallback, self.guard = router_url.rstrip("/"), slug, fallback_slug, guard
        self.http = httpx.Client(transport=transport)

    def close(self) -> None:
        self.http.close()

    def chat_json(self, messages: list[dict], schema: dict | None, *, job_id: str, kind: str, timeout: float) -> LlmResult:
        if contains_private(messages):
            raise EgressDenied("private_string_in_payload")
        self.guard(job_id, kind, messages)                       # raises EgressDenied; nothing was sent
        body = {"messages": messages, "temperature": 0, "response_format": {"type": "json_object"}, "stream": False}
        t0 = time.perf_counter()
        r = None
        for slug in dict.fromkeys([self.slug, self.fallback]):
            gone = self._missing.get((self.base, slug))
            if gone is not None and slug != self.fallback and time.monotonic() - gone < 600:
                continue                                     # the router has no such route: do not ask it every time
            try:
                r = self.http.post(f"{self.base}/route/{slug}", json=body, timeout=timeout)
            except httpx.TimeoutException as e:
                raise LlmTimeout(f"cloud call exceeded {timeout}s") from e
            except httpx.HTTPError as e:
                raise LlmError(f"cloud router unreachable: {type(e).__name__}") from e
            if r.status_code != 404:
                break
            self._missing[(self.base, slug)] = time.monotonic()
        if r is None or r.status_code != 200:
            raise LlmError(f"cloud router {getattr(r, 'status_code', '?')}: {getattr(r, 'text', '')[:200]}")
        try:
            d = r.json()
            raw = d["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LlmBadOutput("unexpected cloud response shape", r.text[:300]) from e
        try:
            data = parse_json_text(raw)
        except ValueError as e:
            raise LlmBadOutput("cloud model did not return JSON", raw[:500]) from e
        stats = {"wall_ms": round((time.perf_counter() - t0) * 1000), "usage": d.get("usage"), "model": d.get("model"),
                 "sha256": payload_sha(messages)}
        return LlmResult(data, raw, stats)
