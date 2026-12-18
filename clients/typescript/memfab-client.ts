/**
 * memfab-client.ts - Node 18+ client for the Jarvis Memory Fabric (plan 20.1). No dependencies, `fetch` only.
 * Runs as-is on Node 22 (type stripping) or compiles with `tsc`; it avoids enums and constructor parameter properties.
 *
 *   import { MemFabClient } from "./memfab-client.ts";
 *   const mf = new MemFabClient("Portable_Agentic-dev-kit");
 *   const st = await mf.openStream("dev/jarvis", "coding_session", { task_id: "tk_1" });
 *   mf.log(st, "user", "build the ingest path");          // never throws, non-blocking
 *   const packet = (await mf.context("resume_task", { task_id: "tk_1" })).packet_text;
 *   await mf.closeStream(st);
 */
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";

export const DEFAULT_URL = "http://127.0.0.1:11442";

export class MemFabError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown>;
  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(`${status} ${code}: ${message}`);
    this.status = status;
    this.code = code;
    this.details = details ?? {};
  }
}

export interface ClientOptions {
  baseUrl?: string;
  token?: string;
  workspace?: string;
  timeoutMs?: number;
  contextTimeoutMs?: number;
  batchSize?: number;
  batchMs?: number;
}

type Json = Record<string, any>;

