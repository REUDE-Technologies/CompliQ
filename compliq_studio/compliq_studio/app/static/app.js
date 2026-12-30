"use strict";
/* CompliQ Inspection Studio — browser UI. Talks to the local server at /api/*. No build step. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const main = $("#main");

const CAT_NAMES = { 1: "Cosmetic", 2: "Minor", 3: "Moderate", 4: "Serious", 5: "Critical" };
const CAT_COLOURS = { 1: "#2F6FB3", 2: "#2E9D58", 3: "#C99A06", 4: "#E07B2E", 5: "#D03B3B" };
const SIDES = ["SS", "LE", "PS", "TE"];
const SIDE_NAMES = { SS: "Suction side", LE: "Leading edge", PS: "Pressure side", TE: "Trailing edge" };
const GROUP_NAMES = { nacelle: "Nacelle / rotor", tower: "Tower" };
const FAIL_REASONS = ["Blurred", "Wrong side or blade", "Blade not in frame", "Over- or under-exposed", "Duplicate photo"];

const S = { info: null, job: null, review: null, scan: null, model: null, runDismissed: false };

/* ---------------------------------------------------------------- api */
const api = {
  async req(method, path, body) {
    const opt = { method, headers: {} };
    if (method !== "GET") opt.headers["X-Studio"] = "1";
    if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    const r = await fetch(path, opt);
    const text = await r.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (!r.ok) {
      const msg = (data && (data.detail || data.error)) || r.statusText;
      const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
      err.status = r.status;
      throw err;
    }
    return data;
  },
  get(p) { return this.req("GET", p); },
  post(p, b = {}) { return this.req("POST", p, b); },
  put(p, b) { return this.req("PUT", p, b); },
};

/* ---------------------------------------------------------------- ui helpers */
function toast(msg, kind = "") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), kind === "bad" ? 7000 : 3500);
}

function modal(html, onReady) {
  const m = $("#modal");
  m.innerHTML = `<div class="dialog" role="dialog" aria-modal="true">${html}</div>`;
  m.hidden = false;
  const close = () => { m.hidden = true; m.innerHTML = ""; };
  m.onclick = (e) => { if (e.target === m) close(); };
  $$("[data-close]", m).forEach((b) => (b.onclick = close));
  const first = $("input, textarea, select, button.btn-primary, button.btn-ok", m);
  if (first) setTimeout(() => first.focus(), 30);
  if (onReady) onReady(m, close);
  return close;
}

function askText({ title, body = "", label, value = "", quick = [], okText = "OK", danger = false }) {
  return new Promise((resolve) => {
    modal(`<h2>${esc(title)}</h2>${body}
      ${quick.length ? `<div class="quick">${quick.map((q) => `<button class="btn btn-sm" data-q="${esc(q)}">${esc(q)}</button>`).join("")}</div>` : ""}
      <label class="field"><span>${esc(label)}</span><input type="text" id="ask" value="${esc(value)}"></label>
      <div class="acts"><button class="btn" data-close>Cancel</button><button class="btn ${danger ? "btn-danger" : "btn-primary"}" id="askok">${esc(okText)}</button></div>`,
    (m, close) => {
      const input = $("#ask", m);
      $$("[data-q]", m).forEach((b) => (b.onclick = () => { input.value = b.dataset.q; input.focus(); }));
      const ok = () => { const v = input.value.trim(); if (!v) { input.focus(); return; } close(); resolve(v); };
      $("#askok", m).onclick = ok;
      input.onkeydown = (e) => { if (e.key === "Enter") ok(); if (e.key === "Escape") { close(); resolve(null); } };
      $$("[data-close]", m).forEach((b) => (b.onclick = () => { close(); resolve(null); }));
      m.onclick = (e) => { if (e.target === m) { close(); resolve(null); } };
    });
  });
}

function confirmBox(title, body, okText = "Continue") {
  return new Promise((resolve) => {
    modal(`<h2>${esc(title)}</h2><div>${body}</div>
      <div class="acts"><button class="btn" data-close>Cancel</button><button class="btn btn-primary" id="cok">${esc(okText)}</button></div>`,
    (m, close) => {
      $("#cok", m).onclick = () => { close(); resolve(true); };
      $$("[data-close]", m).forEach((b) => (b.onclick = () => { close(); resolve(false); }));
      m.onclick = (e) => { if (e.target === m) { close(); resolve(false); } };
    });
  });
}

function reviewer() { return localStorage.getItem("studio.reviewer") || ""; }
async function ensureReviewer() {
  if (reviewer()) return reviewer();
  const name = await askText({ title: "Who is reviewing?", body: '<p class="muted">Your name is saved with each decision and with the package approval.</p>', label: "Your name", okText: "Save" });
  if (name) { localStorage.setItem("studio.reviewer", name); renderReviewer(); }
  return name;
}
function renderReviewer() {
  const el = $("#reviewer");
  const name = reviewer();
  el.innerHTML = name ? `Reviewer: <b>${esc(name)}</b> <button class="btn-link small" id="chgrev">change</button>` : "";
  const b = $("#chgrev");
  if (b) b.onclick = async () => { localStorage.removeItem("studio.reviewer"); renderReviewer(); await ensureReviewer(); };
}

const fmtDate = (iso) => (iso ? iso.replace("T", " ").slice(0, 16) : "—");
const fmtSecs = (s) => (s == null ? "—" : s < 60 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);
const catBadge = (c) => (c ? `<span class="cat cat${c}" title="CAT ${c} ${CAT_NAMES[c]}">CAT ${c}</span>` : "");
const pct = (a, b) => (b ? Math.round((100 * a) / b) : 0);

function setNav(name) {
  $$(".nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === name));
  main.classList.toggle("wide", name === "review");
}

/* ---------------------------------------------------------------- router */
async function route() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
  document.onkeydown = null;
  try {
    if (!parts.length) return await viewTurbines();
    if (parts[0] === "turbines") return await viewTurbines(parts[1], parts[2]);
    if (parts[0] === "inspections") { setNav("inspections"); return await viewInspections(); }
    if (parts[0] === "new") return await viewNew();
    if (parts[0] === "new-turbine") return await viewNewTurbine();
    if (parts[0] === "settings") { setNav("settings"); return await viewSettings(); }
    if (parts[0] === "review" && parts[1]) { setNav("review"); return await viewReview(parts[1], parts[2]); }
    if (parts[0] === "upload" && parts[1]) { setNav("upload"); return await viewUpload(parts[1]); }
    if (parts[0] === "select" && parts[1]) { setNav("select"); return await viewSelect(parts[1]); }
    location.hash = "#/";
  } catch (e) {
    main.innerHTML = `<div class="card"><h2>Something went wrong</h2><p class="muted">${esc(e.message)}</p><a class="btn" href="#/">Back to turbines</a></div>`;
  }
}
window.addEventListener("hashchange", route);

/* ---------------------------------------------------------------- inspections */
/* ---------------------------------------------------------------- turbines (start screen) */
/* The Studio opens here: choose the organization, then the turbine to add new images to, or add a new turbine.
   The list comes from CompliQ (GET /api/cloud/turbines); the last list of each organization is kept in this
   browser so it can still be shown when CompliQ can't be reached. */
const TB = { orgs: null, org: null, list: null, loadedAt: 0, error: null, cachedAt: null, q: "", sort: "code", filter: "all", open: null, hist: {} };
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
/** The date part of an inspection date as written (its own time zone): "2026-11-19T16:15+05:30" -> "19 Nov 2026" */
const dayText = (iso) => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || ""); return m ? `${+m[3]} ${MONTHS[+m[2] - 1]} ${m[1]}` : "—"; };
/** A UTC time stamp as this computer's local date */
const localDay = (iso) => { if (!iso) return "—"; const d = new Date(iso); return isNaN(d) ? dayText(iso) : `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`; };
const fmtNum = (v) => (v == null || v === "" ? "" : String(Math.round(Number(v) * 100) / 100));
const initials = (name) => String(name || "?").split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
const cacheGet = (k) => { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } };
const cacheSet = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* storage full or blocked */ } };
const isConnected = () => {
  const c = (S.info && S.info.settings.cloudflare) || {};
  return !!(c.account_id && c.d1_database_id && c.api_token_set && c.r2_access_key_id && c.r2_secret_access_key_set);
};
const PENDING = ["uploading", "draft", "local"];
const LOCAL_WORDS = { uploading: "upload not finished", draft: "uploaded, not published", local: "run, not uploaded" };
const turbineHash = (org, code) => `#/turbines/${encodeURIComponent(org)}${code ? "/" + encodeURIComponent(code) : ""}`;

async function viewTurbines(orgId, code) {
  setNav("turbines");
  if (!isConnected()) return renderNotConnected();
  const want = orgId || localStorage.getItem("studio.org") || "";
  const reuse = $("#tb-page") && TB.list && TB.org && (!want || TB.org === want) && Date.now() - TB.loadedAt < 60000;
  if (!reuse) await loadTurbineScreen(want);
  else renderCards();
  renderPanel(code || null);
  document.onkeydown = (e) => { if (e.key === "Escape" && TB.open && !$("#modal").innerHTML) location.hash = turbineHash(TB.org); };
}

function renderNotConnected() {
  main.innerHTML = `<div class="page-head"><div><h1>Which turbine are you inspecting?</h1><div class="sub">The turbines come from CompliQ.</div></div></div>
    <div class="card empty"><h2>Connect the Studio to CompliQ</h2>
      <p>Add the Cloudflare keys in Settings to see the organizations and their turbines here. Without them you can still run the model and review on this laptop.</p>
      <div class="row" style="justify-content:center"><a class="btn btn-primary" href="#/settings">Open Settings</a><button class="btn" id="tb-offline">Work offline</button></div></div>`;
  $("#tb-offline").onclick = workOffline;
}

function workOffline() {
  saveSetup({ pick: null, offline: true });
  S.runDismissed = true;
  if (location.hash === "#/new") viewNew(); else location.hash = "#/new";
}

async function loadTurbineScreen(want) {
  main.innerHTML = `<div id="tb-page">
    <div class="page-head"><div><h1>Which turbine are you inspecting?</h1><div class="sub">Pick a turbine to add new images, or add a new turbine.</div></div>
      <div class="actions"><button class="btn" id="tb-refresh" title="Load the list again from CompliQ">↻ Refresh</button></div></div>
    <div id="tb-orgs" class="tb-orgs"><span class="muted"><span class="spin"></span> Loading organizations…</span></div>
    <div id="tb-note"></div>
    <div class="tb-layout" id="tb-layout"><div><div id="tb-tools"></div><div id="tb-grid" class="tb-grid"></div></div><aside id="tb-panel" class="tb-panel" hidden></aside></div>
  </div>`;
  $("#tb-refresh").onclick = () => { TB.loadedAt = 0; TB.orgs = null; viewTurbines(TB.org, TB.open); };
  try {
    TB.orgs = await api.get("/api/cloud/orgs");
    cacheSet("studio.cache.orgs", { at: Date.now(), list: TB.orgs });
    TB.error = null;
  } catch (e) {
    const c = cacheGet("studio.cache.orgs");
    TB.orgs = (c && c.list) || [];
    TB.error = e.message;
    TB.cachedAt = c ? c.at : null;
  }
  const org = TB.orgs.find((o) => o.id === want) || TB.orgs.find((o) => o.turbines > 0) || TB.orgs[0];
  TB.org = org ? org.id : null;
  renderOrgButtons();
  if (!org) {
    TB.list = [];
    renderNote();
    $("#tb-grid").innerHTML = `<div class="card empty tb-empty"><h2>No organizations to inspect yet</h2><p>Create the organization in the CompliQ admin page first (Wind service), then press Refresh.</p></div>`;
    return;
  }
  localStorage.setItem("studio.org", org.id);
  await loadTurbines(org.id);
}

async function loadTurbines(orgId) {
  $("#tb-grid").innerHTML = '<p class="muted"><span class="spin"></span> Loading turbines…</p>';
  try {
    TB.list = await api.get(`/api/cloud/turbines?org_id=${encodeURIComponent(orgId)}`);
    TB.error = null;
    TB.cachedAt = null;
    cacheSet(`studio.cache.turbines.${orgId}`, { at: Date.now(), list: TB.list });
  } catch (e) {
    const c = cacheGet(`studio.cache.turbines.${orgId}`);
    TB.list = c ? c.list : null;
    TB.error = e.message;
    TB.cachedAt = c ? c.at : null;
  }
  TB.loadedAt = Date.now();
  TB.hist = {};
  renderNote();
  renderTools();
  renderCards();
}

function renderOrgButtons() {
  const box = $("#tb-orgs");
  if (!TB.orgs.length) { box.innerHTML = ""; return; }
  box.innerHTML = TB.orgs.map((o) => `<button class="tb-org ${o.id === TB.org ? "on" : ""}" data-org="${esc(o.id)}" title="${esc(o.name)}">
      <span class="tb-logo">${esc(initials(o.name))}${o.logo_version ? `<img alt="" src="/api/cloud/orgs/${encodeURIComponent(o.id)}/logo?v=${encodeURIComponent(o.logo_version)}">` : ""}</span>
      <span class="tb-org-name">${esc(o.name)}</span><span class="tb-count">${o.turbines ?? ""}</span></button>`).join("");
  $$("img", box).forEach((img) => (img.onerror = () => img.remove()));
  $$("[data-org]", box).forEach((b) => (b.onclick = () => {
    if (b.dataset.org === TB.org) return;
    TB.loadedAt = 0;
    TB.open = null;
    location.hash = turbineHash(b.dataset.org);
  }));
}

function renderNote() {
  const org = (TB.orgs || []).find((o) => o.id === TB.org);
  const pending = (TB.list || []).flatMap((t) => (t.local || []).filter((r) => PENDING.includes(r.state)));
  let html = "";
  if (TB.error) {
    html += `<div class="note warn" style="margin-bottom:12px"><b>Couldn't reach CompliQ.</b> ${esc(TB.error)}
      ${TB.cachedAt ? ` Showing the list loaded on ${esc(localDay(new Date(TB.cachedAt).toISOString()))} at ${esc(new Date(TB.cachedAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }))}.` : ""}
      <div class="row" style="margin-top:8px"><button class="btn btn-sm" id="tb-retry">Try again</button><button class="btn btn-sm" id="tb-work-offline">Work offline</button></div></div>`;
  }
  if (pending.length) {
    html += `<div class="note info" style="margin-bottom:12px">${pending.length} inspection${pending.length === 1 ? "" : "s"} of ${esc(org ? org.name : "this organization")} on this laptop ${pending.length === 1 ? "is" : "are"} not published yet. Open the turbine to continue, or see <a href="#/inspections">My inspections</a>.</div>`;
  }
  $("#tb-note").innerHTML = html;
  const r = $("#tb-retry");
  if (r) r.onclick = () => { TB.loadedAt = 0; TB.orgs = null; viewTurbines(TB.org, TB.open); };
  const w = $("#tb-work-offline");
  if (w) w.onclick = workOffline;
}

const FILTERS = [["all", "All"], ["draft", "Unfinished upload"], ["never", "Never published"]];
const matchesFilter = (t, f) => f === "all" || (f === "draft" ? (t.drafts || []).length > 0 : !t.current_id);

function renderTools() {
  const list = TB.list || [];
  $("#tb-tools").innerHTML = `<div class="tb-tools">
      <input type="search" id="tb-q" placeholder="Search code, name or site" value="${esc(TB.q)}" aria-label="Search turbines">
      <select id="tb-sort" aria-label="Sort turbines">
        <option value="code" ${TB.sort === "code" ? "selected" : ""}>Sort by code</option>
        <option value="oldest" ${TB.sort === "oldest" ? "selected" : ""}>Oldest inspection first</option>
        <option value="newest" ${TB.sort === "newest" ? "selected" : ""}>Newest inspection first</option></select>
      <div class="tb-filters">${FILTERS.map(([k, l]) => `<button class="chip-btn ${TB.filter === k ? "on" : ""}" data-f="${k}">${l} <b>${list.filter((t) => matchesFilter(t, k)).length}</b></button>`).join("")}</div>
    </div>`;
  $("#tb-q").oninput = (e) => { TB.q = e.target.value; renderCards(); };
  $("#tb-sort").onchange = (e) => { TB.sort = e.target.value; renderCards(); };
  $$("[data-f]").forEach((b) => (b.onclick = () => { TB.filter = b.dataset.f; renderTools(); renderCards(); }));
}

function visibleTurbines() {
  const q = TB.q.trim().toLowerCase();
  const list = (TB.list || []).filter((t) => matchesFilter(t, TB.filter) && (!q ||
    [t.code, t.name, t.site, t.state, t.manufacturer, t.model].some((v) => String(v || "").toLowerCase().includes(q))));
  const byCode = (a, b) => a.code.localeCompare(b.code, undefined, { numeric: true, sensitivity: "base" });
  const day = (t) => (t.current_date || "").slice(0, 10);
  if (TB.sort === "oldest") list.sort((a, b) => (day(a) || "0").localeCompare(day(b) || "0") || byCode(a, b));
  else if (TB.sort === "newest") list.sort((a, b) => (day(b) || "0").localeCompare(day(a) || "0") || byCode(a, b));
  else list.sort(byCode);
  return list;
}

function catChips(cats, small) {
  return [5, 4, 3, 2, 1].filter((c) => cats && cats[c]).map((c) => `<span class="cat cat${c}${small ? " sm" : ""}" title="${cats[c]} × CAT ${c} ${CAT_NAMES[c]}">CAT ${c} · ${cats[c]}</span>`).join("");
}

function cardHtml(t) {
  const drafts = t.drafts || [];
  const pending = (t.local || []).filter((r) => PENDING.includes(r.state));
  const status = drafts.length ? '<span class="badge warn">Unfinished upload</span>'
    : !t.in_database ? `<span class="badge info" title="In the dashboard's fleet; added to the inspection database with its first upload">Not inspected yet</span>`
    : !t.current_id ? '<span class="badge">Never published</span>'
    : `<span class="faint small">${t.inspections} inspection${t.inspections === 1 ? "" : "s"}</span>`;
  const sub = [t.name && t.name !== t.code ? t.name : "", t.site, t.state].filter(Boolean).map(esc).join(" · ");
  const spec = [[t.manufacturer, t.model].filter(Boolean).join(" "), t.blade_length_m ? `${fmtNum(t.blade_length_m)} m blades` : ""].filter(Boolean).map(esc).join(" · ");
  const cats = catChips(t.current_cats);
  const current = t.current_id
    ? `<div class="tb-cur">Current: <b>${dayText(t.current_date)}</b> · ${t.current_photos ?? "?"} photos</div>
       <div class="tb-cats">${cats || (t.current_not_analysed ? "" : '<span class="badge ok">No findings</span>')}${t.current_not_analysed ? `<span class="badge info">${t.current_not_analysed} not analysed</span>` : ""}</div>`
    : `<div class="tb-cur muted">${t.in_database ? "Never published" : "No inspection yet"}</div>`;
  return `<button class="tb-card ${TB.open === t.code ? "on" : ""}" data-code="${esc(t.code)}">
      <div class="tb-head"><b class="tb-code">${esc(t.code)}</b>${status}</div>
      ${sub ? `<div class="tb-sub">${sub}</div>` : ""}${spec ? `<div class="tb-sub">${spec}</div>` : ""}
      ${current}
      ${pending.length ? `<div class="tb-local">On this laptop: ${pending.length === 1 ? LOCAL_WORDS[pending[0].state] : `${pending.length} not published`}</div>` : ""}
    </button>`;
}

function renderCards() {
  const grid = $("#tb-grid");
  if (!grid) return;
  if (!TB.list) {
    grid.innerHTML = `<div class="card empty tb-empty"><h2>No turbine list</h2><p>CompliQ couldn't be reached and this laptop has no saved list for this organization yet.</p></div>`;
    return;
  }
  const list = visibleTurbines();
  const add = `<button class="tb-card tb-add" id="tb-add"><span class="plus">+</span><b>Add a new turbine</b><span class="small">Code, blade length and the three blade serials</span></button>`;
  grid.innerHTML = add + (list.length ? list.map(cardHtml).join("")
    : `<p class="muted tb-empty">${TB.list.length ? "No turbine matches the search or filter." : "This organization has no turbines yet. Add the first one."}</p>`);
  $("#tb-add").onclick = () => { location.hash = "#/new-turbine"; };
  $$(".tb-card[data-code]", grid).forEach((c) => (c.onclick = () => { location.hash = turbineHash(TB.org, c.dataset.code); }));
}

