"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const LEVEL = { info: ["·", "info"], warning: ["▲", "warning"], error: ["✕", "error"] };
const OUTCOME = { ok: "done", error: "error", client_gone: "client left", cancelled: "cancelled", expired: "timed out" };
const STATE = { loaded: "loaded", loading: "loading", unloading: "unloading", unloaded: "unloaded", unavailable: "unavailable" };
let S = null, skew = 0, timer = 0;

// ---- formatting
const nf = (n, d = 0) => n == null ? "–" : n.toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: d });
const short = (n) => n == null ? "–" : n >= 1e6 ? nf(n / 1e6, 1) + "M" : n >= 1e4 ? nf(n / 1e3) + "K" : nf(n);
const gb = (b, d = 1) => nf(b / 2 ** 30, d);
const size = (b) => b == null ? "" : b >= 1e6 ? nf(b / 1e6, 1) + " MB" : nf(Math.max(1, b / 1e3)) + " KB";
function dur(s) {
  if (s == null) return "–";
  s = Math.max(0, s);
  if (s < 9.95) return nf(s, 1) + " s";
  s = Math.round(s);
  if (s < 60) return s + " s";
  if (s < 3600) return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  return `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min`;
}
const clock = (t) => new Date(t * 1000).toLocaleTimeString("en-GB");
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const now = () => Date.now() / 1000 + skew;
// Times that run are elements of their own, so that the text around them stays put and buttons stay clickable.
const since = (t) => `<span class="num" data-since="${t}">${dur(now() - t)}</span>`;
const until = (t) => `<span class="num" data-until="${t}">${dur(t - now())}</span>`;
function tick() {
  for (const e of document.querySelectorAll("[data-since]")) e.textContent = dur(Math.floor(now() - e.dataset.since));
  for (const e of document.querySelectorAll("[data-until]")) e.textContent = dur(Math.ceil(e.dataset.until - now()));
}
const last = new Map();
function put(id, html) { if (last.get(id) !== html) { last.set(id, html); $(id).innerHTML = html; } }

// A model keeps its color: the slot is its place in the config. The first five can be told apart in
// any pairing, also by the color-blind. Past eight, neutral; the name is always beside it.
const color = (id) => { const i = S.models.findIndex((m) => m.id === id); return i >= 0 && i < 8 ? `var(--s${i})` : "var(--ink2)"; };
const name = (id) => S.models.find((m) => m.id === id)?.name ?? id;
const dot = (id) => `<span class="dot" style="--c:${color(id)}"></span>`;
const model = (id) => `${dot(id)} ${esc(name(id))}`;

// ---- requests to the server
async function api(path, method = "GET") {
  const headers = { "Content-Type": "application/json" }, key = localStorage.getItem("inferry-key");
  if (key) headers.Authorization = `Bearer ${key}`;
  const r = await fetch(path, { method, headers, body: method === "POST" ? "{}" : undefined });
  if (r.status === 401) { if (!$("login").open) $("login").showModal(); throw new Error("a key is required"); }
  const body = await r.json();
  if (!r.ok) throw new Error(body.error?.message ?? r.status);
  return body;
}
function banner(text) { $("banner").hidden = !text; if ($("banner").textContent !== text) $("banner").textContent = text; }

// ---- what is going on
function hold() {
  const g = S.gpu, o = g.owner && name(g.owner), t = g.hold_until ? until(g.hold_until) : "";
  switch (g.hold) {
    case "paused": return "Paused: requests wait in the queue, VRAM is free for other programs.";
    case "reload": return "New configuration: it takes effect once the running requests finish. Waiting requests keep their places.";
    case "stopping": return "Inferry is stopping: the running requests finish first.";
    case "manual": return "Model change requested from the dashboard: finishing the running requests.";
    case "cooldown": return `Load failed. Next attempt in ${t}.`;
    case "grace": return `Another model is waiting. ${esc(o)} accepts its own new requests for another ${t}, then gives way.`;
    case "residency": return `Another model is waiting. ${esc(o)} was loaded recently; the earliest change is in ${t}.`;
    case "linger": return `Another model is waiting. If ${esc(o)} gets no new requests, the change is in ${t}.`;
    case "priority": return `A lower-priority model is waiting. Its turn comes when ${esc(o)} is idle, or in ${t} at the latest.`;
    case "batch": return `Another model is waiting. ${esc(o)} will first serve the requests it was loaded for.`;
    case "draining": return `${esc(o)} takes no new requests: the running ones finish, then the model changes.`;
  }
  return "";
}

