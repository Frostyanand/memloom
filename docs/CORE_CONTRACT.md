# Core contract (verified by reading `core/scripts/src/JarvisCore.cs`, 2026-12-18)

All host calls go through `memfab/sched/core_client.py` (adapter). If Core changes, fix it there only.
Base URL: `http://127.0.0.1:11440`. JSON in/out. Errors carry `{"ok": false, "code": "<code>", "error": "<msg>"}`
(status 409 for `LeaseConflictException`: `busy_with_p0`, `insufficient_ram`; 404 `unknown_module`).

## Endpoints used
| Method & path | Purpose | Notes |
|---|---|---|
| `GET /v1/system/hardware` | free/total RAM+VRAM, `nvidia_gpu_found` | fields `free_vram_mb`, `total_vram_mb`, `free_ram_mb`, `total_ram_mb` |
| `GET /v1/leases` | `{ok, leases:[...]}` lease snapshots | each lease: `lease_id, module, engine, base_model, priority, protected_p0, execution_mode, endpoint_url, actual_vram_mb, status, ttl_sec, last_heartbeat_utc` |
| `POST /v1/runtime/acquire` | lease an Ollama worker | see below |
| `POST /v1/runtime/heartbeat` | `{lease_id, ...telemetry}` -> `{ok, lease}`; `ok:false` + "Lease not found" if expired | |
| `POST /v1/runtime/release` | `{lease_id, module?, unload?:true}` | |
| `GET /v1/services` | `{ok, services:[...]}` per module: status, `active_requests`, active leases count | idle detection |
| `POST /v1/services/<id>/touch` | mark module used | |
| `ANY /modules/<id>/<path>` (or `/v1/modules/...`) | reverse proxy to a module | Authorization pass-through: **NOT verified** (assume headers forwarded; otherwise call :11442 directly) |

## `POST /v1/runtime/acquire` body (fields we send)
```json
{"module": "memory-fabric", "engine": "ollama", "model": "qwen3.5:2b", "domain": "",
 "num_ctx": 8192, "priority": 15, "runtime_preference": "cpu_ram",
 "require_gpu": false, "allow_cpu_fallback": true, "ttl_sec": 600,
 "ram_est_mb": 3000, "min_ram_mb": 3000, "preload": false, "wait_timeout_sec": 0}
```
* **CPU-only is first class:** `runtime_preference: "cpu_ram"` makes Core spawn the worker with no GPU layers
  (`execution_mode: "cpu_ram"`). Gear 1 therefore uses `cpu_ram`; we still pass `num_gpu: 0` per request (defence in depth).
* Gear 2 uses `runtime_preference: "gpu"`, `require_gpu: true`, `priority: 20`, `vram_est_mb` from the model entry, and
  afterwards verifies 100 % GPU residency (`/api/ps` `size_vram == size`, or the `preload` result `gpu_pct == 100`).
* Priority >= 90 => `protected_p0`. Lower priority cannot pre-empt a P0 lease: `409 busy_with_p0`
  (`details.suggested_fallback == "cpu_ram"`). Low RAM => `409 insufficient_ram`.
* Model lookup: Core resolves `model` from its models index (`/v1/models`, scanned from `modules/*/models/`) or a
  supplied `models_dir` + `gguf_path` (it can import a GGUF into an isolated Ollama store).
* Response (ok): `lease_id, module, engine, execution_mode, endpoint_url (http://127.0.0.1:114xx), base_model, num_ctx, port, worker_pid`.
  Use `endpoint_url` as the Ollama base URL for `/api/chat`.
* Leases expire without heartbeat (`ttl_sec`, min 5; default 600). We heartbeat every `core.heartbeat_sec`.

## Idle signals
Core has no single "idle" flag. The idle predicate (plan 15.4) is derived: no leases besides ours (`/v1/leases`),
no module with `active_requests > 0` (`/v1/services`), enough free VRAM (`/v1/system/hardware`).

## Not verified here (deferred to the owner's laptop, Phase 0.6/Phase 2)
* Real lease acquire + Qwen3.5-2B run with JSON-schema `format` (needs Core running and the model in Core's index).
* Reverse-proxy header pass-through.
* Optional enhancement: propose a `cpu-slot` lease type to Core.

## Proposal (task 3.6, not required, nothing depends on it): `cpu-slot` lease
Gear 1 is CPU-bound and today Core only accounts RAM for it (`cpu_ram` lease). Several CPU-heavy modules running at the
same time (memory observer, cli-bridge workers, image-gen CPU fallback) cannot see each other. Proposal for Core:
`POST /v1/runtime/acquire {"engine": "cpu-slot", "module": "...", "threads": N, "priority": P, "ttl_sec": T}` that
consumes N of `physical_cores - 2` "slots" and returns 409 `busy_cpu` when none are free; a module would then size
`num_thread` from the lease. Until Core offers it, memory-fabric self-limits (`num_thread = max(2, physical - 2)`,
`BELOW_NORMAL` priority, and the owner-activity back-off with hysteresis). No code in this module calls the proposed
endpoint.

## Phase 3 additions used by memory-fabric
* Gear 2 acquires `runtime_preference: "gpu"`, `require_gpu: true`, `priority: 20`, `vram_est_mb` (config
  `gear2.model_vram_mb`). If the response carries `gpu_pct` it is trusted; otherwise the worker loads the model
  (`/api/generate` with `keep_alive`) and requires `/api/ps` `size_vram == size`.
* While a Gear-2 job runs the worker polls `GET /v1/leases` every `gear2.stop_poll_sec` (0.5 s): any `protected_p0`
  lease, or any lease of another module, aborts the call and releases ours (measured <= 2 s, see VERIFICATION_LOG).
* Gear 3 never touches Core: it goes to the cloud-router `POST {router_url}/route/<slug>` (OpenAI chat body,
  `choices[0].message.content`), first `cloud.slug` (`memory_extract`), then `cloud.fallback_slug` (`chat`) when the router
  answers 404 for the first.