function renderPanel(code) {
  TB.open = code;
  $$(".tb-card[data-code]").forEach((c) => c.classList.toggle("on", c.dataset.code === code));
  const panel = $("#tb-panel"), layout = $("#tb-layout");
  if (!panel) return;
  const t = code ? (TB.list || []).find((x) => x.code === code) : null;
  if (!t) { panel.hidden = true; layout.classList.remove("open"); TB.open = null; return; }
  layout.classList.add("open");
  panel.hidden = false;
  const org = TB.orgs.find((o) => o.id === TB.org);
  const facts = [["Name", t.name && t.name !== t.code ? t.name : ""], ["Site", [t.site, t.state].filter(Boolean).join(", ")],
    ["Make and model", [t.manufacturer, t.model].filter(Boolean).join(" ")], ["Blade length", t.blade_length_m ? `${fmtNum(t.blade_length_m)} m` : ""],
    ["Rotor diameter", t.rotor_diameter_m ? `${fmtNum(t.rotor_diameter_m)} m` : ""], ["Hub height", t.hub_height_m ? `${fmtNum(t.hub_height_m)} m` : ""],
    ["Rated power", t.rated_power_mw ? `${fmtNum(t.rated_power_mw)} MW` : ""], ["Commissioned", t.commissioned_year || ""],
    ["GPS", t.latitude != null && t.longitude != null ? `${fmtNum(t.latitude)}, ${fmtNum(t.longitude)}` : ""]].filter(([, v]) => v);
  const serials = (t.blade_serials || []).filter((s) => String(s).trim());
  panel.innerHTML = `<div class="tb-ph"><div><div class="tc-org">${esc(org ? org.name : "")}</div><h2>${esc(t.code)}</h2></div>
      <div class="row"><button class="btn btn-sm" id="tb-edit" title="Change this turbine's details in CompliQ">Edit details</button>
      <a class="btn btn-sm" href="${turbineHash(TB.org)}" aria-label="Close" title="Close (Esc)">✕</a></div></div>
    ${facts.length ? `<div class="pointinfo">${facts.map(([k, v]) => `<div><span>${esc(k)}</span>${esc(v)}</div>`).join("")}</div>` : '<p class="muted small">No details in CompliQ yet beyond the code.</p>'}
    <h3>Blade serials</h3>
    ${serials.length === 3 ? `<div class="tb-serials">${serials.map((s, i) => `<span><b>${"ABC"[i]}</b> ${esc(s)}</span>`).join("")}</div>`
      : '<div class="note warn">Not all three serials are in CompliQ. You enter them before the upload.</div>'}
    ${t.in_database ? "" : `<div class="note info" style="margin-top:10px">This turbine is in the dashboard's fleet only. It is added to the inspection database with its first upload.</div>`}
    <div class="tb-actions"><button class="btn btn-primary btn-lg" id="tb-go">Add new images to ${esc(t.code)}</button>
      <p class="small muted">The upload becomes a new inspection of ${esc(t.code)}. When you publish it, it becomes the current one on the dashboard; older inspections stay in the history and in the Turbine log.</p></div>
    <div id="tb-localruns"></div>
    <h3>Inspections in CompliQ</h3><div id="tb-hist"><p class="muted small"><span class="spin"></span> Loading…</p></div>`;
  $("#tb-go").onclick = () => chooseTurbine(t);
  $("#tb-edit").onclick = () => editTurbine(t);
  loadHistory(t);
}

async function loadHistory(t) {
  let rows = TB.hist[t.code];
  if (!rows) {
    try {
      rows = await api.get(`/api/cloud/turbines/${encodeURIComponent(t.code)}/history?org_id=${encodeURIComponent(TB.org)}`);
      TB.hist[t.code] = rows;
    } catch (e) {
      const box = $("#tb-hist");
      if (TB.open === t.code && box) box.innerHTML = `<div class="note bad">${esc(e.message)}</div>`;
      renderLocalRuns(t, new Set((t.drafts || []).map((d) => d.id)));
      return;
    }
  }
  const box = $("#tb-hist");
  if (TB.open !== t.code || !box) return;
  box.innerHTML = rows.length ? `<div class="tb-hist">${rows.map(histRow).join("")}</div>` : '<p class="muted small">No inspections in CompliQ yet.</p>';
  $$("[data-continue]", box).forEach((b) => (b.onclick = () => { location.hash = `#/${b.dataset.ran ? "review" : "upload"}/${encodeURIComponent(b.dataset.continue)}`; }));
  $$("[data-discard]", box).forEach((b) => (b.onclick = () => discardCloudDraft(rows.find((r) => r.id === b.dataset.discard), t)));
  renderLocalRuns(t, new Set(rows.map((r) => r.id)));
}

/** The running discard of this draft, if any: "Deleting photos 120 of 240". */
function discardingText(id) {
  const j = S.job;
  return j && j.kind === "discard" && j.state === "running" && j.inspection_id === id ? discardText(j.progress || {}) : null;
}
function discardText(p) {
  return p.total ? `Deleting photos ${p.done} of ${p.total}` : p.phase === "database" ? "Removing the draft from CompliQ…"
    : p.message || "Discarding…";
}
function discardDone(r) {
  const n = (r && r.images_deleted) || 0;
  return r && r.already_gone ? (n ? `It was already discarded. ${n} photo${n === 1 ? "" : "s"} left behind removed.` : "It was already discarded.")
    : `Draft discarded (${n} photo${n === 1 ? "" : "s"} removed from CompliQ).`;
}

function histRow(r) {
  if (r.status === "uploading") {
    const going = discardingText(r.id);
    return `<div class="tb-hrow draft"><div><b>${dayText(r.inspection_date)}</b> · ${r.image_count} photos <span class="badge warn">Upload not finished</span>
        <div class="small muted">Started ${localDay(r.created_at)}${r.uploaded_by ? ` by ${esc(r.uploaded_by)}` : ""}${r.local ? " on this laptop" : " (not on this laptop)"}. Not visible to the organization.</div></div>
      <div class="row">${going ? `<span class="small muted" data-discarding="${esc(r.id)}"><span class="spin"></span> <span class="txt">${esc(going)}</span></span>`
        : `${r.local ? `<button class="btn btn-sm" data-continue="${esc(r.local.key)}" data-ran="${r.local.ran ? 1 : ""}">Continue on this laptop</button>` : ""}<button class="btn btn-sm btn-danger" data-discard="${esc(r.id)}">Discard…</button>`}</div></div>`;
  }
  return `<div class="tb-hrow"><div><b>${dayText(r.inspection_date)}</b> · ${r.image_count} photos · ${r.findings} finding${r.findings === 1 ? "" : "s"}
      ${r.current ? '<span class="badge ok">Current on the dashboard</span>' : ""}
      <div class="small muted">Published ${localDay(r.published_at)}${r.approved_by ? `, approved by ${esc(r.approved_by)}` : ""}${r.not_analysed ? ` · ${r.not_analysed} photos not analysed` : ""}</div></div>
    <div class="tb-cats">${catChips(r.cats, true)}</div></div>`;
}

/** Runs on this laptop not shown in CompliQ's history: run without uploading, or an upload that stopped
    before the draft was written. */
function renderLocalRuns(t, inCompliq) {
  const box = $("#tb-localruns");
  if (!box || TB.open !== t.code) return;
  const runs = (t.local || []).filter((r) => PENDING.includes(r.state) && !inCompliq.has(r.inspection_id));
  if (!runs.length) { box.innerHTML = ""; return; }
  box.innerHTML = `<h3>On this laptop</h3><div class="tb-hist">${runs.map((r) => `<div class="tb-hrow draft"><div><b>${dayText(r.inspection_date)}</b>
        <span class="badge warn">${esc(LOCAL_WORDS[r.state])}</span><div class="small muted mono">${esc(r.key)}</div></div>
      <div class="row">${r.state === "uploading" ? `<button class="btn btn-sm" data-resume="${esc(r.key)}">Continue the upload</button>` : ""}
        <button class="btn btn-sm" data-continue="${esc(r.key)}" data-ran="${r.ran ? 1 : ""}">Open</button></div></div>`).join("")}</div>`;
  $$("[data-continue]", box).forEach((b) => (b.onclick = () => { location.hash = `#/${b.dataset.ran ? "review" : "upload"}/${encodeURIComponent(b.dataset.continue)}`; }));
  $$("[data-resume]", box).forEach((b) => (b.onclick = () => {
    const r = runs.find((x) => x.key === b.dataset.resume);
    const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?([+-]\d{2}:\d{2}|Z)?/.exec(r.inspection_date || "");
    const extra = { input_dir: r.input_dir || setup().input_dir || "" };
    if (m) { extra.dt = m[1]; if (m[2] && m[2] !== "Z") extra.tz = m[2]; }
    chooseTurbine(t, extra);
  }));
}

/** The turbine the next upload goes to: saved for the New inspection page. */
function chooseTurbine(t, extra = {}) {
  const org = (TB.orgs || []).find((o) => o.id === TB.org);
  const keep = ["code", ...TURBINE_FIELDS.map(([k]) => k), "blade_serials", "in_database", "current_id", "current_date", "inspections", "drafts"];
  const turbine = Object.fromEntries(keep.filter((k) => t[k] !== undefined).map((k) => [k, t[k]]));
  saveSetup({ pick: { org_id: TB.org, org_name: org ? org.name : "", is_new: false, turbine }, offline: false,
    turbine_code: t.code, blade_length_m: t.blade_length_m ?? "", ...extra });
  S.runDismissed = true;
  location.hash = "#/new";
}

/* ---------------------------------------------------------------- edit an existing turbine
   Saved to CompliQ's database; the dashboard copies the details into its fleet list on its next load. */
const EDIT_FIELDS = [
  ["name", "Name", "text"], ["site", "Site", "text"], ["state", "State", "text"], ["manufacturer", "Make", "text"],
  ["model", "Model", "text"], ["blade_length_m", "Blade length (m)", "number", 'step="0.1" min="1" max="150" required'],
  ["rotor_diameter_m", "Rotor diameter (m)", "number", 'step="0.1" min="2" max="300"'],
  ["hub_height_m", "Hub height (m)", "number", 'step="0.1" min="5" max="250"'],
  ["rated_power_mw", "Rated power (MW)", "number", 'step="0.01" min="0.01" max="25"'],
  ["commissioned_year", "Commissioned (year)", "number", 'step="1" min="1980"'],
  ["latitude", "Latitude", "number", 'step="any" min="-90" max="90"'], ["longitude", "Longitude", "number", 'step="any" min="-180" max="180"'],
];
const sameVal = (a, b) => {
  const e = (v) => v == null || String(v).trim() === "";
  if (e(a) && e(b)) return true;
  if (e(a) || e(b)) return false;
  const na = Number(a), nb = Number(b);
  return Number.isFinite(na) && Number.isFinite(nb) && String(a).trim() !== "" ? Math.abs(na - nb) < 1e-9 : String(a).trim() === String(b).trim();
};
const showVal = (v) => (v == null || String(v).trim() === "" ? "—" : Array.isArray(v) ? v.join(" · ") : String(v));

function editTurbine(t) {
  const db = t.db || null;                        // what CompliQ's database holds; null = only in the dashboard's fleet
  const fromFleet = (k) => db && (db[k] == null || db[k] === "") && t[k] != null && t[k] !== "";
  const serials = (t.blade_serials || []).concat(["", "", ""]).slice(0, 3);
  modal(`<h2>Edit ${esc(t.code)}</h2>
    <p class="small muted">Saved to CompliQ. The dashboard shows the new details the next time it is opened or reloaded. The turbine code cannot be changed here.</p>
    ${db ? "" : '<div class="note info">This turbine is only in the dashboard\'s fleet so far; saving adds it to the inspection database too.</div>'}
    <div class="fields ed-grid">${EDIT_FIELDS.map(([k, label, type, extra]) => `<label class="field"><span>${esc(label)}${k === "blade_length_m" ? " *" : ""}</span>
      <input type="${type}" data-ed="${k}" value="${esc(t[k] ?? "")}" ${extra || ""} autocomplete="off">${fromFleet(k) ? '<small>From the dashboard\'s fleet; saved to CompliQ with this edit.</small>' : ""}</label>`).join("")}</div>
    <h3 style="margin-top:14px">Blade serials *</h3>
    <div class="fields ed-grid">${["A", "B", "C"].map((b, i) => `<label class="field"><span>Blade ${b} (B${i + 1})</span><input type="text" data-eds="${i}" value="${esc(serials[i])}" autocomplete="off"></label>`).join("")}</div>
    <div id="ed-msg"></div>
    <div class="acts"><button class="btn" data-close>Cancel</button><button class="btn btn-primary" id="ed-next">Review changes</button></div>`,
  (m, close) => {
    m.querySelector(".dialog").classList.add("wide");
    $("#ed-next", m).onclick = async () => {
      const msg = $("#ed-msg", m);
      const fields = {}, changes = [];
      for (const [k, label] of EDIT_FIELDS) {
        const v = $(`[data-ed="${k}"]`, m).value.trim();
        const base = db ? db[k] : null;
        if (!sameVal(v, base) || (!db && v !== "")) { fields[k] = v === "" ? null : v; if (!sameVal(v, base)) changes.push([label, base, v]); }
      }
      const newSerials = $$("[data-eds]", m).map((i) => i.value.trim());
      const oldSerials = db ? db.blade_serials || [] : [];
      const serialsChanged = newSerials.join("\u0000") !== oldSerials.join("\u0000");
      if (serialsChanged) changes.push(["Blade serials", oldSerials, newSerials]);
      const problems = [];
      if (!$('[data-ed="blade_length_m"]', m).value.trim()) problems.push("Blade length is needed for uploads.");
      if (newSerials.some((x) => !x)) problems.push("Enter all three blade serials.");
      else if (new Set(newSerials.map((x) => x.toUpperCase())).size < 3) problems.push("The three blade serials must be different.");
      const la = $('[data-ed="latitude"]', m).value.trim(), lo = $('[data-ed="longitude"]', m).value.trim();
      if (!!la !== !!lo) problems.push("Give both latitude and longitude, or neither.");
      if ([...Object.values(fields), ...newSerials].some((v) => v != null && /[<>]/.test(String(v)))) problems.push("Remove < and > from the text.");
      const bad = $$("input[type=number]", m).filter((i) => !i.checkValidity());
      if (bad.length) problems.push(`Check: ${bad.map((i) => i.closest("label").querySelector("span").textContent.replace(" *", "")).join(", ")}.`);
      if (problems.length) { msg.innerHTML = `<div class="note bad" style="margin-top:10px">${problems.map(esc).join("<br>")}</div>`; return; }
      if (!changes.length && db) { msg.innerHTML = '<div class="note info" style="margin-top:10px">Nothing changed.</div>'; return; }
      const lengthNote = changes.some(([l]) => l.startsWith("Blade length")) && t.inspections
        ? `<div class="note warn" style="margin-top:10px">The new blade length is used for new inspections. The ${t.inspections} published inspection${t.inspections === 1 ? "" : "s"} keep the distances they were published with.</div>` : "";
      close();
      const by = await ensureReviewer();
      if (!by) return;
      const sure = await confirmBox(`Save the changes to ${t.code}?`,
        `<table class="ed-diff"><thead><tr><th></th><th>Now in CompliQ</th><th>New</th></tr></thead><tbody>${changes.map(([l, a, b]) =>
          `<tr><td>${esc(l)}</td><td>${esc(showVal(a))}</td><td><b>${esc(showVal(b))}</b></td></tr>`).join("")}</tbody></table>${lengthNote}
         <p class="small muted">Saved as ${esc(by)}. The change is recorded in CompliQ's activity log.</p>`, "Save to CompliQ");
      if (!sure) return;
      try {
        const r = await api.post(`/api/cloud/turbines/${encodeURIComponent(t.code)}/edit`,
          { org_id: TB.org, by, fields, serials: serialsChanged || !db ? newSerials : null, expected: db });
        toast(r.updated || r.added ? `${t.code} saved to CompliQ. The dashboard shows it after a reload.` : "Nothing needed saving.", "ok");
        TB.loadedAt = 0;
        route();
      } catch (e) {
        toast(e.message, "bad");
        if (/changed this turbine/.test(e.message)) { TB.loadedAt = 0; route(); }
      }
    };
  });
}

/** The picked turbine is a copy saved when it was chosen: bring it up to date from CompliQ, re-drawing the page if
    anything changed (an edit here or on another laptop, serials added by a publish...). */
async function refreshPick(pick) {
  let rows;
  try { rows = await api.get(`/api/cloud/turbines?org_id=${encodeURIComponent(pick.org_id)}`); } catch { return; }
  const fresh = (rows || []).find((x) => String(x.code).toUpperCase() === String(pick.turbine.code).toUpperCase());
  if (!fresh) return;
  const keep = ["code", ...TURBINE_FIELDS.map(([k]) => k), "blade_serials", "in_database", "current_id", "current_date", "inspections", "drafts"];
  const turbine = Object.fromEntries(keep.filter((k) => fresh[k] !== undefined).map((k) => [k, fresh[k]]));
  const st = setup();
  if (!st.pick || st.pick.turbine.code !== pick.turbine.code || JSON.stringify(st.pick.turbine) === JSON.stringify(turbine)) return;
  saveSetup({ pick: { ...st.pick, turbine }, blade_length_m: turbine.blade_length_m ?? st.blade_length_m });
  if (location.hash.startsWith("#/new") && !location.hash.startsWith("#/new-turbine") && !(S.job && S.job.state === "running")) route();
}

async function discardCloudDraft(r, t) {
  if (!r) return;
  const by = await ensureReviewer();
  if (!by) return;
  const typed = await askText({ title: `Discard the unfinished upload of ${t.code}`,
    body: `<p>This removes the ${r.image_count} photos of ${dayText(r.inspection_date)}${r.uploaded_by ? `, uploaded by ${esc(r.uploaded_by)},` : ""} and the In-progress inspection from CompliQ. The turbine and its published inspections stay${r.local ? ", and so do the files on this laptop" : ""}.</p><p>Type <b>${esc(t.code)}</b> to confirm.</p>`,
    label: "Turbine code", okText: "Discard", danger: true });
  if (!typed) return;
  try {
    S.job = await api.post(`/api/cloud/drafts/${encodeURIComponent(r.id)}/discard`, { org_id: TB.org, by, confirm: typed });
    toast("Discarding the unfinished upload…");
    if (TB.open === t.code) loadHistory(t);          // the card shows the progress from now on
    pollSoon();
  } catch (e) { toast(e.message, "bad"); }
}

/* ---------------------------------------------------------------- add a new turbine */
const CODE_RE = /^[A-Z0-9][A-Z0-9._-]{0,39}$/;

async function viewNewTurbine() {
  setNav("turbines");
  if (!isConnected()) return renderNotConnected();
  main.innerHTML = '<div class="loading">Loading…</div>';
  const orgId = localStorage.getItem("studio.org") || "";
  if (!TB.orgs) {
    try { TB.orgs = await api.get("/api/cloud/orgs"); } catch { TB.orgs = ((cacheGet("studio.cache.orgs") || {}).list) || []; }
  }
  const org = TB.orgs.find((o) => o.id === orgId);
  if (!org) {
    main.innerHTML = `<div class="card empty"><h2>Choose the organization first</h2><p>New turbines are added to an organization in CompliQ.</p><a class="btn btn-primary" href="#/">Choose organization</a></div>`;
    return;
  }
  let existing = TB.org === org.id && TB.list ? TB.list : null;
  if (!existing) {
    try { existing = await api.get(`/api/cloud/turbines?org_id=${encodeURIComponent(org.id)}`); }
    catch { existing = ((cacheGet(`studio.cache.turbines.${org.id}`) || {}).list) || []; }
  }
  const st = setup();
  const prev = st.pick && st.pick.is_new && st.pick.org_id === org.id ? st.pick.turbine : {};
  const serials = (prev.blade_serials || []).concat(["", "", ""]).slice(0, 3);
  main.innerHTML = `<div class="page-head"><div><h1>Add a new turbine</h1><div class="sub">to <b>${esc(org.name)}</b> · it is added to CompliQ when its first upload starts</div></div>
      <div class="actions"><a class="btn" href="${turbineHash(org.id)}">← Back to turbines</a></div></div>
    <div class="card nt-card">
      <div class="fields">${TURBINE_FIELDS.map(([k, label, type, req]) => `<label class="field"><span>${esc(label)}${req ? " *" : ""}</span>
        <input type="${type}" id="nt-${k}" data-k="${k}" value="${esc(prev[k] ?? "")}" ${type === "number" ? 'step="any"' : ""} ${k === "code" ? 'placeholder="WTG-014" autocomplete="off"' : ""}>
        ${k === "code" ? '<small id="nt-code-hint">Letters, digits, "-", "_" or ".", no spaces.</small>' : ""}${k === "blade_length_m" ? "<small>Used for each photo's distance from the root.</small>" : ""}</label>`).join("")}</div>
      <h3 style="margin-top:18px">Blade serials *</h3>
      <div class="fields">${["A", "B", "C"].map((b, i) => `<label class="field"><span>Blade ${b} (B${i + 1})</span><input type="text" id="nt-s${i}" value="${esc(serials[i])}" autocomplete="off"></label>`).join("")}</div>
      <div id="nt-err" style="margin-top:14px"></div>
      <div class="row" style="margin-top:14px"><button class="btn btn-primary btn-lg" id="nt-go">Continue to the photos →</button><span class="small muted">Nothing is sent to CompliQ yet.</span></div>
    </div>`;
  const code = $("#nt-code");
  code.oninput = () => {
    const v = code.value.trim().toUpperCase();
    const dup = existing.find((t) => t.code.toUpperCase() === v);
    $("#nt-code-hint").innerHTML = dup ? `<span class="bad-text">${esc(dup.code)} already exists in ${esc(org.name)}. <a href="${turbineHash(org.id, dup.code)}">Open it</a> to add new images instead.</span>`
      : 'Letters, digits, "-", "_" or ".", no spaces.';
  };
  code.onblur = () => { code.value = code.value.trim().toUpperCase(); };
  code.oninput();
  $(".nt-card").addEventListener("input", () => { $("#nt-err").innerHTML = ""; });
  $("#nt-go").onclick = () => {
    const t = {};
    $$(".nt-card [data-k]").forEach((el) => {
      const v = el.value.trim();
      t[el.dataset.k] = el.type === "number" ? (v === "" ? null : Number(v)) : v;
    });
    t.code = String(t.code || "").toUpperCase();
    t.blade_serials = [0, 1, 2].map((i) => $("#nt-s" + i).value.trim());
    const errs = newTurbineProblems(t, existing, org);
    if (errs.length) { $("#nt-err").innerHTML = `<div class="note bad"><ul>${errs.map((e) => `<li>${e}</li>`).join("")}</ul></div>`; return; }
    if (!t.name) t.name = t.code;
    saveSetup({ pick: { org_id: org.id, org_name: org.name, is_new: true, turbine: t }, offline: false, turbine_code: t.code, blade_length_m: t.blade_length_m });
    S.runDismissed = true;
    location.hash = "#/new";
  };
}