function running(j) {
  const L = S.gpu.live, own = j.model === S.gpu.owner && S.running.filter((x) => x.model === j.model).length === 1;
  let text = "", bar = "";
  if (own && L.state === "reading") {
    const p = L.prompt_total && L.prompt_read != null ? L.prompt_read / L.prompt_total : null;
    text = `reading prompt${L.prompt_total ? `: ${p == null ? "" : short(L.prompt_read) + " of "}${short(L.prompt_total)} tokens` : ""}`;
    if (p != null) bar = `<div class="bar" style="--c:${color(j.model)}"><i style="width:${(100 * p).toFixed(1)}%"></i></div>`;
  } else if (own && L.state === "transcribing") {
    const p = L.audio_total ? Math.min(1, (L.audio_done || 0) / L.audio_total) : null;
    text = `transcribing${p == null ? "" : `: ${dur(L.audio_done || 0)} of ${dur(L.audio_total)}`}`;
    if (p != null) bar = `<div class="bar" style="--c:${color(j.model)}"><i style="width:${(100 * p).toFixed(1)}%"></i></div>`;
  } else {
    const n = own && L.generated ? L.generated : j.output;
    text = n ? `generating: ${nf(n)} tokens${own && L.tok_s ? `, ${nf(L.tok_s, 1)} tok/s` : ""}` : "processing";
  }
  return `<div class="req"><span class="pos" aria-hidden="true">▶</span><span class="who">${esc(j.client)} <span class="muted">${esc(j.path)}${j.model !== S.gpu.owner ? ` · ${esc(name(j.model))}` : ""}</span></span>
    <span class="t">${since(j.started)}</span>${cancel(j, "Stop")}<span class="wide muted">${j.cancelled ? "stopping" : text}</span>${bar}</div>`;
}
const cancel = (j, label) => `<button class="btn small" data-post="/api/requests/${esc(j.id)}/cancel" ${j.cancelled ? "disabled" : ""}>${label}</button>`;

function renderNow() {
  const g = S.gpu;
  let h = "";
  if (!g.owner) {
    h = `<div class="owner"><strong>${S.paused ? "Paused" : "GPU is free"}</strong></div>
      <p class="why muted">${hold() || "A model will load when the first request arrives."}</p>`;
  } else {
    const busy = S.running.some((j) => j.model === g.owner);
    const word = { loading: "loading", unloading: "unloading" }[g.phase]
      ?? (g.draining ? "finishing" : busy || g.live.state !== "idle" ? "working" : "idle");
    h = `<div class="owner">${dot(g.owner)}<strong>${esc(name(g.owner))}</strong><span class="pill">${word}</span></div>`;
    if (g.phase === "loading") {
      const est = g.load_estimate_s;
      h += `<p class="why muted">Loading for ${since(g.since)}${est ? `, usually takes ${dur(est)}` : ""}.</p>`;
      if (est) h += `<div class="bar" style="--c:${color(g.owner)}"><i data-progress="${g.since},${est}"></i></div>`;
    } else if (g.phase === "ready") {
      const outside = !busy && g.live.state !== "idle" ? " The engine is busy with a request that bypassed Inferry." : "";
      h += `<p class="why muted">${hold() || (g.idle_unload_at ? `In memory for ${since(g.since)}. Without new requests it unloads in ${until(g.idle_unload_at)}.` : `In memory for ${since(g.since)}.`)}${outside}</p>`;
    } else h += `<p class="why muted">Releasing VRAM.</p>`;
  }
  if (g.problem) h += `<p class="why"><span aria-hidden="true">▲</span> ${esc(g.problem)}</p>`;
  if (S.running.length) h += `<div style="margin-top:12px">${S.running.map(running).join("")}</div>`;
  put("now", h);
}

