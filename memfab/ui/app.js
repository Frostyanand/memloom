"use strict";
// Vanilla JS, no build step. Every value from the API is untrusted text: only textContent / setAttribute are used.
const $ = (s, r = document) => r.querySelector(s);
function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") n.className = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k !== null && k !== undefined && k !== false) n.append(k.nodeType ? k : document.createTextNode(String(k)));
  return n;
}
const fill = (n, ...k) => n.replaceChildren(...k.flat().filter(x => x !== null && x !== undefined && x !== false));
const csrf = () => (document.cookie.split("; ").find(c => c.startsWith("memfab_csrf=")) || "").split("=")[1] || "";
async function api(path, opts = {}) {
  const r = await fetch("/ui/api" + path, { credentials: "same-origin", ...opts,
    headers: { "X-CSRF-Token": csrf(), "Content-Type": "application/json", ...(opts.headers || {}) } });
  if (r.status === 401) { showLogin(); throw new Error("signed out"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error((j.error && j.error.message) || r.statusText);
  return j;
}
function showLogin() {
  fill($("#view"), el("div", { class: "empty" }, "Signed out. Run MEMORY_UI.bat (or `memfab ui-code`) to open a new session."));
}
const send = (path, method, body) => api(path, { method, body: body === undefined ? undefined : JSON.stringify(body) });
const btn = (label, fn, cls) => el("button", { class: cls || "", onclick: async ev => {
  const b = ev.currentTarget; b.disabled = true;
  try { await fn(); } catch (e) { alert(e.message); } finally { b.disabled = false; }
} }, label);
const when = s => (s || "").slice(0, 16).replace("T", " ");
const short = id => (id || "").slice(-8);
const meta = (...k) => el("div", { class: "meta" }, k.flat().filter(x => x !== null && x !== undefined && x !== "").map(x => x.nodeType ? x : el("span", {}, String(x))));
const pill = (t, cls) => el("span", { class: "pill " + (cls || "") }, t);

function itemCard(it) {
  const flags = [];
  if (it.status && it.status !== "active") flags.push(pill(it.status, it.status === "disputed" ? "warn" : ""));
  if (it.tier === "pinned") flags.push(pill("pinned"));
  return el("div", { class: "card", onclick: () => openItem(it.mem_id) },
    el("div", {}, it.text),
    meta(pill(it.subtype), pill(it.trust), ...flags, it.namespace, (it.recorded_at || "").slice(0, 10),
       it.score !== undefined ? "score " + Number(it.score).toFixed(2) : null,
       it.channels ? it.channels.join("+") : null, "m:" + short(it.mem_id)));
}

async function openItem(id) {
  const d = $("#drawer");
  d.classList.remove("hidden");
  fill(d, el("div", { class: "empty" }, "loading…"));
  try {
    const [item, ver, raw] = await Promise.all([api("/memory/" + encodeURIComponent(id) + "?depth=item"),
      api("/memory/" + encodeURIComponent(id) + "?depth=versions"), api("/memory/" + encodeURIComponent(id) + "?depth=raw")]);
    fill(d, 
      el("button", { class: "ghost", onclick: () => d.classList.add("hidden") }, "Close"),
      el("h2", {}, "Memory item"), el("div", {}, item.text),
      item.verbatim ? el("pre", {}, item.verbatim) : null,
      meta(pill(item.subtype), pill(item.trust), pill(item.status), pill(item.tier || "hot"), item.namespace),
      itemActions(item, d),
      el("h2", {}, "Versions"),
      el("table", {}, el("tr", {}, el("th", {}, "Status"), el("th", {}, "Text"), el("th", {}, "Recorded")),
        ...(ver.versions || []).map(v => el("tr", {}, el("td", {}, v.status), el("td", {}, v.text), el("td", {}, (v.recorded_at || "").slice(0, 10))))),
      el("h2", {}, "Evidence (raw)"),
      ...((raw.evidence || []).map(e => el("pre", {}, `[${e.role}] ${e.ts}\n${e.text}`))),
      (raw.evidence || []).length ? null : el("div", { class: "empty" }, "No raw evidence recorded."));
  } catch (e) { fill(d, el("div", { class: "err" }, e.message)); }
}

function itemActions(item, d) {
  const id = item.mem_id, again = () => openItem(id);
  const base = "/memory/" + encodeURIComponent(id);
  const note = el("div", { class: "meta" });
  const closure = el("select", {}, ...["", "open", "ongoing", "resolved", "do_not_raise"].map(o => el("option", { value: o }, o || "closure…")));
  closure.addEventListener("change", async () => { if (closure.value) { try { await send(base + "/closure", "POST", { closure_status: closure.value }); again(); } catch (e) { alert(e.message); } } });
  const corr = el("input", { placeholder: "corrected statement (8-400 chars)", size: 48 });
  return el("div", { class: "actions" },
    item.tier === "pinned" ? btn("Unpin", async () => { await send(base + "/unpin", "POST", {}); again(); }) : btn("Pin", async () => { await send(base + "/pin", "POST", {}); again(); }),
    item.status === "suppressed" ? btn("Unsuppress", async () => { await send(base + "/unsuppress", "POST", {}); again(); }) : btn("Suppress", async () => { await send(base + "/suppress", "POST", {}); again(); }),
    (item.status === "disputed" || item.status === "tentative") ? btn("Accept", async () => { await send(base + "/decide", "POST", { action: "accept" }); again(); }) : null,
    closure, el("div", {}, corr, btn("Correct", async () => { await send(base + "/correct", "POST", { new_text: corr.value }); d.classList.add("hidden"); })),
    btn("Erase…", () => eraseFlow(id, d), "danger"), note);
}

async function eraseFlow(id, d) {
  const pv = await api("/memory/" + encodeURIComponent(id) + "/erase-preview");
  const typed = prompt(`Erase ${pv.items} memory item(s), ${pv.raw_events} raw event(s) and ${pv.summaries} summary(ies) for good?\nThis cannot be undone. Type "erase" to confirm.`);
  if (typed !== "erase") return;
  const r = await send("/memory/" + encodeURIComponent(id) + "?confirm=erase", "DELETE");
  d.classList.add("hidden");
  alert(`Erased ${r.erased.length} item(s); ${r.raw_spans_erased} raw line(s) overwritten.`);
  route();
}

const pages = {
  async search(view) {
    const q = el("input", { type: "search", placeholder: "Ask memory…", id: "q" });
    const ns = el("input", { placeholder: "namespace (e.g. dev/*)", id: "ns", size: 18 });
    const mk = (id, opts) => el("select", { id }, ...opts.map(o => el("option", { value: o }, o || id)));
    const typ = mk("type", ["", "fact", "event", "procedure", "plan", "personal"]);
    const sta = mk("status", ["", "active", "tentative", "disputed", "superseded", "suppressed", "tombstoned"]);
    const tru = mk("trust", ["", "S0", "S1", "S2", "S3"]);
    const out = el("div", {});
    const run = async () => {
      const p = new URLSearchParams({ q: q.value, namespace: ns.value, type: typ.value, status: sta.value, trust: tru.value });
      fill(out, el("div", { class: "empty" }, "searching…"));
      try {
        const r = await api("/search?" + p);
        const nodes = r.items.map(itemCard);
        if (r.raw && r.raw.length) nodes.push(el("h2", {}, "Recent, not yet digested"), ...r.raw.map(x => el("div", { class: "card" }, x.text, meta(x.mem_id))));
        fill(out, ...(nodes.length ? nodes : [el("div", { class: "empty" }, "Nothing found.")]));
      } catch (e) { fill(out, el("div", { class: "err" }, e.message)); }
    };
    q.addEventListener("keydown", e => { if (e.key === "Enter") run(); });
    fill(view, el("div", { class: "bar" }, q, ns, typ, sta, tru, el("button", { onclick: run }, "Search")), out);
    run();
  },
  async timeline(view) {
    const r = await api("/timeline?days=60");
    const nodes = [];
    for (const d of r.days) nodes.push(el("div", { class: "day" }, d.date), ...d.items.map(itemCard));
    if (r.streams.length) {
      nodes.push(el("h2", {}, "Sessions"));
      for (const s of r.streams) nodes.push(el("div", { class: "card" }, el("div", {}, s.title || s.kind),
        s.gist ? meta(s.gist) : null,
        meta(pill(s.status), s.namespace, (s.opened_at || "").slice(0, 16), s.last_seq + " events")));
    }
    fill(view, ...(nodes.length ? nodes : [el("div", { class: "empty" }, "Nothing recorded yet.")]));
  },
  async tasks(view) {
    const r = await api("/tasks");
    if (!r.tasks.length) return fill(view, el("div", { class: "empty" }, "No tasks yet."));
    fill(view, ...r.tasks.map(t => el("div", { class: "card", onclick: () => openTask(t.task_id) },
      el("div", {}, t.title), meta(pill(t.status), t.namespace, t.task_id, (t.updated_at || "").slice(0, 16)))));
  },
  async routines(view) {
    const r = await api("/routines");
    if (!r.routines.length) return fill(view, el("div", { class: "empty" }, "No routines yet."));
    fill(view, ...r.routines.map(t => {
      const ta = el("textarea", { rows: 4, cols: 70 }); ta.value = t.global_instructions || "";
      return el("div", { class: "card" }, el("div", {}, t.title), meta(pill(t.last_status || "never run"), t.schedule, "runs " + t.run_count, when(t.last_run_at)),
        t.carry_over.length ? meta("carry-over: " + t.carry_over.map(c => c.text).join(" | ")) : null,
        meta("cursor " + JSON.stringify(t.cursor)), el("h2", {}, "Global instructions"), ta,
        btn("Save", async () => { await send("/routines/" + encodeURIComponent(t.routine_id), "PUT", { global_instructions: ta.value }); }));
    }));
  },
  async review(view) {
    const r = await api("/review");
    const act = (rid, a) => btn(a[0].toUpperCase() + a.slice(1), async () => { await send("/review/" + encodeURIComponent(rid), "POST", { action: a }); route(); });
    const nodes = [el("h2", {}, "Needs a decision")];
    for (const x of r.review) nodes.push(el("div", { class: "card" }, el("div", {}, x.summary), meta(pill(x.kind), when(x.created_at)),
      ...x.refs.map(m => el("pre", {}, `${m.status} · ${m.trust} · ${m.namespace}\n${m.text}`)), act(x.review_id, "accept"), act(x.review_id, "reject"), act(x.review_id, "dismiss")));
    if (!r.review.length) nodes.push(el("div", { class: "empty" }, "Nothing waiting."));
    nodes.push(el("h2", {}, "Disputed items"), ...(r.disputed.length ? r.disputed.map(itemCard) : [el("div", { class: "empty" }, "None.")]));
    nodes.push(el("h2", {}, "Tentative profile facts"), ...(r.tentative.length ? r.tentative.map(itemCard) : [el("div", { class: "empty" }, "None.")]));
    nodes.push(el("h2", {}, "Sleep runs"));
    for (const run of r.runs) nodes.push(el("div", { class: "card", onclick: () => openRun(run.run_id) }, el("div", {}, run.run_id),
      meta(pill(run.status), when(run.started_at), run.abort_reason)));
    fill(view, ...nodes);
  },
  async pins(view) {
    const r = await api("/blocks");
    const nodes = [el("h2", {}, "Blocks (versioned; locked ones change only here)")];
    for (const b of r.blocks) {
      const ta = el("textarea", { rows: 4, cols: 70 }); ta.value = b.text;
      nodes.push(el("div", { class: "card" }, el("div", {}, `${b.scope} / ${b.label}`), meta(b.locked ? pill("locked") : null, b.vault ? pill("vault") : null, "v" + b.version, b.updated_by, when(b.updated_at)),
        ta, btn("Save", async () => { await send("/blocks/" + encodeURIComponent(b.block_id), "PUT", { text: ta.value }); route(); }),
        btn("History", async () => { const h = await api("/blocks/" + encodeURIComponent(b.block_id) + "/history"); alert(h.history.map(x => `v${x.version} ${x.updated_by} ${when(x.updated_at)}\n${x.text}`).join("\n---\n")); })));
    }
    nodes.push(el("h2", {}, "Pinned memories"), ...(r.pins.length ? r.pins.map(itemCard) : [el("div", { class: "empty" }, "No pinned memories.")]));
    fill(view, ...nodes);
  },
  async tags(view) {
    const [t, e] = await Promise.all([api("/tags"), api("/entities")]);
    const nodes = [el("h2", {}, "Tags")];
    for (const x of t.tags) {
      const into = el("input", { placeholder: "merge into…", size: 14 }), nn = el("input", { placeholder: "rename to…", size: 14 });
      nodes.push(el("div", { class: "card" }, el("div", {}, x.tag), meta(pill(x.status), x.parent ? "parent " + x.parent : null, "used " + x.usage, x.merged_into ? "→ " + x.merged_into : null),
        x.status === "proposed" ? btn("Accept", async () => { await send("/tags/" + encodeURIComponent(x.tag) + "/accept", "POST", {}); route(); }) : null,
        x.status !== "merged" ? [into, btn("Merge", async () => { await send("/tags/" + encodeURIComponent(x.tag) + "/merge", "POST", { into: into.value }); route(); }), nn,
          btn("Rename", async () => { await send("/tags/" + encodeURIComponent(x.tag) + "/rename", "POST", { new_name: nn.value }); route(); })] : null));
    }
    nodes.push(el("h2", {}, "Entities"));
    for (const x of e.entities) {
      const into = el("input", { placeholder: "merge into entity id…", size: 22 }), al = el("input", { placeholder: "add alias…", size: 14 });
      nodes.push(el("div", { class: "card" }, el("div", {}, x.name), meta(pill(x.kind), x.namespace, x.items + " items", x.aliases.length ? "aka " + x.aliases.join(", ") : null, x.entity_id),
        x.description ? meta(x.description) : null, al, btn("Add alias", async () => { await send("/entities/" + encodeURIComponent(x.entity_id) + "/edit", "POST", { alias: al.value }); route(); }),
        into, btn("Merge", async () => { await send("/entities/" + encodeURIComponent(x.entity_id) + "/merge", "POST", { into: into.value }); route(); })));
    }
    fill(view, ...nodes);
  },
  async privacy(view) {
    const p = await api("/privacy");
    const nodes = [el("h2", {}, "Buddy vault"), el("div", { class: "card" }, el("div", {}, "State: " + p.vault.state), p.vault.last_error ? meta(p.vault.last_error) : null,
      p.vault.state === "unlocked" ? btn("Lock", async () => { await send("/privacy/vault/lock", "POST", {}); route(); }) : null,
      p.vault.state === "locked" ? btn("Unlock", async () => { await send("/privacy/vault/unlock", "POST", {}); route(); }) : null)];
    nodes.push(el("h2", {}, "Life bridge (what may be copied into your life memory)"));
    for (const k of p.bridge.all_kinds) { const on = p.bridge.source_kinds.includes(k);
      nodes.push(el("div", { class: "card" }, el("div", {}, "stream kind: " + k), meta(pill(on ? "on" : "off")),
        btn(on ? "Turn off" : "Turn on", async () => { await send("/privacy/bridge", "POST", { kind: k, kind_enabled: !on }); route(); }))); }
    for (const m of p.bridge.modules) nodes.push(el("div", { class: "card" }, el("div", {}, "module: " + m.module), meta(pill(m.enabled ? "on" : "off")),
      btn(m.enabled ? "Turn off" : "Turn on", async () => { await send("/privacy/bridge", "POST", { module: m.module, enabled: !m.enabled }); route(); })));
    nodes.push(meta("never bridged: " + p.bridge.excluded_namespaces.join(", ")));
    nodes.push(el("h2", {}, "Clients and scopes"));
    for (const c of p.clients) nodes.push(el("div", { class: "card" }, el("div", {}, c.client_id), meta(c.revoked ? pill("revoked", "warn") : null, "read " + c.read.join(", "), "write " + c.write.join(", ")),
      c.revoked || c.client_id === "ui" ? null : btn("Revoke token", async () => { if (confirm("Revoke " + c.client_id + "?")) { await send("/privacy/clients/" + encodeURIComponent(c.client_id) + "/revoke", "POST", {}); route(); } })));
    nodes.push(el("h2", {}, "Cloud egress log (latest first)"));
    nodes.push(...(p.egress.length ? p.egress.slice(0, 50).map(x => meta(x.ts, x.decision || x.allowed, x.kind, x.reason)) : [el("div", { class: "empty" }, "Nothing has left this device.")]));
    fill(view, ...nodes);
  },
  async health(view) {
    const r = await api("/health");
    const ev = await api("/evals");
    const h = r.health || {};
    const stat = (k, v) => el("div", { class: "stat" }, el("b", {}, v), el("span", {}, k));
    fill(view, 
      el("h2", {}, "State"),
      el("div", { class: "grid" }, stat("worker", h.worker), stat("gears", (h.gear_available || []).join(",")),
        stat("embedder", h.embedder), stat("embed pending", h.embed_pending), stat("backlog tokens", h.backlog_tokens),
        stat("Core", JSON.stringify(h.core && h.core.state !== undefined ? h.core.state : h.core || "n/a"))),
      el("h2", {}, "Counts"),
      el("div", { class: "grid" }, ...Object.entries(r.counts).map(([k, v]) => stat(k, v))),
      el("h2", {}, "Latency (ms)"),
      el("pre", {}, JSON.stringify(r.metrics, null, 2)),
      el("h2", {}, "Evaluation"),
      ev.running ? el("div", { class: "empty" }, "An evaluation is running…") : null,
      el("div", { class: "bar" }, btn("Run QA / ABS / ACL", async () => { await send("/evals/run", "POST", { suites: ["QA", "ABS", "ACL"] }); route(); }),
        btn("Reindex", async () => { const x = await send("/reindex", "POST", {}); alert("embedded " + x.main.embedded); route(); })),
      el("table", {}, el("tr", {}, el("th", {}, "Suite"), el("th", {}, "When"), el("th", {}, "Result"), el("th", {}, "Metrics")),
        ...ev.results.slice(0, 40).map(x => el("tr", {}, el("td", {}, x.suite), el("td", {}, when(x.run_at)),
          el("td", {}, x.passed === null ? "n/a" : x.passed ? "pass" : "FAIL"), el("td", {}, JSON.stringify(x.metrics))))));
  },
};

async function openRun(id) {
  const d = $("#drawer");
  d.classList.remove("hidden");
  try {
    const r = await api("/runs/" + encodeURIComponent(id) + "/diff");
    fill(d, el("button", { class: "ghost", onclick: () => d.classList.add("hidden") }, "Close"), el("h2", {}, "Run " + id),
      meta(pill(r.run.status), when(r.run.started_at), r.run.abort_reason),
      el("table", {}, el("tr", {}, el("th", {}, "Table"), el("th", {}, "Change"), el("th", {}, "Rows")), ...r.counts.map(c => el("tr", {}, el("td", {}, c.tbl), el("td", {}, c.op), el("td", {}, c.n)))),
      el("h2", {}, "Memory changes"), ...r.sample.map(s => el("pre", {}, `${s.op} ${s.mem_id}\n${s.before ? "- " + s.before + "\n" : ""}${s.after ? "+ " + s.after : ""}`)),
      r.run.status === "committed" ? btn("Revert this run", async () => { if (confirm("Revert everything this run changed?")) { await send("/runs/" + encodeURIComponent(id) + "/revert", "POST", {}); d.classList.add("hidden"); route(); } }, "danger") : null);
  } catch (e) { fill(d, el("div", { class: "err" }, e.message)); }
}

async function openTask(id) {
  const d = $("#drawer");
  d.classList.remove("hidden");
  try {
    const t = await api("/tasks/" + encodeURIComponent(id));
    fill(d, 
      el("button", { class: "ghost", onclick: () => d.classList.add("hidden") }, "Close"),
      el("h2", {}, t.title), meta(pill(t.status), t.namespace, t.task_id),
      t.intent ? el("div", {}, t.intent) : null,
      el("h2", {}, "Plan"),
      ...(t.plan || []).map(s => el("div", {}, (s.status === "done" ? "☑ " : s.step_id === t.current_step ? "▶ " : "☐ ") + s.title)),
      el("h2", {}, "Todos"), ...(t.todos || (t.items || []).filter(x => x.kind === "todo" || x.kind === "next_step")).map(x => el("div", {}, (x.status === "done" ? "☑ " : "☐ ") + x.text)),
      el("h2", {}, "Blockers"), ...(t.blockers || (t.items || []).filter(x => x.kind === "blocker")).map(x => el("div", {}, x.text || JSON.stringify(x))),
      el("h2", {}, "Open errors"), ...(t.open_errors || []).map(x => el("pre", {}, x.first_line || x.signature || x.signature_text || x.error_text || JSON.stringify(x))),
      el("h2", {}, "Files touched"), ...(t.artifacts || t.files || []).map(a => meta(a.path + " · " + (a.action || ""))),
      el("h2", {}, "Handoffs"), ...(t.handoffs || []).map(x => meta(`${x.from_module} → ${x.to_module} ${x.note || ""}`)));
  } catch (e) { fill(d, el("div", { class: "err" }, e.message)); }
}

async function route() {
  const page = (location.hash || "#search").slice(1) || "search";
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("on", a.dataset.page === page));
  $("#drawer").classList.add("hidden");
  const view = $("#view");
  fill(view, el("div", { class: "empty" }, "loading…"));
  try { await api("/me"); await (pages[page] || pages.search)(view); }
  catch (e) { if (e.message !== "signed out") fill(view, el("div", { class: "err" }, e.message)); }
}
$("#logout").addEventListener("click", async () => { try { await api("/logout", { method: "POST" }); } catch (_) {} showLogin(); });
window.addEventListener("hashchange", route);
route();