/** Problems with a new turbine's details (HTML-safe messages). */
function newTurbineProblems(t, existing, org) {
  const errs = [];
  const num = (v) => typeof v === "number" && isFinite(v);
  if (!t.code) errs.push("Enter the turbine code.");
  else if (!CODE_RE.test(t.code)) errs.push('The turbine code can use letters, digits, "-", "_" and "." (no spaces), up to 40 characters.');
  else if (existing.some((x) => x.code.toUpperCase() === t.code)) errs.push(`${esc(t.code)} already exists in ${esc(org.name)}. Go back and open it to add new images.`);
  if (!num(t.blade_length_m) || t.blade_length_m < 5 || t.blade_length_m > 150) errs.push("Enter the blade length in metres (5 to 150).");
  if (t.blade_serials.some((s) => !s)) errs.push("Enter all three blade serials.");
  else if (new Set(t.blade_serials.map((s) => s.toUpperCase())).size < 3) errs.push("The three blade serials must be different.");
  if (t.latitude != null && (!num(t.latitude) || Math.abs(t.latitude) > 90)) errs.push("Latitude must be between -90 and 90.");
  if (t.longitude != null && (!num(t.longitude) || Math.abs(t.longitude) > 180)) errs.push("Longitude must be between -180 and 180.");
  if (t.commissioned_year != null && (!Number.isInteger(t.commissioned_year) || t.commissioned_year < 1980 || t.commissioned_year > new Date().getFullYear() + 1)) errs.push("Commissioned year looks wrong.");
  for (const [k, label] of [["rotor_diameter_m", "Rotor diameter"], ["hub_height_m", "Hub height"], ["rated_power_mw", "Rated power"]]) {
    if (t[k] != null && (!num(t[k]) || t[k] <= 0)) errs.push(`${label} must be a positive number.`);
  }
  return errs;
}

async function viewInspections() {
  main.innerHTML = '<div class="loading">Loading inspections…</div>';
  const list = await api.get("/api/inspections");
  const head = `<div class="page-head"><div><h1>My inspections</h1><div class="sub">Inspections on this laptop, saved in <code>${esc(S.info.output_dir)}</code></div></div>
    <div class="actions"><button class="btn" id="sample">Try with sample data</button><a class="btn btn-primary" href="#/">Start a new inspection</a></div></div>`;
  if (!list.length) {
    main.innerHTML = head + `<div class="card empty">
      <div class="art"><svg width="34" height="34" viewBox="0 0 32 32"><path d="M16 5v22M16 16l-9 5.5M16 16l9 5.5" stroke="#1e3a5f" stroke-width="2.6" stroke-linecap="round" fill="none"/><circle cx="16" cy="16" r="2.6" fill="#1e3a5f"/></svg></div>
      <h2>No inspections yet</h2>
      <p>Point the app at a turbine's photo folder (12 blade sides + nacelle + tower). The photos are uploaded to CompliQ first, the model runs on the originals, you review the findings, then publish them.</p>
      <div class="row" style="justify-content:center"><a class="btn btn-primary btn-lg" href="#/">Choose a turbine</a><button class="btn btn-lg" id="sample2">Try with sample data</button></div>
      <div class="steps">
        <div><b>1 · Upload</b>14 folders: B1–B3 × SS, LE, PS, TE (20 each), nacelle, tower. Clean WebPs go to CompliQ as In progress.</div>
        <div><b>2 · Run</b>The model checks every original photo and draws an annotated copy for review.</div>
        <div><b>3 · Review</b>Approve each photo, remove wrong boxes, approve the package.</div>
        <div><b>4 · Publish</b>Adds the approved findings to the uploaded inspection and makes it visible.</div>
      </div></div>`;
  } else {
    const rows = list.map((w) => {
      const r = w.review;
      const done = r.approved + r.failed;
      const up = w.upload;
      const ing = w.ingest;
      const upCell = up && up.status === "published" ? `<span class="badge ok" title="${esc(up.org_name || "")}">In CompliQ</span>`
        : ing && ing.state === "complete" ? `<span class="badge info" title="Photos uploaded to ${esc(ing.org_name || "")}; admins see it as In progress">In progress</span>`
        : ing && ing.state === "uploading" ? '<span class="badge warn">Upload unfinished</span>'
        : up && up.status === "incomplete" ? '<span class="badge warn">Unfinished</span>'
        : up && up.status === "deleted" ? '<span class="badge">Deleted</span>'
        : ing && ing.state === "discarded" ? '<span class="badge">Draft discarded</span>' : '<span class="faint">—</span>';
      const pkg = w.validation_ok === false ? `<span class="badge bad">${w.validation_errors} errors</span>`
        : r.package_approved ? '<span class="badge ok">Approved</span>'
        : r.approval_voided ? '<span class="badge warn">Changed after approval</span>' : '<span class="badge">Not approved</span>';
      return `<tr class="click" data-key="${esc(w.key)}" data-ran="${w.run_state ? 1 : ""}">
        <td><b>${esc(w.turbine_code)}</b><div class="faint small mono">${esc(w.key)}</div></td>
        <td class="nowrap">${fmtDate(w.inspection_date)}</td>
        <td>${w.run_state ? w.photos : (ing && ing.image_count) || w.photos}${w.gaps && w.run_state ? ` <span class="badge warn" title="failed or unavailable">${w.gaps} gaps</span>` : ""}</td>
        <td>${w.detections}</td>
        <td class="nowrap"><span class="bar ok minibar"><i style="width:${pct(done, r.reviewable)}%"></i></span> <span class="small muted">${done}/${r.reviewable}</span></td>
        <td>${pkg}</td><td>${upCell}</td>
        <td class="small muted">${esc(w.model?.model_name || "")} ${esc(w.model?.model_version || "")}${modeBadge(w.model)}${w.run_state && w.run_state !== "complete" ? ` <span class="badge warn">${esc(w.run_state)}</span>` : ""}</td>
      </tr>`;
    }).join("");
    main.innerHTML = head + `<div class="tablewrap"><table class="list"><thead><tr><th>Turbine</th><th>Inspection date</th><th>Photos</th><th>Findings</th><th>Review</th><th>Package</th><th>CompliQ</th><th>Model</th></tr></thead><tbody>${rows}</tbody></table></div>`;
    $$("tr[data-key]").forEach((tr) => (tr.onclick = () => (location.hash = `#/${tr.dataset.ran ? "review" : "upload"}/${encodeURIComponent(tr.dataset.key)}`)));
  }
  [$("#sample"), $("#sample2")].forEach((b) => b && (b.onclick = startSample));
}

async function startSample() {
  if (!(await confirmBox("Make sample photos?", '<p>This draws 258 synthetic photos (12 blade sides × 20, 8 nacelle, 10 tower) into the <code>samples</code> folder, about 40 seconds. They are drawings, not real blades, and run with a <b>demo model</b> that replays the drawn defects, so you can try review and upload before model.pt is ready.</p>', "Make samples"))) return;
  try { S.job = await api.post("/api/sample"); S.runDismissed = false; pollSoon(); toast("Making sample photos…"); }
  catch (e) { toast(e.message, "bad"); }
}

/* ---------------------------------------------------------------- setup + run */
function setup() {
  try { return JSON.parse(localStorage.getItem("studio.setup")) || {}; } catch { return {}; }
}
function saveSetup(patch) { localStorage.setItem("studio.setup", JSON.stringify({ ...setup(), ...patch })); }

/* The switch next to the model file: Whole photo (the model sees each full photo) or Tiles 640 (the ML team's
   Overlapping Tiling Layer). Each side remembers its own model file. */