function renderQueue() {
  const n = S.turns.reduce((a, t) => a + t.jobs.length, 0);
  const oldest = Math.min(...S.turns.flatMap((t) => t.jobs.map((j) => j.arrived)));
  put("qsum", n ? `${plural(n, "request")}, longest wait ${since(oldest)}` : "");
  let pos = 0;
  put("queue", !n ? `<div class="empty">Nothing is waiting</div>` : S.turns.map((t, i) => {
    // The forecast moves by fractions of a second at every poll: round it, or the rows would be rebuilt under the mouse.
    const when = t.starts == null ? "" : `<span class="muted" title="Estimated from average request and load times">≈ in ${until(Math.round(t.starts / 5) * 5)}</span>`;
    const load = t.needs_load ? `<span class="muted">${S.gpu.owner === t.model && S.gpu.phase === "loading" ? "loading" : `needs loading${t.load_s ? `, about ${dur(t.load_s)}` : ""}`}</span>` : `<span class="muted">already in memory</span>`;
    return `<div class="turn" style="--c:${color(t.model)}"><h3>${esc(name(t.model))} ${load} ${when}</h3>${t.jobs.slice(0, 25).map((j) => `
      <div class="req"><span class="pos num">${++pos}</span><span class="who">${esc(j.client)} <span class="muted">${esc(j.path)}${j.stream ? " · stream" : ""}${j.bytes ? " · " + size(j.bytes) : ""}</span></span>
      <span class="t">${since(j.arrived)}</span>${cancel(j, "Remove")}</div>`).join("")}${t.jobs.length > 25 ? (pos += t.jobs.length - 25, `<div class="more muted">and ${t.jobs.length - 25} more</div>`) : ""}</div>`;
  }).join(""));
}

// ---- the server
const charts = {};
function spark(id, values, max, unit) {
  const w = 120, h = 34, n = 150, v = values.slice(-n);
  charts[id] = { v, unit };
  const x = (i) => w - (v.length - 1 - i) * w / (n - 1), y = (a) => h - 2 - (h - 4) * Math.min(1, a / max);
  const pts = v.map((a, i) => a == null ? "" : `${x(i).toFixed(1)},${y(a).toFixed(1)}`).filter(Boolean);
  return `<svg viewBox="0 0 ${w} ${h}" data-spark="${id}" role="img" aria-label="last 5 minutes"><line x1="0" x2="${w}" y1="${h - 1}" y2="${h - 1}" stroke="var(--line)"/>
    <polyline points="${pts.join(" ")}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round"/><line class="cross" y1="0" y2="${h}" stroke="var(--ink2)" visibility="hidden"/></svg>`;
}
function renderHardware() {
  const H = S.hardware.history, h = H.at(-1) ?? {}, P = S.hardware.processes;
  const tile = (label, value, unit, key, max, f = (x) => x) => value == null ? "" :
    `<div class="tile"><span class="label">${label}</span><b class="num">${value} <small>${unit}</small></b>${spark(key, H.map((s) => s[key] == null ? null : f(s[key])), max, unit.split(" ")[0])}</div>`;
  let v = "";
  if (h.vram_total) {
    const big = P.filter((p) => p.mem > 64 << 20).slice(0, 4), shown = big.reduce((a, p) => a + p.mem, 0), rest = Math.max(0, h.vram_used - shown);
    const parts = [...big.map((p) => [p.name, p.mem, "process " + p.pid]), ["other and driver", rest, ""]].filter((p) => p[1] > 0);
    const shade = (i) => `color-mix(in srgb, var(--accent) ${100 - i * 20}%, var(--card))`;
    v = `<section class="card"><div class="head"><h2>VRAM</h2><span class="muted num">${gb(h.vram_total - h.vram_used)} GB free</span></div>
      <b class="num" style="font-size:26px">${gb(h.vram_used)} <small class="muted">of ${gb(h.vram_total)} GB</small></b>
      <div class="vram">${parts.map((p, i) => `<i style="width:${(100 * p[1] / h.vram_total).toFixed(1)}%;background:${shade(i)}" data-tip="${esc(p[0])}\n${gb(p[1], 2)} GB"></i>`).join("")}</div>
      <ul class="plist">${parts.map((p, i) => `<li title="${esc(p[2])}"><span class="dot" style="--c:${shade(i)}"></span><span>${esc(p[0])}</span><span class="num">${gb(p[1])} GB</span></li>`).join("")}</ul></section>`;
  } else v = `<section class="card"><h2>GPU</h2><p class="muted">No readings: ${esc(S.hardware.error)}</p></section>`;
  const ramMax = h.ram_total / 2 ** 30;
  put("hw", v + `<section class="card">` +
    tile(esc(S.hardware.static.gpu ?? "GPU"), h.gpu == null ? null : nf(h.gpu), "%", "gpu", 100) +
    tile("GPU temperature", h.temp == null ? null : nf(h.temp), "°C", "temp", 100) +
    tile("GPU power", h.power == null ? null : nf(h.power), `W of ${nf(h.power_limit)}`, "power", h.power_limit || 300) +
    tile("RAM", h.ram_used == null ? null : gb(h.ram_used, 0), `GB of ${nf(ramMax)}`, "ram_used", ramMax, (x) => x / 2 ** 30) +
    tile("CPU", h.cpu == null ? null : nf(h.cpu), "%", "cpu", 100) + `</section>`);
}

