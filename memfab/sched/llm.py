"""Ollama chat client with JSON-schema constrained output (plan 15.2). Streaming disabled."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import httpx


class LlmError(Exception):
    pass


class LlmTimeout(LlmError):
    pass


class LlmBadOutput(LlmError):
    def __init__(self, msg: str, raw: str = ""):
        super().__init__(msg)
        self.raw = raw


@dataclass
class LlmResult:
    data: dict
    raw: str
    stats: dict = field(default_factory=dict)


class OllamaClient:
    def __init__(self, base_url: str, *, transport=None):
        self.base = base_url.rstrip("/")
        self.http = httpx.Client(transport=transport)

    def close(self):
        self.http.close()

    def chat_json(self, model: str, messages: list[dict], schema: dict | None, options: dict, *, timeout: float,
                  keep_alive: str = "5m") -> LlmResult:
        body = {"model": model, "messages": messages, "stream": False, "think": False, "keep_alive": keep_alive,
                "options": options}
        if schema is not None:
            body["format"] = schema
        t0 = time.perf_counter()
        try:
            r = self.http.post(self.base + "/api/chat", json=body, timeout=timeout)
        except httpx.TimeoutException as e:
            raise LlmTimeout(f"ollama call exceeded {timeout}s") from e
        except httpx.HTTPError as e:
            raise LlmError(f"ollama unreachable: {type(e).__name__}") from e
        if r.status_code != 200:
            raise LlmError(f"ollama {r.status_code}: {r.text[:200]}")
        d = r.json()
        raw = (d.get("message") or {}).get("content", "")
        stats = {k: d.get(k) for k in ("prompt_eval_count", "eval_count", "total_duration", "load_duration")}
        stats["wall_ms"] = round((time.perf_counter() - t0) * 1000)
        try:
            return LlmResult(json.loads(raw), raw, stats)
        except ValueError as e:
            raise LlmBadOutput("model did not return JSON", raw[:500]) from e

    def load(self, model: str, keep_alive: str = "5m", timeout: float = 120) -> None:
        """Load the model without generating (Ollama: empty prompt + keep_alive)."""
        try:
            r = self.http.post(self.base + "/api/generate", json={"model": model, "keep_alive": keep_alive}, timeout=timeout)
        except httpx.HTTPError as e:
            raise LlmError(f"ollama load failed: {type(e).__name__}") from e
        if r.status_code != 200:
            raise LlmError(f"ollama load {r.status_code}")

    def resident_on_gpu(self, model: str) -> bool:
        """Plan 15.4: Gear 2 only when the model is 100 % on GPU (/api/ps size_vram == size)."""
        r = self.http.get(self.base + "/api/ps", timeout=5)
        for m in r.json().get("models", []):
            if m.get("name", "").startswith(model.split(":")[0]) or m.get("model") == model:
                return m.get("size", 1) > 0 and m.get("size_vram") == m.get("size")
        return False