const MODES = { whole: "Whole photo", tiles640: "Tiles 640 (ML spec)" };
const MODE_HINTS = {
  whole: "The model sees each full photo once, as before.",
  tiles640: "Each photo is cut into 640 px tiles with 20% overlap. The tile model runs on every tile, then the boxes are put back together and cleaned up as in the ML team's spec. Slower than Whole photo.",
};
function modeOf(st = setup()) { return MODES[st.mode] ? st.mode : (S.info?.settings?.model?.mode === "tiles640" ? "tiles640" : "whole"); }
function defaultModelPath(mode) {
  const s = (S.info && S.info.settings) || {};
  return mode === "tiles640" ? (s.tiles640?.path || "models/C1_A_merged.pt") : (s.model?.path || "models/model.pt");
}
function modelPathFor(mode, st = setup()) {
  const paths = st.model_paths || {};
  if (paths[mode]) return paths[mode];
  if (mode === "whole" && st.model_path && !st.model_paths) return st.model_path;   // saved before the switch existed
  return defaultModelPath(mode);
}
function modeSwitch(id, mode) {
  return `<div class="seg" id="${id}" role="group" aria-label="Model mode">${Object.entries(MODES).map(([k, l]) =>
    `<button type="button" data-mode="${k}" class="${k === mode ? "on" : ""}" aria-pressed="${k === mode}">${esc(l)}</button>`).join("")}</div>`;
}
function wireModeSwitch(el, onChange) {
  if (!el) return;
  $$("[data-mode]", el).forEach((b) => (b.onclick = () => {
    if (b.classList.contains("on")) return;
    $$("[data-mode]", el).forEach((x) => { x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", String(x === b)); });
    onChange(b.dataset.mode);
  }));
}
/** "Runs on the graphics card / on the processor", under the model file and in Settings. */
async function showDevice(el) {
  if (!el) return;
  let d;
  try { d = S.device || (S.device = await api.get("/api/device")); } catch { return; }
  el.innerHTML = d.runs_on === "gpu"
    ? `<span class="badge ok">Runs on the graphics card</span> <span class="small muted">${esc(d.gpu || "")}</span>`
    : `<span class="badge warn">Runs on the processor</span> <span class="small muted">${
      d.setting === "cpu" ? "Device is set to CPU in Settings."
      : d.nvidia_present ? (d.cuda_build ? "PyTorch can't reach the NVIDIA card; update its driver, then restart the Studio."
        : "The NVIDIA card isn't used yet: close the Studio and start it again with start.bat (it installs the graphics-card version of PyTorch once, about 3 GB), or run use_gpu.bat.")
      : "No NVIDIA card was found on this laptop."}</span>`;
}
const currentMode = () => ($("#modeseg .on") || {}).dataset?.mode || modeOf();
const modeBadge = (model) => (model && model.mode === "tiles640" ? ' <span class="badge info" title="Made in the Tiles 640 mode">Tiles 640</span>' : "");
/** Before a run in the other mode on an inspection this laptop already ran: it checks every photo again. */
async function confirmModeChange(code, dt, mode, startNew) {
  if (startNew || !code || !dt) return true;
  let local = null;
  try { local = await api.get(`/api/local?code=${encodeURIComponent(code)}&date=${encodeURIComponent(dt.slice(0, 10))}`); }
  catch { return true; }
  if (!local || !local.exists || !local.ran || !local.mode || local.mode === mode || local.state === "published") return true;
  return confirmBox(`Run in ${MODES[mode]} mode?`, `<p>This laptop already ran ${esc(local.code || "this inspection")} on this date in <b>${esc(MODES[local.mode] || local.mode)}</b> mode. Running it in <b>${esc(MODES[mode])}</b> mode checks every photo again and resets their review. Boxes drawn by hand are kept.</p>`, "Run again");
}

async function viewNew() {
  const job = S.job;
  if (job && ["run", "ingest"].includes(job.kind) && !S.runDismissed) return renderRun();
  setNav("turbines");
  const st = setup();
  const s = S.info.settings;
  const tz = st.tz || s.inspection?.timezone || "+05:30";
  const connected = isConnected();
  const pick = connected && !st.offline && st.pick && st.pick.turbine ? st.pick : null;
  if (connected && !pick && !st.offline) {
    main.innerHTML = `<div class="card empty"><h2>Choose the turbine first</h2>
      <p>New images are always added to a turbine: pick it from CompliQ, or add a new turbine.</p>
      <div class="row" style="justify-content:center"><a class="btn btn-primary" href="#/">Choose turbine</a><button class="btn" id="go-offline">Work offline</button></div></div>`;
    $("#go-offline").onclick = workOffline;
    return;
  }
  if (pick && !pick.is_new) refreshPick(pick);        // details may have changed since the turbine was picked
  const t = pick ? pick.turbine : null;
  const serials = t ? (pick.typed_serials || t.blade_serials || []).concat(["", "", ""]).slice(0, 3) : [];
  const needSerials = !!t && !pick.is_new && (t.blade_serials || []).filter((x) => String(x).trim()).length < 3;
  const needLength = !!t && !t.blade_length_m;
  const drafts = (t && t.drafts) || [];
  const turbineCard = pick ? `<div class="card tc-card">
      <div class="tc-head"><div><div class="tc-org">${esc(pick.org_name)}</div>
          <h2 class="tc-code">${esc(t.code)}${pick.is_new ? ' <span class="badge info">New turbine</span>' : ""}</h2>
          <div class="muted small">${esc([t.name && t.name !== t.code ? t.name : "", t.site, [t.manufacturer, t.model].filter(Boolean).join(" ")].filter(Boolean).join(" · "))}</div></div>
        <div class="row">${pick.is_new ? '<a class="btn btn-sm" href="#/new-turbine">Edit details</a>' : ""}<a class="btn btn-sm" href="${turbineHash(pick.org_id)}">Change turbine</a></div></div>
      <div class="pointinfo">
        <div><span>Blade length</span>${t.blade_length_m ? `${esc(fmtNum(t.blade_length_m))} m` : '<b class="bad-text">needed</b>'}</div>
        <div><span>Blade serials</span>${(t.blade_serials || []).filter((x) => String(x).trim()).length === 3 ? t.blade_serials.map(esc).join(" · ") : '<b class="bad-text">needed</b>'}</div>
        ${pick.is_new ? "" : `<div><span>Current inspection</span>${t.current_id ? dayText(t.current_date) : "none yet"}</div><div><span>Inspections</span>${t.inspections || 0}</div>`}
      </div>
      ${pick.is_new ? '<div class="note info" style="margin-top:12px">The turbine and its blade serials are added to CompliQ when the upload starts.</div>'
        : `<p class="small muted" style="margin:10px 0 0">The upload becomes a new inspection of ${esc(t.code)}. Publishing it makes it the current one on the dashboard; older inspections stay in the history.</p>`}
      ${drafts.length ? `<div class="note warn" style="margin-top:10px">${esc(t.code)} already has an unfinished upload from ${dayText(drafts[0].inspection_date)}${drafts[0].by ? ` (by ${esc(drafts[0].by)})` : ""}. <a href="${turbineHash(pick.org_id, t.code)}">Continue or discard it</a>, unless you mean to start another one.</div>` : ""}
      ${needSerials ? `<h3 style="margin-top:14px">Blade serials *</h3><p class="small muted">Not all three are in CompliQ yet; they are saved with this upload.</p>
        <div class="fields" id="tc-serials">${["A", "B", "C"].map((b, i) => `<label class="field"><span>Blade ${b} (B${i + 1})</span><input type="text" data-serial="${i}" value="${esc(serials[i])}" autocomplete="off"></label>`).join("")}</div>` : ""}
      <input type="hidden" id="turbine_code" value="${esc(t.code)}">
      ${needLength ? `<label class="field" style="margin-top:12px"><span>Blade length (m) *</span><input type="number" step="0.1" min="0" id="blade_length_m" value="${esc(st.blade_length_m || "")}"><small>Not in CompliQ yet; saved with this upload.</small></label>`
        : `<input type="hidden" id="blade_length_m" value="${esc(t.blade_length_m)}">`}
    </div>`
    : `<div class="card"><h2>Turbine <span class="badge">Offline</span></h2>
      <p class="small muted" style="margin:0 0 10px">Not linked to CompliQ: the run, review and package stay on this laptop until you publish from the Package page.${connected ? ` <a href="#/" id="pick-instead">Choose a turbine from CompliQ</a> to upload first.` : ""}</p>
      <div class="fields">
        <label class="field"><span>Turbine code</span><input type="text" id="turbine_code" placeholder="WTG-001" value="${esc(st.turbine_code || "")}"></label>
        <label class="field"><span>Blade length (m)</span><input type="number" step="0.1" min="0" id="blade_length_m" value="${esc(st.blade_length_m ?? s.inspection?.blade_length_m ?? "")}"><small>Used for distance from the root.</small></label>
      </div></div>`;
  main.innerHTML = `<div class="page-head"><div><h1>New inspection${t ? ` · ${esc(t.code)}` : ""}</h1><div class="sub">${pick ? "Photos → upload to CompliQ (In progress) → model on the original photos → review → publish the findings" : "Photos → model on this laptop → review → package"}</div></div></div>
  <div class="grid2">
    <div class="stack">
      ${turbineCard}
      <div class="card"><h2>1 · Photo folder</h2>
        <div class="inputgroup"><input type="text" id="input_dir" placeholder="e.g. D:\\Inspections\\WTG-001_2026-11-04" value="${esc(st.input_dir || "")}">
          <button class="btn" id="browse_in">Browse…</button><button class="btn btn-primary" id="scan">Scan</button></div>
        <p class="small faint" style="margin-top:6px">Sub-folders: B1-SS … B3-TE (20 photos each, P01 at the root), NACELLE, TOWER. Names like "Blade 1/SS" also work.</p>
        <div id="scanres"></div>
      </div>
    </div>
    <div class="stack">
      <div class="card"><h2>2 · Date and time</h2>
        <div class="fields">
          <label class="field"><span>Inspection date and time</span><input type="datetime-local" id="dt" value="${esc(st.dt || "")}"></label>
          <label class="field"><span>Time zone</span><input type="text" id="tz" value="${esc(tz)}"></label>
        </div>
        <div id="datenote"></div>
        <label class="field" style="margin-top:14px"><span>Where the originals live (optional)</span><input type="text" id="source_video" placeholder="Drive: Inspections/2026/WTG-001" value="${esc(st.source_video || "")}"><small>Stored as <code>source_video</code>; never shown to viewer accounts.</small></label>
      </div>
      <div class="card"><h2>3 · Model</h2>
        <div class="modebar"><span class="small muted">Mode</span>${modeSwitch("modeseg", modeOf(st))}</div>
        <p class="small muted modehint" id="modehint">${esc(MODE_HINTS[modeOf(st)])}</p>
        <div class="inputgroup"><input type="text" id="model_path" value="${esc(modelPathFor(modeOf(st), st))}">
          <button class="btn" id="browse_model">Browse…</button><button class="btn" id="checkmodel">Check</button></div>
        <div id="modelres" style="margin-top:10px"></div>
        <div id="devline" class="row" style="gap:6px;margin-top:10px"></div>
        <details style="margin-top:10px"><summary>Camera and size settings</summary>
          <p class="small muted">Size in mm needs distance × sensor width ÷ (focal length × image width). Distance comes from the photo's laser range when the drone records it; otherwise the value here. Leave empty if unknown — sizes stay null and the CAT uses the class minimum.</p>
          <div class="fields">
            <label class="field"><span>Distance to blade (m)</span><input type="number" step="0.1" id="cam_dist" value="${esc(st.camera?.distance_to_blade_m ?? s.camera?.distance_to_blade_m ?? "")}"></label>
            <label class="field"><span>Focal length (mm)</span><input type="number" step="0.01" id="cam_focal" placeholder="from EXIF" value="${esc(st.camera?.focal_length_mm ?? s.camera?.focal_length_mm ?? "")}"></label>
            <label class="field"><span>Sensor width (mm)</span><input type="number" step="0.01" id="cam_sensor" value="${esc(st.camera?.sensor_width_mm ?? s.camera?.sensor_width_mm ?? "")}"></label>
          </div>
        </details>
      </div>
      <div class="card"><h2>4 · Start</h2>
        <div>
          <label class="field"><span>Package format</span><select id="schema_version">
            <option value="1.1" ${(st.schema_version || s.package?.schema_version) !== "1.0" ? "selected" : ""}>1.1 — blades + nacelle + tower</option>
            <option value="1.0" ${(st.schema_version || s.package?.schema_version) === "1.0" ? "selected" : ""}>1.0 — blades only (current spec)</option></select>
            <small>1.1 needs the backend schema update in the PRD.</small></label>
        </div>
        <div class="stack" style="margin-top:12px">
          <label class="check"><input type="checkbox" id="fresh"> <span>Re-process every photo <span class="faint">(otherwise unchanged photos reuse earlier results)</span></span></label>
          <label class="check" id="newwrap" hidden><input type="checkbox" id="new_inspection"> <span>Start as a new inspection <span class="faint">(new inspection ID; this turbine and date already has one on this laptop)</span></span></label>
        </div>
        <div id="runerr" style="margin-top:12px"></div>
        ${pick ? `<div class="row" style="margin-top:14px"><button class="btn btn-primary btn-lg" id="ingest">Upload photos, then run model</button></div>
          <p class="small muted" style="margin-top:8px">Checks the folder, ${pick.is_new ? "adds the turbine to CompliQ, " : ""}converts every photo to the clean WebP and uploads it to <b>${esc(pick.org_name)}</b>, writes the draft (In progress), then runs the model on the original photos.</p>
          <div class="row" style="margin-top:10px"><button class="btn btn-sm" id="ingestonly">Upload photos only</button><button class="btn btn-sm" id="run">Run without uploading</button><span class="muted small" id="runhint"></span></div>`
        : `<div class="row" style="margin-top:14px"><button class="btn btn-primary btn-lg" id="run">Run the model</button></div>
          <p class="small muted" style="margin-top:8px">Runs on this laptop only. ${connected ? "To upload first, choose the turbine from CompliQ." : "To upload, add the CompliQ keys in Settings."}</p>`}
      </div>
    </div>
  </div>`;

  const persist = () => saveSetup(readForm());
  $$("input, select", main).forEach((el) => el.addEventListener("change", persist));
  $$("#tc-serials [data-serial]").forEach((el) => el.addEventListener("change", () => {
    const p = setup().pick;
    if (p) saveSetup({ pick: { ...p, typed_serials: $$("#tc-serials [data-serial]").map((x) => x.value.trim()) } });
  }));
  $("#scan").onclick = doScan;
  $("#input_dir").onkeydown = (e) => { if (e.key === "Enter") doScan(); };
  $("#browse_in").onclick = () => browse("folder", "#input_dir", doScan);
  $("#browse_model").onclick = () => browse("file", "#model_path", checkModel);
  $("#checkmodel").onclick = checkModel;
  showDevice($("#devline"));
  wireModeSwitch($("#modeseg"), (m) => {
    const before = setup();
    const paths = { ...(before.model_paths || {}), [modeOf(before)]: $("#model_path").value.trim() };
    saveSetup({ mode: m, model_paths: paths });
    $("#model_path").value = modelPathFor(m, setup());
    $("#modehint").textContent = MODE_HINTS[m];
    saveSetup(readForm());
    $("#modelres").innerHTML = "";
    if (S.model && S.model.path === $("#model_path").value && S.model.mode === m) renderModel(S.model.data);
  });
  $("#run").onclick = startRun;
  const pi = $("#pick-instead");
  if (pi) pi.onclick = () => saveSetup({ offline: false });
  if (pick) {
    $("#ingest").onclick = () => startIngest(true);
    $("#ingestonly").onclick = () => startIngest(false);
  }
  $("#dt").addEventListener("change", checkDate);
  checkDate();
  if (st.input_dir) doScan();
  if (S.model && S.model.path === $("#model_path").value && S.model.mode === currentMode()) renderModel(S.model.data);
  else if ($("#model_path").value === "demo") checkModel();
}

/** Notes under the date: older than the current inspection, or this laptop already has this turbine and date. */
async function checkDate() {
  const box = $("#datenote");
  if (!box) return;
  const pick = setup().pick;
  const code = ($("#turbine_code") || {}).value || "";
  const dt = $("#dt").value;
  const notes = [];
  const t = pick && !setup().offline ? pick.turbine : null;
  if (t && t.current_id && dt && dt.slice(0, 10) < String(t.current_date || "").slice(0, 10)) {
    notes.push(`<div class="note warn" style="margin-top:10px">This date is older than ${esc(t.code)}'s current inspection (${dayText(t.current_date)}). It still becomes the current one on the dashboard when you publish, because the newest upload wins.</div>`);
  }
  let local = null;
  if (code && dt) {
    try { local = await api.get(`/api/local?code=${encodeURIComponent(code)}&date=${encodeURIComponent(dt.slice(0, 10))}`); } catch { local = null; }
  }
  if ($("#dt").value !== dt) return;              // the date changed while asking
  const wrap = $("#newwrap"), box2 = $("#new_inspection");
  if (local && local.exists && !["discarded", "deleted"].includes(local.state)) {
    wrap.hidden = false;
    if (local.state === "published") {
      if (!box2.dataset.touched) box2.checked = true;
      notes.push(`<div class="note info" style="margin-top:10px">This laptop already has the published inspection of ${esc(code)} on this date (<span class="mono">${esc(local.key)}</span>). Keep <b>Start as a new inspection</b> ticked to upload these images as another inspection.</div>`);
    } else {
      notes.push(`<div class="note info" style="margin-top:10px">This laptop already has an unfinished inspection of ${esc(code)} on this date (<span class="mono">${esc(local.key)}</span>, ${esc(LOCAL_WORDS[local.state] || local.state)}). Starting continues it: photos already sent are skipped. Tick <b>Start as a new inspection</b> to start over instead.</div>`);
    }
  } else {
    wrap.hidden = true;
    box2.checked = false;
  }
  box2.onchange = () => { box2.dataset.touched = "1"; };
  box.innerHTML = notes.join("");
}

// "Not filmed" and "Flip" marks belong to one photo folder: choosing another folder starts with none, so marks made
// for an earlier inspection can't silently drop photos from this one.
const dirKey = (d) => String(d || "").trim().replace(/[\\/]+$/, "").replace(/\//g, "\\").toLowerCase();
function overridesFor(dir, st) {
  const same = st.overrides_dir === undefined ? true : dirKey(st.overrides_dir) === dirKey(dir);
  return { overrides: same ? (st.overrides || {}) : {}, overrides_dir: dir };
}

function readForm() {
  const v = (id) => ($("#" + id) ? $("#" + id).value.trim() : "");
  const st = setup();
  const mode = currentMode();
  return {
    input_dir: v("input_dir"), turbine_code: v("turbine_code").toUpperCase(), dt: v("dt"), tz: v("tz"),
    blade_length_m: v("blade_length_m"), source_video: v("source_video"), model_path: v("model_path"),
    mode, model_paths: $("#model_path") ? { ...(st.model_paths || {}), [mode]: v("model_path") } : (st.model_paths || {}),
    schema_version: v("schema_version"), ...overridesFor(v("input_dir"), st),
    camera: { distance_to_blade_m: v("cam_dist"), focal_length_mm: v("cam_focal"), sensor_width_mm: v("cam_sensor") },
  };
}

async function browse(kind, sel, then) {
  try {
    const r = await api.post("/api/browse", { kind, initial: $(sel).value || undefined });
    if (r.path) { $(sel).value = r.path; saveSetup(readForm()); if (then) then(); }
    else if (r.error) toast(r.error, "bad");
  } catch (e) { toast(e.message, "bad"); }
}

async function doScan() {
  const form = readForm();
  saveSetup(form);
  const box = $("#scanres");
  if (!form.input_dir) { box.innerHTML = '<div class="note warn" style="margin-top:10px">Enter the photo folder first.</div>'; return; }
  box.innerHTML = '<p class="muted" style="margin-top:12px"><span class="spin"></span> Scanning…</p>';
  try {
    const r = await api.post("/api/scan", { input_dir: form.input_dir, overrides: form.overrides, strict: true });
    S.scan = r;
    const pick = setup().offline ? null : setup().pick;
    if (!pick && !$("#turbine_code").value && r.suggested_turbine) $("#turbine_code").value = r.suggested_turbine;
    if (!$("#dt").value && (r.first_capture || r.suggested_date)) $("#dt").value = (r.first_capture || r.suggested_date + "T00:00").slice(0, 16);
    if (r.demo_data && !/demo/.test($("#model_path").value) && !S.info.model_exists) {
      $("#model_path").value = "demo";
      checkModel();
    }
    saveSetup(readForm());
    renderScan(r);
    if (pick && r.suggested_turbine && r.suggested_turbine.toUpperCase() !== String(pick.turbine.code).toUpperCase()) {
      $("#scanres").insertAdjacentHTML("afterbegin", `<div class="note warn" style="margin-top:10px">The folder name looks like <b>${esc(r.suggested_turbine)}</b>, but you are adding images to <b>${esc(pick.turbine.code)}</b>. Check that this is the right folder.</div>`);
    }
    checkDate();
  } catch (e) { box.innerHTML = `<div class="note bad" style="margin-top:10px">${esc(e.message)}</div>`; }
}

function folderCell(f) {
  const cls = f.issues.length ? "bad" : f.warnings.length ? "warn" : "ok";
  const n = f.mode === "not_filmed" ? `<span class="small">not filmed${f.photo_count ? ` · ${f.photo_count} photos in folder` : ""}</span>` : `${f.assigned}<small> / ${f.group === "blade" ? 20 : f.photo_count}</small>`;
  const meta = f.issues[0] || f.warnings[0] || (f.path ? `${f.path}${f.reversed ? " · tip→root" : ""}${f.mode === "numbered" ? " · by number" : ""}` : "");
  const acts = f.group === "blade" ? `<div class="acts">
      ${f.mode === "order" && !f.issues.length ? `<button class="btn-link" data-flip="${f.key}" title="Flip the order if this pass was flown tip to root">⇄ Flip</button>` : ""}
      ${f.mode === "not_filmed" ? `<button class="btn-link" data-unfilm="${f.key}">Undo</button>` : `<button class="btn-link" data-film="${f.key}" title="Mark all 20 points unavailable with a reason">Not filmed</button>`}</div>` : "";
  return `<div class="fcell ${cls}" title="${esc([...f.issues, ...f.warnings].join("\n"))}"><div class="n">${n}</div><div class="meta">${esc(meta)}</div>${acts}</div>`;
}

function renderScan(r) {
  const F = r.folders;
  let html = '<div class="folders" style="margin-top:14px"><div></div>' + SIDES.map((s) => `<div class="hdr" title="${SIDE_NAMES[s]}">${s}</div>`).join("");
  for (const b of [1, 2, 3]) html += `<div class="rowlbl">Blade ${b}</div>` + SIDES.map((s) => folderCell(F[`B${b}-${s}`])).join("");
  html += "</div>";
  html += '<div class="comps">' + ["nacelle", "tower"].map((c) => {
    const f = F[c];
    const cls = f.issues.length ? "bad" : f.mode === "missing" ? "warn" : "ok";
    const codes = f.assigned ? `${c === "nacelle" ? "NAC" : "TWR"}-01 … ${String(f.assigned).padStart(2, "0")}` : "";
    return `<div class="fcell ${cls}"><div class="n">${f.assigned}<small> photos · ${GROUP_NAMES[c]}</small></div><div class="meta">${esc(f.issues[0] || f.warnings[0] || `${f.path} · ${codes}`)}</div></div>`;
  }).join("") + "</div>";
  const notes = [...r.issues, ...r.warnings];
  if (notes.length) html += `<div class="note warn" style="margin-top:10px"><ul>${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul></div>`;
  html += r.ok ? `<div class="note ok" style="margin-top:10px">Ready: ${r.blade_photo_count} blade photos, ${r.nacelle_photo_count} nacelle, ${r.tower_photo_count} tower.</div>`
    : '<div class="note bad" style="margin-top:10px">Fix the red folders before running. Hover a folder to see why.</div>';
  $("#scanres").innerHTML = html;
  const ov = () => ({ ...(setup().overrides || {}) });
  $$("[data-flip]").forEach((b) => (b.onclick = () => { const o = ov(); const k = b.dataset.flip; o[k] = { ...(o[k] || {}), reverse: !(o[k] || {}).reverse }; saveSetup({ overrides: o }); doScan(); }));
  $$("[data-film]").forEach((b) => (b.onclick = async () => {
    const reason = await askText({ title: `${b.dataset.film} not filmed`, body: '<p class="muted">All 20 points become "unavailable" with this reason, and the package status becomes partial.</p>', label: "Reason", quick: ["Wind gust aborted pass", "Battery swap, pass skipped", "Blade side not reachable"], okText: "Mark not filmed" });
    if (!reason) return;
    const o = ov(); o[b.dataset.film] = { ...(o[b.dataset.film] || {}), not_filmed: reason }; saveSetup({ overrides: o }); doScan();
  }));
  $$("[data-unfilm]").forEach((b) => (b.onclick = () => { const o = ov(); delete (o[b.dataset.unfilm] || {}).not_filmed; saveSetup({ overrides: o }); doScan(); }));
}

async function checkModel() {
  const path = $("#model_path").value.trim();
  saveSetup(readForm());
  const box = $("#modelres");
  if (!path) { box.innerHTML = ""; return; }
  const mode = currentMode();
  box.innerHTML = '<p class="muted"><span class="spin"></span> Loading model…</p>';
  try {
    const r = await api.post("/api/model", { model_path: path, mode, input_dir: ($("#input_dir") || {}).value || null });
    S.model = { path, mode, data: r };
    if (currentMode() === mode) renderModel(r);
  } catch (e) { S.model = null; box.innerHTML = `<div class="note bad">${esc(e.message)}</div>`; }
}

function renderModel(r) {
  const chips = Object.entries(r.classes).map(([n, c]) => `<span class="chip ${c ? "ok" : "bad"}" title="${c ? "→ " + c : "not one of the six codes; skipped"}">${esc(n)}${c && c !== n ? " → " + esc(c) : ""}</span>`).join("");
  $("#modelres").innerHTML = `<div class="row" style="margin-bottom:8px"><b>${esc(r.info.model_name)}</b> <span class="badge">v${esc(r.info.model_version)}</span>
    ${r.info.demo ? '<span class="badge warn">Demo — replays sample boxes, not a real model</span>' : ""}
    ${r.info.version_from === "default" ? '<span class="badge warn" title="Add models/model.json with model_name and model_version">version not set</span>' : ""}</div>
    <div class="chips">${chips}</div>
    ${r.unknown.length ? `<div class="note warn" style="margin-top:8px">${r.unknown.length} model class(es) are not among the six codes and will be skipped. Map them in <code>config/classes.yaml</code> → <code>model_name_map</code>.</div>` : ""}
    ${r.not_covered.length ? `<p class="small muted" style="margin-top:8px">The model never predicts: ${r.not_covered.map(esc).join(", ")}</p>` : ""}
    ${r.mode === "tiles640" ? tilesInfo(r.tiles || {}) : ""}`;
}

/** What Check found out about a tile model: training size, NMS in a tile, tiles per photo. */
function tilesInfo(t) {
  const size = (t.params && t.params.tile_size) || 640;
  const trained = t.trained_imgsz == null ? '<span class="badge warn" title="The model file does not say which image size it was trained at">Training size unknown</span>'
    : t.trained_imgsz === size ? `<span class="badge ok">Trained at ${t.trained_imgsz}</span>`
    : `<span class="badge warn" title="Tiles are ${size} px and are not resized; a model trained at another size may miss defects">Trained at ${t.trained_imgsz}, tiles are ${size}</span>`;
  const nms = t.nms_in_tiles === true ? `<span class="badge" title="Ultralytics removes overlapping boxes inside each tile">NMS in each tile: IoU ${esc((t.params || {}).iou ?? 0.2)}</span>`
    : t.nms_in_tiles === false ? '<span class="badge" title="The model\'s end-to-end head gives one box per object without NMS">No NMS in a tile (end-to-end head)</span>' : "";
  const per = t.tiles_per_photo ? `<span class="badge info">${t.tiles_per_photo} tiles per photo (${t.photo_size[0]} × ${t.photo_size[1]})</span>`
    : '<span class="small muted">Scan the photo folder, then Check again to see the tiles per photo.</span>';
  const r = t.routing;
  const routing = r ? `<p class="small muted" style="margin-top:8px">Merged model: ${Object.entries(r.class_sources || {}).map(([c, src]) => `${esc(c)} ← ${esc(String(src).replace(/\.pt$/, ""))}`).join(" · ") || `class heads ${esc(JSON.stringify(r.class_owner))}`}.<br>Head code: ${esc(t.custom_code || "")}</p>` : "";
  const tc = (t.params || {}).confidence ?? 0.25;
  const cls = Object.entries((S.info && S.info.classes) || {});
  const keep = cls.length ? `<p class="small muted" style="margin-top:8px">Boxes kept per class (class threshold or tile confidence ${esc(tc)}, whichever is higher): ${cls.map(([c, d]) => `${esc(c)} ${Math.max(tc, d.threshold).toFixed(2)}`).join(" · ")}</p>` : "";
  return `<div class="row" style="gap:6px;margin-top:10px">${trained}${nms}${per}</div>${keep}${routing}`;
}

/** The organization and turbine for the upload, from the turbine chosen on the start screen. */
function turbineChoice() {
  const st = setup();
  const pick = st.offline ? null : st.pick;
  if (!pick || !pick.turbine) return { error: "Choose the turbine first." };
  const t = {};
  for (const [k] of TURBINE_FIELDS) if (pick.turbine[k] !== undefined && pick.turbine[k] !== null && pick.turbine[k] !== "") t[k] = pick.turbine[k];
  t.code = String(pick.turbine.code || "").toUpperCase();
  const typed = $$("#tc-serials [data-serial]");
  t.blade_serials = typed.length ? typed.map((el) => el.value.trim()) : (pick.turbine.blade_serials || []).map((x) => String(x).trim());
  const len = Number(($("#blade_length_m") || {}).value);
  if (!t.blade_length_m && len > 0) t.blade_length_m = len;
  const missing = [];
  if (!t.code) missing.push("turbine code");
  if (!t.blade_length_m) missing.push("blade length");
  if (t.blade_serials.length !== 3 || t.blade_serials.some((x) => !x)) missing.push("all three blade serials");
  if (missing.length) return { error: "Turbine details missing: " + missing.join(", ") + "." };
  return { org_id: pick.org_id, org_name: pick.org_name, turbine: t };
}

async function startIngest(runAfter) {
  const f = readForm();
  saveSetup(f);
  const errs = [];
  if (!S.scan || !S.scan.ok) errs.push("Scan the photo folder and fix any red folders.");
  if (!f.dt) errs.push("Enter the inspection date and time.");
  if (!/^[+-]\d{2}:\d{2}$/.test(f.tz)) errs.push("Time zone must look like +05:30.");
  if (runAfter && !f.model_path) errs.push("Enter the model path.");
  const choice = turbineChoice();
  if (choice.error) errs.push(choice.error);
  if (errs.length) { $("#runerr").innerHTML = `<div class="note bad"><ul>${errs.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>`; return; }
  const by = await ensureReviewer();
  if (!by) return;
  if (runAfter && !(await confirmModeChange(choice.turbine.code, f.dt, f.mode, $("#new_inspection").checked))) return;
  const camera = Object.fromEntries(Object.entries(f.camera).filter(([, v]) => v !== "").map(([k, v]) => [k, Number(v)]));
  const n = S.scan.blade_photo_count + (f.schema_version === "1.1" ? S.scan.nacelle_photo_count + S.scan.tower_photo_count : 0);
  if (!(await confirmBox("Upload the photos to CompliQ?", `<p><b>${n} photos</b> of <b>${esc(choice.turbine.code)}</b> go to <b>${esc(choice.org_name)}</b> now, as clean WebP images.</p><p>Admins see the inspection as <b>In progress</b>; nobody else sees it until you publish the findings. You can discard the draft at any time before that.</p>${runAfter ? "<p>The model then runs on the original photos on this laptop.</p>" : ""}`, runAfter ? "Upload and run" : "Upload"))) return;
  const body = {
    input_dir: f.input_dir, inspection_date: `${f.dt.length === 16 ? f.dt + ":00" : f.dt}${f.tz}`,
    org_id: choice.org_id, org_name: choice.org_name, turbine: choice.turbine, by,
    blade_length_m: f.blade_length_m ? Number(f.blade_length_m) : null, source_video: f.source_video || null,
    overrides: f.overrides, schema_version: f.schema_version, new_inspection: $("#new_inspection").checked,
    run_after: runAfter, model_path: f.model_path, mode: f.mode, camera, fresh: $("#fresh").checked,
  };
  try {
    S.job = await api.post("/api/ingest", body);
    S.runDismissed = false;
    renderRun();
    pollSoon();
  } catch (e) { $("#runerr").innerHTML = `<div class="note bad">${esc(e.message)}</div>`; }
}

async function startRun() {
  const f = readForm();
  saveSetup(f);
  const errs = [];
  if (!S.scan || !S.scan.ok) errs.push("Scan the photo folder and fix any red folders.");
  if (!f.turbine_code) errs.push("Enter the turbine code.");
  if (!f.dt) errs.push("Enter the inspection date and time.");
  if (!/^[+-]\d{2}:\d{2}$/.test(f.tz)) errs.push("Time zone must look like +05:30.");
  if (!f.model_path) errs.push("Enter the model path.");
  if (errs.length) { $("#runerr").innerHTML = `<div class="note bad"><ul>${errs.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>`; return; }
  if (!f.blade_length_m && !(await confirmBox("No blade length?", "<p>Without it every <code>distance_m</code> in points.json is null. You can still run and add it later by running again.</p>", "Run anyway"))) return;
  if (!(await confirmModeChange(f.turbine_code, f.dt, f.mode, $("#new_inspection").checked))) return;
  const camera = Object.fromEntries(Object.entries(f.camera).filter(([, v]) => v !== "").map(([k, v]) => [k, Number(v)]));
  const body = {
    input_dir: f.input_dir, turbine_code: f.turbine_code, inspection_date: `${f.dt.length === 16 ? f.dt + ":00" : f.dt}${f.tz}`,
    blade_length_m: f.blade_length_m ? Number(f.blade_length_m) : null, model_path: f.model_path, mode: f.mode,
    source_video: f.source_video || null, camera, overrides: f.overrides, schema_version: f.schema_version,
    fresh: $("#fresh").checked, new_inspection: $("#new_inspection").checked,
    cloud_target: (() => { const st = setup(); const p = st.offline ? null : st.pick;
      return p && String(p.turbine.code).toUpperCase() === f.turbine_code ? { org_id: p.org_id, org_name: p.org_name, code: f.turbine_code } : {}; })(),
  };
  try {
    S.job = await api.post("/api/run", body);
    S.runDismissed = false;
    renderRun();
    pollSoon();
  } catch (e) { $("#runerr").innerHTML = `<div class="note bad">${esc(e.message)}</div>`; }
}

function runStatusHtml(j) {
  const p = j.progress || {};
  if (j.state === "running") {
    const what = p.phase === "loading_model" ? p.message : p.phase === "packaging" ? "Writing the package and validating…"
      : p.phase === "images" ? `Uploading ${p.code || "…"}` : ["checking", "turbine", "database"].includes(p.phase) ? (p.message || p.phase)
      : p.phase === "uploaded" ? "Photos uploaded · starting the model…"
      : p.selected === false ? `Skipping ${p.code || "…"} (not selected for the model)` : `Checking ${p.code || "…"}`;
    return `<div class="row"><span class="spin"></span><b>${esc(what)}</b><span class="muted">${esc(p.photo || "")}</span><span class="spacer"></span><button class="btn btn-danger" id="cancel">Cancel</button></div>`;
  }
  if (j.state === "done" && j.kind === "ingest" && !(j.result || {}).processed && (j.result || {}).processed !== 0) {
    const r = j.result || {};
    return `<div class="note ok"><b>Photos uploaded.</b> ${r.images_sent} sent${r.images_already_there ? `, ${r.images_already_there} already there` : ""}. The inspection is in CompliQ as <b>In progress</b> (admins only) for ${esc(r.org_name || "")} · ${esc(r.turbine || "")}.</div>
      <div class="row" style="margin-top:12px"><a class="btn btn-primary btn-lg" href="#/upload/${encodeURIComponent(r.workspace)}">Run the model →</a><button class="btn" id="newinsp">New inspection</button></div>`;
  }
  if (j.state === "done") {
    const r = j.result || {};
    const ing = r.ingest ? `<div class="note ok" style="margin-bottom:8px"><b>Photos uploaded</b> to ${esc(r.ingest.org_name || "")} · ${esc(r.ingest.turbine || "")}: ${r.ingest.images_sent} sent${r.ingest.images_already_there ? `, ${r.ingest.images_already_there} already there` : ""}. Admins see it as In progress.</div>` : "";
    return ing + `<div class="note ${r.validation_ok ? "ok" : "bad"}"><b>Run finished.</b> ${r.processed} photos checked${r.reused ? `, ${r.reused} reused from the last run` : ""}, ${r.detections} findings.
      ${r.validation_ok ? "The package passes validation." : `The package has validation errors:<ul>${(r.validation_errors || []).map((e) => `<li>${esc(e)}</li>`).join("")}</ul>`}
      ${(r.unknown_model_classes || []).length ? `<br>Skipped model classes: ${r.unknown_model_classes.map(esc).join(", ")}` : ""}</div>
      <div class="row" style="margin-top:12px"><a class="btn btn-primary btn-lg" href="#/review/${encodeURIComponent(r.workspace)}">Review findings →</a><button class="btn" id="newinsp">New inspection</button></div>`;
  }
  const what = j.kind === "ingest" && !(j.progress || {}).phase?.match(/^(loading_model|running|packaging)$/) ? "Upload" : "Run";
  return `<div class="note ${j.state === "cancelled" ? "warn" : "bad"}"><b>${what} ${j.state === "cancelled" ? "cancelled." : "stopped."}</b> ${esc(j.error || (what === "Upload" ? "Photos already sent are kept; upload again to continue." : "Finished photos are kept; run again to continue."))}
    ${(j.details || []).length ? `<ul>${j.details.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}</div>
    <div class="row" style="margin-top:12px"><button class="btn btn-primary" id="dismiss">Back to setup</button></div>`;
}

function renderRun() {
  const j = S.job;
  if (!j) return viewNew();
  let root = $("#runview");
  if (!root || root.dataset.job !== j.id) {
    main.innerHTML = `<div id="runview" data-job="${esc(j.id)}"><div class="page-head"><div><h1>${esc(j.label)}</h1><div class="sub">Started ${esc(fmtDate(j.started_at))} UTC</div></div></div>
    <div class="runbox"><div class="stack">
      <div class="card">
        <div class="row" style="align-items:flex-end;margin-bottom:12px"><div class="bignum"><span id="rc-done">0</span><span class="muted" style="font-size:18px"> / <span id="rc-total">…</span></span></div>
          <div class="spacer"></div><div class="right"><div class="muted small" id="rc-elapsed"></div><div><b id="rc-eta"></b></div></div></div>
        <div class="bar"><i id="rc-bar" style="width:0"></i></div>
        <div style="margin-top:14px" id="rc-status"></div>
      </div>
      <div class="card"><h2>Recent findings</h2><div id="rc-thumbs"><p class="muted">Photos with findings appear here as the run goes.</p></div></div>
    </div>
    <div class="card"><h2>Log</h2><div class="events" id="rc-log"><p class="muted">Waiting…</p></div></div></div></div>`;
    root = $("#runview");
  }
  const c = j.counts || {};
  $("#rc-done").textContent = c.done ?? 0;
  $("#rc-total").textContent = c.total ?? "…";   // photos selected for the model run
  $("#rc-elapsed").textContent = `Elapsed ${fmtSecs(c.elapsed_s)}`;
  $("#rc-eta").textContent = j.state === "running" && c.eta_s != null ? `About ${fmtSecs(c.eta_s)} left` : "";
  $("#rc-bar").style.width = `${pct(c.done || 0, c.total || 0)}%`;
  const sig = `${j.state}|${(j.progress || {}).phase}|${(j.progress || {}).code}`;
  if (root.dataset.sig !== sig) {
    root.dataset.sig = sig;
    $("#rc-status").innerHTML = runStatusHtml(j);
    const cb = $("#cancel");
    if (cb) cb.onclick = async () => { await api.post("/api/job/cancel"); toast("Cancelling after the current photo…"); };
    const d = $("#dismiss");
    if (d) d.onclick = () => { S.runDismissed = true; viewNew(); };
    const n = $("#newinsp");
    if (n) n.onclick = () => { S.runDismissed = true; location.hash = "#/"; };
  }
  const finds = (j.events || []).filter((e) => e.phase === "running" && e.detections > 0).slice(-12).reverse();
  const fsig = finds.map((e) => e.code).join(",");
  if (finds.length && root.dataset.fsig !== fsig) {
    root.dataset.fsig = fsig;
    const key = j.workspace;
    $("#rc-thumbs").innerHTML = `<div class="thumbs">${finds.map((e) => `<a href="#/review/${encodeURIComponent(key)}/${encodeURIComponent(e.code)}" title="${e.detections} finding(s)"><img loading="lazy" src="/api/inspections/${encodeURIComponent(key)}/image/${encodeURIComponent(e.code)}?kind=athumb&t=${encodeURIComponent(e.at)}"><span>${esc(e.code)}</span></a>`).join("")}</div>`;
  }
  const lsig = String((j.events || []).length) + j.state;
  if (root.dataset.lsig !== lsig) {
    root.dataset.lsig = lsig;
    $("#rc-log").innerHTML = (j.events || []).slice().reverse().map((e) => `<div><span class="faint mono">${esc(e.at)}</span><span>${esc(e.phase === "images" ? `${e.code}: uploaded` : e.code && e.detections != null ? `${e.code}: ${e.detections} finding${e.detections === 1 ? "" : "s"}` : e.message || e.phase)}</span></div>`).join("") || '<p class="muted">Waiting…</p>';
  }
}

/* ---------------------------------------------------------------- review */
function blades(points) { return points.filter((p) => p.group === "blade"); }

async function viewReview(key, code) {
  main.innerHTML = '<div class="loading">Loading inspection…</div>';
  const data = await api.get(`/api/inspections/${encodeURIComponent(key)}`);
  const byCode = Object.fromEntries(data.points.map((p) => [p.code, p]));
  const R = (S.review = { key, data, byCode, filter: S.review?.key === key ? S.review.filter : "all", showBoxes: true, actual: false, hot: null, point: null });
  const startCode = code && byCode[code] ? code
    : (data.points.find((p) => p.review_state === "pending" && p.count) || data.points.find((p) => p.review_state === "pending") || data.points.find((p) => p.status === "inspected") || data.points[0])?.code;
  R.current = startCode;
  renderReviewShell();
  await loadPoint(startCode);
  document.onkeydown = reviewKeys;
}

function renderReviewShell() {
  const R = S.review, d = R.data, r = d.review;
  const done = r.approved + r.failed;
  const v = d.validation || {};
  const vbadge = v.ok === false ? `<button class="badge bad" id="showval" style="border:0;cursor:pointer">${v.errors.length} validation errors</button>`
    : v.ok ? `<span class="badge ok" title="Checked ${esc(fmtDate(v.checked_at))}">✓ Valid package</span>` : "";
  const appr = r.package_approved
    ? `<span class="badge ok">✓ Approved by ${esc(r.approved_by)}</span><a class="btn btn-primary" href="#/upload/${encodeURIComponent(R.key)}">Publish →</a>`
    : `<button class="btn" id="bulkclean" ${r.pending ? "" : "disabled"} title="Approve every photo with no findings that is still waiting">Approve clean photos</button>
       <button class="btn btn-ok" id="approvepkg" ${r.pending ? "disabled" : ""} title="${r.pending ? `${r.pending} photos still need a decision` : "Approve the package for upload"}">Approve package…</button>`;
  const up = d.upload && d.upload.status === "published" ? '<span class="badge ok">Published</span>' : "";
  main.innerHTML = `<div class="review-head card" style="padding:12px 18px">
    <div class="title"><h1>${esc(d.turbine_code)} <span class="muted" style="font-weight:500">· ${esc(fmtDate(d.inspection_date).slice(0, 10))}</span></h1>
      <div class="small muted" style="margin-top:3px">ID <span class="mono">${esc(d.inspection_id)}</span> · ${esc(d.model?.model_name || "")} ${esc(d.model?.model_version || "")}${modeBadge(d.model)} · format ${esc(d.schema_version)}</div>
      <div class="small row" style="margin-top:5px;gap:8px">${vbadge}${up}${up ? "" : `<a href="#/select/${encodeURIComponent(R.key)}">Choose photos for the model</a> ·`}<a href="#/upload/${encodeURIComponent(R.key)}">Package &amp; publish →</a></div></div>
    <div class="stats"><div class="stat"><b>${d.photos}</b><span>photos</span></div><div class="stat"><b>${d.detections}</b><span>findings</span></div>
      <div class="stat"><b>${d.gaps}</b><span>no image</span></div>${r.not_analysed ? `<div class="stat" title="Photos left out of the model run: published as Not analysed"><b>${r.not_analysed}</b><span>not analysed</span></div>` : ""}</div>
    <div class="review-progress"><div class="lbl"><span>Reviewed</span><span>${done} / ${r.reviewable}</span></div><div class="bar ok"><i style="width:${pct(done, r.reviewable)}%"></i></div>
      <div class="small faint" style="margin-top:4px">${r.approval_voided ? '<span style="color:var(--warn)">Changed after approval — approve again</span>' : `${d.removed} box${d.removed === 1 ? "" : "es"} removed`}</div></div>
    <div class="row" style="margin-left:auto">${appr}</div>
  </div>
  <div class="review">
    <div class="card mapcard" id="map"></div>
    <div class="card viewer" id="viewer"><div class="loading">Loading…</div></div>
  </div>`;
  renderMap();
  const sv = $("#showval");
  if (sv) sv.onclick = () => modal(`<h2>Validation errors</h2><div class="note bad"><ul>${v.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div><div class="acts"><button class="btn" data-close>Close</button></div>`);
  const bc = $("#bulkclean");
  if (bc) bc.onclick = bulkClean;
  const ap = $("#approvepkg");
  if (ap) ap.onclick = approvePackage;
}

function sqClass(p) {
  const c = ["sq"];
  if (p.status === "unavailable") c.push("unavailable");
  else if (p.status === "failed") c.push("failed");
  else if (p.analysis_status === "not_analysed") c.push("notanalysed");
  else if (p.max_cat) c.push("c" + p.max_cat);
  if (p.review_state === "approved") c.push("approved");
  if (p.code === S.review.current) c.push("sel");
  const f = S.review.filter;
  if ((f === "findings" && !p.count) || (f === "pending" && p.review_state !== "pending")) c.push("dim");
  return c.join(" ");
}
function sqTitle(p) {
  const st = p.status !== "inspected" ? `${p.status}: ${p.reason || ""}` : p.analysis_status === "not_analysed" ? "not analysed (left out of the model run)" : `${p.count} finding${p.count === 1 ? "" : "s"}${p.max_cat ? " · max CAT " + p.max_cat : ""} · ${p.review_state}`;
  return `${p.code} — ${st}`;
}
const sq = (p) => `<button class="${sqClass(p)}" data-code="${p.code}" title="${esc(sqTitle(p))}" aria-label="${esc(sqTitle(p))}"></button>`;

function renderMap() {
  const R = S.review, pts = R.data.points;
  const f = R.filter;
  let html = `<div class="filters">${[["all", "All"], ["findings", "With findings"], ["pending", "To review"]].map(([k, l]) => `<button class="btn btn-sm ${f === k ? "on" : ""}" data-filter="${k}">${l}</button>`).join("")}</div>`;
  for (const b of [1, 2, 3]) {
    const bp = pts.filter((p) => p.code.startsWith(`B${b}-`));
    const n = bp.reduce((a, p) => a + p.count, 0);
    html += `<div class="blade"><h4><span>Blade ${b}</span><span class="faint">${n} finding${n === 1 ? "" : "s"}</span></h4>`;
    for (const s of SIDES) html += `<div class="prow"><span class="lbl" title="${SIDE_NAMES[s]}">${s}</span><div class="squares">${bp.filter((p) => p.code.slice(3, 5) === s).map(sq).join("")}</div></div>`;
    html += '<div class="axis"><span>root · P01</span><span>P20 · tip</span></div></div>';
  }
  for (const g of ["nacelle", "tower"]) {
    const gp = pts.filter((p) => p.group === g);
    if (!gp.length) continue;
    html += `<div class="blade"><h4><span>${GROUP_NAMES[g]}</span><span class="faint">${gp.length} photos${R.data.schema_version === "1.0" ? " · not in a 1.0 package" : ""}</span></h4><div class="prow"><span class="lbl">${g === "nacelle" ? "NAC" : "TWR"}</span><div class="squares wrap">${gp.map(sq).join("")}</div></div></div>`;
  }
  html += `<div class="legend"><span><i class="sq"></i>Clean</span>${[1, 2, 3, 4, 5].map((c) => `<span><i class="sq c${c}"></i>CAT ${c}</span>`).join("")}
    <span><i class="sq approved"></i>Approved</span><span><i class="sq notanalysed"></i>Not analysed</span><span><i class="sq failed"></i>Unusable</span><span><i class="sq unavailable"></i>No photo</span></div>`;
  const map = $("#map");
  map.innerHTML = html;
  $$("[data-filter]", map).forEach((b) => (b.onclick = () => { R.filter = b.dataset.filter; renderMap(); }));
  $$(".sq[data-code]", map).forEach((b) => (b.onclick = () => loadPoint(b.dataset.code)));
}

function updateSquare(code) {
  const p = S.review.byCode[code];
  const el = $(`.sq[data-code="${code}"]`);
  if (el && p) { el.className = sqClass(p); el.title = sqTitle(p); }
}

async function loadPoint(code) {
  const R = S.review;
  const prev = R.current;
  R.current = code;
  R.hot = null;
  updateSquare(prev);
  updateSquare(code);
  history.replaceState(null, "", `#/review/${encodeURIComponent(R.key)}/${encodeURIComponent(code)}`);
  const p = R.byCode[code];
  if (!p || p.status === "unavailable" || (p.status === "failed" && !p.review_state)) {
    R.point = null;
    renderViewer(p);
    return;
  }
  try {
    R.point = await api.get(`/api/inspections/${encodeURIComponent(R.key)}/points/${encodeURIComponent(code)}`);
    if (R.current === code) renderViewer(p);
  } catch (e) { toast(e.message, "bad"); }
}

function describeCode(code, group) {
  if (group === "nacelle" || group === "tower") return `${GROUP_NAMES[group]} · photo ${Number(code.slice(4))}`;
  return `Blade ${code[1]} · ${SIDE_NAMES[code.slice(3, 5)]} · point ${Number(code.slice(6))}`;
}

function renderViewer(mp) {
  const R = S.review, pt = R.point, el = $("#viewer");
  const code = R.current;
  const nav = `<div class="row"><button class="btn btn-sm" id="prev" title="Previous (←)">←</button><button class="btn btn-sm" id="next" title="Next (→)">→</button>
    <button class="btn btn-sm" id="nextpending" title="Next photo to review (N)">Next to review <kbd>N</kbd></button></div>`;
  if (!pt) {
    el.innerHTML = `<div class="viewer-head"><span class="code">${esc(code)}</span><span class="muted">${esc(describeCode(code, mp?.group))}</span><span class="spacer"></span>${nav}</div>
      <div class="stage"><div class="empty-stage"><b>${esc(mp?.status === "failed" ? "Photo could not be processed" : "No photo for this point")}</b><br>${esc(mp?.reason || "")}<br><span class="small">It goes into points.json as "${esc(mp?.status)}" with this reason.</span></div></div>`;
    wireNav();
    return;
  }
  const notAnalysed = pt.analysis_status === "not_analysed" && pt.review_state !== "failed";
  const stateLabel = notAnalysed ? '<span class="badge">Not analysed</span>' : pt.review_state === "approved" ? '<span class="badge ok">✓ Approved</span>'
    : pt.review_state === "failed" ? `<span class="badge bad">Unusable — ${esc(pt.review_reason)}</span>` : '<span class="badge warn">To review</span>';
  const img = `/api/inspections/${encodeURIComponent(R.key)}/image/${encodeURIComponent(code)}?kind=webp`;
  const boxes = pt.detections.map((d, i) => {
    const b = d.bbox, col = CAT_COLOURS[d.severity_suggested];
    return `<div class="box ${d.removed ? "removed" : ""} ${d.manual ? "manual" : ""}" data-i="${i}" style="left:${b.x_min * 100}%;top:${b.y_min * 100}%;width:${(b.x_max - b.x_min) * 100}%;height:${(b.y_max - b.y_min) * 100}%;border-color:${col}">
      <span class="tag" style="background:${col}">${i + 1} · ${esc(S.info.classes[d.class]?.label || d.class)} ${d.manual ? "✎" : d.confidence.toFixed(2)}</span></div>`;
  }).join("");
  const editable = pt.review_state !== "failed" && pt.analysis_status !== "not_analysed";
  const classOptions = (cur) => Object.entries(S.info.classes).map(([k, c]) =>
    `<option value="${esc(k)}" ${k === cur ? "selected" : ""}>${esc(c.label)}</option>`).join("");
  const dets = pt.detections.length ? pt.detections.map((d, i) => `<div class="det ${d.removed ? "removed" : ""}" data-i="${i}">
      <div class="num" style="background:${CAT_COLOURS[d.severity_suggested]}">${i + 1}</div>
      <div class="det-main"><div class="t">${editable && !d.removed
          ? `<select class="cls-select" data-relabel="${d.detection_id}" title="Change the class of this box">${classOptions(d.class)}</select>`
          : esc(S.info.classes[d.class]?.label || d.class)} ${catBadge(d.severity_suggested)} <span class="muted small">${d.manual ? "drawn by hand" : `conf ${d.confidence.toFixed(2)}`}</span>
          ${d.relabeled_from ? `<span class="badge small" title="The model said ${esc(S.info.classes[d.relabeled_from]?.label || d.relabeled_from)}">renamed · model: ${esc(S.info.classes[d.relabeled_from]?.label || d.relabeled_from)}</span>` : ""}
          ${d.pieces > 1 ? `<span class="badge small" title="Tiles 640 joined ${d.pieces} boxes from neighbouring tiles into this one. Its size, and so its CAT, covers all of them.">joined from ${d.pieces} pieces</span>` : ""}</div>
        <div class="s">${d.length_mm != null ? `${d.length_mm} × ${d.width_mm} mm` : "size unknown"} · ${esc(d.severity_reason)}</div>
        ${(d.flags || []).map((f) => `<div class="flag">⚠ ${esc(f)}</div>`).join("")}
        ${d.removed && d.removed_note ? `<div class="s">Removed: ${esc(d.removed_note)}</div>` : ""}</div>
      <div>${d.removed ? `<button class="btn btn-sm" data-restore="${d.detection_id}">Restore</button>` : `<button class="btn btn-sm btn-danger" data-remove="${d.detection_id}" data-manual="${d.manual ? 1 : ""}" title="${d.manual ? "Delete this hand-drawn box" : "Remove this box"} (X)">${d.manual ? "Delete" : "Remove"}</button>`}</div></div>`).join("")
    : '<p class="muted">No findings above the class thresholds — a clean point. If the model missed a defect, use <b>Draw box</b>.</p>';
  const dropped = pt.dropped || {};
  const unknown = Object.entries(dropped.unknown_class || {}).map(([k, n]) => `${k} ×${n}`).join(", ");
  const tl = dropped.tiles;
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const info = [
    ...(tl ? [["Tiles 640", `${plural(tl.tiles, "tile")} · ${plural(tl.raw, "box")} → ${tl.kept} after clean-up (${plural(tl.duplicate, "duplicate")}, ${plural(tl.class_conflict, "class conflict")}, ${tl.merged} merged)`]] : []),
    ["Photo", pt.source], ["Captured", fmtDate(pt.captured_at)], ["Original", pt.orig_width ? `${pt.orig_width} × ${pt.orig_height}` : "—"],
    ["WebP", `${pt.image_width} × ${pt.image_height}`], ["Zone", pt.zone || "—"],
    ["Distance to blade", pt.distance_to_target_m ? `${pt.distance_to_target_m} m (${pt.distance_source})` : "unknown"],
    ["mm per px (WebP)", pt.mm_per_px ?? "unknown"],
    ["Dropped", `${dropped.below_threshold || 0} below threshold${unknown ? ` · unknown classes: ${unknown}` : ""}`],
  ].map(([k, v]) => `<div><span>${esc(k)}</span>${esc(v)}</div>`).join("");
  const failed = pt.review_state === "failed";
  el.innerHTML = `<div class="viewer-head"><span class="code">${esc(code)}</span><span class="muted">${esc(describeCode(code, pt.group))}</span>${stateLabel}<span class="spacer"></span>${nav}</div>
    <div class="stage ${R.showBoxes ? "" : "noboxes"} ${R.actual ? "actual" : ""} ${R.drawing && editable ? "drawing" : ""}" id="stage"><div class="frame" id="frame"><img src="${img}" alt="${esc(code)}" draggable="false"><div class="boxes">${failed ? "" : boxes}</div></div></div>
    <div class="toolbar">
      ${failed ? `<button class="btn" id="reset">Restore photo <kbd>R</kbd></button>`
        : notAnalysed ? `<a class="btn" href="#/select/${encodeURIComponent(R.key)}">Choose photos for the model…</a><button class="btn" id="fail">Mark unusable <kbd>U</kbd></button>`
        : `<button class="btn btn-ok" id="approve" ${pt.review_state === "approved" ? "disabled" : ""}>✓ Approve <kbd>A</kbd></button>
           <button class="btn" id="fail">Mark unusable <kbd>U</kbd></button>
           ${pt.review_state === "approved" ? '<button class="btn" id="reset">Undo approval <kbd>R</kbd></button>' : ""}`}
      ${editable ? `<button class="btn ${R.drawing ? "btn-primary" : ""}" id="tdraw" title="Drag on the photo to draw a box the model missed (D, Esc to stop)">${R.drawing ? "Drawing… click to stop" : "✎ Draw box"} <kbd>D</kbd></button>` : ""}
      <span class="spacer"></span>
      <label class="check"><input type="checkbox" id="tboxes" ${R.showBoxes ? "checked" : ""}> Boxes <kbd>B</kbd></label>
      <button class="btn btn-sm" id="tactual">${R.actual ? "Fit to width" : "Actual size"} <kbd>F</kbd></button>
      <a class="btn btn-sm" target="_blank" href="/api/inspections/${encodeURIComponent(R.key)}/image/${encodeURIComponent(code)}?kind=annotated">Annotated copy ↗</a>
    </div>
    <div class="side-panel"><div><h3>Findings (${pt.kept_count})</h3><div class="dets">${failed ? '<p class="muted">Marked unusable: this point has no image or findings in the package.</p>'
      : notAnalysed ? '<div class="note">The model was not run on this photo. It is published with its image as <b>Not analysed</b>, never as clean. To analyse it, select it in <b>Choose photos for the model</b> and run the model again.</div>' : dets}</div></div>
      <div><h3>Point</h3><div class="pointinfo">${info}</div>${pt.reviewed_by ? `<p class="small faint" style="margin-top:12px">Last decision by ${esc(pt.reviewed_by)} · ${esc(fmtDate(pt.reviewed_at))}</p>` : ""}</div></div>`;
  wireNav();
  const on = (id, fn) => { const b = $("#" + id); if (b) b.onclick = fn; };
  on("approve", () => act("approve", { advance: true }));
  on("fail", markUnusable);
  on("reset", () => act("reset"));
  $("#tboxes").onchange = (e) => { R.showBoxes = e.target.checked; $("#stage").classList.toggle("noboxes", !R.showBoxes); };
  on("tactual", () => { R.actual = !R.actual; renderViewer(mp); });
  $$("[data-remove]").forEach((b) => (b.onclick = () => act("remove_detection", { detection_id: b.dataset.remove, manual: !!b.dataset.manual })));
  $$("[data-relabel]").forEach((sel) => (sel.onchange = () => act("relabel_detection", { detection_id: sel.dataset.relabel, class: sel.value })));
  on("tdraw", () => { R.drawing = !R.drawing; renderViewer(mp); });
  if (editable) wireDrawing(mp);
  $$("[data-restore]").forEach((b) => (b.onclick = () => act("restore_detection", { detection_id: b.dataset.restore })));
  const hot = (i) => { R.hot = i; $$(".box, .det").forEach((x) => x.classList.toggle("hot", x.dataset.i === String(i))); };
  $$(".det, .box").forEach((x) => { x.onmouseenter = () => hot(x.dataset.i); x.onmouseleave = () => hot(null); });
  $$(".box").forEach((x) => (x.onclick = () => { const row = $(`.det[data-i="${x.dataset.i}"]`); if (row) row.scrollIntoView({ block: "nearest" }); hot(x.dataset.i); }));
}

/* Manual annotation: drag a box on the photo, then pick its class. Coordinates are fractions of the photo. */
function wireDrawing(mp) {
  const R = S.review, frame = $("#frame");
  if (!frame || !R.drawing) return;
  let start = null, rect = null;
  const at = (e) => {
    const r = frame.getBoundingClientRect();
    return { x: Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), y: Math.min(1, Math.max(0, (e.clientY - r.top) / r.height)) };
  };
  frame.onpointerdown = (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    frame.setPointerCapture(e.pointerId);
    start = at(e);
    rect = document.createElement("div");
    rect.className = "draw-rect";
    frame.appendChild(rect);
  };
  frame.onpointermove = (e) => {
    if (!start) return;
    const p = at(e);
    Object.assign(rect.style, { left: `${Math.min(start.x, p.x) * 100}%`, top: `${Math.min(start.y, p.y) * 100}%`,
      width: `${Math.abs(p.x - start.x) * 100}%`, height: `${Math.abs(p.y - start.y) * 100}%` });
  };
  frame.onpointerup = async (e) => {
    if (!start) return;
    const p = at(e), s0 = start;
    start = null;
    const bbox = { x_min: Math.min(s0.x, p.x), y_min: Math.min(s0.y, p.y), x_max: Math.max(s0.x, p.x), y_max: Math.max(s0.y, p.y) };
    if (bbox.x_max - bbox.x_min < 0.005 || bbox.y_max - bbox.y_min < 0.005) { rect.remove(); return; }   // a click, not a box
    const cls = await pickClass();
    rect.remove();
    if (cls) act("add_detection", { class: cls, bbox });
  };
}

function pickClass() {
  const R = S.review;
  return new Promise((resolve) => {
    const items = Object.entries(S.info.classes).map(([k, c], i) => `<button class="btn cls-choice ${k === R.lastClass ? "btn-primary" : ""}" data-cls="${esc(k)}">
      <kbd>${i + 1}</kbd> ${esc(c.label)} <span class="muted small">CAT ${c.cat[0]}–${c.cat[1]}</span></button>`).join("");
    modal(`<h2>Class for the new box</h2><p class="muted">The suggested CAT is worked out from the class, the box size and the zone, like the model's boxes.</p>
      <div class="cls-list">${items}</div><div class="acts"><button class="btn" data-close>Cancel</button></div>`, (m, close) => {
      const keys = Object.keys(S.info.classes);
      const choose = (k) => { R.lastClass = k; document.removeEventListener("keydown", onKey, true); close(); resolve(k); };
      const onKey = (e) => {
        if (/^[1-9]$/.test(e.key) && keys[Number(e.key) - 1]) { e.preventDefault(); e.stopPropagation(); choose(keys[Number(e.key) - 1]); }
        if (e.key === "Escape") { document.removeEventListener("keydown", onKey, true); close(); resolve(null); }
      };
      document.addEventListener("keydown", onKey, true);
      $$("[data-cls]", m).forEach((b) => (b.onclick = () => choose(b.dataset.cls)));
      $$("[data-close]", m).forEach((b) => (b.onclick = () => { document.removeEventListener("keydown", onKey, true); close(); resolve(null); }));
      m.onclick = (e) => { if (e.target === m) { document.removeEventListener("keydown", onKey, true); close(); resolve(null); } };
    });
  });
}

function wireNav() {
  const b = (id, fn) => { const el = $("#" + id); if (el) el.onclick = fn; };
  b("prev", () => step(-1));
  b("next", () => step(1));
  b("nextpending", nextPending);
}

function orderedCodes() { return S.review.data.points.map((p) => p.code); }
function step(dir) {
  const codes = orderedCodes();
  const R = S.review;
  let i = codes.indexOf(R.current);
  for (let k = 0; k < codes.length; k++) {
    i = (i + dir + codes.length) % codes.length;
    const p = R.byCode[codes[i]];
    const f = R.filter;
    if ((f === "findings" && !p.count) || (f === "pending" && p.review_state !== "pending")) continue;
    return loadPoint(codes[i]);
  }
}
function nextPending() {
  const codes = orderedCodes();
  const R = S.review;
  const i = codes.indexOf(R.current);
  for (let k = 1; k <= codes.length; k++) {
    const c = codes[(i + k) % codes.length];
    if (R.byCode[c].review_state === "pending") return loadPoint(c);
  }
  toast("Every photo has a decision. Approve the package when ready.", "ok");
}

async function act(action, extra = {}) {
  const R = S.review;
  const by = await ensureReviewer();
  if (!by) return;
  const code = R.current;
  try {
    const { manual, advance, ...send } = extra;
    const res = await api.post(`/api/inspections/${encodeURIComponent(R.key)}/review`, { code, action, by, ...send });
    const pt = res.point;
    R.point = pt;
    const mp = R.byCode[code];
    Object.assign(mp, {
      review_state: pt.review_state, count: pt.kept_count, max_cat: pt.max_cat,
      status: pt.review_state === "failed" ? "failed" : pt.status,
    });
    R.data.review = res.review;
    if (["remove_detection", "restore_detection", "fail", "reset", "add_detection", "relabel_detection"].includes(action)) R.data.validation = null;
    R.data.detections = R.data.points.reduce((a, p) => a + (p.status === "inspected" ? p.count : 0), 0);
    if (action === "remove_detection" && !extra.manual) R.data.removed += 1;
    if (action === "restore_detection") R.data.removed -= 1;
    const keepCode = R.current;
    renderReviewShell();
    R.current = keepCode;
    renderViewer(mp);
    if (action === "remove_detection") toast(extra.manual ? "Hand-drawn box deleted." : "Box removed. It stays in the QA note for retraining.");
    if (action === "add_detection") toast(`Box added: ${S.info.classes[extra.class]?.label || extra.class}`, "ok");
    if (action === "relabel_detection") toast(`Class changed to ${S.info.classes[extra.class]?.label || extra.class}`, "ok");
    if (extra.advance) nextPending();
  } catch (e) { toast(e.message, "bad"); }
}

async function markUnusable() {
  const reason = await askText({ title: `Mark ${S.review.current} unusable`, body: '<p class="muted">The point becomes "failed" in points.json with this reason, with no image and no findings.</p>', label: "Reason", quick: FAIL_REASONS, okText: "Mark unusable", danger: true });
  if (reason) act("fail", { reason, advance: true });
}

async function bulkClean() {
  const R = S.review;
  const clean = R.data.points.filter((p) => p.review_state === "pending" && !p.count).length;
  if (!clean) return toast("No clean photos are waiting for review.");
  if (!(await confirmBox(`Approve ${clean} clean photos?`, `<p>These photos have no findings above the thresholds. Approving them in bulk is quick, but the model can miss defects — skim them first if you have time.</p>`, `Approve ${clean}`))) return;
  const by = await ensureReviewer();
  if (!by) return;
  try {
    const r = await api.post(`/api/inspections/${encodeURIComponent(R.key)}/bulk`, { action: "approve_clean", by });
    toast(`${r.approved} clean photos approved`, "ok");
    viewReview(R.key, R.current);
  } catch (e) { toast(e.message, "bad"); }
}

async function approvePackage() {
  const R = S.review, d = R.data;
  const by = await ensureReviewer();
  if (!by) return;
  const byCat = {};
  d.points.forEach((p) => { if (p.max_cat && p.status === "inspected") byCat[p.max_cat] = (byCat[p.max_cat] || 0) + 1; });
  const failed = d.points.filter((p) => p.status === "failed").length;
  const unavailable = d.points.filter((p) => p.status === "unavailable").length;
  modal(`<h2>Approve package for publishing</h2>
    <p><b>${esc(d.turbine_code)}</b> · ${esc(fmtDate(d.inspection_date))} · format ${esc(d.schema_version)}</p>
    <div class="note"><ul style="margin:0">
      <li>${d.photos - failed + (d.gaps - failed - unavailable)} photos with images, ${d.detections} findings ${Object.keys(byCat).sort().map((c) => catBadge(Number(c)) + "×" + byCat[c]).join(" ")}</li>
      ${d.review.not_analysed ? `<li><b>${d.review.not_analysed} photos not analysed</b> (left out of the model run): published with their images as "Not analysed". The database needs migration 0003 for this.</li>` : ""}
      <li>${failed} marked unusable, ${unavailable} with no photo — package status will be <b>${failed + unavailable ? "partial" : "complete"}</b></li>
      <li>${d.removed} boxes removed in review (kept in the QA note)</li></ul></div>
    <label class="field" style="margin-top:12px"><span>Approved by</span><input type="text" id="apby" value="${esc(by)}"></label>
    <label class="check" style="margin-top:10px"><input type="checkbox" id="apok"> <span>I reviewed the findings and the package is ready to publish to CompliQ.</span></label>
    <div id="aperr"></div>
    <div class="acts"><button class="btn" data-close>Cancel</button><button class="btn btn-ok" id="apgo" disabled>Approve</button></div>`,
  (m, close) => {
    $("#apok", m).onchange = (e) => ($("#apgo", m).disabled = !e.target.checked);
    $("#apgo", m).onclick = async () => {
      $("#apgo", m).disabled = true;
      try {
        await api.post(`/api/inspections/${encodeURIComponent(R.key)}/approve`, { by: $("#apby", m).value.trim() });
        close();
        toast("Package approved — ready to publish", "ok");
        location.hash = `#/upload/${encodeURIComponent(R.key)}`;
      } catch (e) { $("#aperr", m).innerHTML = `<div class="note bad" style="margin-top:10px">${esc(e.message)}</div>`; $("#apgo", m).disabled = false; }
    };
  });
}

function reviewKeys(e) {
  if (!S.review || !$("#modal").hidden || ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
  const R = S.review, pt = R.point;
  const k = e.key.toLowerCase();
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (k === "arrowright") { e.preventDefault(); step(1); }
  else if (k === "arrowleft") { e.preventDefault(); step(-1); }
  else if (k === "n") nextPending();
  else if (k === "b") { R.showBoxes = !R.showBoxes; const c = $("#tboxes"); if (c) c.checked = R.showBoxes; $("#stage")?.classList.toggle("noboxes", !R.showBoxes); }
  else if (k === "f") $("#tactual")?.click();
  else if (k === "d" && $("#tdraw")) $("#tdraw").click();
  else if (k === "escape" && R.drawing) $("#tdraw")?.click();
  else if (!pt) return;
  else if (k === "a" && pt.review_state === "pending") act("approve", { advance: true });
  else if (k === "u" && pt.review_state !== "failed") markUnusable();
  else if (k === "r" && pt.review_state !== "pending") act("reset");
  else if (/^[1-9]$/.test(k) && pt.detections[Number(k) - 1]) {
    R.hot = String(Number(k) - 1);
    $$(".box, .det").forEach((x) => x.classList.toggle("hot", x.dataset.i === R.hot));
  } else if ((k === "x" || k === "delete") && R.hot != null && pt.detections[R.hot] && !pt.detections[R.hot].removed) {
    act("remove_detection", { detection_id: pt.detections[R.hot].detection_id, manual: !!pt.detections[R.hot].manual });
  }
}

/* ---------------------------------------------------------------- choose photos for the model */
async function viewSelect(key) {
  main.innerHTML = '<div class="loading">Loading photos…</div>';
  const [d, sel] = await Promise.all([api.get(`/api/inspections/${encodeURIComponent(key)}`), api.get(`/api/inspections/${encodeURIComponent(key)}/selection`)]);
  if (!sel.photos.length) {
    main.innerHTML = `<div class="card"><h2>No photos yet</h2><p class="muted">Upload the photos first (New inspection), then choose which go through the model.</p><a class="btn" href="#/upload/${encodeURIComponent(key)}">Back</a></div>`;
    return;
  }
  const published = d.upload && d.upload.status === "published";
  const P = { key, photos: sel.photos, byCode: Object.fromEntries(sel.photos.map((p) => [p.code, p])), last: null, dirty: false, ms: sel.ms_per_photo };
  const order = P.photos.map((p) => p.code);
  const thumb = (c) => `/api/inspections/${encodeURIComponent(key)}/image/${encodeURIComponent(c)}?kind=thumb`;
  const tile = (p) => `<button class="ptile ${p.selected ? "on" : ""}" data-code="${esc(p.code)}" title="${esc(p.code)}${p.analysed ? ` · analysed before (${p.detections} finding${p.detections === 1 ? "" : "s"}); selecting it again reuses that result` : ""}">
      ${p.has_image ? `<img loading="lazy" src="${thumb(p.code)}" alt="">` : '<span class="noimg">no image</span>'}
      <span class="pcode">${esc(p.code.slice(-2))}</span>${p.analysed ? '<span class="pdone" aria-hidden="true"></span>' : ""}<span class="pcheck" aria-hidden="true"></span></button>`;
  let grid = "";
  for (const b of [1, 2, 3]) {
    const rows = SIDES.map((s) => P.photos.filter((p) => p.code.startsWith(`B${b}-${s}-`))).filter((r) => r.length);
    if (!rows.length) continue;
    grid += `<div class="card selblade"><div class="row" style="margin-bottom:8px"><h2 style="margin:0">Blade ${b}</h2><button class="btn btn-sm" data-group="B${b}-">Select / clear blade</button></div>`;
    for (const r of rows) {
      const s = r[0].code.slice(3, 5);
      grid += `<div class="selrow"><button class="btn btn-sm rowbtn" data-group="${esc(r[0].code.slice(0, 6))}" title="Select / clear ${SIDE_NAMES[s]}">${s}</button><div class="ptiles">${r.map(tile).join("")}</div></div>`;
    }
    grid += `<div class="axis small faint" style="margin-left:52px"><span>root · P01</span><span>P20 · tip</span></div></div>`;
  }
  for (const g of ["nacelle", "tower"]) {
    const gp = P.photos.filter((p) => p.group === g);
    if (gp.length) grid += `<div class="card selblade"><div class="row" style="margin-bottom:8px"><h2 style="margin:0">${GROUP_NAMES[g]}</h2><button class="btn btn-sm" data-group="${g === "nacelle" ? "NAC-" : "TWR-"}">Select / clear all</button></div><div class="ptiles wrap">${gp.map(tile).join("")}</div></div>`;
  }
  main.innerHTML = `<div class="page-head"><div><h1>Choose photos for the model · ${esc(d.turbine_code)} <span class="muted" style="font-weight:500">${esc(fmtDate(d.inspection_date).slice(0, 10))}</span></h1>
      <div class="sub">Selected photos go through the model. The others keep their uploaded image and are published as <b>Not analysed</b>, never as clean.</div></div>
    <div class="actions"><a class="btn" href="#/upload/${encodeURIComponent(key)}">← Package</a></div></div>
  ${published ? '<div class="note warn" style="margin-bottom:14px">This inspection is already published. A new selection only applies if you start it again as a new inspection.</div>' : ""}
  <div class="card selbar">
    <div class="selcount"><b id="selnum"></b><span class="muted" id="seltime"></span></div>
    <div class="row" style="gap:6px;flex-wrap:wrap">
      <button class="btn btn-sm" data-preset="all">All</button><button class="btn btn-sm" data-preset="none">None</button><button class="btn btn-sm" data-preset="invert">Invert</button>
      <span class="faint small" style="margin:0 4px">Zone:</span>
      ${[["1-7", "Root P01–07"], ["8-14", "Mid P08–14"], ["15-20", "Tip P15–20"]].map(([z, l]) => `<button class="btn btn-sm" data-zone="${z}" title="Selects this zone on every blade side; if it is already all selected, clears it">${l}</button>`).join("")}
    </div>
    <div class="row" style="margin-left:auto;gap:8px"><span class="small faint" id="selsaved"></span><button class="btn" id="selsave">Save selection</button><button class="btn btn-primary" id="selrun" ${published ? "disabled" : ""}>Save and run the model…</button></div>
  </div>
  <p class="small muted" style="margin:6px 2px 12px">Click a photo to select or clear it; Shift-click to do a whole range. The side buttons (SS, LE, PS, TE) do a whole row. A dot means the photo was analysed before: selecting it again reuses that result instantly.</p>
  <div class="stack">${grid}</div>`;

  const refresh = () => {
    const n = P.photos.filter((p) => p.selected).length;
    const need = P.photos.filter((p) => p.selected && !p.analysed).length;
    $("#selnum").textContent = `${n} of ${P.photos.length} photos selected`;
    $("#seltime").textContent = need ? ` · ${need} need the model, about ${fmtSecs((need * P.ms) / 1000)}` : n ? " · all already analysed: no model time" : " · nothing will be analysed";
    $("#selsaved").textContent = P.dirty ? "Not saved yet" : sel.at ? `Saved ${fmtDate(sel.at)} UTC${sel.by ? " by " + sel.by : ""}` : "Every photo selected (default)";
    $$(".ptile").forEach((t) => t.classList.toggle("on", P.byCode[t.dataset.code].selected));
  };
  const setMany = (codes, on) => { codes.forEach((c) => { P.byCode[c].selected = on; }); P.dirty = true; refresh(); };
  const toggleGroup = (codes) => setMany(codes, !codes.every((c) => P.byCode[c].selected));
  $$(".ptile").forEach((t) => (t.onclick = (e) => {
    const c = t.dataset.code;
    const on = !P.byCode[c].selected;
    if (e.shiftKey && P.last && P.last !== c) {
      const [a, b] = [order.indexOf(P.last), order.indexOf(c)].sort((x, y) => x - y);
      setMany(order.slice(a, b + 1), on);
    } else setMany([c], on);
    P.last = c;
  }));
  $$("[data-group]").forEach((b) => (b.onclick = () => toggleGroup(order.filter((c) => c.startsWith(b.dataset.group)))));
  $$("[data-preset]").forEach((b) => (b.onclick = () => {
    const k = b.dataset.preset;
    if (k === "all") setMany(order, true); else if (k === "none") setMany(order, false);
    else { P.photos.forEach((p) => { p.selected = !p.selected; }); P.dirty = true; refresh(); }
  }));
  $$("[data-zone]").forEach((b) => (b.onclick = () => {
    const [lo, hi] = b.dataset.zone.split("-").map(Number);
    toggleGroup(order.filter((c) => /^B\d-/.test(c) && Number(c.slice(-2)) >= lo && Number(c.slice(-2)) <= hi));
  }));
  const save = async () => {
    const by = await ensureReviewer();
    if (!by) return false;
    try {
      const r = await api.put(`/api/inspections/${encodeURIComponent(key)}/selection`, { excluded: P.photos.filter((p) => !p.selected).map((p) => p.code), by });
      Object.assign(sel, { at: r.at, by: r.by });
      P.dirty = false; refresh(); toast("Selection saved", "ok");
      return true;
    } catch (e) { toast(e.message, "bad"); return false; }
  };
  $("#selsave").onclick = save;
  $("#selrun").onclick = async () => {
    if (!P.photos.some((p) => p.selected) && !(await confirmBox("No photos selected?", "<p>Every photo is published as <b>Not analysed</b>. Continue?</p>", "Continue"))) return;
    if (await save()) runModelDialog(key);
  };
  refresh();
}

/* ---------------------------------------------------------------- package + upload */
async function viewUpload(key) {
  main.innerHTML = '<div class="loading">Loading package…</div>';
  const [d, info] = await Promise.all([api.get(`/api/inspections/${encodeURIComponent(key)}`), api.get("/api/info")]);
  S.info = info;
  const r = d.review, v = d.validation || { errors: [], warnings: [] };
  const up = d.upload;
  const insp = d.inspection || {};
  const cf = info.settings.cloudflare || {};
  const connected = !!(cf.account_id && cf.d1_database_id && cf.api_token_set && cf.r2_access_key_id && cf.r2_secret_access_key_set);
  const valHtml = v.ok === false ? `<div class="note bad"><b>${v.errors.length} errors</b><ul>${v.errors.slice(0, 30).map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>`
    : v.ok ? '<div class="note ok">✓ Passes every rule in the ML spec' + (d.schema_version === "1.1" ? " plus the 1.1 nacelle/tower rules" : "") + ".</div>" : '<div class="note">Not validated yet.</div>';
  const warnHtml = (v.warnings || []).length ? `<details><summary>${v.warnings.length} warning${v.warnings.length === 1 ? "" : "s"}</summary><ul class="small">${v.warnings.slice(0, 40).map((w) => `<li>${esc(w)}</li>`).join("")}</ul></details>` : "";
  const published = up && up.status === "published";
  const ing = d.ingest && d.ingest.state !== "discarded" ? d.ingest : null;
  const ran = !!d.run_state;
  const draftCard = !ing ? "" : `<div class="card"><h2>Uploaded to CompliQ first</h2>
      ${ing.state === "complete"
        ? `<div class="note ${published ? "ok" : "info"}">${ing.image_count || ing.uploaded} photos of <b>${esc(ing.turbine?.code || d.turbine_code)}</b> are in <b>${esc(ing.org_name || "")}</b> since ${esc(fmtDate(ing.finished_at))} UTC (by ${esc(ing.by || "")}). ${published ? "Published." : "Admins see it as <b>In progress</b>; nobody else sees it until the findings are published."}</div>`
        : `<div class="note warn">The upload stopped after ${ing.uploaded} photos. Open <a href="${turbineHash(ing.org_id, ing.turbine?.code || d.turbine_code)}">${esc(ing.turbine?.code || d.turbine_code)}</a> and choose <b>Continue the upload</b>: photos already sent are skipped.</div>`}
      ${published ? "" : `<div class="row" style="margin-top:12px"><a class="btn" href="#/select/${encodeURIComponent(key)}">Choose photos for the model…</a>${ran ? "" : '<button class="btn btn-primary" id="runmodel">Run the model…</button>'}${ing.state === "complete" && connected ? '<button class="btn btn-danger" id="discard">Discard draft…</button>' : ""}</div>
        ${ran ? "" : '<p class="small muted" style="margin-top:8px">The model runs on the original photos on this laptop. Nothing more is sent until you publish.</p>'}`}
    </div>`;
  main.innerHTML = `<div class="page-head"><div><h1>Package · ${esc(d.turbine_code)} <span class="muted" style="font-weight:500">${esc(fmtDate(d.inspection_date).slice(0, 10))}</span></h1>
      <div class="sub">Inspection ID <span class="mono">${esc(d.inspection_id)}</span></div></div>
    <div class="actions"><a class="btn" href="#/review/${encodeURIComponent(key)}">← Review</a></div></div>
  <div class="grid2">
    <div class="stack">
      <div class="card"><h2>Package contents</h2>
        <div class="pointinfo" style="margin-bottom:14px">
          <div><span>Turbine</span>${esc(d.turbine_code)}</div><div><span>Blade length</span>${insp.blade_length_m != null ? esc(insp.blade_length_m) + " m" : "not set"}</div>
          <div><span>Images</span>${d.photos}</div><div><span>Findings</span>${d.detections}</div>
          <div><span>Failed / unavailable</span>${d.gaps}</div>${r.not_analysed ? `<div><span>Not analysed</span>${r.not_analysed}</div>` : ""}<div><span>Model</span>${esc(d.model?.model_name)} ${esc(d.model?.model_version)}${modeBadge(d.model)}</div></div>
        <label class="field"><span>Package format</span><select id="fmt">
          <option value="1.0" ${d.schema_version === "1.0" ? "selected" : ""}>1.0 — blades only</option>
          <option value="1.1" ${d.schema_version === "1.1" ? "selected" : ""}>1.1 — blades + nacelle + tower</option></select>
          <small>CompliQ shows blades today. The database is ready for nacelle and tower (1.1). Changing it rebuilds the package and needs approval again.</small></label>
        <div class="row" style="margin-top:14px"><button class="btn btn-sm" data-open="package">Open package folder</button><button class="btn btn-sm" data-open="qa">Open QA folder</button>${ran || !ing ? '<button class="btn btn-sm" id="reval">Re-validate</button>' : ""}</div>
        <p class="small faint mono" style="margin-top:10px;word-break:break-all">${esc(d.package_dir)}</p>
      </div>
      <div class="card"><h2>Validation</h2>${valHtml}${warnHtml}</div>
    </div>
    <div class="stack">
      ${draftCard}
      ${ing && ing.state === "complete" && !published ? `<div class="card"><h2>Publish the findings</h2>
        ${!connected ? `<div class="note warn">The CompliQ connection is not set up on this laptop. Add the Cloudflare keys in <a href="#/settings">Settings</a>.</div>`
          : !ran ? '<div class="note">Run the model and review the findings first.</div>'
          : `${r.package_approved ? `<div class="note ok" style="margin-bottom:14px">✓ Approved by <b>${esc(r.approved_by)}</b> · ${esc(fmtDate(r.approved_at))} UTC</div>`
            : `<div class="note warn" style="margin-bottom:14px">${r.approval_voided ? "The package changed after it was approved." : "Not approved yet."} Publishing unlocks after the package is approved in <a href="#/review/${encodeURIComponent(key)}">Review</a>.</div>`}
          <div class="row"><button class="btn btn-primary btn-lg" id="pubdraft" ${r.package_approved ? "" : "disabled"}>${up && up.status === "incomplete" ? "Resume publishing" : "Publish findings"}</button>
            <span class="small muted">The photos are already in CompliQ: this adds the findings and makes the inspection visible to the organization.</span></div>
          <div id="upstatus" style="margin-top:14px"></div>`}
      </div>` : ing && ing.state === "complete" ? "" : `<div class="card"><h2>Publish to CompliQ</h2>
        ${!connected ? `<div class="note warn">The CompliQ connection is not set up on this laptop. Add the Cloudflare keys in <a href="#/settings">Settings</a>.</div>`
          : `${r.package_approved ? `<div class="note ok" style="margin-bottom:14px">✓ Approved by <b>${esc(r.approved_by)}</b> · ${esc(fmtDate(r.approved_at))} UTC</div>`
            : `<div class="note warn" style="margin-bottom:14px">${r.approval_voided ? "The package changed after it was approved." : "Not approved yet."} Publishing unlocks after the package is approved in <a href="#/review/${encodeURIComponent(key)}">Review</a>.</div>`}
          <div class="stack">
            <label class="field"><span>Organization</span><select id="org"><option value="">Loading…</option></select></label>
            <label class="field"><span>Turbine</span><select id="turb" disabled><option value="">Choose the organization first</option></select>
              <small>Turbines already in CompliQ for this organization. Pick "Add a new turbine" if it isn't there.</small></label>
            <div id="turbdetail"></div>
          </div>
          <div class="row" style="margin-top:14px"><button class="btn btn-primary btn-lg" id="publish" disabled>${published ? "Publish again" : up && up.status === "incomplete" ? "Resume publishing" : "Publish"}</button>
            <span class="small muted">Sends the images, writes the inspection to the database, then makes it visible in the dashboard.</span></div>
          <div id="upstatus" style="margin-top:14px"></div>`}
      </div>`}
      ${up && !(ing && ing.state === "complete" && !published && up.status !== "incomplete") ? `<div class="card"><h2>In CompliQ</h2>${published
        ? `<div class="note ok">Published to <b>${esc(up.org_name || "")}</b> · ${esc(up.turbine || d.turbine_code)} on ${esc(fmtDate(up.finished_at))} UTC, approved by ${esc(up.approved_by || "")}.<br>${up.images_sent} images sent${up.images_already_there ? `, ${up.images_already_there} already there` : ""}. It is on the dashboard's Inspections tab.</div>
           ${connected ? `<div class="row" style="margin-top:12px"><button class="btn btn-danger" id="unpublish">Delete from CompliQ…</button><span class="small muted">Removes this inspection and its images from the dashboard. The files on this laptop stay.</span></div>` : ""}`
        : up.status === "deleted" ? `<div class="note">Deleted from CompliQ on ${esc(fmtDate(up.deleted_at))} UTC by ${esc(up.deleted_by || "")}. Publish again to put it back.</div>`
        : `<div class="note warn">Not finished: ${esc(up.error)}${(up.details || []).length ? `<ul>${up.details.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}<br>Publish again to finish — images already sent are skipped.</div>`}</div>` : ""}
    </div>
  </div>`;
  $$("[data-open]").forEach((b) => (b.onclick = async () => {
    const res = await api.post(`/api/inspections/${encodeURIComponent(key)}/open`, { which: b.dataset.open });
    if (!res.ok) toast(`Could not open the folder: ${res.path}`, "bad");
  }));
  if ($("#reval")) $("#reval").onclick = async () => { try { await api.post(`/api/inspections/${encodeURIComponent(key)}/validate`); toast("Validated"); viewUpload(key); } catch (e) { toast(e.message, "bad"); } };
  $("#fmt").onchange = async (e) => {
    const ok = await confirmBox("Change package format?", `<p>The package is rebuilt as ${esc(e.target.value)}${r.package_approved ? " and needs approval again" : ""}.</p>`, "Rebuild");
    if (!ok) { e.target.value = d.schema_version; return; }
    try { await api.post(`/api/inspections/${encodeURIComponent(key)}/schema`, { schema_version: e.target.value }); toast(`Rebuilt as ${e.target.value}`); viewUpload(key); }
    catch (err) { toast(err.message, "bad"); }
  };
  const un = $("#unpublish");
  if (un) un.onclick = () => unpublishDialog(key, d.turbine_code);
  if (connected && !(ing && ing.state === "complete")) setupPublishForm(key, d, insp, r);
  const rm = $("#runmodel");
  if (rm) rm.onclick = () => runModelDialog(key);
  const dc = $("#discard");
  if (dc) dc.onclick = () => discardDialog(key, d.turbine_code);
  const pd = $("#pubdraft");
  if (pd) pd.onclick = async () => {
    if (!(await confirmBox("Publish the findings?", `<p><b>${esc(d.turbine_code)}</b> · ${esc(fmtDate(d.inspection_date).slice(0, 10))} → <b>${esc(ing.org_name || "")}</b>, ${d.detections} findings.</p><p>Everyone in that organization will see it on the dashboard as soon as it finishes.</p>`, "Publish"))) return;
    try { S.job = await api.post(`/api/inspections/${encodeURIComponent(key)}/publish`, {}); renderUploadStatus(); pollSoon(); }
    catch (e) { toast(e.message, "bad"); }
  };
  const job = S.job && ["publish", "unpublish", "discard"].includes(S.job.kind) && S.job.workspace === key ? S.job : null;
  if (job) renderUploadStatus();
}

const NEW_TURBINE = "__new__";
const TURBINE_FIELDS = [
  ["code", "Turbine code", "text", true], ["name", "Name", "text"], ["site", "Site", "text"], ["state", "State", "text"],
  ["latitude", "Latitude", "number"], ["longitude", "Longitude", "number"], ["manufacturer", "Manufacturer", "text"],
  ["model", "Model", "text"], ["blade_length_m", "Blade length (m)", "number", true], ["rotor_diameter_m", "Rotor diameter (m)", "number"],
  ["hub_height_m", "Hub height (m)", "number"], ["rated_power_mw", "Rated power (MW)", "number"], ["commissioned_year", "Commissioned (year)", "number"],
];

async function setupPublishForm(key, d, insp, r) {
  const orgSel = $("#org"), turbSel = $("#turb"), detail = $("#turbdetail"), pub = $("#publish");
  let turbines = [];
  const pkgCode = String(d.turbine_code || "").toUpperCase();
  const want = insp.cloud_target?.org_id || localStorage.getItem("studio.org") || "";
  try {
    const orgs = await api.get("/api/cloud/orgs");
    orgSel.innerHTML = `<option value="">Choose the organization…</option>` + orgs.map((o) => `<option value="${esc(o.id)}" ${o.id === want ? "selected" : ""}>${esc(o.name)}${o.is_platform ? " (platform)" : ""}</option>`).join("");
  } catch (e) { orgSel.innerHTML = `<option value="">Could not load</option>`; detail.innerHTML = `<div class="note bad">${esc(e.message)}</div>`; return; }

  const current = () => turbSel.value === NEW_TURBINE ? null : turbines.find((t) => t.code === turbSel.value);
  const loadTurbines = async () => {
    turbSel.disabled = true; pub.disabled = true; detail.innerHTML = "";
    if (!orgSel.value) { turbSel.innerHTML = `<option value="">Choose the organization first</option>`; return; }
    localStorage.setItem("studio.org", orgSel.value);
    turbSel.innerHTML = `<option>Loading…</option>`;
    try { turbines = await api.get(`/api/cloud/turbines?org_id=${encodeURIComponent(orgSel.value)}`); }
    catch (e) { detail.innerHTML = `<div class="note bad">${esc(e.message)}</div>`; return; }
    const match = turbines.find((t) => t.code.toUpperCase() === pkgCode);
    turbSel.innerHTML = `<option value="">Choose the turbine…</option>` + turbines.map((t) => `<option value="${esc(t.code)}" ${match === t ? "selected" : ""}>${esc(t.code)}${t.name && t.name !== t.code ? " — " + esc(t.name) : ""}${t.site ? " · " + esc(t.site) : ""}</option>`).join("") + `<option value="${NEW_TURBINE}" ${match ? "" : "selected"}>+ Add a new turbine…</option>`;
    turbSel.disabled = false;
    renderDetail();
  };

  const field = (t, [k, label, type, req], editable) => `<label class="field"><span>${esc(label)}${req ? " *" : ""}</span><input type="${type}" data-t="${k}" value="${esc(t[k] ?? "")}" ${editable ? "" : "disabled"} ${type === "number" ? 'step="any"' : ""}></label>`;
  const renderDetail = () => {
    const t = current();
    const isNew = turbSel.value === NEW_TURBINE;
    if (!turbSel.value) { detail.innerHTML = ""; pub.disabled = true; return; }
    const base = isNew ? { code: d.turbine_code, blade_length_m: insp.blade_length_m, blade_serials: ["", "", ""] } : t;
    const serials = (base.blade_serials || []).concat(["", "", ""]).slice(0, 3);
    const needSerials = isNew || serials.some((x) => !String(x).trim());
    const otherCode = !isNew && t.code.toUpperCase() !== pkgCode;
    const lenDiff = !isNew && t.blade_length_m && insp.blade_length_m && Math.abs(t.blade_length_m - insp.blade_length_m) > 0.05;
    detail.innerHTML = `${otherCode ? `<div class="note warn" style="margin-bottom:10px">This package was built for <b>${esc(d.turbine_code)}</b>. To publish it under <b>${esc(t.code)}</b>, switch the package to that turbine (it is rebuilt and needs approval again).
          <div style="margin-top:8px"><button class="btn btn-sm" id="switchturb">Switch package to ${esc(t.code)}</button></div></div>` : ""}
      ${lenDiff ? `<div class="note warn" style="margin-bottom:10px">Blade length differs: CompliQ has ${esc(t.blade_length_m)} m, this package used ${esc(insp.blade_length_m)} m (distances along the blade come from the package).</div>` : ""}
      ${isNew ? `<div class="note" style="margin-bottom:10px">New turbine for this organization. It appears in the dashboard's fleet once published.</div>` : `<p class="small muted" style="margin:0 0 8px">${t.in_database ? `In CompliQ with ${t.inspections || 0} published inspection${t.inspections === 1 ? "" : "s"}.` : "In the dashboard's fleet; added to the inspection database on first publish."}</p>`}
      <div class="fields">${TURBINE_FIELDS.map((f) => field(base, f, isNew)).join("")}</div>
      <h3 style="margin-top:14px">Blade serials${needSerials ? " *" : ""}</h3>
      <div class="fields">${["A", "B", "C"].map((b, i) => `<label class="field"><span>Blade ${b} (B${i + 1})</span><input type="text" data-serial="${i}" value="${esc(serials[i])}" ${needSerials ? "" : "disabled"}></label>`).join("")}</div>`;
    const sw = $("#switchturb");
    if (sw) sw.onclick = async () => {
      if (!(await confirmBox(`Switch to ${t.code}?`, `<p>The package is rebuilt for <b>${esc(t.code)}</b>${t.blade_length_m ? ` with blade length ${esc(t.blade_length_m)} m` : ""}. Photo decisions stay; approve the package again.</p>`, "Switch"))) return;
      try { await api.post(`/api/inspections/${encodeURIComponent(key)}/turbine`, { code: t.code, blade_length_m: t.blade_length_m, org_id: orgSel.value, org_name: orgSel.selectedOptions[0]?.textContent }); toast("Switched — approve the package again"); location.hash = `#/review/${encodeURIComponent(key)}`; }
      catch (e) { toast(e.message, "bad"); }
    };
    pub.disabled = !r.package_approved || otherCode;
  };
  orgSel.onchange = loadTurbines;
  turbSel.onchange = renderDetail;
  if (orgSel.value) loadTurbines();

  pub.onclick = async () => {
    const isNew = turbSel.value === NEW_TURBINE;
    const t = isNew ? {} : { ...current() };
    $$("#turbdetail [data-t]").forEach((el) => { if (isNew || !el.disabled) t[el.dataset.t] = el.type === "number" ? (el.value === "" ? null : Number(el.value)) : el.value.trim(); });
    if (isNew || $$("#turbdetail [data-serial]").some((el) => !el.disabled)) t.blade_serials = $$("#turbdetail [data-serial]").map((el) => el.value.trim());
    const errs = [];
    if (!t.code) errs.push("turbine code");
    if (String(t.code || "").toUpperCase() !== pkgCode) errs.push(`turbine code must be ${d.turbine_code} (the package's turbine)`);
    if (!t.blade_length_m) errs.push("blade length");
    if ((t.blade_serials || []).length !== 3 || t.blade_serials.some((x) => !x)) errs.push("all three blade serials");
    if (errs.length) return toast("Missing: " + errs.join(", "), "bad");
    const orgName = orgSel.selectedOptions[0]?.textContent || "";
    if (!(await confirmBox("Publish to CompliQ?", `<p><b>${esc(d.turbine_code)}</b> · ${esc(fmtDate(d.inspection_date).slice(0, 10))} → <b>${esc(orgName)}</b>.</p><p>Everyone in that organization will see it on the dashboard as soon as it finishes.</p>`, "Publish"))) return;
    try {
      S.job = await api.post(`/api/inspections/${encodeURIComponent(key)}/publish`, { org_id: orgSel.value, org_name: orgName, turbine: t });
      renderUploadStatus(); pollSoon();
    } catch (e) { toast(e.message, "bad"); }
  };
}

async function runModelDialog(key) {
  let d = null;
  try { d = await api.get(`/api/inspections/${encodeURIComponent(key)}`); } catch { d = null; }
  const lastMode = d && d.run_state && d.model ? (d.model.mode || "whole") : null;
  let mode = modeOf();
  modal(`<h2>Run the model</h2><p class="muted">The model runs on the original photos of this inspection. The WebPs already uploaded are kept as they are.</p>
    <div class="modebar"><span class="small muted">Mode</span>${modeSwitch("rm-seg", mode)}</div>
    <p class="small muted modehint" id="rm-hint">${esc(MODE_HINTS[mode])}</p>
    <label class="field"><span>Model file</span><input type="text" id="rm-path" value="${esc(modelPathFor(mode))}"></label>
    <div id="rm-warn"></div>
    <div class="acts"><button class="btn" data-close>Cancel</button><button class="btn btn-primary" id="rm-ok">Run</button></div>`,
  (m, close) => {
    const warn = () => {
      $("#rm-warn", m).innerHTML = lastMode && lastMode !== mode ? `<div class="note warn" style="margin-top:10px">This inspection was run in <b>${esc(MODES[lastMode] || lastMode)}</b> mode. Running it in <b>${esc(MODES[mode])}</b> mode checks every photo again and resets their review. Boxes drawn by hand are kept.</div>` : "";
    };
    warn();
    wireModeSwitch($("#rm-seg", m), (next) => {
      saveSetup({ model_paths: { ...(setup().model_paths || {}), [mode]: $("#rm-path", m).value.trim() } });
      mode = next;
      $("#rm-path", m).value = modelPathFor(mode);
      $("#rm-hint", m).textContent = MODE_HINTS[mode];
      warn();
    });
    const ok = async () => {
      const path = $("#rm-path", m).value.trim();
      if (!path) { $("#rm-path", m).focus(); return; }
      close();
      try {
        S.job = await api.post(`/api/inspections/${encodeURIComponent(key)}/run`, { model_path: path, mode });
        S.runDismissed = false;
        saveSetup({ model_path: path, mode, model_paths: { ...(setup().model_paths || {}), [mode]: path } });
        location.hash = "#/new";
        pollSoon();
      } catch (e) { toast(e.message, "bad"); }
    };
    $("#rm-ok", m).onclick = ok;
    $("#rm-path", m).onkeydown = (e) => { if (e.key === "Enter") ok(); };
  });
}

async function discardDialog(key, code) {
  const by = await ensureReviewer();
  if (!by) return;
  const typed = await askText({ title: "Discard the draft", body: `<p>This removes the uploaded photos and the In-progress inspection from CompliQ. The turbine stays, and so do the files on this laptop, so you can upload again.</p><p>Type <b>${esc(code)}</b> to confirm.</p>`, label: "Turbine code", okText: "Discard", danger: true });
  if (!typed) return;
  try { S.job = await api.post(`/api/inspections/${encodeURIComponent(key)}/discard`, { by, confirm: typed }); renderUploadStatus(); pollSoon(); }
  catch (e) { toast(e.message, "bad"); }
}

async function unpublishDialog(key, code) {
  const by = await ensureReviewer();
  if (!by) return;
  const typed = await askText({ title: "Delete from CompliQ", body: `<p>This removes the inspection, its findings and its images from the dashboard for everyone. The package on this laptop stays, so you can publish again.</p><p>Type <b>${esc(code)}</b> to confirm.</p>`, label: "Turbine code", okText: "Delete", danger: true });
  if (!typed) return;
  try { S.job = await api.post(`/api/inspections/${encodeURIComponent(key)}/unpublish`, { by, confirm: typed }); renderUploadStatus(); pollSoon(); }
  catch (e) { toast(e.message, "bad"); }
}

const UPLOAD_STEPS = [["checking", "Check"], ["turbine", "Turbine"], ["images", "Images"], ["database", "Database"], ["publishing", "Publish"]];
function renderUploadStatus() {
  const box = $("#upstatus");
  const j = S.job;
  if (!box || !j || !["publish", "unpublish", "discard"].includes(j.kind)) return;
  const p = j.progress || {};
  if (j.kind === "discard") {
    box.innerHTML = j.state === "running" ? `<p class="muted"><span class="spin"></span> ${esc(discardText(p))}</p>${p.total ? `<div class="bar" style="margin-top:8px"><i style="width:${pct(p.done, p.total)}%"></i></div>` : ""}`
      : j.state === "done" ? `<div class="note ok">${esc(discardDone(j.result))}</div>` : `<div class="note bad">${esc(j.error)}</div>`;
    return;
  }
  if (j.kind === "unpublish") {
    box.innerHTML = j.state === "running" ? `<p class="muted"><span class="spin"></span> ${esc(p.message || "Deleting…")} ${p.total ? `${p.done}/${p.total}` : ""}</p>`
      : j.state === "done" ? `<div class="note ok">Deleted from CompliQ (${j.result.images_deleted} images).</div>` : `<div class="note bad">${esc(j.error)}</div>`;
    return;
  }
  const at = UPLOAD_STEPS.findIndex(([k]) => k === p.phase);
  const steps = UPLOAD_STEPS.map(([k, l], i) => `<span class="chip ${j.state === "done" || i < at ? "ok" : ""}" ${i === at && j.state === "running" ? 'style="background:#e8efff;color:#1d4ed8"' : ""}>${i === at && j.state === "running" ? '<span class="spin" style="width:10px;height:10px"></span> ' : ""}${l}</span>`).join("");
  let body = "";
  if (j.state === "running" && p.total && ["images", "database"].includes(p.phase)) body = `<div class="bar" style="margin-top:10px"><i style="width:${pct(p.done, p.total)}%"></i></div><p class="small muted" style="margin-top:6px">${p.phase === "images" ? `${p.done} / ${p.total} images` : `${p.done} / ${p.total} database rows`}</p>`;
  if (j.state === "done") body = `<div class="note ok" style="margin-top:10px"><b>${j.result.already_published ? "Already published" : "Published"}.</b> ${j.result.images_sent} images sent${j.result.images_already_there ? `, ${j.result.images_already_there} already there` : ""}. Open the dashboard's Inspections tab to see it.</div>`;
  if (j.state === "error" || j.state === "cancelled") body = `<div class="note bad" style="margin-top:10px"><b>${esc(j.error)}</b>${(j.details || []).length ? `<ul>${j.details.slice(0, 15).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}<br>Publish again to finish.</div>`;
  box.innerHTML = `<div class="chips">${steps}</div>${body}${j.state === "running" ? '<button class="btn btn-sm btn-danger" id="upcancel" style="margin-top:10px">Cancel</button>' : ""}`;
  const c = $("#upcancel");
  if (c) c.onclick = () => api.post("/api/job/cancel");
}

/* ---------------------------------------------------------------- settings */
async function viewSettings() {
  S.info = await api.get("/api/info");
  const s = S.info.settings;
  const f = (sec, key, label, type = "text", hint = "", extra = "") => {
    const val = (s[sec] || {})[key];
    return `<label class="field"><span>${esc(label)}</span><input type="${type}" data-s="${sec}.${key}" value="${esc(val ?? "")}" ${extra}>${hint ? `<small>${hint}</small>` : ""}</label>`;
  };
  const sel = (sec, key, label, opts, hint = "") => `<label class="field"><span>${esc(label)}</span><select data-s="${sec}.${key}">${opts.map(([v, l]) => `<option value="${esc(v)}" ${String((s[sec] || {})[key]) === v ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>${hint ? `<small>${hint}</small>` : ""}</label>`;
  const secret = (key, label, hint) => {
    const isSet = (s.cloudflare || {})[`${key}_set`];
    return `<label class="field"><span>${esc(label)} ${isSet ? '<span class="badge ok">saved</span>' : '<span class="badge warn">not set</span>'}</span><input type="password" autocomplete="off" data-s="cloudflare.${key}" placeholder="${isSet ? "•••••••• (leave empty to keep)" : ""}">${hint ? `<small>${hint}</small>` : ""}</label>`;
  };
  const chk = (sec, key, label) => `<label class="check"><input type="checkbox" data-s="${sec}.${key}" ${(s[sec] || {})[key] ? "checked" : ""}> <span>${esc(label)}</span></label>`;
  const classes = Object.entries(S.info.classes).map(([c, d]) => `<tr><td class="mono">${esc(c)}</td><td>${esc(d.label)}</td><td>${d.cat[0]}–${d.cat[1]}</td><td>${d.threshold.toFixed(2)}</td></tr>`).join("");
  main.innerHTML = `<div class="page-head"><div><h1>Settings</h1><div class="sub">Saved to <code>config/settings.local.yaml</code> in ${esc(S.info.project)}</div></div>
    <div class="actions"><button class="btn btn-primary" id="save">Save settings</button></div></div>
  <div class="grid2"><div class="stack">
    <div class="card"><h2>Model</h2><div id="setdev" class="row" style="gap:6px;margin-bottom:12px"></div><div class="fields">
      ${sel("model", "mode", "Default mode", [["whole", "Whole photo"], ["tiles640", "Tiles 640 (ML spec)"]], "Where the switch on New inspection starts")}
      ${f("model", "path", "Whole photo model file", "text", "Relative to the app folder, e.g. models/model.pt")}
      ${f("model", "imgsz", "Inference size", "number", "ML spec uses 1024")}
      ${sel("model", "device", "Device", [["auto", "Auto (GPU if available)"], ["cpu", "CPU"], ["0", "GPU 0"]], "Both modes. The NVIDIA card needs the CUDA build: run use_gpu.bat once")}
      ${f("model", "name", "Model name override", "text", "Empty = models/model.json or file name")}
      ${f("model", "version", "Model version override", "text")}
    </div><div style="margin-top:12px">${chk("model", "tiled", "Whole photo: also run on overlapping 1280 px tiles (older small-defect option, slower)")}</div>
    <div class="fields" style="margin-top:10px">${f("model", "tile_size", "Tile size (px)", "number")}${f("model", "tile_overlap", "Tile overlap", "number", "", 'step="0.05" min="0" max="0.5"')}</div></div>
    <div class="card"><h2>Tiles 640 (ML spec)</h2>
      <p class="small muted">The ML team's Overlapping Tiling Layer: 640 px tiles, 20% overlap, then three clean-up steps. The values are the spec's (1 Dec 2026); change them together with the ML team.</p>
      <div class="fields">
        ${f("tiles640", "path", "Tile model file", "text", "Relative to the app folder, e.g. models/C1_A_merged.pt")}
        ${f("tiles640", "confidence", "Confidence (every class)", "number", "Spec: 0.25", 'step="0.01" min="0.001" max="1"')}
        ${f("tiles640", "iou", "NMS IoU inside a tile", "number", "Spec: 0.20", 'step="0.01" min="0" max="1"')}
        ${f("tiles640", "batch", "Tiles per model call", "number", "Lower it if the graphics card runs out of memory. 1 = one call per tile, like the spec's script", 'min="1" max="64"')}
        ${f("tiles640", "cross_tile_iou", "Step 1 · duplicate IoU", "number", "Spec: 0.50", 'step="0.01" min="0" max="1"')}
        ${f("tiles640", "class_conflict_iou", "Step 2 · Coating conflict IoU", "number", "Spec: 0.45", 'step="0.01" min="0" max="1"')}
        ${f("tiles640", "merge_max_gap_px", "Step 3 · join gap (px)", "number", "Spec: 16", 'min="0"')}
        ${f("tiles640", "merge_max_other_class_cover", "Step 3 · cross-class guard", "number", "Spec: 0.25", 'step="0.01" min="0" max="1"')}
        ${f("tiles640", "merge_min_fill_ratio", "Step 3 · minimum fill", "number", "0 = off (spec)", 'step="0.05" min="0" max="1"')}
        ${f("tiles640", "merge_max_side_px", "Step 3 · longest joined side (px)", "number", "0 = off (spec). 960 keeps a long edge in several boxes", 'min="0"')}
      </div>
      <div style="margin-top:12px">${chk("tiles640", "merge", "Step 3 · join the pieces of one defect (chain merge)")}</div></div>
    <div class="card"><h2>Package and export</h2><div class="fields">
      ${sel("package", "schema_version", "Default package format", [["1.1", "1.1 — blades + nacelle + tower"], ["1.0", "1.0 — blades only"]])}
      ${f("package", "output_dir", "Output folder", "text", "Where packages and QA folders go")}
      ${f("export", "long_edge", "WebP longest edge (px)", "number", "ML spec: 1600")}
      ${f("export", "webp_quality", "WebP quality", "number", "ML spec: about 80")}
      ${f("export", "annotated_long_edge", "Annotated copy longest edge (px)", "number")}
    </div></div>
    <div class="card"><h2>Classes and thresholds</h2><p class="small muted">Edit <code>config/classes.yaml</code> (thresholds, model name mapping) and <code>config/severity_rules.yaml</code> (CAT rule). Changes apply to the next run; no restart needed. In Tiles 640 a class keeps a box only if its confidence is at least the class threshold <i>and</i> the tile confidence.</p>${S.info.config_error ? `<div class="note bad">Could not read the edited settings: ${esc(S.info.config_error)}</div>` : ""}
      <div class="tablewrap"><table class="list"><thead><tr><th>Code</th><th>Dashboard label</th><th>CAT</th><th>Threshold</th></tr></thead><tbody>${classes}</tbody></table></div></div>
  </div><div class="stack">
    <div class="card"><h2>Inspection and camera defaults</h2><div class="fields">
      ${f("inspection", "blade_length_m", "Blade length (m)", "number")}${f("inspection", "timezone", "Time zone", "text", "Used when photos carry no offset")}
      ${f("camera", "distance_to_blade_m", "Distance to blade (m)", "number", "When photos have no laser range")}
      ${f("camera", "focal_length_mm", "Focal length (mm)", "number", "Empty = from EXIF")}
      ${f("camera", "sensor_width_mm", "Sensor width (mm)", "number", "Long side, e.g. 17.3 for a 4/3-inch sensor")}
    </div></div>
    <div class="card"><h2>Photo folders</h2><div class="fields">
      ${sel("input", "order", "Map 20 photos to P01–P20 by", [["name", "File name"], ["capture_time", "Capture time"]])}
      ${sel("input", "direction", "Photos run", [["root_to_tip", "Root → tip"], ["tip_to_root", "Tip → root"]])}
      ${f("input", "nacelle_max_photos", "Max nacelle photos", "number")}${f("input", "tower_max_photos", "Max tower photos", "number")}
      ${f("components", "nacelle_model", "Nacelle model", "text", "same | none | path to .pt")}${f("components", "tower_model", "Tower model", "text", "same | none | path to .pt")}
    </div></div>
    <div class="card"><h2>CompliQ connection (Cloudflare)</h2>
      <p class="small muted">The keys stay on this laptop in <code>config/settings.local.yaml</code>. Anyone with them can change the CompliQ database, so keep this laptop's account private. Secret fields show empty once saved; leave them empty to keep the saved value.</p>
      <div class="fields">
        ${f("cloudflare", "account_id", "Account ID", "text", "Cloudflare dashboard, account sidebar")}
        ${f("cloudflare", "d1_database_id", "D1 database ID", "text", "database_id in wrangler.jsonc")}
        ${secret("api_token", "API token", "Account · D1 · Edit")}
        ${f("cloudflare", "r2_bucket", "R2 bucket", "text", "compliq-files")}
        ${f("cloudflare", "r2_access_key_id", "R2 access key ID", "text", "Object Read & Write on the bucket")}
        ${secret("r2_secret_access_key", "R2 secret access key", "")}
      </div>
      <details style="margin-top:10px"><summary>Advanced (testing only)</summary><div class="fields">
        ${f("cloudflare", "api_base", "API base", "text", "https://api.cloudflare.com/client/v4")}
        ${f("cloudflare", "r2_endpoint", "R2 endpoint", "text", "Empty = https://&lt;account&gt;.r2.cloudflarestorage.com")}
        ${f("upload", "parallel", "Images at once", "number")}
      </div></details>
      <div class="row" style="margin-top:12px"><button class="btn" id="cftest">Save and test connection</button><span id="cfres" class="small"></span></div>
    </div>
  </div></div>`;
  const save = async (quiet) => {
    const out = {};
    $$("[data-s]").forEach((el) => {
      const [sec, key] = el.dataset.s.split(".");
      let v = el.type === "checkbox" ? el.checked : el.value.trim();
      if (el.type === "number") v = v === "" ? null : Number(v);
      if ((el.type === "text" || el.type === "password") && v === "" && ["name", "version"].indexOf(key) < 0) v = null;
      if (key === "device" && v === "0") v = 0;
      (out[sec] = out[sec] || {})[key] = v === "" ? null : v;
    });
    try { await api.put("/api/settings", out); S.info = await api.get("/api/info"); S.device = null; showDevice($("#setdev")); if (!quiet) toast("Settings saved", "ok"); return true; }
    catch (e) { toast(e.message, "bad"); return false; }
  };
  $("#save").onclick = () => save(false);
  showDevice($("#setdev"));
  $("#cftest").onclick = async () => {
    const res = $("#cfres");
    if (!(await save(true))) return;
    res.innerHTML = '<span class="spin"></span> Testing…';
    try {
      const r = await api.post("/api/cloud/test");
      res.innerHTML = r.ok ? `<span class="badge ok">✓ Connected</span> ${r.organizations} organizations, bucket ${esc(r.bucket)}`
        : `<span class="badge warn">Connected, but</span> ${r.problems.map(esc).join(" ")}`;
      viewSettings();
    } catch (e) { res.innerHTML = `<span class="badge bad">Failed</span> ${esc(e.message)}`; }
  };
}

/* ---------------------------------------------------------------- job polling */
let pollTimer = null, pollSeq = 0;
function pollSoon() { pollSeq++; clearTimeout(pollTimer); pollTimer = setTimeout(pollJob, 250); }
async function pollJob() {
  const seq = pollSeq;
  let job = null, failed = false;
  try { job = await api.get("/api/job"); } catch { failed = true; /* server restarting */ }
  // pollSoon() ran while this request was out (e.g. a job was just started): this answer may predate the job, and the
  // poll pollSoon() scheduled takes over, so leave S.job and the timer to it.
  if (seq !== pollSeq) return;
  const prev = S.job;
  S.job = job;
  const chip = $("#jobchip");
  if (job && job.state === "running") {
    const p = job.progress || {};
    chip.hidden = false;
    chip.href = ["publish", "unpublish", "discard"].includes(job.kind) ? `#/upload/${encodeURIComponent(job.workspace)}` : "#/new";
    chip.innerHTML = `<span class="spin"></span>${esc(job.label)}${p.total ? ` · ${p.done}/${p.total}` : ""}`;
  } else chip.hidden = true;
  const view = location.hash;
  if (job && job.kind === "discard" && job.state === "running" && job.inspection_id) {
    const el = document.querySelector(`[data-discarding="${CSS.escape(job.inspection_id)}"] .txt`);
    if (el) el.textContent = discardText(job.progress || {});
  }
  if (job && ["run", "ingest"].includes(job.kind) && view.startsWith("#/new") && !S.runDismissed) renderRun();
  if (job && ["publish", "unpublish", "discard"].includes(job.kind) && view.startsWith("#/upload/")) renderUploadStatus();
  const finished = prev && prev.state === "running" && job && job.id === prev.id && job.state !== "running";
  if (finished) TB.loadedAt = 0;                 // uploads, publishing and discards change the turbine list
  const onTurbines = view === "" || view === "#/" || view.startsWith("#/turbines");
  if (finished) {
    if (job.kind === "sample" && job.state === "done") {
      saveSetup({ input_dir: job.result.input_dir, model_path: "demo", mode: "whole", model_paths: { ...(setup().model_paths || {}), whole: "demo" }, turbine_code: "WTG-001", dt: "2026-11-04T10:30", blade_length_m: "48.5", overrides: {}, pick: null, offline: true });
      toast("Sample photos ready — scan and run them", "ok");
      S.runDismissed = true;
      if (view.startsWith("#/new")) viewNew(); else location.hash = "#/new";
    } else if (job.kind === "run") toast(job.state === "done" ? "Run finished" : `Run ${job.state}`, job.state === "done" ? "ok" : "bad");
    else if (job.kind === "ingest") toast(job.state === "done" ? (job.result?.ingest ? "Photos uploaded and model run finished" : "Photos uploaded to CompliQ") : `Upload ${job.state}: ${job.error || ""}`, job.state === "done" ? "ok" : "bad");
    else if (job.kind === "discard") {
      toast(job.state === "done" ? discardDone(job.result) : `Discard ${job.state}: ${job.error || ""}`, job.state === "done" ? "ok" : "bad");
      if (view.startsWith("#/upload/") && job.workspace) viewUpload(job.workspace);
      if (onTurbines) route();
    }
    else if (job.kind === "publish" || job.kind === "unpublish") {
      const what = job.kind === "publish" ? "Published to CompliQ" : "Deleted from CompliQ";
      toast(job.state === "done" ? what : `${job.kind === "publish" ? "Publish" : "Delete"} ${job.state}: ${job.error || ""}`, job.state === "done" ? "ok" : "bad");
      if (view.startsWith("#/upload/")) setTimeout(() => viewUpload(job.workspace), job.state === "done" ? 1500 : 0);
    } else if (job.state !== "done") toast(job.error || "Job failed", "bad");
  }
  // Poll while a job runs (or the server is unreachable); when idle or the tab is hidden, stop until the tab is
  // shown again, the user navigates, or a job is started here (pollSoon).
  clearTimeout(pollTimer);
  pollTimer = null;
  if (!document.hidden && (failed || (job && job.state === "running"))) pollTimer = setTimeout(pollJob, failed ? 2500 : 700);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) pollSoon(); });
window.addEventListener("hashchange", () => { if (!pollTimer) pollSoon(); });

/* ---------------------------------------------------------------- boot */
(async function boot() {
  try { S.info = await api.get("/api/info"); }
  catch (e) { main.innerHTML = `<div class="card"><h2>Cannot reach the app server</h2><p class="muted">${esc(e.message)}. Start it with start.bat (Windows) or start.sh.</p></div>`; return; }
  renderReviewer();
  await pollJob();
  route();
})();