function renderTimeline() {
  const W = S.window_s, t1 = S.now, t0 = t1 - W, pct = (t) => (100 * (Math.max(t, t0) - t0) / W).toFixed(2);
  const spans = S.spans.map((s, i) => ({ ...s, end: i === S.spans.length - 1 && S.gpu.owner === s.model && S.gpu.phase !== "empty" && s.ok == null ? t1 : s.t1 }));
  const seen = S.models.filter((m) => spans.some((s) => s.model === m.id));
  put("legend", seen.length ? seen.map((m) => `<span>${model(m.id)}</span>`).join("") + `<span>pale: loading</span>` : "");
  const marks = [];
  for (let i = 0; i <= 6; i++) marks.push(`<span style="left:${i * 100 / 6}%">${new Date((t0 + i * W / 6) * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}</span>`);
  put("timeline", `<div class="lane" role="img" aria-label="Which model held the GPU">${spans.map((s) => {
    const kind = s.kind === "load" ? (s.ok === 0 ? "failed to load" : "loading") : "in memory";
    return `<i class="${s.kind}${s.ok === 0 ? " fail" : ""}" style="--c:${color(s.model)};left:${pct(s.t0)}%;width:${(pct(s.end) - pct(s.t0)).toFixed(2)}%" data-tip="${esc(name(s.model))}: ${kind}\n${clock(s.t0)} – ${clock(s.end)}\n${dur(s.end - s.t0)}"></i>`;
  }).join("")}</div><div class="axis">${marks.join("")}</div>`);
}

function renderTables() {
  put("models", `<thead><tr><th>Model</th><th>State</th><th class="r">Waiting</th><th class="r">Priority</th><th class="r">Load time</th><th class="r">Requests</th><th class="r">Avg wait</th><th class="r">Tokens in</th><th class="r">Tokens out</th><th class="r">Tok/s</th><th></th></tr></thead><tbody>` +
    S.models.map((m) => {
      const d = m.day ?? {}, off = m.up === false && m.engine !== "openai" ? "server is not running" : "";
      const act = !m.gpu ? "" : m.state === "loaded" ? `<button class="btn small" data-post="/api/models/${encodeURIComponent(m.id)}/unload">Unload</button>`
        : m.state === "unloaded" ? `<button class="btn small" data-post="/api/models/${encodeURIComponent(m.id)}/load" ${S.paused ? "disabled" : ""}>Load</button>` : "";
      return `<tr><td>${model(m.id)}<small>${esc(m.id)} · ${esc(m.engine)}${m.gpu ? "" : " · no GPU"}</small></td>
        <td>${STATE[m.state]}<small>${m.cooldown_until ? `retry in ${until(m.cooldown_until)}` : off}</small></td><td class="r">${m.queued || "–"}</td><td class="r">${m.priority}</td>
        <td class="r">${m.load_s ? dur(m.load_s) : "–"}</td><td class="r">${nf(d.requests ?? 0)}${d.errors ? `<small class="err">errors: ${d.errors}</small>` : ""}</td>
        <td class="r">${dur(d.wait_avg)}<small>${d.wait_max ? "max " + dur(d.wait_max) : ""}</small></td>
        <td class="r">${short(d.prompt_tokens)}<small>${d.cached_tokens ? nf(100 * d.cached_tokens / d.prompt_tokens) + "% cached" : ""}</small></td><td class="r">${short(d.output_tokens)}</td><td class="r">${nf(d.tok_s, 1)}</td><td class="r">${act}</td></tr>`;
    }).join("") + "</tbody>");
  put("recent", !S.recent.length ? `<tbody><tr><td class="muted">No requests yet</td></tr></tbody>` :
    `<thead><tr><th>Time</th><th>Model</th><th>Client</th><th>Result</th><th class="r">Waited</th><th class="r">First token</th><th class="r">Run time</th><th class="r">In</th><th class="r">Out</th><th class="r">Tok/s</th></tr></thead><tbody>` +
    S.recent.map((r) => `<tr><td class="num">${clock(r.t)}</td><td>${model(r.model)}</td><td>${esc(r.client)}</td><td class="${r.outcome === "error" ? "err" : ""}" title="${esc(r.error)}">${OUTCOME[r.outcome] ?? r.outcome}</td>
      <td class="r">${dur(r.wait_s)}</td><td class="r">${dur(r.ttft_s)}</td><td class="r">${dur(r.run_s)}</td><td class="r">${short(r.prompt_tokens)}</td><td class="r">${short(r.output_tokens)}</td><td class="r">${nf(r.tok_s, 1)}</td></tr>`).join("") + "</tbody>");
  put("events", S.events.map((e) => `<div class="ev"><span class="muted num">${clock(e.t)}</span><span class="${e.level === "error" ? "err" : ""}" title="${LEVEL[e.level][1]}">${LEVEL[e.level][0]}</span><span>${e.model ? `<b>${esc(name(e.model))}</b>: ` : ""}${esc(e.text)}</span></div>`).join("") || `<div class="empty">Nothing yet</div>`);
}

