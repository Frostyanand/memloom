import { MemFabClient, MemFabError } from "../../clients/typescript/memfab-client.ts";

const out: Record<string, unknown> = {};
const mf = new MemFabClient("Portable_Agentic-dev-kit");
out.health = (await mf.health()).ok;
const st = await mf.openStream("dev/ts", "coding_session", { title: "ts smoke" });
for (let i = 0; i < 120; i++) mf.log(st, "user", `message number ${i} about the TypeScript exporter`);
mf.log(st, "tool_call", "", { meta: { tool_name: "write", tool_call_id: "c1", args: { path: "a.ts" } } });
mf.log(st, "user", "retry me", { idemKey: "fixed-key" });
mf.log(st, "user", "retry me", { idemKey: "fixed-key" });                 // duplicate: stored once
out.flushed = await mf.flush();
const m = await mf.remember("dev/ts", "decision", "We decided to use a TypeScript client for the exporter.");
out.remembered = typeof m.mem_id === "string";
const rec = await mf.recall("what did we decide for the exporter");
out.recall_hit = JSON.stringify(rec).includes("TypeScript client");
const task = await mf.createTask("dev/ts", "TS exporter", { task_id: "tk_ts" });
const ctx = await mf.context("resume_task", { task_id: "tk_ts" });
out.context = typeof ctx.packet_text === "string";
try { await mf.expand("mem_doesnotexist"); out.error = "no throw"; } catch (e) { out.error = e instanceof MemFabError ? e.status : String(e); }
await mf.closeStream(st);
// down server -> log never throws and the batch is spooled to disk
const dead = new MemFabClient("Portable_Agentic-dev-kit", { baseUrl: "http://127.0.0.1:9", timeoutMs: 300 });
dead.log(st, "user", "while the server is down");
out.dead_flushed = await dead.flush(15000);
out.dead_warnings = dead.warnings.length;
console.log("RESULT " + JSON.stringify(out));
