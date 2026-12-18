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
      el("h2", {}, "Versions"),
      el("table", {}, el("tr", {}, el("th", {}, "Status"), el("th", {}, "Text"), el("th", {}, "Recorded")),
        ...(ver.versions || []).map(v => el("tr", {}, el("td", {}, v.status), el("td", {}, v.text), el("td", {}, (v.recorded_at || "").slice(0, 10))))),
      el("h2", {}, "Evidence (raw)"),
      ...((raw.evidence || []).map(e => el("pre", {}, `[${e.role}] ${e.ts}\n${e.text}`))),
      (raw.evidence || []).length ? null : el("div", { class: "empty" }, "No raw evidence recorded."));
  } catch (e) { fill(d, el("div", { class: "err" }, e.message)); }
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
  async health(view) {
    const r = await api("/health");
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
      el("pre", {}, JSON.stringify(r.metrics, null, 2)));
  },
};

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
      el("h2", {}, "Todos"), ...(t.todos || []).map(x => el("div", {}, (x.status === "done" ? "☑ " : "☐ ") + x.text)),
      el("h2", {}, "Blockers"), ...(t.blockers || []).map(x => el("div", {}, x.text || JSON.stringify(x))),
      el("h2", {}, "Open errors"), ...(t.open_errors || []).map(x => el("pre", {}, x.signature_text || x.error_text || JSON.stringify(x))),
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
