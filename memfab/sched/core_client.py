"""Adapter for the Jarvis Core broker (docs/CORE_CONTRACT.md). All host-system I/O for leases lives here."""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger("memfab.core")


class CoreError(Exception):
    pass


class CoreUnavailable(CoreError):
    pass


class BusyWithP0(CoreError):
    pass


class InsufficientRam(CoreError):
    pass


class CoreClient:
    def __init__(self, base_url: str, *, module: str = "memory-fabric", timeout: float = 4.0, transport=None):
        self.base = base_url.rstrip("/")
        self.module = module
        self.http = httpx.Client(timeout=timeout, transport=transport)

    def close(self) -> None:
        self.http.close()

    # ------------------------------------------------------------------ plumbing
    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            r = self.http.request(method, self.base + path, json=body)
        except httpx.HTTPError as e:
            raise CoreUnavailable(f"core unreachable: {type(e).__name__}") from e
        try:
            data = r.json()
        except ValueError:
            raise CoreUnavailable(f"core returned non-JSON ({r.status_code})")
        if r.status_code == 409:
            code = (data.get("code") or "") if isinstance(data, dict) else ""
            if code == "busy_with_p0":
                raise BusyWithP0(data.get("error", "busy with P0"))
            if code == "insufficient_ram":
                raise InsufficientRam(data.get("error", "insufficient ram"))
            raise CoreError(f"conflict: {data}")
        if r.status_code >= 400 or (isinstance(data, dict) and data.get("ok") is False):
            raise CoreError(f"core error {r.status_code}: {str(data)[:200]}")
        return data

    # ------------------------------------------------------------------ reads
    def hardware(self) -> dict:
        return self._call("GET", "/v1/system/hardware")

    def leases(self) -> list[dict]:
        return self._call("GET", "/v1/leases").get("leases", [])

    def services(self) -> list[dict]:
        return self._call("GET", "/v1/services").get("services", [])

    def p0_active(self) -> bool:
        return any(l.get("protected_p0") for l in self.leases())

    def reachable(self) -> bool:
        try:
            self.leases()
            return True
        except CoreError:
            return False

    # ------------------------------------------------------------------ leases
    def acquire(self, model: str, *, priority: int, num_ctx: int, cpu_only: bool, ram_est_mb: int = 3000,
                ttl_sec: int = 600, vram_est_mb: int = 0) -> dict:
        body = {"module": self.module, "engine": "ollama", "model": model, "domain": "", "num_ctx": num_ctx,
                "priority": priority, "runtime_preference": "cpu_ram" if cpu_only else "gpu",
                "require_gpu": not cpu_only, "allow_cpu_fallback": cpu_only, "ttl_sec": ttl_sec,
                "ram_est_mb": ram_est_mb, "min_ram_mb": ram_est_mb, "preload": False, "wait_timeout_sec": 0}
        if not cpu_only and vram_est_mb:
            body["vram_est_mb"] = vram_est_mb
        d = self._call("POST", "/v1/runtime/acquire", body)
        lease = d.get("lease") if isinstance(d.get("lease"), dict) else d
        if not lease.get("lease_id") or not lease.get("endpoint_url"):
            raise CoreError(f"unexpected acquire response: {str(d)[:200]}")
        return lease

    def heartbeat(self, lease_id: str) -> bool:
        try:
            return bool(self._call("POST", "/v1/runtime/heartbeat", {"lease_id": lease_id}).get("ok", True))
        except BusyWithP0:
            raise
        except CoreError:
            return False

    def release(self, lease_id: str, unload: bool = True) -> None:
        try:
            self._call("POST", "/v1/runtime/release", {"lease_id": lease_id, "module": self.module, "unload": unload})
        except CoreError as e:
            log.warning("release failed: %s", e)


class LocalRuntime:
    """Standalone mode (no Core): a fixed, owner-provided Ollama URL; never the default port unless configured."""

    def __init__(self, ollama_url: str):
        self.url = ollama_url.rstrip("/")

    def p0_active(self) -> bool:
        return False

    def reachable(self) -> bool:
        return bool(self.url)

    def leases(self) -> list[dict]:
        return []

    def acquire(self, model: str, **kw) -> dict:
        if not self.url:
            raise CoreUnavailable("no core and no core.ollama_url configured")
        return {"lease_id": "local", "endpoint_url": self.url, "execution_mode": "local"}

    def heartbeat(self, lease_id: str) -> bool:
        return True

    def release(self, lease_id: str, unload: bool = True) -> None:
        pass
