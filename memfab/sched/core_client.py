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
    def _call(self, method: str, path: str, body: dict | None = None, *, timeout: float | None = None) -> dict:
        """Real Core timings on the owner's laptop: /v1/leases 2 ms, hardware 0.8 s, services 5.4 s, acquire (spawns an
        Ollama worker and optionally preloads the model) tens of seconds - so the timeout is per call."""
        try:
            r = self.http.request(method, self.base + path, json=body, **({"timeout": timeout} if timeout else {}))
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
        return self._call("GET", "/v1/system/hardware", timeout=15)

    def leases(self) -> list[dict]:
        return self._call("GET", "/v1/leases").get("leases", [])

    def services(self, *, live_probe: bool = False) -> list[dict]:
        """Use `?probe=0` (cached service state) by default so idle/active_requests checks return in milliseconds
        instead of blocking ~4-5 s behind Core's live health probes (NFR-08)."""
        path = "/v1/services" if live_probe else "/v1/services?probe=0"
        return self._call("GET", path, timeout=5 if not live_probe else 30).get("services", [])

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
                ttl_sec: int = 600, vram_est_mb: int = 0, preload: bool = False, full_gpu_only: bool = False,
                timeout: float = 240) -> dict:
        body = {"module": self.module, "engine": "ollama", "model": model, "domain": "", "num_ctx": num_ctx,
                "priority": priority, "runtime_preference": "cpu_ram" if cpu_only else "gpu",
                "require_gpu": not cpu_only, "allow_cpu_fallback": cpu_only, "ttl_sec": ttl_sec,
                "ram_est_mb": ram_est_mb, "min_ram_mb": ram_est_mb, "preload": preload, "wait_timeout_sec": 0,
                "kv_cache_type": "q8_0", "flash_attention": True, "num_parallel": 1}
        if full_gpu_only:                         # Gear 2: a split model is useless to us, so never accept offload
            body["allow_gpu_cpu_offload"] = False
            body["allow_cpu_fallback"] = False
        if not cpu_only and vram_est_mb:
            body["vram_est_mb"] = vram_est_mb
        d = self._call("POST", "/v1/runtime/acquire", body, timeout=timeout)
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
            self._call("POST", "/v1/runtime/release", {"lease_id": lease_id, "module": self.module, "unload": unload},
                       timeout=60)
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