function render() {
  const waiting = S.turns.reduce((a, t) => a + t.jobs.length, 0);
  const [word, c] = S.gpu.problem ? ["needs attention", "--warn"] : S.paused ? ["paused", "--warn"] : S.running.length ? ["working", "--good"] : S.gpu.phase === "loading" || S.gpu.phase === "unloading" ? ["switching model", "--accent"] : waiting ? ["waiting for a switch", "--accent"] : ["idle", "--ink2"];
  put("pill", `<span class="dot round" style="--c:var(${c})"></span><span>${word}${waiting ? `<span class="wideonly">, ${waiting} queued</span>` : ""}</span>`);
  document.title = waiting ? `(${waiting}) Inferry` : "Inferry";
  put("pause", S.paused ? `Resume` : `Free <span class="wideonly">the </span>GPU`);
  $("pause").classList.toggle("primary", S.paused);
  $("pause").dataset.post = S.paused ? "/api/resume" : "/api/pause";
  renderNow(); renderQueue(); renderHardware(); renderTimeline(); renderTables(); progress();
}
function progress() {
  for (const e of document.querySelectorAll("[data-progress]")) {
    const [t, est] = e.dataset.progress.split(",").map(Number);
    e.style.width = Math.min(97, 100 * (now() - t) / est) + "%";
  }
}

async function poll() {
  clearTimeout(timer);
  if (document.hidden) return;
  try {
    const s = await api("/api/state");
    skew = s.now - Date.now() / 1000;
    S = s;
    render();
    banner(S.gpu.intruders.length ? `Another model was loaded bypassing Inferry: ${S.gpu.intruders.map(name).join(", ")}. It will be unloaded as soon as it is idle.` : "");
  } catch (e) {
    banner(S ? `No connection to Inferry (${e.message}). Showing the last data received.` : `No connection to Inferry: ${e.message}`);
  }
  timer = setTimeout(poll, 1000);
}

// ---- interaction
document.addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-post]");
  if (!b || b.disabled) return;
  b.disabled = true;
  try { await api(b.dataset.post, "POST"); await poll(); } catch (e) { banner(`Failed: ${e.message}`); } finally { b.disabled = false; }
});
$("theme").addEventListener("click", () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; localStorage.setItem("inferry-theme", t);
});
$("login").addEventListener("close", () => { localStorage.setItem("inferry-key", $("key").value); $("key").value = ""; poll(); });