/** MEMFAB_WORKSPACE, else <MEMFAB_FABRIC_ROOT>/workspaces/memory-fabric, else walk up looking for the fabric root. */
export function findWorkspace(start?: string): string | undefined {
  const env = process.env.MEMFAB_WORKSPACE;
  if (env) return env;
  const root = process.env.MEMFAB_FABRIC_ROOT;
  if (root) return join(root, "workspaces", "memory-fabric");
  let p = resolve(start ?? process.cwd());
  for (;;) {
    if (existsSync(join(p, "core")) && existsSync(join(p, "modules"))) return join(p, "workspaces", "memory-fabric");
    if (existsSync(join(p, "workspaces", "memory-fabric"))) return join(p, "workspaces", "memory-fabric");
    const up = dirname(p);
    if (up === p) return undefined;
    p = up;
  }
}

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export class MemFabClient {
  clientId: string;
  baseUrl: string;
  workspace?: string;
  token?: string;
  timeoutMs: number;
  contextTimeoutMs: number;
  batchSize: number;
  batchMs: number;
  warnings: string[] = [];
  private queue: Json[] = [];
  private counters: Record<string, number> = {};
  private pending = 0;
  private draining: Promise<void> | null = null;
  private waiters: Array<() => void> = [];

  constructor(clientId: string, opts: ClientOptions = {}) {
    this.clientId = clientId;
    this.baseUrl = (opts.baseUrl ?? process.env.MEMFAB_URL ?? DEFAULT_URL).replace(/\/+$/, "");
    this.workspace = opts.workspace ?? findWorkspace();
    this.token = opts.token ?? process.env.MEMFAB_TOKEN ?? this.readToken();
    this.timeoutMs = opts.timeoutMs ?? 2000;
    this.contextTimeoutMs = opts.contextTimeoutMs ?? 5000;
    this.batchSize = opts.batchSize ?? 50;
    this.batchMs = opts.batchMs ?? 100;
  }

  private readToken(): string | undefined {
    if (!this.workspace) return undefined;
    const f = join(this.workspace, "clients", `${this.clientId}.token`);
    return existsSync(f) ? readFileSync(f, "utf-8").trim() : undefined;
  }

  // ---------------------------------------------------------------- http
  async request(method: string, path: string, body?: unknown, timeoutMs?: number, params?: Json): Promise<Json> {
    let url = this.baseUrl + path;
    if (params) {
      const q = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) q.set(k, String(v));
      const s = q.toString();
      if (s) url += "?" + s;
    }
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs ?? this.timeoutMs);
    try {
      const r = await fetch(url, {
        method,
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${this.token ?? ""}` },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctl.signal,
      });
      const text = await r.text();
      const data = text ? JSON.parse(text) : {};
      if (!r.ok) {
        const e = (data && data.error) || {};
        throw new MemFabError(r.status, e.code ?? "http_error", e.message ?? r.statusText, e.details);
      }
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  // ---------------------------------------------------------------- streams
  async openStream(namespace: string, kind: string, extra: Json = {}): Promise<string> {
    const r = await this.request("POST", "/v1/streams", { namespace, kind, ...extra });
    return r.stream_id;
  }

  async closeStream(streamId: string, status = "closed"): Promise<Json> {
    await this.flush();
    return this.request("POST", `/v1/streams/${streamId}/close`, { status });
  }

  // ---------------------------------------------------------------- logging (never throws)
  log(streamId: string, role: string, content = "", opts: { kind?: string; meta?: Json; idemKey?: string; ts?: string } = {}): void {
    try {
      const kind = opts.kind ?? (role === "tool_call" || role === "tool_result" ? role : "message");
      let idem = opts.idemKey;
      if (!idem) {
        const n = (this.counters[streamId] = (this.counters[streamId] ?? 0) + 1);
        idem = `${this.clientId}:${streamId}:${process.pid}:${n}`;
      }
      const ev: Json = { stream_id: streamId, role, kind, content, idem_key: idem };
      if (opts.meta) ev.meta = opts.meta;
      if (opts.ts) ev.ts = opts.ts;
      this.pending += 1;
      this.queue.push(ev);
      if (!this.draining) this.draining = this.drain();
    } catch (e) {
      this.warnings.push(`log failed: ${e}`);
    }
  }

  /** Resolves once every queued event has been delivered or spooled (false on timeout). */
  async flush(timeoutMs = 10000): Promise<boolean> {
    if (this.pending === 0) return true;
    return new Promise<boolean>((resolveFn) => {
      const t = setTimeout(() => resolveFn(false), timeoutMs);
      this.waiters.push(() => {
        clearTimeout(t);
        resolveFn(true);
      });
    });
  }

  private async drain(): Promise<void> {
    try {
      while (this.queue.length) {
        await sleep(this.batchMs);                          // let a burst accumulate: batches of <= batchSize
        const batch = this.queue.splice(0, this.batchSize);
        try {
          await this.sendBatch(batch);
        } finally {
          this.pending -= batch.length;
        }
      }
    } finally {
      this.draining = null;
      const w = this.waiters.splice(0);
      for (const f of w) f();
    }
  }

  private async sendBatch(batch: Json[]): Promise<void> {
    const body = { events: batch };
    for (const delay of [0, 100, 300, 900]) {
      if (delay) await sleep(delay);
      try {
        const r = await this.request("POST", "/v1/events", body);
        const bad = (r.results ?? []).filter((x: Json) => x.status === "error");
        if (bad.length) this.warnings.push(`${bad.length} event(s) rejected: ${bad[0].error}`);
        return;
      } catch (e) {
        if (e instanceof MemFabError && [400, 401, 403, 404, 409, 413, 423].includes(e.status)) {
          this.warnings.push(`log dropped: ${e.message}`);
          return;
        }
      }
    }
    this.spool(body);
  }

  private spool(body: Json): void {
    try {
      if (!this.workspace) {
        this.warnings.push("no workspace to spool into; events dropped");
        return;
      }
      const d = join(this.workspace, "spool");
      mkdirSync(d, { recursive: true });
      const rnd = Math.random().toString(16).slice(2, 10);
      const name = `${this.clientId}-${process.pid}-${String(Date.now()).padStart(13, "0")}${rnd}.jsonl`;
      writeFileSync(join(d, name), JSON.stringify(body) + "\n", "utf-8");
    } catch (e) {
      this.warnings.push(`spool failed: ${e}`);
    }
  }

  // ---------------------------------------------------------------- retrieval
  private clean(o: Json): Json {
    return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined && v !== null));
  }

  context(intent: string, o: { task_id?: string; routine_id?: string; stream_id?: string; budget?: number; scopes?: string[] } = {}): Promise<Json> {
    return this.request("POST", "/v1/context", this.clean({ intent, ...o }), this.contextTimeoutMs);
  }

  recall(query: string, o: Json = {}): Promise<Json> {
    return this.request("POST", "/v1/recall", this.clean({ query, ...o }), this.contextTimeoutMs);
  }

  expand(ident: string, depth = "item"): Promise<Json> {
    return this.request("GET", `/v1/memories/${ident}`, undefined, undefined, { depth });
  }

  remember(namespace: string, subtype: string, text: string, o: Json = {}): Promise<Json> {
    return this.request("POST", "/v1/memories", this.clean({ namespace, subtype, text, ...o }));
  }

  correct(ident: string, newText: string, reason?: string): Promise<Json> {
    return this.request("POST", `/v1/memories/${ident}/correct`, this.clean({ new_text: newText, reason }));
  }

  feedback(used: string[] = [], mentioned: string[] = [], intent = "recall"): Promise<Json> {
    return this.request("POST", "/v1/feedback", { used, mentioned, intent });
  }

  // ---------------------------------------------------------------- tasks
  createTask(namespace: string, title: string, o: Json = {}): Promise<Json> {
    return this.request("POST", "/v1/tasks", { namespace, title, ...o });
  }

  getTask(taskId: string): Promise<Json> {
    return this.request("GET", `/v1/tasks/${taskId}`);
  }

  async listTasks(namespace?: string, status?: string): Promise<Json[]> {
    return (await this.request("GET", "/v1/tasks", undefined, undefined, { namespace, status })).tasks;
  }

  taskOps(taskId: string, ops: Json[], origin?: string): Promise<Json> {
    return this.request("PATCH", `/v1/tasks/${taskId}`, this.clean({ ops, origin }));
  }

  checkpoint(taskId: string, o: { stream_id?: string; note?: string; next_step?: string } = {}): Promise<Json> {
    return this.request("POST", `/v1/tasks/${taskId}/checkpoint`, this.clean(o), this.contextTimeoutMs);
  }

  handoff(taskId: string, toModule: string, note?: string): Promise<Json> {
    return this.request("POST", `/v1/tasks/${taskId}/handoff`, this.clean({ to_module: toModule, from_module: this.clientId, note }), this.contextTimeoutMs);
  }

  getHandoff(handoffId: string): Promise<Json> {
    return this.request("GET", `/v1/handoffs/${handoffId}`);
  }

  // ---------------------------------------------------------------- routines
  routineStart(routineId: string, budget?: number): Promise<Json> {
    return this.request("POST", `/v1/routines/${routineId}/runs`, budget ? { budget } : {}, this.contextTimeoutMs);
  }

  async routineFinish(routineId: string, streamId: string, o: { status?: string; cursor?: Json; carry_over?: unknown[]; summary?: string } = {}): Promise<Json> {
    await this.flush();
    return this.request("POST", `/v1/routines/${routineId}/runs/${streamId}/finish`, this.clean({ status: o.status ?? "ok", cursor: o.cursor ?? {}, carry_over: o.carry_over ?? [], summary: o.summary }));
  }

  health(): Promise<Json> {
    return this.request("GET", "/health");
  }

  async close(): Promise<void> {
    await this.flush(5000);
  }
}