// ---- settings for clients
const C = { tool: "", tools: [], file: "", asked: 0 };
async function connect() {
  const mine = ++C.asked;
  const picked = [...document.querySelectorAll("#cmodels input:checked")].map((e) => e.value);
  const tool = C.tools.find((t) => t.id === C.tool), start = $("cstart").value;
  for (const b of $("ctools").children) b.setAttribute("aria-pressed", b.value === C.tool);
  $("cmodels").hidden = !tool.several;
  for (const o of $("cstart").options) o.disabled = tool.several && !picked.includes(o.value);
  if (tool.several && !picked.includes(start)) {
    if (!picked.length) { $("ctext").textContent = "Choose at least one model."; $("ccopy").disabled = $("csave").disabled = true; return; }
    $("cstart").value = picked[0];
  }
  const q = new URLSearchParams({ url: location.origin, models: tool.several ? picked.join() : "", default: $("cstart").value });
  const c = await api(`/api/connect/${C.tool}?${q}`);
  if (mine !== C.asked) return;                        // something else was chosen meanwhile
  $("ccopy").disabled = $("csave").disabled = false;
  C.file = c.file.split("/").pop() || "inferry.txt";
  $("ctext").textContent = c.text;
  $("cfile").innerHTML = c.file ? `File: <b>${esc(c.file)}</b>` : "";
  $("cnote").textContent = `${c.note} ${c.key}`;
}
const refresh = () => connect().catch((e) => { $("ctext").textContent = `Failed: ${e.message}`; });
$("connect").addEventListener("click", async () => {
  try {
    const c = await api("/api/connect");
    C.tools = c.tools; C.tool ||= c.tools[0].id;
    $("ctools").innerHTML = c.tools.map((t) => `<button type="button" class="btn small" value="${esc(t.id)}">${esc(t.name)}</button>`).join("");
    $("cmodels").innerHTML = `<legend class="muted">Models</legend>` + c.models.map((m) => `<label><input type="checkbox" value="${esc(m.id)}" checked>${esc(m.name)}</label>`).join("");
    $("cstart").innerHTML = c.models.map((m) => `<option value="${esc(m.id)}" ${m.id === c.default ? "selected" : ""}>${esc(m.name)}</option>`).join("");
    $("cdlg").showModal();
    await refresh();
  } catch (e) { banner(`Failed: ${e.message}`); }
});
$("ctools").addEventListener("click", (ev) => { if (ev.target.value) { C.tool = ev.target.value; refresh(); } });
$("cmodels").addEventListener("change", refresh);
$("cstart").addEventListener("change", refresh);
$("ccopy").addEventListener("click", async () => {
  // The clipboard API exists on https and localhost only; over plain http select the text and copy that.
  let ok = true;
  try { await navigator.clipboard.writeText($("ctext").textContent); } catch {
    getSelection().selectAllChildren($("ctext")); ok = document.execCommand("copy");
  }
  $("ccopy").textContent = ok ? "Copied" : "Press Ctrl+C";
  setTimeout(() => { $("ccopy").textContent = "Copy"; }, 1500);
});
$("csave").addEventListener("click", () => {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([$("ctext").textContent])); a.download = C.file; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
});
document.addEventListener("visibilitychange", poll);
document.addEventListener("pointermove", (ev) => {
  const tip = $("tip"), svg = ev.target.closest?.("[data-spark]"), el = ev.target.closest?.("[data-tip]");
  document.querySelectorAll(".cross").forEach((c) => c.setAttribute("visibility", "hidden"));
  let text = el?.dataset.tip;
  if (svg) {
    const { v, unit } = charts[svg.dataset.spark], box = svg.getBoundingClientRect(), f = (ev.clientX - box.left) / box.width;
    const i = v.length - 1 - Math.round((1 - f) * 149);
    if (v[i] != null) {
      text = `${nf(v[i], v[i] < 10 ? 1 : 0)} ${unit}\n${dur((v.length - 1 - i) * 2)} ago`;
      const c = svg.querySelector(".cross"), x = f * 120;
      c.setAttribute("x1", x); c.setAttribute("x2", x); c.setAttribute("visibility", "visible");
    }
  }
  tip.hidden = !text;
  if (text) {
    tip.textContent = text;
    tip.style.left = Math.min(ev.clientX + 12, innerWidth - tip.offsetWidth - 8) + "px";
    tip.style.top = Math.max(8, ev.clientY - tip.offsetHeight - 12) + "px";
  }
});
document.documentElement.dataset.theme = localStorage.getItem("inferry-theme") ?? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
setInterval(() => { if (S) { tick(); progress(); } }, 1000);
poll();
