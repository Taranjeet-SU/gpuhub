"use strict";
/* GPU Hub frontend - plain JS, no build step. */

// ================================================================ helpers
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const now = () => Date.now() / 1000;
const gb = mib => mib == null ? "–" : `${(mib / 1024).toFixed(1)} GB`;
const bytes = b => b == null ? "–" : b < 1024 ? `${b} B` : b < 2 ** 20 ? `${(b / 1024).toFixed(1)} KB` : b < 2 ** 30 ? `${(b / 2 ** 20).toFixed(1)} MB` : `${(b / 2 ** 30).toFixed(2)} GB`;
const gbB = b => b == null ? "?" : `${(b / 2 ** 30).toFixed(b < 10 * 2 ** 30 ? 2 : 1)} GB`;
function dur(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 86400) { const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return m ? `${h} h ${m} min` : `${h} h`; }
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600); return h ? `${d} d ${h} h` : `${d} d`;
}
function ago(ts) {
  if (!ts) return "–";
  const s = now() - ts;
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  const d = Math.round(s / 86400), w = Math.round(s / 86400 / 7);
  if (s < 86400 * 14) return `${d} day${d === 1 ? "" : "s"} ago`;
  return `${w} week${w === 1 ? "" : "s"} ago`;
}
const exact = ts => ts ? new Date(ts * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "";
const timeEl = ts => `<time datetime="${new Date(ts * 1000).toISOString()}" title="${esc(exact(ts))}" data-ago="${ts}">${ago(ts)}</time>`;
const status = (kind, label) => `<span class="status ${kind}">${esc(label)}</span>`;
const swatch = slot => `<span class="swatch" style="background:${slotVar(slot)}"></span>`;
const slotVar = slot => slot >= 0 && slot < 8 ? `var(--s${slot})` : "var(--s-other)";
/** Only touch the DOM when the markup actually changed - keeps text selection, focus and hover intact. */
function setHTML(el, html) { if (typeof el === "string") el = $(el); if (el && el._html !== html) { el.innerHTML = html; el._html = html; } }

async function api(path, body) {
  let r;
  try {
    // relative URL: works at the site root and under a prefix such as /gpuhub/ behind nginx
    r = await fetch(path.replace(/^\//, ""), body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {});
  } catch (e) { NET.fail(); throw new Error("Can't reach the GPU Hub server"); }
  const d = await r.json().catch(() => ({error: r.statusText}));
  if (r.status === 401 && !path.startsWith("/api/login")) { showLogin(); throw new Error("Signed out"); }
  if (!r.ok) throw new Error(d.error || r.statusText);
  NET.ok();
  return d;
}
function toast(msg, isErr, ms = isErr ? 8000 : 5000) {
  const t = document.createElement("div");
  t.className = "toast" + (isErr ? " err" : ""); t.textContent = msg;
  $("#toasts").appendChild(t); setTimeout(() => t.remove(), ms);
}
function copyFallback(text) {   // works on plain http, where the Clipboard API is unavailable
  const ta = document.createElement("textarea");
  ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  const ok = document.execCommand("copy"); ta.remove();
  return ok ? Promise.resolve() : Promise.reject(new Error("copy failed"));
}
function copyText(text) {
  const p = navigator.clipboard && window.isSecureContext ? navigator.clipboard.writeText(text).catch(() => copyFallback(text)) : copyFallback(text);
  return p.catch(() => { toast("Couldn't copy automatically – select the text and copy it by hand.", true); return Promise.reject(); });
}
function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
function luminance(hex) {
  const m = hex.match(/^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i); if (!m) return 0;
  const [r, g, b] = m.slice(1).map(h => { const c = parseInt(h, 16) / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
/** Class for segment text: "light" (= black text) when dark ink contrasts better with the fill than white does. */
function inkOn(color) {
  const L = luminance(color), white = 1.05 / (L + 0.05), dark = (L + 0.05) / (luminance("#000000") + 0.05);
  return dark > white ? "light" : "";
}

// ================================================================ state
let ME = null, PENDING = 0, ROUTE = "overview", RANGE = 1;
let ST = null, OL = null, HIST = null, AUD = null, ADMIN_USERS = null;
const EXPANDED = new Set();
const REMINDED = new Set();
const NET = {
  lastOk: now(), failing: false,
  ok() { this.lastOk = now(); this.failing = false; },
  fail() { this.failing = true; },
};

// ================================================================ sign in
function showLogin() {
  ME = null; ST = null; OL = null; SS = null; LLM = null; USE = null;
  $("#loginView").classList.remove("hidden");
  ["#hdr", "#topbar", "#main", "#staleBanner"].forEach(s => $(s).classList.add("hidden"));
  document.documentElement.classList.remove("signed-in");
  $("#lu").focus();
}
$("#loginForm").onsubmit = async e => {
  e.preventDefault();
  const msg = $("#loginMsg"); msg.className = "form-msg"; msg.textContent = "";
  if (!$("#lu").value || !$("#lp").value) { msg.className = "form-msg err"; msg.textContent = "Enter your username and password."; return; }
  try { await api("/api/login", {username: $("#lu").value, password: $("#lp").value}); $("#lp").value = ""; boot(); }
  catch (err) { msg.className = "form-msg err"; msg.textContent = err.message === "Invalid username or password" ? "That username and password don't match." : err.message; }
};
function signupProblem(u, pw) {
  if (u.length < 3) return "Use at least 3 characters for the username.";
  if (u.length > 40) return "Use at most 40 characters for the username.";
  if (!/^[a-z0-9._-]+$/.test(u)) return "Use only lowercase letters, digits, dot, dash or underscore in the username.";
  if (pw.length < 8) return "Use at least 8 characters for the password.";
  return null;
}
$("#su").addEventListener("input", () => { const v = $("#su").value, l = v.toLowerCase(); if (v !== l) $("#su").value = l; $("#signupMsg").textContent = ""; });
$("#sp").addEventListener("input", () => { $("#signupMsg").textContent = ""; });
$("#signupForm").onsubmit = async e => {
  e.preventDefault();
  const msg = $("#signupMsg");
  const problem = signupProblem($("#su").value.trim(), $("#sp").value);
  if (problem) { msg.className = "form-msg err"; msg.textContent = problem; (problem.includes("password") ? $("#sp") : $("#su")).focus(); return; }
  if (!$("#sq").value) { msg.className = "form-msg err"; msg.textContent = "Choose a security question."; $("#sq").focus(); return; }
  if ($("#sa").value.trim().length < 3) { msg.className = "form-msg err"; msg.textContent = "Use at least 3 characters for the security answer."; $("#sa").focus(); return; }
  try {
    const user = $("#su").value.trim();
    await api("/api/signup", {username: $("#su").value, password: $("#sp").value, sec_q: $("#sq").value, sec_a: $("#sa").value});
    ["#su", "#sp", "#sa", "#sq", "#lp"].forEach(x => $(x).value = ""); msg.textContent = ""; $("#loginMsg").textContent = "";
    showForm("#loginForm"); $("#lu").value = user; $("#lp").focus();
    toast("Account requested. You will be able to access the account once approved by an admin.", false, 10000);
  } catch (err) { msg.className = "form-msg err"; msg.textContent = err.message; }
};
// ---- security questions
let SEC_QS = null;
async function securityQuestions() {
  if (!SEC_QS) SEC_QS = (await api("/api/security-questions")).questions;
  return SEC_QS;
}
const qOptions = (cur = "") => `<option value="">Choose a question…</option>` + (SEC_QS || []).map(x => `<option value="${x.id}" ${x.id === cur ? "selected" : ""}>${esc(x.text)}</option>`).join("");

// ---- forgotten password and reset links
const LOGIN_FORMS = ["#loginForm", "#signupForm", "#forgotForm", "#resetForm"];
function showForm(id) { LOGIN_FORMS.forEach(f => $(f).classList.toggle("hidden", f !== id)); }
let RESET_TOKEN = null;
const resetTokenInHash = () => (location.hash.match(/^#\/reset\/([A-Za-z0-9_-]{20,100})$/) || [])[1];
function forgotStep(n) {
  $("#fStep1").classList.toggle("hidden", n !== 1); $("#fStep2").classList.toggle("hidden", n !== 2);
  $("#fGo").textContent = n === 1 ? "Continue" : "Reset password";
  $("#forgotMsg").textContent = "";
}
$("#toForgot").onclick = () => { showForm("#forgotForm"); forgotStep(1); $("#fu").value = $("#lu").value; ["#fa", "#fp1", "#fp2"].forEach(x => $(x).value = ""); $("#fu").focus(); };
$("#fChange").onclick = () => { forgotStep(1); $("#fu").focus(); };
$("#forgotForm").onsubmit = async e => {
  e.preventDefault();
  const msg = $("#forgotMsg"); msg.className = "form-msg err";
  const user = $("#fu").value.trim().toLowerCase();
  if (!$("#fStep1").classList.contains("hidden")) {           // step 1: show the question
    if (!user) { msg.textContent = "Enter your username."; return; }
    try { const d = await api("/api/password/question", {username: user}); $("#fWho").textContent = user; $("#fQ").textContent = d.question; forgotStep(2); $("#fa").focus(); }
    catch (err) { msg.textContent = err.message; }
    return;
  }
  const a = $("#fp1").value;                                   // step 2: answer + new password
  if ($("#fa").value.trim().length < 1) { msg.textContent = "Type your answer."; return $("#fa").focus(); }
  if (a.length < 8) { msg.textContent = "Use at least 8 characters for the new password."; return $("#fp1").focus(); }
  if (a !== $("#fp2").value) { msg.textContent = "The two passwords don't match."; return $("#fp2").focus(); }
  $("#fGo").disabled = true;
  try {
    const d = await api("/api/password/answer-reset", {username: user, answer: $("#fa").value, password: a});
    showForm("#loginForm"); $("#lu").value = d.username; $("#lp").value = "";
    $("#loginMsg").className = "form-msg ok"; $("#loginMsg").textContent = d.message; $("#lp").focus();
  } catch (err) { msg.textContent = err.message; }
  $("#fGo").disabled = false;
};
$("#fAskAdmin").onclick = async () => {
  const msg = $("#forgotMsg"), user = $("#fu").value.trim();
  if (!user) { msg.className = "form-msg err"; msg.textContent = "Enter your username first."; return $("#fu").focus(); }
  try { const d = await api("/api/password/request", {username: user}); msg.className = "form-msg ok"; msg.textContent = d.message + " The link works once, for 24 hours."; }
  catch (err) { msg.className = "form-msg err"; msg.textContent = err.message; }
};
async function showReset(token) {
  RESET_TOKEN = token;
  $("#loginView").classList.remove("hidden");
  ["#hdr", "#topbar", "#main", "#staleBanner"].forEach(s => $(s).classList.add("hidden"));
  document.documentElement.classList.remove("signed-in");
  showForm("#resetForm"); $("#resetMsg").textContent = ""; $("#rp1").value = $("#rp2").value = "";
  try {
    const d = await api("/api/password/reset/check", {token});
    $("#resetFor").textContent = `For the account ${d.username}. Other browsers signed in to it will be signed out.`;
    $("#resetGo").disabled = false; $("#rp1").focus();
  } catch (err) { $("#resetFor").textContent = ""; $("#resetMsg").className = "form-msg err"; $("#resetMsg").textContent = err.message; $("#resetGo").disabled = true; }
}
$("#resetForm").onsubmit = async e => {
  e.preventDefault();
  const msg = $("#resetMsg"), a = $("#rp1").value, b = $("#rp2").value;
  msg.className = "form-msg err";
  if (a.length < 8) { msg.textContent = "Use at least 8 characters for the password."; return $("#rp1").focus(); }
  if (a !== b) { msg.textContent = "The two passwords don't match."; return $("#rp2").focus(); }
  try {
    const d = await api("/api/password/reset", {token: RESET_TOKEN, password: a});
    history.replaceState(null, "", location.pathname);
    showForm("#loginForm"); $("#lu").value = d.username; $("#lp").value = "";
    $("#loginMsg").className = "form-msg ok"; $("#loginMsg").textContent = d.message; $("#lp").focus();
  } catch (err) { msg.textContent = err.message; }
};
$("#toSignup").addEventListener("click", async () => { await securityQuestions().catch(() => {}); if ($("#sq").options.length < 2) $("#sq").innerHTML = qOptions(); });
$("#toSignup").onclick = () => { $("#loginForm").classList.add("hidden"); $("#signupForm").classList.remove("hidden"); $("#su").focus(); };
$("#toLogin").onclick = () => { $("#signupForm").classList.add("hidden"); $("#loginForm").classList.remove("hidden"); $("#lu").focus(); };
["#lu", "#lp"].forEach(s => $(s).addEventListener("input", () => { $("#loginMsg").textContent = ""; }));
$("#logoutBtn").onclick = async () => { closeAcct(); await api("/api/logout", {}).catch(() => {}); showLogin(); };
// ---- account menu
function closeAcct() { $("#acctMenu").classList.add("hidden"); $("#acctBtn").setAttribute("aria-expanded", "false"); }
$("#acctBtn").onclick = e => {
  e.stopPropagation();
  const open = $("#acctMenu").classList.toggle("hidden") === false;
  $("#acctBtn").setAttribute("aria-expanded", String(open));
  if (open) $("#acctMenu button").focus();
};
document.addEventListener("click", e => { if (!e.target.closest(".acct")) closeAcct(); });
$("#acctMenu").addEventListener("keydown", e => {
  const items = [...$$("#acctMenu button")], i = items.indexOf(document.activeElement);
  if (e.key === "Escape") { closeAcct(); $("#acctBtn").focus(); }
  if (e.key === "ArrowDown") { e.preventDefault(); items[(i + 1) % items.length].focus(); }
  if (e.key === "ArrowUp") { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
});
$("#sqBtn").onclick = async () => {
  closeAcct();
  await securityQuestions().catch(() => {});
  openModal(`<h2 id="modalTitle">Security question</h2>
    <p style="margin:0">If you forget your password, answering this lets you set a new one yourself, without asking an admin.</p>
    <form id="sqForm" class="stack">
      <label class="field">Question <select id="sqQ">${qOptions()}</select></label>
      <label class="field">Answer <input id="sqA" autocomplete="off"><span class="hint small">At least 3 characters. Not case-sensitive.</span></label>
      <label class="field">Current password <input type="password" id="sqP" autocomplete="current-password"></label>
      <p class="form-msg err" id="sqErr" role="alert"></p>
      <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Save security question</button></div>
    </form>`, () => {
    $("#sqForm").onsubmit = async e => {
      e.preventDefault();
      const err = $("#sqErr");
      if (!$("#sqQ").value) { err.textContent = "Choose a question."; return; }
      if ($("#sqA").value.trim().length < 3) { err.textContent = "Use at least 3 characters for the answer."; return; }
      try {
        toast((await api("/api/account/security-question", {question: $("#sqQ").value, answer: $("#sqA").value, current: $("#sqP").value})).message);
        ME.has_sec_q = true; $("#sqDot").classList.add("hidden"); closeModal();
      } catch (e2) { err.textContent = e2.message; }
    };
  });
};
$("#pwBtn").onclick = () => {
  closeAcct();
  openModal(`<h2 id="modalTitle">Change password</h2>
    <form id="cpForm" class="stack">
      <label class="field">Current password <input type="password" id="cpOld" autocomplete="current-password" autofocus></label>
      <label class="field">New password <input type="password" id="cpNew" autocomplete="new-password"><span class="hint small">At least 8 characters</span></label>
      <label class="field">New password again <input type="password" id="cpNew2" autocomplete="new-password"></label>
      <p class="small muted" style="margin:0">Other browsers signed in to your account are signed out. This one stays signed in.</p>
      <p class="form-msg err" id="cpErr" role="alert"></p>
      <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Change password</button></div>
    </form>`, () => {
    $("#cpForm").onsubmit = async e => {
      e.preventDefault();
      const err = $("#cpErr"), a = $("#cpNew").value;
      if (a.length < 8) { err.textContent = "Use at least 8 characters for the new password."; return; }
      if (a !== $("#cpNew2").value) { err.textContent = "The two new passwords don't match."; return; }
      try { toast((await api("/api/password/change", {current: $("#cpOld").value, new: a})).message); closeModal(); }
      catch (e2) { err.textContent = e2.message; }
    };
  });
};

function themeIsDark() {
  const t = document.documentElement.dataset.theme;
  return t ? t === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
}
function syncThemeBtn() { $("#themeBtn").setAttribute("aria-label", themeIsDark() ? "Switch to light theme" : "Switch to dark theme"); }
$("#themeBtn").onclick = () => {
  document.documentElement.dataset.theme = themeIsDark() ? "light" : "dark";
  localStorage.theme = document.documentElement.dataset.theme; syncThemeBtn();
  if (ST) renderOverview(); if (HIST) renderHistory();
};

async function boot() {
  const tok = resetTokenInHash();
  if (tok) return showReset(tok);                  // a reset link opens the reset form, signed in or not
  const d = await api("/api/me").catch(() => ({}));
  if (!d.user) return showLogin();
  ME = d.user; PENDING = d.pending || 0;
  $("#loginView").classList.add("hidden");
  ["#hdr", "#topbar", "#main"].forEach(s => $(s).classList.remove("hidden"));
  document.documentElement.classList.add("signed-in");
  $("#avatar").textContent = ME.username.slice(0, 1);
  $("#sqDot").classList.toggle("hidden", !!ME.has_sec_q);
  if (!ME.has_sec_q && !sessionStorage.sqReminded) {           // existing accounts: ask once per browser session
    sessionStorage.sqReminded = "1";
    setTimeout(() => toast("Set a security question so you can reset your password yourself: open the menu under your name."), 1500);
  }
  $("#whoami").textContent = ME.username + (ME.role === "admin" ? " (admin)" : ME.role === "llm_user" ? " (LLM API)" : ME.custom ? " (custom access)" : "");
  // tabs follow the account's permissions (the server refuses the rest anyway)
  renderNav();
  syncThemeBtn(); renderPending(); route();
}
function renderPending() {
  if (ME) renderNav();
}

// ================================================================ routing
const ROUTES = ["overview", "notebooks", "files", "models", "llm", "processes", "admin"];
const ROUTE_PERM = {overview: "monitor", processes: "monitor", notebooks: "notebooks", files: "files", models: "models", llm: "llm"};
const canRoute = r => !!ME && (ME.role === "admin" || (r !== "admin" && (ME.can || []).includes(ROUTE_PERM[r])));
function route() {
  let r = (location.hash.match(/^#\/(\w+)/) || [])[1] || "overview";
  const home = ROUTES.find(canRoute) || "none";
  if (home === "none") r = "none";
  else if (!ROUTES.includes(r) || !canRoute(r)) {
    r = home; history.replaceState(null, "", `#/${home}`);
  }
  ROUTE = r;
  if (r === "notebooks" && /^#\/notebooks\/all/.test(location.hash) && ME?.role === "admin") $("#nbAll").checked = true;
  SUB = (location.hash.match(/^#\/\w+\/(\w+)/) || [])[1] || DEFAULT_SUB[r] || "";
  if (r === "admin") {
    if (!ADMIN_PAGES[SUB]) SUB = "users";
    $$("[data-admin]").forEach(x => x.classList.toggle("hidden", x.dataset.admin !== SUB));
    $("#h-admin").textContent = ADMIN_PAGES[SUB];
    $("#adminLede").textContent = ADMIN_LEDES[SUB];
  }
  if (r !== CLOSED_FOR) { CLOSED.clear(); CLOSED_FOR = r; }
  renderNav();
  $$("[data-view]").forEach(s => s.classList.toggle("hidden", s.dataset.view !== r));
  document.title = `${{none: "No access", overview: "Overview", notebooks: "Notebooks", files: "Files", models: "Models", llm: "LLM API", processes: "Processes", admin: "Admin"}[r]} – GPU Hub`;
  refresh(true);
  if (r === "overview") loadHistory();
}
// ================================================================ sidebar menu (one definition: links, groups, permissions, breadcrumb)
const NI = {
  overview: '<path d="M4 15a8 8 0 1 1 16 0"/><path d="M12 15l4-4.5"/><path d="M4 19h16"/>',
  notebooks: '<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 3v18M12.5 8h3.5M12.5 12h3.5"/>',
  files: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  models: '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M4 7.5l8 4.5 8-4.5M12 12v9"/>',
  admin: '<path d="M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
};
const icon = k => `<svg class="ni" viewBox="0 0 24 24" aria-hidden="true">${NI[k]}</svg>`;
const NAV = [
  {id: "monitor", label: "Overview", icon: "overview", items: [
    {label: "GPU usage", route: "overview"}, {label: "Processes", route: "processes"}]},
  {label: "Notebooks", icon: "notebooks", route: "notebooks"},
  {label: "Files", icon: "files", route: "files"},
  {id: "models", label: "Models", icon: "models", items: [
    {label: "Ollama models", route: "models"}, {label: "LLM API models", route: "llm", sub: "models", admin: true},
    {label: "LLM API quickstart", route: "llm", sub: "start"},
    {label: "API keys", route: "llm", sub: "keys"}, {label: "Usage", route: "llm", sub: "usage"}]},
  {id: "admin", label: "Administration", icon: "admin", items: [
    {label: "Users and access", route: "admin", sub: "users", pending: true}, {label: "Servers and workspaces", route: "admin", sub: "servers"},
    {label: "Activity log", route: "admin", sub: "log"}, {label: "Alerts", route: "admin", sub: "alerts"}]},
];
const DEFAULT_SUB = {llm: "start", admin: "users"};
const ADMIN_LEDES = {
  users: "Approve sign-ups and choose what each account can use.",
  servers: "Check that each GPU server is reporting, finish setup, and see how much disk each workspace uses.",
  log: "What people and GPU Hub did: sign-ups, sessions, stopped processes, models and API keys.",
  alerts: "Google Chat messages when a notebook or kernel has been idle for a day, and when a Mac Studio or one of its models goes down.",
};
const ADMIN_PAGES = {users: "Users and access", servers: "Servers and workspaces", log: "Activity log", alerts: "Alerts"};
let SUB = "";
const OPEN = new Set(JSON.parse(localStorage.navOpen || "[]"));   // groups opened by hand
const CLOSED = new Set();                                         // groups closed by hand while one of their pages is open
let CLOSED_FOR = null;
const isCurrent = it => it.route === ROUTE && (!it.sub || it.sub === SUB);
const hrefOf = it => `#/${it.route}${it.sub ? "/" + it.sub : ""}`;
function renderNav() {
  if (!ME) return;
  const badge = PENDING && ME.role === "admin" ? `<span class="count" aria-label="${PENDING} sign-up${PENDING === 1 ? "" : "s"} waiting">${PENDING}</span>` : "";
  const link = (it, cls = "") => `<a href="${hrefOf(it)}" class="${cls}" ${isCurrent(it) ? 'aria-current="page"' : ""}>${it.icon ? icon(it.icon) : ""}<span class="nl">${esc(it.label)}</span>${it.pending ? badge : ""}</a>`;
  let crumbs = [];
  const html = NAV.map(n => {
    if (!n.items) {
      if (!canRoute(n.route)) return "";
      if (isCurrent(n)) crumbs = [n.label];
      return link(n);
    }
    const items = n.items.filter(it => canRoute(it.route) && (!it.admin || ME.role === "admin"));
    if (!items.length) return "";
    const cur = items.find(isCurrent);
    if (cur) crumbs = [n.label, cur.label];
    const open = OPEN.has(n.id) || (!!cur && !CLOSED.has(n.id));
    const pend = n.id === "admin" && PENDING;
    return `<div class="nav-group ${open ? "open" : ""} ${cur ? "has-current" : ""} ${pend ? "has-pending" : ""}">
      <button type="button" class="nav-head" data-group="${n.id}" aria-expanded="${open}" aria-controls="grp-${n.id}">${icon(n.icon)}<span class="nl">${esc(n.label)}</span>${n.id === "admin" ? badge : ""}
        <svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></button>
      <div class="sub-nav" id="grp-${n.id}" role="group" aria-label="${esc(n.label)}">${items.map(it => link(it)).join("")}</div></div>`;
  }).join("");
  setHTML("#sideNav", html);
  setHTML("#crumbs", crumbs.map((c, i) => i === crumbs.length - 1 ? `<span aria-current="page">${esc(c)}</span>` : `<span>${esc(c)}</span><span class="sep" aria-hidden="true">›</span>`).join(""));
}
$("#sideNav").addEventListener("click", e => {
  const h = e.target.closest(".nav-head"); if (!h) return;
  const id = h.dataset.group, open = h.getAttribute("aria-expanded") === "true";
  if (open) { OPEN.delete(id); CLOSED.add(id); } else { OPEN.add(id); CLOSED.delete(id); }
  localStorage.navOpen = JSON.stringify([...OPEN]);
  renderNav();
});
function syncSideToggle() {
  const c = document.documentElement.classList.contains("side-collapsed");
  $("#sideToggle").setAttribute("aria-expanded", String(!c));
  $("#sideToggle").setAttribute("aria-label", c ? "Expand the menu" : "Collapse the menu");
  $("#sideToggle").title = c ? "Expand the menu" : "Collapse the menu";
}
$("#sideToggle").onclick = e => {
  const c = document.documentElement.classList.toggle("side-collapsed");
  if (e.detail) e.currentTarget.blur();   // mouse click: drop focus so the slide-out closes when the pointer leaves
  localStorage.side = c ? "collapsed" : "";
  syncSideToggle();
  if (ROUTE === "overview") { if (HIST) renderHistory(); renderOverview(); }   // charts follow the new width
  if (ROUTE === "llm" && USE) renderUsage();
};
syncSideToggle();
addEventListener("hashchange", () => { if (resetTokenInHash()) return showReset(resetTokenInHash()); if (RESET_TOKEN) return leaveReset(); if (ME) { route(); $("#main").focus({preventScroll: true}); } });

// ================================================================ refresh loop
let busy = false;
async function refresh(force) {
  if (!ME || (busy && !force)) return;
  busy = true;
  try {
    if (["overview", "processes", "admin", "notebooks", "files"].includes(ROUTE)) { ST = await api("/api/status"); ST._got = now(); }
    if (ROUTE === "files" && force) await loadFiles();
    if (ROUTE === "notebooks" || ROUTE === "processes") SS = await api("/api/sessions" + ($("#nbAll").checked ? "?all=1" : ""));
    if (ROUTE === "notebooks") renderNotebooks();
    if (ROUTE === "overview") renderOverview();
    if (ROUTE === "processes") { renderProcs(); loadProcHistory(); }
    if (ROUTE === "models" && !ST?.nodes) { ST = await api("/api/status"); ST._got = now(); }
    if (ROUTE === "models" || ROUTE === "admin") { OL = await api("/api/ollama"); }
    if (ROUTE === "models") renderModels();
    if (ROUTE === "llm") await loadLLM(force);
    if (ROUTE === "admin") { await loadAdmin(); renderNotify(); renderServers(); renderWorkspaces(); }
  } catch (e) { if (e.message !== "Signed out") console.error(e); }
  busy = false;
  renderLive();
}
setInterval(() => refresh(), 5000);
setInterval(() => ROUTE === "models" && OL?.pulls?.some(p => p.status === "downloading") && refresh(), 1500);
setInterval(() => ROUTE === "overview" && !$("#histCharts .tip:not(.hidden)") && loadHistory(), 60000);   // not while someone is reading a value
setInterval(async () => {
  if (!ME) return;
  const d = await api("/api/me").catch(() => null);
  if (!d?.user) return;
  PENDING = d.pending || 0; renderPending();
  const sig = u => `${u.role}|${(u.can || []).join()}|${(u.servers || []).join()}`;
  if (sig(d.user) !== sig(ME)) boot();          // an admin changed this account's permissions: reapply tabs
}, 30000);
setInterval(tick, 1000);
addEventListener("resize", () => { if (ROUTE === "overview") { if (HIST) renderHistory(); renderOverview(); } if (ROUTE === "llm" && USE) renderUsage(); });

/** Once a second: relative times, countdowns, "updated Xs ago". No re-render. */
function tick() {
  $$("[data-ago]").forEach(el => { const t = ago(+el.dataset.ago); if (el.textContent !== t) el.textContent = t; });
  $$("[data-until]").forEach(el => {
    const end = +el.dataset.until, start = +el.dataset.from, left = end - now();
    if (el.classList.contains("countdown")) el.firstElementChild.style.width = `${Math.max(0, Math.min(100, 100 * left / (end - start)))}%`;
    else el.textContent = left > 0 ? `${dur(left)} left` : "ending…";
  });
  renderLive();
  checkReminders();
}
const GPU_ROUTES = ["overview", "notebooks", "files", "models", "processes", "admin"];   // pages that show GPU data
function renderLive() {
  if (!ME) return;
  const gpu = GPU_ROUTES.includes(ROUTE) && ST;      // only judge GPU data where it's shown (not on LLM API)
  const age = gpu && ST.sample_age != null ? ST.sample_age + (now() - (ST._got || now())) : null;
  const silent = now() - NET.lastOk;
  const down = gpu ? (ST.nodes || []).filter(nodeDown) : [];
  const stale = NET.failing || silent > 20 || (age != null && age > 30) || (gpu && ST.error);
  const live = $("#liveState");
  live.classList.toggle("stale", !!stale || down.length > 0);
  live.textContent = stale ? "Not updating" : down.length ? `${down.map(n => n.label).join(", ")} not reporting`
    : `Updated ${Math.max(0, Math.round(age ?? silent))} s ago`;
  const b = $("#staleBanner");
  let msg = "";
  if (NET.failing || silent > 20) msg = `Can't reach the GPU Hub server. The numbers below are from ${dur(silent)} ago. Retrying…`;
  else if (gpu && ST.error) msg = `The GPU sampler is failing: ${ST.error}. Numbers may be out of date.`;
  else if (age != null && age > 30) msg = `GPU data is ${dur(age)} old. The sampler may have stopped.`;
  b.textContent = msg; b.classList.toggle("hidden", !msg);
}

// ================================================================ servers ("nodes")
const isMac = n => n?.kind === "mac";      // Apple Silicon: CPU and GPU share one unified memory
const nodeDown = n => !n.local && (n.age == null || n.age > 30);
const nodeOf = id => (ST?.nodes || []).find(n => n.id === id) || {};
const localNode = () => (ST?.nodes || []).find(n => n.local) || {gpus: ST?.gpus || [], procs: ST?.procs || [], reserved: ST?.reserved || []};
const allProcs = () => (ST?.nodes || []).flatMap(n => n.procs.map(p => ({...p, node: n.id, nodeLabel: n.label})));
const nodeFree = n => { const g = n.gpus?.[0]; return g && g.mem_total != null ? g.mem_total - g.mem_used - (n.reserved || []).reduce((a, r) => a + r.mib, 0) : null; };

// ================================================================ overview
function holdersNow(node = localNode()) {
  const map = new Map();
  for (const p of node.procs || []) {
    const h = map.get(p.holder) || {holder: p.holder, who: p.who, slot: p.slot, mem: 0, procs: [], container: p.container, owner: p.owner};
    h.mem += p.mem; h.procs.push(p); map.set(p.holder, h);
  }
  return [...map.values()].sort((a, b) => (a.slot < 0) - (b.slot < 0) || a.slot - b.slot);
}
function memBarHTML(node, barPx) {
  const g = node.gpus[0] || {}, total = g.mem_total || 1, free = nodeFree(node);
  const hs = holdersNow(node);
  const other = Math.max(0, (g.mem_used || 0) - hs.reduce((a, h) => a + h.mem, 0));
  const segs = hs.map(h => ({label: h.who, mem: h.mem, slot: h.slot, holder: h.holder}));
  if (other > 300) segs.push({label: isMac(node) ? "macOS and other apps" : "Driver & other", mem: other, slot: -1});
  for (const r of node.reserved || []) segs.push({label: `${r.who}, requested`, mem: r.mib, slot: r.slot, reserved: true});
  const html = segs.map(sg => {
    const color = sg.slot >= 0 ? cssVar(`--s${sg.slot}`) : cssVar("--s-other");
    const w = 100 * sg.mem / total, px = barPx * w / 100, text = `${sg.label} ${gb(sg.mem)}`;
    if (sg.reserved) return `<div class="mseg reserved" style="flex:0 0 calc(${w}% - 2px);box-shadow:inset 0 0 0 2px ${color};color:var(--ink)" title="${esc(text)}, asked for but not used yet">${px > 70 ? `<span class="n">Requested</span><span class="v">${gb(sg.mem)}</span>` : ""}</div>`;
    return `<div class="mseg ${inkOn(color)}" style="flex:0 0 calc(${w}% - 2px);background:${color}" title="${esc(text)}"
      ${sg.holder ? `tabindex="0" data-holder="${esc(sg.holder)}" data-node="${node.id}" role="link" aria-label="${esc(text)}, show processes"` : ""}>${px > 70
        ? `<span class="n">${esc(sg.label)}</span><span class="v">${gb(sg.mem)}</span>` : ""}</div>`;
  }).join("") + (free > 0 ? `<div class="mseg free" style="flex:1 1 auto">${barPx * free / total > 70 ? `<span class="n">Free</span><span class="v">${gb(free)}</span>` : ""}</div>` : "");
  const label = `${isMac(node) ? "Unified memory" : "GPU memory"} on ${node.label}: ${segs.map(sg => `${sg.label} ${gb(sg.mem)}`).join(", ")}, ${gb(free)} free of ${gb(g.mem_total)}`;
  const totGb = total / 1024, step = totGb > 48 ? 8 : 4, ticks = [];
  for (let v = 0; v < totGb - step / 2; v += step) ticks.push(v); ticks.push(totGb);
  return `<div class="membar" role="img" aria-label="${esc(label)}">${html}</div>
    <div class="scale" aria-hidden="true">${ticks.map((v, i) => `<span style="left:${100 * v / totGb}%">${Math.round(v)}${i === ticks.length - 1 ? " GB" : ""}</span>`).join("")}</div>`;
}
function instrumentHTML(node, barPx) {
  const g = node.gpus?.[0], s = node.sys || {};
  const head = `<div class="inst-title"><h2>${esc(node.label)}</h2><span class="muted">${esc(node.host)}${node.hostname ? `, ${esc(node.hostname)}` : ""}</span></div>`;
  if (nodeDown(node) || !g) {
    return `<section class="instrument down" aria-label="${esc(node.label)}">${head}
      <div class="callout critical">${status("critical", "Not reporting")} ${node.age ? `Last data ${dur(node.age)} ago. ` : ""}${esc(node.error || "Waiting for the first reading over SSH.")}</div></section>`;
  }
  const free = nodeFree(node), hs = holdersNow(node);
  const disks = (node.disks || []).map(d => `${esc(d.label)} <b>${gbB(d.free)}</b> free`).join("&ensp;");
  if (isMac(node)) {
    const load = s.load?.[0];
    return `<section class="instrument wide" aria-label="${esc(node.label)}">
    <div class="inst-head">${head}<dl class="stats"><div><dt>GPU busy</dt><dd>${g.util ?? "–"}%</dd></div><div><dt>CPU</dt><dd>${s.cpu != null ? s.cpu.toFixed(s.cpu < 10 ? 1 : 0) : "–"}%</dd></div>
      <div><dt>Load (1 min)</dt><dd>${load != null ? load.toFixed(1) : "–"}</dd></div><div><dt>Cores</dt><dd>${s.cores ?? "–"}</dd></div></dl></div>
    <div class="inst-free"><span class="big">${gb(free)} free</span> <span class="muted">of ${gb(g.mem_total)} ${esc(g.name.replace(", unified memory", ""))} unified memory, shared by CPU and GPU</span></div>
    ${memBarHTML(node, barPx)}
    <div class="vitals"><span>${disks}</span><span class="muted">Apple doesn't report GPU temperature or power without admin rights.</span></div>
    <table class="table holders"><thead><tr class="head"><th>Using memory</th><th>Running</th><th class="num">Memory</th><th>Started</th></tr></thead><tbody>${
      hs.length ? hs.map(h => `<tr><td><span class="who">${swatch(h.slot)}${esc(h.who)}</span><span class="sub">${h.holder.startsWith("llm:") ? "Model server" : "macOS user"}</span></td>
          <td>${esc([...new Set(h.procs.map(p => p.what))].join(", "))}<span class="sub">${h.procs.length} process${h.procs.length > 1 ? "es" : ""}</span></td>
          <td class="num">${gb(h.mem)}</td><td>${h.procs[0]?.start_time ? timeEl(Math.min(...h.procs.map(p => p.start_time || Infinity))) : "–"}</td></tr>`).join("")
        : `<tr><td colspan="4" class="empty">No app is using more than 1 GB.</td></tr>`}</tbody></table>
  </section>`;
  }
  return `<section class="instrument" aria-label="${esc(node.label)}">
    <div class="inst-head">${head}<dl class="stats"><div><dt>Busy</dt><dd>${g.util ?? "–"}%</dd></div><div><dt>Temperature</dt><dd>${g.temp ?? "–"} °C</dd></div>
      <div><dt>Power</dt><dd>${g.power != null ? g.power.toFixed(0) : "–"} W</dd></div></dl></div>
    <div class="inst-free"><span class="big">${gb(free)} free</span> <span class="muted">of ${gb(g.mem_total)}, ${esc(g.name.replace("NVIDIA GeForce ", ""))}</span></div>
    ${memBarHTML(node, barPx)}
    <div class="vitals"><span>CPU <b>${s.cpu != null ? s.cpu.toFixed(0) : "–"}%</b> of ${s.cores ?? "–"} cores</span><span>RAM <b>${gb(s.ram_used)}</b> of ${gb(s.ram_total)}</span><span>${disks}</span></div>
    <table class="table holders"><thead><tr class="head"><th>Holder</th><th>Running</th><th class="num">GPU memory</th><th>GPU activity</th></tr></thead><tbody>${
      hs.length ? hs.map(h => {
        const whats = [...new Set(h.procs.map(p => p.what))];
        const rep = h.procs.find(p => p.util > 0) || h.procs.reduce((a, p) => p.idle_secs < a.idle_secs ? p : a);
        return `<tr><td><span class="who">${swatch(h.slot)}${esc(h.who)}</span>
            <span class="sub">${h.container ? "Docker container" : h.holder.startsWith("ollama") ? "Ollama" : "Linux user"}</span></td>
          <td>${esc(whats.join(", "))}<span class="sub">${h.procs.length} process${h.procs.length > 1 ? "es" : ""}</span></td>
          <td class="num">${gb(h.mem)}</td><td>${activity(rep)}</td></tr>`;
      }).join("") : `<tr><td colspan="4" class="empty">Nothing is using this GPU.</td></tr>`}</tbody></table>
  </section>`;
}
let OV_NODE = localStorage.ovNode || null;      // the server shown on GPU usage
function ovNode(nodes) {
  if (!nodes.some(n => n.id === OV_NODE)) OV_NODE = (nodes.find(n => !isMac(n)) || nodes[0])?.id || null;
  return nodes.find(n => n.id === OV_NODE);
}
function srvTabs(nodes) {
  return nodes.map(n => {
    const g = n.gpus?.[0], down = nodeDown(n) || !g, free = down ? null : nodeFree(n);
    const lvl = down ? "critical" : (n.alerts || []).some(a => a.level === "critical") ? "critical" : (n.alerts || []).length ? "warning" : "good";
    const chip = down ? "Not reporting" : isMac(n) ? (g.name || "").replace(", unified memory", "") : (g.name || "").replace("NVIDIA GeForce ", "");
    const sel = n.id === OV_NODE;
    return `<button type="button" role="tab" class="srv-tab" data-ov-node="${n.id}" aria-selected="${sel}" ${sel ? 'id="srvTabActive"' : 'tabindex="-1"'}>
      <span class="st-name">${status(lvl, "")}${esc(n.label)}</span>
      <span class="st-free">${free == null ? "–" : gb(free)} <span class="muted">free</span></span>
      <span class="st-chip muted">${esc(chip)}${!down && g.mem_total ? `, ${gb(g.mem_total)}` : ""}</span></button>`;
  }).join("");
}
$("#srvSwitch").addEventListener("click", e => {
  const b = e.target.closest("[data-ov-node]"); if (!b) return;
  OV_NODE = b.dataset.ovNode; localStorage.ovNode = OV_NODE;
  renderOverview(); if (HIST) renderHistory();
  $(`#srvSwitch [data-ov-node="${OV_NODE}"]`)?.focus();
});
$("#srvSwitch").addEventListener("keydown", e => {               // arrow keys move between server tabs
  if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(e.key)) return;
  const tabs = $$("#srvSwitch [data-ov-node]"), i = tabs.findIndex(t => t.dataset.ovNode === OV_NODE);
  const j = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : (i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
  e.preventDefault(); tabs[j].click();
});
function renderOverview() {
  if (!ST) return;
  const nodes = ST.nodes || [];
  const alerts = nodes.flatMap(n => n.alerts || []);
  setHTML("#health", alerts.length ? `<div class="health">${alerts.map(a => `<div class="alert ${a.level}" role="${a.level === "critical" ? "alert" : "status"}">
      ${status(a.level, a.level === "critical" ? "Needs attention" : "Warning")}<span>${esc(a.text)}</span></div>`).join("")}</div>` : "");
  // each server's free memory is on its tab below; this line only reports health
  setHTML("#fleetNote", alerts.length ? "" : `${status("good", "All checks normal on every server")}`);
  const can = p => ME.role === "admin" || (ME.can || []).includes(p);
  setHTML("#quickActions", [can("notebooks") && `<a class="btn primary" href="#/notebooks">Start a notebook</a>`,
    can("models") && `<a class="btn" href="#/models">Load an Ollama model</a>`,
    can("llm") && `<a class="btn" href="#/llm/keys">Get an LLM API key</a>`].filter(Boolean).join(""));
  // one server at a time: tabs to pick it, then its card at full width
  const sel = ovNode(nodes);
  setHTML("#srvSwitch", srvTabs(nodes));
  const grid = $("#instruments");
  setHTML(grid, sel ? instrumentHTML(sel, grid.clientWidth - 48) : "");
}
let FOCUS = null;   // {holder, node, until}: rows to highlight after clicking a bar segment
$("#instruments").addEventListener("click", e => {
  const s = e.target.closest("[data-holder]");
  if (s) { FOCUS = {holder: s.dataset.holder, node: s.dataset.node, until: now() + 6, done: false}; PROC_NODE = ""; location.hash = "#/processes"; }
});
$("#instruments").addEventListener("keydown", e => { if (e.key === "Enter") e.target.closest("[data-holder]")?.click(); });

// ---------------- history charts
$("#range").onclick = e => {
  const b = e.target.closest("button"); if (!b) return;
  RANGE = +b.dataset.h; $$("#range button").forEach(x => x.setAttribute("aria-pressed", String(x === b))); loadHistory();
};
async function loadHistory() {
  if (!ME) return;
  const want = RANGE, box = $("#histCharts"); if (HIST && HIST._hours !== want) box.classList.add("loading");
  try {
    const d = await api(`/api/history?hours=${want}`);
    if (want !== RANGE) return;                    // another range was picked meanwhile
    d._hours = want; HIST = d; renderHistory();
  } catch (e) { if (want === RANGE) $("#histNote").textContent = `Couldn't load the history: ${e.message} It is tried again every minute.`; }
  if (want === RANGE) box.classList.remove("loading");
}
const EVENT_TEXT = {
  ollama_loaded: d => `Loaded ${d}`, ollama_released: d => `Unloaded ${d.replace(/ \(booking \d+\)/, "")}`,
  ollama_expired: d => `Booking ended: ${d.replace(/ \(booking \d+\)/, "")}`, ollama_force_unload: d => `Force-unloaded ${d}`,
  stop_done: d => d.replace(/ \[gpu\w+\]/, "").replace(/^(container|pid)/, m => m === "pid" ? "Stopped process" : "Stopped container").replace(/:.*$/, ""),
  ollama_pull_done: d => `Downloaded ${d}`, session_running: d => `${d.replace(/^s/, "S")} started`, session_stopped: d => `${d.replace(/^s/, "S").replace(/:.*/, "")} stopped`,
};
// the two servers in comparison charts: solid ink and dashed grey, always with a legend
const NODE_STYLE = [{stroke: "var(--ink)", dash: ""}, {stroke: "var(--ink-2)", dash: "6 4"}, {stroke: "var(--accent)", dash: "2 3"}];
function renderHistory() {
  const h = HIST; if (!h) return;
  const win = {since: h.since, now: h.now, bucket: h.bucket};
  const all = h.node_list || [];
  const nodes = all.filter(n => n.id === (OV_NODE || all[0]?.id));
  const selNode = nodeOf(nodes[0]?.id);
  $("#histH").textContent = nodes[0] ? `History on ${nodes[0].label}` : "History";
  $("#cpuNote").textContent = isMac(selNode) ? "Models run on the GPU, so CPU stays low while they answer." : "";
  const firsts = nodes.map(n => h.nodes[n.id]?.first).filter(Boolean);
  const notes = [];
  if (firsts.length && Math.max(...firsts) > h.since) notes.push(`Recording started ${nodes.filter(n => h.nodes[n.id]?.first > h.since).map(n => `${n.label} at ${exact(h.nodes[n.id].first)}`).join(", ")}; earlier times have no data.`);
  $("#histNote").textContent = notes.join(" ");
  const grid = $("#holderCharts");
  const want = nodes.map(n => `<figure class="chart-block"><figcaption>${isMac(nodeOf(n.id)) ? "Memory" : "GPU memory"} by holder <span class="muted">(GB)</span></figcaption>
      <div class="chart big" id="cH-${n.id}"></div><div class="legend" id="lgH-${n.id}"></div></figure>`).join("");
  if (grid._html !== want) { grid.innerHTML = want; grid._html = want; }
  for (const n of nodes) {
    const v = h.nodes[n.id] || {holder_t: [], holders: [], events: []};
    const last = h.gpu.filter(r => r.node === n.id && r.gpu === 0).pop();
    const cap = (last?.mem_total || nodeOf(n.id).gpus?.[0]?.mem_total || 0) / 1024;
    stackChart($(`#cH-${n.id}`), v.holder_t, v.holders.map(x => ({...x, values: x.values.map(y => y / 1024)})), {win, cap, partial: isMac(nodeOf(n.id)), events: v.events, height: 240});
    setHTML(`#lgH-${n.id}`, v.holders.map(x => `<span>${swatch(x.slot)}${esc(x.label)}</span>`).join("") +
      `<span><svg width="18" height="8" aria-hidden="true"><line x1="0" y1="4" x2="18" y2="4" stroke="currentColor" stroke-dasharray="3 3"/></svg>${isMac(nodeOf(n.id)) ? "Memory" : "GPU"} capacity</span>` +
      (v.events.length ? `<span><svg width="10" height="10" aria-hidden="true"><path d="M1 1h8L5 7z" fill="currentColor"/></svg>Model or session event</span>` : ""));
  }
  const series = (rows, f) => nodes.map((n, i) => ({label: n.label, ...NODE_STYLE[i % NODE_STYLE.length], pts: rows.filter(r => r.node === n.id).map(r => [r.t, f(r)])}));
  const ram = Math.max(0, ...h.sys.filter(r => nodes.some(n => n.id === r.node)).map(r => r.ram_total / 1024));
  // the peak keeps short bursts visible: averaged over minutes, a 6-second answer almost disappears
  const gpuRows = h.gpu.filter(r => r.gpu === 0), utilSeries = [
    {label: "Peak", stroke: "var(--accent)", dash: "", wash: true, pts: series(gpuRows, r => r.util_max)[0]?.pts || []},
    {label: "Average", stroke: "var(--ink)", dash: "", pts: series(gpuRows, r => r.util)[0]?.pts || []}];
  lineChart($("#cUtil"), utilSeries, {max: 100, fmt: v => v.toFixed(v < 10 && v % 1 ? 1 : 0), unit: "%", win, height: 200});
  const cpuPeak = Math.max(0, ...h.sys.filter(r => nodes.some(n => n.id === r.node)).map(r => r.cpu || 0));
  const cpuMax = [10, 20, 40, 60].find(m => cpuPeak <= m * 0.9) || 100;      // zoom in on quiet servers: 1% of 100 looks like no data
  $("#cpuScale").textContent = cpuMax < 100 ? `(%, scale up to ${cpuMax}%)` : "(%)";
  $("#ramH").textContent = isMac(selNode) ? "Memory used by everything" : "RAM used";
  lineChart($("#cCpu"), series(h.sys, r => r.cpu).map(x => ({...x, label: "CPU"})), {max: cpuMax, fmt: v => v.toFixed(v < 10 && v % 1 ? 1 : 0), unit: "%", win});
  lineChart($("#cRam"), series(h.sys, r => r.ram_used / 1024).map(x => ({...x, label: "used"})), {top: ram ? memTop(ram) : undefined, cap: ram, fmt: v => v.toFixed(0), unit: " GB", win});
  setHTML("#lgRam", `<span><svg width="18" height="8" aria-hidden="true"><line x1="0" y1="4" x2="18" y2="4" stroke="currentColor" stroke-dasharray="3 3"/></svg>Installed memory</span>`);
  setHTML("#lgUtil", utilSeries.map(s => `<span><svg width="22" height="8" aria-hidden="true"><line x1="0" y1="4" x2="22" y2="4" stroke="${s.stroke}" stroke-width="2"/></svg>${s.label}</span>`).join(""));
}
/** Ticks on round clock times (6:00 PM, midnight as a date), as many as fit, with "now" at the right edge. */
function axisTicks(win, W, P) {
  const M = 60, H = 3600, D = 86400, span = win.now - win.since, px = W - P.l - P.r;
  const room = Math.max(2, Math.floor(px / 92));
  const step = [5*M, 10*M, 15*M, 30*M, H, 2*H, 3*H, 4*H, 6*H, 12*H, D, 2*D, 7*D, 14*D, 30*D, 90*D].find(x => span / x <= room) || 365 * D;
  const off = new Date(win.now * 1000).getTimezoneOffset() * 60, out = [];
  for (let t = Math.ceil((win.since - off) / step) * step + off; t < win.now; t += step) {
    if ((win.now - t) / span * px < 58) break;                    // keep clear of "now"
    const d = new Date(t * 1000), midnight = !d.getHours() && !d.getMinutes();
    out.push({t, anchor: "middle", label: step >= D ? d.toLocaleDateString([], {day: "numeric", month: "short"})
      : midnight ? d.toLocaleDateString([], {weekday: "short", day: "numeric", month: "short"})
      : d.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})});
  }
  return [...out, {t: win.now, anchor: "end", label: "now"}];
}
/** "Dec 16, 1:11 – 1:17 PM": a point on the longer ranges stands for several minutes, so say which. */
function spanText(t, bucket) {
  if (bucket < 60) return exact(t);
  const f = x => new Date(x * 1000), hm = {hour: "numeric", minute: "2-digit"};
  return `${f(t).toLocaleDateString([], {weekday: "short", day: "numeric", month: "short"})}, ${f(t - bucket / 2).toLocaleTimeString([], hm)} – ${f(t + bucket / 2).toLocaleTimeString([], hm)}`;
}
const memTop = v => v <= 128 ? Math.ceil(v / 8) * 8 || 8 : niceMax(v);      // memory axes end at the machine's own size
function niceMax(v) {   // round the axis top up to a readable step
  if (v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v)), f = v / p;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 4 ? 4 : f <= 5 ? 5 : f <= 8 ? 8 : 10) * p;
}
function frame(el, {W, H, P, ymax, fmt, win}) {
  const X = t => P.l + (W - P.l - P.r) * Math.min(1, Math.max(0, (t - win.since) / (win.now - win.since)));
  const Y = v => P.t + (H - P.t - P.b) * (1 - Math.min(v, ymax) / ymax);
  const steps = [0, .25, .5, .75, 1].map(k => k * ymax).filter((v, i) => H > 200 || i % 2 === 0);
  const grid = steps.map(v => `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--rule)"/>
      <text x="${P.l - 6}" y="${Y(v) + 4}" text-anchor="end" font-size="11" fill="var(--ink-2)">${fmt(v)}</text>`).join("");
  const xs = axisTicks(win, W, P).map(k => `<text x="${X(k.t)}" y="${H - 4}" text-anchor="${k.anchor}" font-size="11" fill="var(--ink-2)">${esc(k.label)}</text>`).join("");
  return {X, Y, axes: grid + xs};
}
function segments(ts, gap) {   // split indices wherever samples are missing
  const out = [[]];
  ts.forEach((t, i) => { if (i && t - ts[i - 1] > gap) out.push([]); out[out.length - 1].push(i); });
  return out.filter(s => s.length);
}
/** Line chart with one line per server. series: [{label, stroke, dash, pts: [[t, v]]}] */
function lineChart(el, series, {max, top, cap, fmt, unit, win, height = 160}) {
  series = series.map(s => ({...s, pts: s.pts.filter(p => p[1] != null)})).filter(s => s.pts.length);
  const W = el.clientWidth, H = height, P = {l: 34, r: 10, t: 8, b: 22};
  if (W < 160) return;
  if (!series.length) { setHTML(el, `<div class="nodata" style="height:${H}px">No data in this period yet</div>`); return; }
  const ymax = top ?? niceMax(max ?? Math.max(1, ...series.flatMap(s => s.pts.map(p => p[1]))) * 1.05);
  const {X, Y, axes} = frame(el, {W, H, P, ymax, fmt, win});
  const gap = Math.max(win.bucket * 2.5, 20);
  const lines = series.map(s => segments(s.pts.map(p => p[0]), gap).map(seg => seg.length > 1
    ? `<path d="${seg.map((i, k) => `${k ? "L" : "M"}${X(s.pts[i][0]).toFixed(1)},${Y(s.pts[i][1]).toFixed(1)}`).join("")}" fill="none" stroke="${s.stroke}" stroke-width="2" stroke-dasharray="${s.dash}" stroke-linejoin="round" stroke-linecap="round"/>`
    : `<circle cx="${X(s.pts[seg[0]][0])}" cy="${Y(s.pts[seg[0]][1])}" r="3.5" fill="${s.stroke}"/>`).join("")).join("");
  const washes = series.filter(s => s.wash).map(s => segments(s.pts.map(p => p[0]), gap).filter(g => g.length > 1).map(g =>
    `<path d="M${X(s.pts[g[0]][0]).toFixed(1)},${Y(0)}${g.map(i => `L${X(s.pts[i][0]).toFixed(1)},${Y(s.pts[i][1]).toFixed(1)}`).join("")}L${X(s.pts[g[g.length - 1]][0]).toFixed(1)},${Y(0)}Z" fill="${s.stroke}" opacity=".14"/>`).join("")).join("");
  const capLine = cap ? `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(cap)}" y2="${Y(cap)}" stroke="var(--ink-2)" stroke-dasharray="4 4"/>` : "";
  const t0 = Math.min(...series.map(s => s.pts[0][0])), x0 = X(t0), blank = t0 - win.since > Math.max(win.bucket * 3, 60) && x0 - P.l > 4;
  const before = !blank ? "" : `<rect x="${P.l}" y="${P.t}" width="${x0 - P.l}" height="${H - P.b - P.t}" fill="var(--ink-2)" opacity=".07"/>` + (x0 - P.l > 230
    ? `<text x="${(P.l + x0) / 2}" y="${P.t + (H - P.b - P.t) * .25 + 4}" text-anchor="middle" font-size="12" fill="var(--ink-2)">Not recorded before ${esc(exact(t0))}</text>` : "");
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="${esc(el.previousElementSibling?.textContent || "")} over time, ${series.map(s => s.label).join(" and ")}">${axes}${before}${washes}${capLine}${lines}
    <line class="xh" y1="${P.t}" y2="${H - P.b}" stroke="var(--ink-2)" visibility="hidden"/>
    <rect x="${P.l}" y="0" width="${W - P.l - P.r}" height="${H}" fill="transparent"/></svg><div class="tip hidden"></div>`;
  el._html = null;
  const base = series.reduce((a, s) => s.pts.length > a.pts.length ? s : a);
  hover(el, W, X, base.pts.map(p => p[0]), i => {
    const t = base.pts[i][0];
    const rows = series.map(s => {
      const near = s.pts.reduce((a, p) => Math.abs(p[0] - t) < Math.abs(a[0] - t) ? p : a);
      const ok = Math.abs(near[0] - t) <= win.bucket * 1.5;
      return `<div class="trow"><svg width="16" height="6" aria-hidden="true"><line x1="0" y1="3" x2="16" y2="3" stroke="${s.stroke}" stroke-width="2" stroke-dasharray="${s.dash}"/></svg>
        <span class="tv">${ok ? fmt(near[1]) + unit : "no data"}</span><span>${esc(s.label)}</span></div>`;
    }).join("");
    return `<div class="muted">${esc(spanText(t, win.bucket))}</div>${rows}${cap ? `<div class="trow"><svg width="16" height="6" aria-hidden="true"></svg><span class="tv">${fmt(cap) + unit}</span><span>installed</span></div>` : ""}`;
  });
}
function stackChart(el, ts, series, {win, cap, partial, events = [], height = 240}) {
  const W = el.clientWidth, H = height, P = {l: 34, r: 10, t: 14, b: 22};
  if (W < 160) return;
  if (!ts.length || !series.length) { setHTML(el, `<div class="nodata" style="height:${H}px">No per-holder data in this period yet</div>`); return; }
  const tot = ts.map((_, i) => series.reduce((a, s) => a + s.values[i], 0));
  const top = Math.max(cap || 0, ...tot);
  const ymax = memTop(top);
  const {X, Y, axes} = frame(el, {W, H, P, ymax, fmt: v => v.toFixed(0), win});
  const segs = segments(ts, Math.max(win.bucket * 2.5, 20));
  let base = ts.map(() => 0), areas = "", seams = "";
  for (const s of series) {
    const top = base.map((b, i) => b + s.values[i]);
    for (const seg of segs) {
      const up = seg.map(i => `${X(ts[i]).toFixed(1)},${Y(top[i]).toFixed(1)}`);
      const down = seg.slice().reverse().map(i => `${X(ts[i]).toFixed(1)},${Y(base[i]).toFixed(1)}`);
      if (seg.length === 1) {
        const x = X(ts[seg[0]]);
        areas += `<rect x="${x - 2}" width="4" y="${Y(top[seg[0]])}" height="${Math.max(0, Y(base[seg[0]]) - Y(top[seg[0]]))}" fill="${slotVar(s.slot)}"/>`;
      } else {
        areas += `<path d="M${up.join("L")}L${down.join("L")}Z" fill="${slotVar(s.slot)}"/>`;
      }
      // a thin gap between neighbours, only where both are thick enough: it must never paint over a thin layer or a short spike
      const thick = i => Y(base[i]) - Y(top[i]) > 4 && Y(top[i]) - Y(tot[i]) > 4;
      for (let k = 1; k < seg.length; k++) { const i = seg[k - 1], j = seg[k];
        if (thick(i) && thick(j)) seams += `M${X(ts[i]).toFixed(1)},${Y(top[i]).toFixed(1)}L${X(ts[j]).toFixed(1)},${Y(top[j]).toFixed(1)}`; }
    }
    base = top;
  }
  const capLine = cap ? `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(cap)}" y2="${Y(cap)}" stroke="var(--ink-2)" stroke-dasharray="4 4"/>` : "";
  const evs = events.filter(e => e.ts >= win.since);
  const marks = evs.map(e => `<path d="M${X(e.ts) - 5},${P.t - 12}h10l-5,7z" fill="var(--ink-2)"/>`).join("");
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="GPU memory by holder over time">${axes}${areas}<path d="${seams}" stroke="var(--paper)" stroke-width="1.5" fill="none"/>${capLine}${marks}
    <line class="xh" y1="${P.t}" y2="${H - P.b}" stroke="var(--ink)" visibility="hidden"/>
    <rect x="${P.l}" y="0" width="${W - P.l - P.r}" height="${H}" fill="transparent"/></svg><div class="tip hidden"></div>`;
  el._html = null;
  hover(el, W, X, ts, i => {
    const t = ts[i], near = evs.filter(e => Math.abs(X(e.ts) - X(t)) < 8);
    const rows = series.slice().reverse().filter(s => s.values[i] > 0.05)
      .map(s => `<div class="trow"><span class="key" style="background:${slotVar(s.slot)}"></span><span class="tv">${s.values[i].toFixed(1)} GB</span><span>${esc(s.label)}</span></div>`).join("");
    return `<div class="muted">${esc(spanText(t, win.bucket))}</div>${rows || '<div class="muted">Nothing was holding memory</div>'}
      <div class="trow"><span class="key"></span><span class="tv">${tot[i].toFixed(1)} GB</span><span>${partial ? "in total, without macOS and small apps" : `in use${cap ? `, ${(cap - tot[i]).toFixed(1)} GB free` : ""}`}</span></div>
      ${near.map(e => `<div class="ev">▾ ${esc((EVENT_TEXT[e.action] || (d => d))(e.detail))} <span class="muted">by ${esc(e.username)}</span></div>`).join("")}`;
  });
}
/** Crosshair + tooltip. The other charts in the same section show the line at the same time, so a GPU spike can be
    matched with memory and CPU. Arrow keys move it when the chart has focus. */
function hover(el, W, X, ts, html) {
  const svg = el.querySelector("svg"), xh = svg.querySelector(".xh"), tip = el.querySelector(".tip");
  let cur = -1;
  const line = x => { xh.setAttribute("x1", x); xh.setAttribute("x2", x); xh.setAttribute("visibility", "visible"); };
  const peers = () => [...(el.closest("section") || document).querySelectorAll(".chart")].filter(c => c !== el && c.querySelector("svg") && c._at);
  el._at = t => t == null ? xh.setAttribute("visibility", "hidden") : line(X(t));
  const show = i => {
    cur = i; const px = X(ts[i]), w = svg.clientWidth;
    line(px); tip.innerHTML = html(i); tip.classList.remove("hidden");
    const vals = [...tip.querySelectorAll(".tv")]; vals.forEach(v => v.style.minWidth = "");
    const widest = Math.max(0, ...vals.map(v => v.offsetWidth)); vals.forEach(v => v.style.minWidth = `${widest}px`);
    const left = px * w / W;
    tip.style.left = `${Math.max(0, left + 14 + tip.offsetWidth > w ? left - 14 - tip.offsetWidth : left + 14)}px`; tip.style.top = "6px";
    peers().forEach(c => c._at(ts[i]));
  };
  const hide = () => { cur = -1; xh.setAttribute("visibility", "hidden"); tip.classList.add("hidden"); peers().forEach(c => c._at(null)); };
  svg.addEventListener("pointermove", e => {
    // pointer position in the chart's own units; getScreenCTM accounts for page zoom (large screens and TVs)
    const pt = svg.createSVGPoint(); pt.x = e.clientX; pt.y = e.clientY;
    const mx = pt.matrixTransform(svg.getScreenCTM().inverse()).x;
    let best = 0; ts.forEach((t, i) => { if (Math.abs(X(t) - mx) < Math.abs(X(ts[best]) - mx)) best = i; });
    show(best);
  });
  svg.addEventListener("pointerleave", hide);
  svg.setAttribute("tabindex", "0"); tip.setAttribute("aria-live", "polite");
  svg.addEventListener("blur", hide);
  svg.addEventListener("keydown", e => {
    const last = ts.length - 1, at = cur < 0 ? last : cur;
    const to = {ArrowLeft: cur < 0 ? last : at - 1, ArrowRight: at + 1, PageUp: at - 10, PageDown: at + 10, Home: 0, End: last}[e.key];
    if (e.key === "Escape") return hide();
    if (to === undefined) return;
    e.preventDefault(); show(Math.max(0, Math.min(last, to)));
  });
}

// ================================================================ processes
const SERVICE = p => !!p.container || p.holder?.startsWith("ollama");
const STALE = p => !SERVICE(p) && !(p.util > 0) && p.idle_secs > 3600;
let PROC_NODE = "";   // "" = all servers
function activity(p) {
  if (p.util > 0) return status("good", `Active, ${p.util}% busy`);
  const watched = !p.last_active;
  const txt = p.idle_secs < 120 ? "Idle now" : `Idle ${watched ? "" : "for "}${dur(p.idle_secs)}${watched ? "+" : ""}`;
  return status(STALE(p) ? "warning" : "idle", txt);
}
function procAction(p) {
  const s = ST.stops?.[`${p.node}:${p.pid}:${p.ticks}`] || (p.container && Object.values(ST.stops || {}).find(x => x.cid === p.container.id && x.status === "stopping"));
  if (s && s.status === "stopping") return status("warning", "Stopping…");
  if (ME.role !== "admin") return "";
  const n = nodeOf(p.node);
  if (p.holder === "ollama:shared") return `<a class="btn small quiet" href="#/models">Unload in Models</a>`;
  if (p.container?.session && n.local) return `<button class="btn small" data-stop-sess="${p.container.session}">Stop session…</button>`;
  const own = p.owner === n.os_user;
  const blocked = !p.container && !own && !n.kill_helper;
  const why = n.local ? "Install the stop helper first. See Admin › Setup." : `Stopping other users' processes on ${n.label} needs a helper installed there with sudo.`;
  return `<button class="btn small" data-stop="${p.node}:${p.pid}" ${blocked ? `disabled title="${esc(why)}"` : ""}>${p.container ? "Stop container…" : "Stop…"}</button>`;
}
function renderProcs() {
  $("#procLede").textContent = "Every program using a GPU right now: who runs it, how much memory it holds and whether it is doing any work."
    + (ME.role === "admin" ? " Stop the ones that are stuck." : "");
  if (!ST) return;
  const focus = FOCUS && FOCUS.until > now() ? FOCUS : null;
  const admin = ME.role === "admin";
  const nodes = ST.nodes || [];
  setHTML("#procNode", [["", "All servers"], ...nodes.map(n => [n.id, n.label])].map(([id, l]) =>
    `<button data-n="${id}" aria-pressed="${PROC_NODE === id}">${esc(l)}</button>`).join(""));
  const rows = allProcs().filter(p => !PROC_NODE || p.node === PROC_NODE).sort((a, b) => STALE(b) - STALE(a) || b.mem - a.mem);
  const stale = rows.filter(STALE);
  setHTML("#procSummary", `${rows.length} process${rows.length === 1 ? "" : "es"} using ${gb(rows.reduce((a, p) => a + p.mem, 0))}${PROC_NODE ? ` on ${esc(nodeOf(PROC_NODE).label)}` : ` on ${nodes.length} servers`}.` +
    (stale.length ? ` <b>${stale.length} idle for over an hour</b> while holding ${gb(stale.reduce((a, p) => a + p.mem, 0))}.` : "") +
    `<br><span class="small">Idle time is measured from when GPU Hub first saw each process; “+” means no activity at all since then.</span>`);
  const recent = Object.values(ST.stops || {}).filter(v => v.status !== "stopping");
  const cols = 7;
  setHTML("#procTbl", `<thead><tr class="head"><th>Who</th><th>What</th><th>Server</th><th class="num">GPU memory</th><th>GPU activity</th><th>Started</th><th></th></tr></thead><tbody>` +
    recent.map(v => `<tr><td colspan="${cols}">${status(v.status === "stopped" ? "good" : "critical", v.status === "stopped" ? "Stopped" : "Couldn't stop")} <span class="muted">${esc(v.msg)} (by ${esc(v.by)})</span></td></tr>`).join("") +
    (rows.length ? rows.map(p => {
      const key = `${p.node}:${p.pid}:${p.start_time}`, open = EXPANDED.has(key);
      const target = focus && p.holder === focus.holder && p.node === focus.node;
      return `<tr class="${STALE(p) ? "flag" : ""} ${target ? "target" : ""}">
        <td><span class="who">${swatch(p.slot)}${esc(p.who)}</span><span class="sub">${p.container ? "Docker container" : p.holder.startsWith("ollama") ? "Ollama" : "Linux user"}</span></td>
        <td>${esc(p.what)}</td><td>${esc(p.nodeLabel)}</td>
        <td class="num">${gb(p.mem)}</td><td>${activity(p)}</td>
        <td>${p.start_time ? timeEl(p.start_time) : "–"}</td>
        <td class="actions"><button class="btn small quiet" data-toggle="${key}" aria-expanded="${open}">${open ? "Hide details" : "Details"}</button> ${procAction(p)}</td></tr>
        ${open ? `<tr class="detail"><td colspan="${cols}"><dl class="kv">
          <dt>Server</dt><dd>${esc(p.nodeLabel)} (${esc(nodeOf(p.node).host)})</dd>
          <dt>Process ID</dt><dd>${p.pid}</dd><dt>Linux user</dt><dd>${esc(p.owner)}</dd><dt>RAM</dt><dd>${gb(p.rss_mb)}</dd>
          ${p.container ? `<dt>Container</dt><dd>${esc(p.container.name)} (${esc(p.container.id)})</dd><dt>Image</dt><dd>${esc(p.container.image)}</dd>` : ""}
          <dt>Started</dt><dd>${esc(exact(p.start_time))}</dd>
          <dt>${admin ? "Command" : "Program"}</dt><dd class="cmd">${esc(p.cmd)}</dd></dl>
          ${admin ? `<button class="btn small" data-copy="${esc(p.cmd)}" style="margin-top:8px">Copy command</button>` : ""}</td></tr>` : ""}`;
    }).join("") : `<tr><td colspan="${cols}" class="empty">Nothing is running on ${PROC_NODE ? "this GPU" : "the GPUs"}.</td></tr>`) + "</tbody>");
  if (focus && !FOCUS.done) {
    const r = $("#procTbl tr.target"); if (r) { FOCUS.done = true; r.scrollIntoView({block: "center"}); r.querySelector("button")?.focus({preventScroll: true}); }
  }
}
$("#procNode").onclick = e => { const b = e.target.closest("button[data-n]"); if (b) { PROC_NODE = b.dataset.n; renderProcs(); } };
$("#procTbl").onclick = e => {
  const t = e.target.closest("[data-toggle]");
  if (t) { EXPANDED.has(t.dataset.toggle) ? EXPANDED.delete(t.dataset.toggle) : EXPANDED.add(t.dataset.toggle); renderProcs(); return; }
  const c = e.target.closest("[data-copy]");
  if (c) { copyText(c.dataset.copy).then(() => toast("Command copied"), () => {}); return; }
  const ss = e.target.closest("button[data-stop-sess]");
  if (ss) {
    const s = SS?.sessions.find(x => x.id === +ss.dataset.stopSess);
    if (s) return stopSessionDialog(s);
    return api("/api/sessions?all=1").then(d => stopSessionDialog(d.sessions.find(x => x.id === +ss.dataset.stopSess)));
  }
  const b = e.target.closest("button[data-stop]");
  if (b) { const [node, pid] = b.dataset.stop.split(":"); const p = allProcs().find(x => x.node === node && x.pid === +pid); if (p) openStopDialog(p); }
};
async function loadProcHistory() {
  const {rows} = await api("/api/procs/history");
  const label = id => nodeOf(id || "gpu1").label || id;
  setHTML("#procHist", `<thead><tr class="head"><th>Who</th><th>What</th><th>Server</th><th>Started</th><th>Last seen</th><th class="num">Peak GPU memory</th></tr></thead><tbody>` +
    rows.filter(p => !PROC_NODE || (p.node || "gpu1") === PROC_NODE).map(p => `<tr>
      <td>${esc((p.holder || "").replace(/^(user|ctr|jupyter):/, "").replace(/^ollama:.*/, "Ollama") || p.owner)}</td><td>${esc(p.what || p.name)}</td>
      <td>${esc(label(p.node))}</td><td>${p.start_time ? timeEl(p.start_time) : "–"}</td>
      <td>${now() - p.last_seen < 15 ? status("good", "Running") : timeEl(p.last_seen)}</td>
      <td class="num">${gb(p.max_mem)}</td></tr>`).join("") + "</tbody>");
}

// ---------------- modal
let lastFocus = null;
function openModal(html, onOpen) {
  lastFocus = document.activeElement;
  $("#modalBody").onchange = null;
  $("#modalBody").classList.remove("wide");
  $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden");
  onOpen && onOpen();
  ($("#modalBody").querySelector("[autofocus]") || $("#modalBody").querySelector("button, input, textarea"))?.focus();
}
function closeModal() { $("#modal").classList.add("hidden"); lastFocus?.focus?.(); }
$("#modal").addEventListener("click", e => { if (e.target.id === "modal" || e.target.closest("[data-close]")) closeModal(); });
addEventListener("keydown", e => {
  if ($("#modal").classList.contains("hidden")) return;
  if (e.key === "Escape") closeModal();
  if (e.key === "Tab") {   // keep focus inside the dialog
    const f = [...$("#modalBody").querySelectorAll("button, input, textarea, select, a[href]")].filter(x => !x.disabled);
    if (!f.length) return;
    if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
    else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
  }
});
function confirmDialog({title, body, confirm, danger}) {
  return new Promise(res => {
    openModal(`<h2 id="modalTitle">${esc(title)}</h2><div>${body}</div>
      <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn ${danger ? "danger" : "primary"}" id="cfOk">${esc(confirm)}</button></div>`,
      () => { $("#cfOk").onclick = () => { closeModal(); res(true); }; $$("#modalBody [data-close]").forEach(b => b.addEventListener("click", () => res(false))); });
  });
}
function openStopDialog(p) {
  const c = p.container;
  const siblings = c ? allProcs().filter(x => x.node === p.node && x.container && x.container.id === c.id) : [p];
  const restartWarn = c && ["always", "unless-stopped"].includes(c.restart)
    ? `<div class="callout">Docker will start this container again if Docker or the server restarts (restart policy “${esc(c.restart)}”).</div>` : "";
  openModal(`<h2 id="modalTitle">${c ? `Stop container ${esc(c.name)}?` : `Stop ${esc(p.what)}?`}</h2>
    <dl class="kv"><dt>Server</dt><dd>${esc(p.nodeLabel || "")} (${esc(nodeOf(p.node).host || "")})</dd><dt>Who</dt><dd>${esc(p.who)}</dd>
      ${c ? `<dt>Image</dt><dd class="mono">${esc(c.image)}</dd>` : ""}
      <dt>Frees about</dt><dd>${gb(siblings.reduce((a, x) => a + x.mem, 0))} of GPU memory</dd>
      <dt>GPU activity</dt><dd>${activity(p)}</dd>
      <dt>${siblings.length > 1 ? `Processes (${siblings.length})` : "Command"}</dt><dd class="cmd">${siblings.map(x => `${x.pid}: ${esc(x.cmd.slice(0, 160))}`).join("\n")}</dd></dl>
    ${c ? `<div class="callout">This stops the whole container. Any service it runs goes offline.</div>` : ""}${restartWarn}
    <label>Reason <span class="hint">Required. Saved in the activity log.</span><textarea id="stopReason" autofocus placeholder="For example: idle for 6 weeks, holding 2.3 GB"></textarea></label>
    <label class="check"><input type="checkbox" id="stopForce"> Stop immediately, without the 15-second graceful shutdown</label>
    <p id="stopErr" class="form-msg err" role="alert"></p>
    <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn danger" id="stopGo">${c ? "Stop container" : "Stop process"}</button></div>`,
  () => {
    $("#stopGo").onclick = async () => {
      const reason = $("#stopReason").value.trim();
      if (!reason) { $("#stopErr").textContent = "Add a reason before stopping."; $("#stopReason").focus(); return; }
      $("#stopGo").disabled = true;
      try { const r = await api("/api/procs/stop", {node: p.node, pid: p.pid, ticks: p.ticks, reason, force: $("#stopForce").checked}); closeModal(); toast(r.message); refresh(true); }
      catch (err) { $("#stopErr").textContent = err.message; $("#stopGo").disabled = false; }
    };
  });
}

// ================================================================ notebooks (Jupyter sessions)
let SS = null;
const REASON = {
  discarded: "Deleted while paused", expired: "Not resumed in time",
  time_up: "Time ran out", stopped_by_owner: "You stopped it", stopped_by_admin: "Stopped by an admin",
  ran_out_of_ram: "Ran out of RAM (32 GB limit)", exited: "JupyterLab exited", failed: "Couldn't start", cancelled: "Request cancelled",
};
const STEPS = ["Requested", "Waiting for GPU memory", "Starting", "Running"];
function stepper(active, note) {
  return `<ol class="steps" aria-label="Session progress">${STEPS.map((t, i) => `<li class="${i < active ? "done" : i === active ? "now" : ""}"
    ${i === active ? 'aria-current="step"' : ""}>${esc(t)}</li>`).join("")}</ol>${note ? `<p class="small muted" style="margin:6px 0 0">${note}</p>` : ""}`;
}
function meter(label, used, limit, warnAt, warnText) {
  const pct = limit ? Math.min(100, 100 * used / limit) : 0, warn = limit && used / limit >= warnAt;
  return `<div class="meterline"><span class="ml-label">${label}</span>
    <div class="meter2 ${warn ? "warn" : ""}" role="meter" aria-label="${esc(label)}" aria-valuenow="${Math.round(pct)}" aria-valuemin="0" aria-valuemax="100"><div style="width:${pct}%"></div></div>
    <span class="ml-val">${gb(used)} <span class="muted">of ${gb(limit)}</span></span></div>${warn && warnText ? `<p class="small warn-text">${status("warning", "Heads up")} ${warnText}</p>` : ""}`;
}
function kernelRows(s) {
  const ks = s.info?.kernels || [];
  if (!ks.length) return `<p class="small muted">No notebooks are running. Open JupyterLab to start one.</p>`;
  return `<table class="table kernels stack-sm"><thead><tr class="head"><th>Notebook</th><th>State</th><th class="num">GPU memory</th><th></th></tr></thead><tbody>${ks.map(k => {
    const idle = k.last_activity ? now() - k.last_activity : null;
    const state = k.state === "busy" || k.util > 0 ? status("good", "Running code") : k.state === "starting" ? status("warning", "Starting") :
      status(idle > 86400 ? "warning" : "idle", idle ? `Idle ${dur(idle)}` : "Idle");
    const name = k.path ? k.path.split("/").pop() : "Kernel without a notebook";
    return `<tr><td data-label="Notebook"><b>${esc(name)}</b>${k.path && k.path.includes("/") ? `<span class="sub">${esc(k.path)}</span>` : ""}</td>
      <td data-label="State">${state}</td><td class="num" data-label="GPU memory">${gb(k.gpu_mib)}</td>
      <td class="actions"><button class="btn small quiet" data-k="${s.id}:${k.id}:interrupt">Interrupt</button>
        <button class="btn small quiet" data-k="${s.id}:${k.id}:restart">Restart</button>
        <button class="btn small" data-k="${s.id}:${k.id}:shutdown">Shut down</button></td></tr>`;
  }).join("")}</tbody></table>`;
}
const srvOf = id => (SS?.servers || []).find(x => x.id === id) || {};
const sessTitle = s => s.name || `${s.env_label} session`;
const renameBtn = s => s.mine || ME.role === "admin" ? `<button class="link small rename" data-rename="${s.id}" aria-label="Rename ${esc(sessTitle(s))}">Rename</button>` : "";
function sessionCard(s) {
  const who = s.mine ? "" : `<span class="muted"> by ${esc(s.username)}</span>`;
  const head = (right) => `<div class="row-between"><div><b class="sess-name">${esc(sessTitle(s))}</b>${who} ${renameBtn(s)}
      <span class="sub">${esc(s.env_label)} on ${esc(s.node_label)}${s.purpose ? `: ${esc(s.purpose)}` : ""}</span></div><div class="row">${right}</div></div>`;
  const stopBtn = `<button class="btn small" data-stop-session="${s.id}">${s.status === "queued" ? "Cancel request" : "Stop session…"}</button>`;
  const filesBtn = `<button class="btn small quiet" data-files="${esc(s.node)}|${esc(s.username)}">Files</button>`;
  if (s.status === "queued" || s.status === "starting") {
    const sv = srvOf(s.node);
    const note = s.status === "starting" ? "Starting JupyterLab. This usually takes under a minute."
      : `${s.queue_pos > 1 ? `Number ${s.queue_pos} in the queue for ${esc(s.node_label)}. ` : ""}Needs ${gb(s.gpu_mib)} of GPU memory and ${gb(sv.free_mib)} is free there.
         It starts automatically when memory frees up.${sv.ram_free_mib != null && sv.ram_free_mib < SS.min_free_ram_mib ? ` Also waiting for RAM: ${gb(sv.ram_free_mib)} free.` : ""}`;
    return `<article class="session pending-s">${head(stopBtn)}${stepper(s.status === "queued" ? 1 : 2, note)}</article>`;
  }
  const i = s.info || {}, left = s.ends - now(), ending = left < 15 * 60;
  const room = Math.max(0, s.started + (SS?.max_secs || 259200) - s.ends);     // time that can still be added
  const over = (i.gpu_mib || 0) > s.gpu_mib;
  const idleTxt = i.busy ? status("good", "Running code") : i.idle_secs > 120 ? status(i.idle_secs > 86400 ? "warning" : "idle", `Idle ${dur(i.idle_secs)}`) : status("idle", "Idle now");
  return `<article class="session ${ending ? "ending" : ""}" aria-label="${esc(s.env_label)} session ${s.id} on ${esc(s.node_label)}">
    ${head(`${s.open_url ? `<a class="btn primary" href="${s.open_url}" target="_blank" rel="noopener">Open JupyterLab</a>` : ""}`)}
    <div class="small"><span data-until="${s.ends}" data-from="${s.started}">${dur(left)} left</span> &nbsp;${idleTxt}
      ${ending ? ` &nbsp;${status("warning", "Ending soon")} Save your notebooks or add time.` : ""}</div>
    <div class="countdown" data-until="${s.ends}" data-from="${s.started}"><div style="width:${Math.max(0, Math.min(100, 100 * left / (s.ends - s.started)))}%"></div></div>
    <div class="meters">
      ${meter("GPU memory", i.gpu_mib || 0, s.gpu_mib, over ? 1 : 2, `Using more than the ${gb(s.gpu_mib)} you asked for. Others may run out of GPU memory.`)}
      ${meter("RAM", i.ram_mib || 0, s.ram_limit_mib, 0.8, "Close to the 32 GB limit. The session restarts if it goes over.")}
    </div>
    <h3 class="small-h">Notebooks</h3>${kernelRows(s)}
    <div class="row-between" style="margin-top:6px"><span class="small muted">Stopping pauses the session: resume it later with the same notebooks and files.</span>
      <div class="row">${filesBtn}${room >= 3600 ? `<button class="btn small" data-extend-session="${s.id}" data-secs="3600">Add 1 hour</button>` : ""}
        ${room >= 86400 ? `<button class="btn small" data-extend-session="${s.id}" data-secs="86400">Add 1 day</button>` : ""}${stopBtn}</div></div>
    <div class="small muted">${room >= 60 ? `Can be extended by up to ${dur(room)} more (3-day maximum per booking).`
      : `${status("idle", "3-day maximum reached")} When it ends it pauses: resume it to book the GPU again (a new request).`}</div>
    ${i.error ? `<p class="small err">Couldn't read the session's state: ${esc(i.error)}</p>` : ""}
  </article>`;
}
function pausedCard(s) {
  const who = s.mine ? "" : `<span class="muted"> by ${esc(s.username)}</span>`;
  const why = {time_up: "Its time ran out", stopped_by_owner: "Stopped", stopped_by_admin: `Stopped by ${esc(s.stopped_by || "an admin")}`}[s.reason] || "Paused";
  return `<article class="session paused-s" aria-label="Paused ${esc(s.env_label)} session ${s.id} on ${esc(s.node_label)}">
    <div class="row-between"><div><b class="sess-name">${esc(sessTitle(s))}</b>${who} ${renameBtn(s)}<span class="sub">${esc(s.env_label)} on ${esc(s.node_label)}${s.purpose ? `: ${esc(s.purpose)}` : ""}</span></div>
      <div class="row">${s.mine ? `<button class="btn primary" data-resume="${s.id}">Resume…</button>` : ""}<button class="btn small quiet" data-discard="${s.id}">Delete…</button></div></div>
    <div class="small">${status("idle", "Paused")} ${why} ${timeEl(s.stopped)}. Kept until ${esc(exact(s.kept_until))}. Asks for ${gb(s.gpu_mib)} of GPU memory when resumed.</div>
    ${s.note && s.reason === "stopped_by_admin" ? `<p class="small muted" style="margin:0">Reason: ${esc(s.note)}</p>` : ""}
  </article>`;
}
function resumeDialog(s) {
  openModal(`<h2 id="modalTitle">Resume “${esc(sessTitle(s))}” on ${esc(s.node_label)}</h2>
    <p style="margin:0">The same JupyterLab comes back, with your open notebooks, files and installed packages. Notebooks need their cells run again: programs that were running stopped when the session paused.</p>
    <fieldset class="fs"><legend>How long?</legend><div class="chips">${DUR_CHOICES.map(([v, t]) => `<label><input type="radio" name="rdur" value="${v}" ${v === 7200 ? "checked" : ""}><span>${t}</span></label>`).join("")}</div>
      <span class="hint small">Up to 3 days. You can add time while it runs, up to 3 days in total.</span></fieldset>
    <p class="form-msg err" id="rsErr" role="alert"></p>
    <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="rsGo">Resume session</button></div>`, () => {
    $("#rsGo").onclick = async () => {
      $("#rsGo").disabled = true;
      try { toast((await api(`/api/sessions/${s.id}/resume`, {seconds: +$("#modalBody input[name=rdur]:checked").value})).message); closeModal(); refresh(true); }
      catch (err) { $("#rsErr").textContent = err.message; $("#rsGo").disabled = false; }
    };
  });
}
$("#nbPaused").addEventListener("click", async e => {
  const r = e.target.closest("[data-resume]");
  if (r) return resumeDialog(SS.sessions.find(x => x.id === +r.dataset.resume));
  const d = e.target.closest("[data-discard]");
  if (d) {
    const s = SS.sessions.find(x => x.id === +d.dataset.discard);
    if (!await confirmDialog({title: "Delete this paused session?", danger: true, confirm: "Delete session",
      body: `<p>It can't be resumed afterwards. Files in ${s.mine ? "your" : `${esc(s.username)}’s`} workspace on ${esc(s.node_label)} are kept, and a new session opens them again.</p>`})) return;
    try { toast((await api(`/api/sessions/${s.id}/discard`, {})).message); } catch (err) { toast(err.message, true); }
    refresh(true);
  }
});
function renameDialog(s) {
  openModal(`<h2 id="modalTitle">Rename session</h2>
    <form id="rnForm" class="stack"><label class="field">Name <input id="rnName" maxlength="60" value="${esc(s.name || "")}" placeholder="${esc(`${s.env_label} session`)}" autofocus>
      <span class="hint small">Up to 60 characters. Leave it empty to show “${esc(`${s.env_label} session`)}”.</span></label>
      <p class="form-msg err" id="rnErr" role="alert"></p>
      <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Save name</button></div></form>`, () => {
    $("#rnName").select();
    $("#rnForm").onsubmit = async e => {
      e.preventDefault();
      try { toast((await api(`/api/sessions/${s.id}/rename`, {name: $("#rnName").value})).message); closeModal(); refresh(true); }
      catch (err) { $("#rnErr").textContent = err.message; }
    };
  });
}
$("section[data-view=notebooks]").addEventListener("click", e => {
  const r = e.target.closest("[data-rename]");
  if (r) { e.stopPropagation(); renameDialog(SS.sessions.find(x => x.id === +r.dataset.rename)); }
}, true);
function renderNotebooks() {
  if (!SS) return;
  const admin = ME.role === "admin";
  $("#nbAllWrap").classList.toggle("hidden", !admin);
  const ORDER = {running: 0, starting: 1, queued: 2};
  const active = SS.sessions.filter(s => s.status in ORDER).sort((a, b) => ORDER[a.status] - ORDER[b.status] || a.created - b.created);
  const paused = SS.sessions.filter(s => s.status === "paused").sort((a, b) => b.stopped - a.stopped);
  const past = SS.sessions.filter(s => !(s.status in ORDER) && s.status !== "paused");
  // where to start: one card per server this person may use, the roomiest one gets the primary button
  const allowed = SS.servers.filter(x => x.allowed);
  const best = allowed.reduce((a, x) => (x.free_mib ?? -1) > (a?.free_mib ?? -1) ? x : a, null);
  setHTML("#nbServers", allowed.map(x => {
    const nd = nodeOf(x.id), g = nd.gpus?.[0], here = active.filter(s => s.node === x.id).length;
    const ready = x.envs.some(e => e.ready);
    return `<section class="srv-card" aria-label="${esc(x.label)}">
      <div class="row-between"><div><b class="srv-name">${esc(x.label)}</b> <span class="muted small">${esc(x.host)}</span></div>
        <span class="small muted">${here ? `${here} session${here > 1 ? "s" : ""} of yours here` : ""}</span></div>
      <div class="srv-free"><span class="big">${gb(x.free_mib)}</span> <span class="muted">free of ${gb(g?.mem_total)} GPU memory</span></div>
      ${miniBar(nd)}
      <div class="row-between"><button class="link small" data-files="${esc(x.id)}|${esc(ME.username)}">Your files on ${esc(x.label)}</button>
        <button class="btn ${x.id === best?.id ? "primary" : ""}" data-start-node="${esc(x.id)}" ${ready ? "" : "disabled title=\"No environment is ready on this server yet\""}>Start on ${esc(x.label)}</button></div>
    </section>`;
  }).join("") || `<p class="muted">You can't start sessions on any server. Ask an admin.</p>`);
  $("#nbListH").textContent = $("#nbAll").checked ? "All sessions" : "Your sessions";
  setHTML("#nbActive", active.length ? `<div class="sessions">${active.map(sessionCard).join("")}</div>`
    : `<p class="muted nb-empty">No sessions running. Start one on a server above: you get JupyterLab with the GPU, 32 GB of RAM and the files you saved last time.</p>`);
  ["#nbPausedH", "#nbPausedNote"].forEach(x => $(x).classList.toggle("hidden", !paused.length));
  setHTML("#nbPaused", paused.length ? `<div class="sessions">${paused.map(pausedCard).join("")}</div>` : "");
  $("#nbPastWrap").classList.toggle("hidden", !past.length);
  if (!active.length && past.length && !$("#nbPastWrap")._touched) $("#nbPastWrap").open = true;
  setHTML("#nbPast", `<table class="table"><thead><tr class="head"><th>Session</th><th>Server</th><th>Ran</th><th>Ended</th><th>Why</th><th></th></tr></thead><tbody>` +
    past.map(s => `<tr><td><b>${esc(sessTitle(s))}</b>${s.mine ? "" : ` <span class="muted">by ${esc(s.username)}</span>`} ${renameBtn(s)}
        <span class="sub">${esc(s.env_label)}, ${gb(s.gpu_mib)} GPU memory${s.purpose ? `, ${esc(s.purpose)}` : ""}</span></td><td>${esc(s.node_label)}</td>
      <td>${s.started ? dur((s.stopped || now()) - s.started) : "–"}</td><td>${s.stopped ? timeEl(s.stopped) : "–"}</td>
      <td>${esc(REASON[s.reason] || s.reason || "")}${s.note && s.reason !== "failed" ? `<span class="sub">${esc(s.note.slice(0, 160))}</span>` : ""}
        ${s.reason === "failed" && s.note ? `<details><summary class="small">Details</summary><pre class="cmd">${esc(s.note)}</pre></details>` : ""}</td>
      <td class="actions"><button class="btn small quiet" data-files="${esc(s.node)}|${esc(s.username)}">Files</button>
        ${s.mine && srvOf(s.node).allowed ? `<button class="btn small" data-again="${s.id}">Start again</button>` : ""}</td></tr>`).join("") + "</tbody></table>");
}
$("#nbAll").addEventListener("change", () => refresh(true));
$("#nbPastWrap").addEventListener("toggle", () => { $("#nbPastWrap")._touched = true; });
function miniBar(nd) {   // compact memory bar in the holder colours, for the server cards
  const g = nd.gpus?.[0]; if (!g) return `<div class="pbar"><div class="pseg free" style="flex:1"></div></div>`;
  const total = g.mem_total || 1, hs = holdersNow(nd);
  const seg = (w, bg, t) => `<div class="pseg" title="${esc(t)}" style="flex:0 0 calc(${100 * w / total}% - 2px);${bg}"></div>`;
  const other = Math.max(0, (g.mem_used || 0) - hs.reduce((a, h) => a + h.mem, 0));
  return `<div class="pbar" role="img" aria-label="${esc(`GPU memory on ${nd.label}: ${hs.map(h => `${h.who} ${gb(h.mem)}`).join(", ")}`)}">${
    hs.map(h => seg(h.mem, `background:${slotVar(h.slot)}`, `${h.who} ${gb(h.mem)}`)).join("") +
    (other > 300 ? seg(other, "background:var(--s-other)", `Driver & other ${gb(other)}`) : "") +
    (nd.reserved || []).map(r => seg(r.mib, `box-shadow:inset 0 0 0 2px ${slotVar(r.slot)}`, `${r.who}, requested ${gb(r.mib)}`)).join("")
  }<div class="pseg free" style="flex:1 1 auto"></div></div>`;
}
$("#nbServers").addEventListener("click", e => {
  const st = e.target.closest("[data-start-node]"); if (st) return openStartDialog({node: st.dataset.startNode});
  const fb = e.target.closest("[data-files]"); if (fb) { const [n, u] = fb.dataset.files.split("|"); openFilesFor(n, u); }
});
function openFilesFor(node, user) { FS.node = node; FS.user = user; FS.path = ""; location.hash = "#/files"; }
$("#nbActive").addEventListener("click", async e => {
  const fb = e.target.closest("[data-files]"); if (fb) { const [n, u] = fb.dataset.files.split("|"); return openFilesFor(n, u); }
  const k = e.target.closest("[data-k]");
  if (k) {
    const [sid, kid, action] = k.dataset.k.split(":");
    if (action === "shutdown" && !await confirmDialog({title: "Shut down this kernel?", body: "<p>Its variables and GPU memory are released. The notebook file stays in your workspace.</p>", confirm: "Shut down kernel", danger: true})) return;
    k.disabled = true;
    try { toast((await api(`/api/sessions/${sid}/kernels/${kid}/${action}`, {})).message); } catch (err) { toast(err.message, true); }
    return refresh(true);
  }
  const x = e.target.closest("[data-extend-session]");
  if (x) { x.disabled = true; try { toast((await api(`/api/sessions/${x.dataset.extendSession}/extend`, {seconds: +x.dataset.secs})).message); } catch (err) { toast(err.message, true); } return refresh(true); }
  const st = e.target.closest("[data-stop-session]");
  if (st) stopSessionDialog(SS.sessions.find(s => s.id === +st.dataset.stopSession));
});
$("#nbPast").addEventListener("click", e => {
  const fb = e.target.closest("[data-files]"); if (fb) { const [n, u] = fb.dataset.files.split("|"); return openFilesFor(n, u); }
  const b = e.target.closest("[data-again]"); if (!b) return;
  openStartDialog(SS.sessions.find(x => x.id === +b.dataset.again));
});
function stopSessionDialog(s, after) {
  if (!s) return;
  if (s.status === "queued") {
    return api(`/api/sessions/${s.id}/stop`, {}).then(r => { toast(r.message); refresh(true); }, err => toast(err.message, true));
  }
  const other = !s.mine;
  openModal(`<h2 id="modalTitle">Stop ${other ? `${esc(s.username)}’s` : "this"} session on ${esc(s.node_label || "")}?</h2>
    <p style="margin:0">The session is paused: running code stops, unsaved changes are lost and its GPU memory is freed for others.
      ${other ? "Its owner" : "You"} can resume it within ${dur(SS.keep_secs || 30 * 86400)}, with the same notebooks, files and packages.</p>
    ${other ? `<label>Reason <span class="hint">Required. Shown to ${esc(s.username)} and saved in the activity log.</span>
      <textarea id="ssReason" autofocus placeholder="For example: idle for 2 days, holding 8 GB"></textarea></label>` : ""}
    <p id="ssErr" class="form-msg err" role="alert"></p>
    <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn danger" id="ssGo">Stop and pause</button></div>`, () => {
    $("#ssGo").onclick = async () => {
      const reason = other ? $("#ssReason").value.trim() : "";
      if (other && !reason) { $("#ssErr").textContent = "Add a reason before stopping."; return; }
      $("#ssGo").disabled = true;
      try { toast((await api(`/api/sessions/${s.id}/stop`, {reason})).message); closeModal(); after ? after() : refresh(true); }
      catch (err) { $("#ssErr").textContent = err.message; $("#ssGo").disabled = false; }
    };
  });
}
// ---------------- start dialog with a live preview on the chosen server's memory bar
const GPU_CHOICES = [1, 2, 4, 8, 12, 16, 24];
const DUR_CHOICES = [[1800, "30 min"], [7200, "2 h"], [28800, "8 h"], [86400, "1 day"], [259200, "3 days"]];
function previewBar(gpuMib, nodeId) {
  const nd = nodeOf(nodeId), g = nd.gpus?.[0];
  if (!g) return `<p class="small muted">No live reading from this server yet.</p>`;
  const total = g.mem_total || 1, hs = holdersNow(nd), res = nd.reserved || [];
  const sfree = srvOf(nodeId).free_mib ?? nodeFree(nd);
  const fits = gpuMib <= sfree;
  const seg = (w, style, cls = "") => `<div class="pseg ${cls}" style="flex:0 0 calc(${100 * w / total}% - 2px);${style}"></div>`;
  const other = Math.max(0, (g.mem_used || 0) - hs.reduce((a, h) => a + h.mem, 0));
  let bar = hs.map(h => seg(h.mem, `background:${slotVar(h.slot)}`)).join("") + (other > 300 ? seg(other, "background:var(--s-other)") : "")
    + res.map(r => seg(r.mib, `box-shadow:inset 0 0 0 2px ${slotVar(r.slot)}`)).join("");
  bar += (fits ? seg(gpuMib, "", "ghost") : "") + `<div class="pseg free" style="flex:1 1 auto"></div>`;
  return `<div class="pbar" aria-hidden="true">${bar}</div>${fits ? "" : `<div class="pbar over" aria-hidden="true"><div class="pseg ghost" style="flex:0 0 ${100 * gpuMib / total}%"></div></div>`}
    <p class="small ${fits ? "ok-text" : "warn-text"}" style="margin:4px 0 0">${fits ? `Fits on ${esc(nd.label)}: starts right away. ${gb(sfree - gpuMib)} stays free for others.`
      : `Doesn't fit on ${esc(nd.label)} yet: ${gb(sfree)} is free. Your session waits in the queue and starts when memory frees up.`}</p>`;
}
function openStartDialog(prefill) {
  const allowed = (SS?.servers || []).filter(x => x.allowed);
  if (!allowed.length) return toast("You can't start sessions on any server.", true);
  let node = allowed.find(x => x.id === prefill?.node)?.id || allowed[0].id;
  const gpuDef = prefill?.gpu_mib && GPU_CHOICES.includes(Math.round(prefill.gpu_mib / 1024)) ? Math.round(prefill.gpu_mib / 1024) : 8;
  const durDef = prefill?.duration && DUR_CHOICES.some(d => d[0] === prefill.duration) ? prefill.duration : 7200;
  const serverPick = allowed.length > 1
    ? `<fieldset class="fs"><legend>Server</legend><div class="choice-cards">${allowed.map(x => `<label><input type="radio" name="srv" value="${x.id}" ${x.id === node ? "checked" : ""}><span><b>${esc(x.label)}</b><small>${gb(x.free_mib)} GPU memory free</small></span></label>`).join("")}</div></fieldset>`
    : `<p style="margin:0">Runs on <b>${esc(allowed[0].label)}</b> <span class="muted">(${esc(allowed[0].host)})</span>.</p>`;
  openModal(`<h2 id="modalTitle">Start a Jupyter session</h2>${serverPick}
    <fieldset class="fs"><legend>Environment</legend><div class="chips" id="envChips"></div><p class="small muted" id="envDetail" style="margin:4px 0 0"></p></fieldset>
    <fieldset class="fs"><legend>GPU memory you expect to use</legend><div class="chips">${GPU_CHOICES.map(v => `<label><input type="radio" name="gpu" value="${v}" ${v === gpuDef ? "checked" : ""}><span>${v} GB</span></label>`).join("")}</div>
      <div id="pv" style="margin-top:10px"></div></fieldset>
    <fieldset class="fs"><legend>How long?</legend><div class="chips">${DUR_CHOICES.map(([v, t]) => `<label><input type="radio" name="dur" value="${v}" ${v === durDef ? "checked" : ""}><span>${t}</span></label>`).join("")}
      <label><input type="radio" name="dur" value="custom"><span>Other</span></label></div>
      <div class="inline-form hidden" id="durCustom" style="margin-top:8px"><label>Length <input type="number" id="durN" min="1" value="45" style="width:90px"></label>
        <label>&nbsp;<select id="durU"><option value="60">minutes</option><option value="3600">hours</option><option value="86400">days</option></select></label>
        <span class="small muted">From 1 minute to 3 days.</span></div></fieldset>
    <label>Name <span class="hint">Optional. How the session is listed for you, for example “whisper fine-tune”.</span><input id="sName" maxlength="60" value="${esc(prefill?.name || "")}" placeholder="For example: whisper fine-tune"></label>
    <label>What is it for? <span class="hint">Required. A short description of the work, shown to admins and in idle alerts.</span><input id="sPurpose" maxlength="300" required value="${esc(prefill?.purpose || "")}" placeholder="For example: fine-tuning whisper on support calls"></label>
    <p class="small muted" style="margin:0">Every session gets 32 GB of RAM and all CPU cores. Packages you install with <code>pip</code> and files in your workspace on that server are kept for next time.</p>
    <p id="sErr" class="form-msg err" role="alert"></p>
    <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="sGo">Start session</button></div>`, () => {
    const renderEnvs = () => {
      const envs = srvOf(node).envs || [], cur = $("#modalBody input[name=env]:checked")?.value || prefill?.env;
      const def = envs.find(e => e.ready && e.id === cur)?.id || envs.find(e => e.ready)?.id;
      $("#envChips").innerHTML = envs.map(e => `<label title="${esc(e.detail)}"><input type="radio" name="env" value="${e.id}" ${e.id === def ? "checked" : ""} ${e.ready ? "" : "disabled"}><span>${esc(e.label)}${e.ready ? "" : " (not yet)"}</span></label>`).join("");
    };
    const upd = () => {
      node = $("#modalBody input[name=srv]:checked")?.value || node;
      if ($("#envChips").dataset.node !== node) { renderEnvs(); $("#envChips").dataset.node = node; }
      const env = (srvOf(node).envs || []).find(e => e.id === $("#modalBody input[name=env]:checked")?.value);
      $("#envDetail").textContent = env ? env.detail : "No environment is ready on this server yet.";
      $("#pv").innerHTML = previewBar(+$("#modalBody input[name=gpu]:checked").value * 1024, node);
      $("#durCustom").classList.toggle("hidden", $("#modalBody input[name=dur]:checked").value !== "custom");
    };
    $("#modalBody").onchange = upd; upd();
    $("#modalBody input[name=gpu]:checked").setAttribute("autofocus", "");
    $("#sGo").onclick = async () => {
      const durSel = $("#modalBody input[name=dur]:checked").value;
      const seconds = durSel === "custom" ? +$("#durN").value * +$("#durU").value : +durSel;
      const maxS = SS?.max_secs || 259200;
      if (!(seconds >= 60 && seconds <= maxS)) { $("#sErr").textContent = `Choose a length from 1 minute to ${dur(maxS)}.`; return; }
      const env = $("#modalBody input[name=env]:checked")?.value;
      if (!env) { $("#sErr").textContent = "No environment is available on this server yet."; return; }
      $("#sGo").disabled = true;
      try {
        if ($("#sPurpose").value.trim().length < 5) throw new Error("Describe what this session is for (at least 5 characters), for example the project or task.");
        const r = await api("/api/sessions", {node, env, gpu_gb: +$("#modalBody input[name=gpu]:checked").value, seconds, purpose: $("#sPurpose").value, name: $("#sName").value});
        closeModal(); toast(r.message); refresh(true);
      } catch (err) { $("#sErr").textContent = err.message; $("#sGo").disabled = false; }
    };
  });
}
// ---------------- admin: servers
function renderServers() {
  if (!ST?.nodes) return;
  setHTML("#serversBlock", `<h2>Servers</h2><table class="table servers"><thead><tr class="head"><th>Server</th><th>Status</th><th>GPU</th><th>Connection</th></tr></thead><tbody>${
    ST.nodes.map(n => {
      const g = n.gpus?.[0];
      return `<tr><td><b>${esc(n.label)}</b><span class="sub">${esc(n.host)}${n.hostname ? `, ${esc(n.hostname)}` : ""}</span></td>
        <td>${nodeDown(n) ? status("critical", "Not reporting") : status("good", "Reporting")}<span class="sub">${n.age != null ? `Last data ${dur(n.age)} ago` : "No data yet"}</span>
          ${n.error && nodeDown(n) ? `<span class="sub err">${esc(n.error)}</span>` : ""}</td>
        <td>${g ? `${esc(g.name.replace("NVIDIA GeForce ", ""))}<span class="sub">${gb(g.mem_used)} of ${gb(g.mem_total)} used</span>` : "–"}</td>
        <td>${n.local ? "This server" : `SSH as <code>${esc(n.os_user || "")}</code>`}<span class="sub">${n.local ? "Sessions and models run here" : "Monitoring and stopping processes"}</span></td></tr>`;
    }).join("")}</tbody></table>`);
}
// ---------------- admin: Google Chat alerts
async function renderNotify() {
  const n = await api("/api/admin/notify").catch(() => null); if (!n) return;
  setHTML("#notifyBlock", `<h2 class="section-gap">Idle alerts</h2><div class="check-item">
    ${n.configured ? status("good", "Connected") : status("warning", "Not set up")}
    <div>${n.configured ? `Jupyter sessions and kernels with no activity for ${esc(n.idle_hours)} h are reported to the Google Chat space <code>${esc(n.space || "")}</code>, at most once a day each.
      ${n.last ? `<span class="sub">Last message: ${esc(n.last.action === "notify_test" ? "test" : n.last.action === "idle_alert_failed" ? "failed" : "alert")} ${timeEl(n.last.ts)}</span>` : `<span class="sub">No messages sent yet.</span>`}`
      : "Add a Google Chat webhook to <code>data/notify.json</code> to get idle alerts."}</div>
    ${n.configured ? `<button class="btn small" id="notifyTest">Send test message</button>` : ""}</div>
    <h2 class="section-gap">Mac Studio health alerts</h2>
    <p class="small muted" style="margin:0 0 8px">Each Mac Studio, and each LLM API model running on one, is checked every 30 seconds. If one fails two checks in a row, a card goes to the same Google Chat space, and another when it's back up. Models an admin stops aren't reported.</p>
    <table class="table"><thead><tr class="head"><th>Checked</th><th>State</th><th>Details</th></tr></thead><tbody>${(n.health || []).map(x => `<tr>
      <td>${esc(x.name)}</td><td>${x.down ? status("critical", "Down") : x.failing ? status("warning", "Failed last check") : status("good", "Up")}</td>
      <td>${x.down || x.failing ? `${esc(x.reason || "")}<span class="sub">Since ${timeEl(x.since)}</span>` : '<span class="muted">–</span>'}</td></tr>`).join("")
      || `<tr><td colspan="3" class="empty">No Mac Studios are set up.</td></tr>`}</tbody></table>
    ${n.health_last ? `<p class="small muted">Last card sent ${timeEl(n.health_last.ts)}: ${esc(n.health_last.detail)}</p>` : ""}
    ${n.reports ? `<h2 class="section-gap">Cost saved reports</h2>
    <p class="small muted" style="margin:0 0 8px">${n.reports.daily ? `Monday to Thursday at ${esc(n.reports.time)} ${esc(n.reports.tz)}, a card with the LLM API cost saved that day (Monday's covers the weekend).` : "Daily cards are turned off."}
      ${n.reports.weekly ? `On Friday at ${esc(n.reports.time)}, the weekly report instead: the week's totals, each day, and the top users.` : "The weekly report is turned off."} Both go to the same Google Chat space.</p>
    ${n.reports.last ? `<p class="small muted">Last: ${esc(n.reports.last.action.endsWith("failed") ? "couldn't post" : n.reports.last.action.startsWith("weekly") ? "weekly report" : "daily card")} ${timeEl(n.reports.last.ts)}${n.reports.last.action.endsWith("failed") ? `: ${esc(n.reports.last.detail)}` : ""}</p>` : ""}` : ""}`);
  const b = $("#notifyTest");
  if (b) b.onclick = async () => { b.disabled = true; try { toast((await api("/api/admin/notify/test", {})).message); } catch (err) { toast(err.message, true); } b.disabled = false; renderNotify(); };
}

// ================================================================ models (Ollama on every server)
let DL_NODE = null;
const olSrv = id => (OL?.servers || []).find(x => x.id === id) || {};
const mkey = m => `${m.node}|${m.name}`;
function myBookings() {
  return (OL?.models || []).flatMap(m => m.bookings.filter(b => b.mine).map(b => ({...b, model: m.name, node: m.node, node_label: m.node_label, m})));
}
function renderModels() {
  const d = OL; if (!d) return;
  setHTML("#olServers", `<thead><tr class="head"><th>Server</th><th>GPU memory free</th><th>Models</th><th>Address for your code</th><th></th></tr></thead><tbody>${
    d.servers.map(x => `<tr><td><b>${esc(x.label)}</b><span class="sub">${esc(x.host)}</span></td>
      <td>${x.error ? status("critical", "Ollama unreachable") : gb(x.free_mib)}${x.error ? `<span class="sub err">${esc(x.error)}</span>` : ""}</td>
      <td>${d.models.filter(m => m.node === x.id).length} downloaded, ${d.models.filter(m => m.node === x.id && m.state !== "available").length} loaded</td>
      <td><code>${esc(x.endpoint)}</code></td><td class="actions"><button class="btn small" data-copy="${esc(x.endpoint)}">Copy address</button></td></tr>`).join("")}</tbody>`);
  setHTML("#olErr", "");
  // downloads (running ones pinned here, finished ones shown for 15 min)
  setHTML("#dlList", d.pulls.map(p => {
    const pct = p.total ? Math.min(100, 100 * p.completed / p.total) : 0;
    const eta = p.speed && p.total ? (p.total - p.completed) / p.speed : null;
    const st = {downloading: ["info", "Downloading"], done: ["good", "Downloaded"], failed: ["critical", "Download failed"], cancelled: ["idle", "Cancelled"]}[p.status];
    const mine = p.by === ME.username || ME.role === "admin";
    const phase = ph => /^pulling manifest/.test(ph) ? "fetching model info" : /^pulling [0-9a-f]/.test(ph) ? "downloading files" : /verifying/.test(ph) ? "verifying" : /writing manifest|success/.test(ph) ? "finishing" : ph;
    return `<div class="dl"><div class="row-between"><div><b>${esc(p.model)}</b> <span class="muted">to ${esc(olSrv(p.node).label || p.node)}</span> &nbsp;${status(...st)}</div>
        ${p.status === "downloading" && mine ? `<button class="btn small" data-cancel="${esc(p.key)}">Cancel download</button>` : ""}</div>
      ${p.status === "downloading" ? `<div class="progress" role="progressbar" aria-label="Download progress" aria-valuenow="${pct.toFixed(0)}" aria-valuemin="0" aria-valuemax="100"><div style="width:${pct}%"></div></div>
        <div class="small muted">${pct.toFixed(0)}% – ${gbB(p.completed)} of ${gbB(p.total)}${p.speed ? `, ${(p.speed / 2 ** 20).toFixed(1)} MB/s` : ""}${eta != null && p.speed > 0 ? `, about ${dur(eta)} left` : ""} (${esc(phase(p.phase))})</div>`
        : `<div class="small muted">${p.status === "done" ? "Ready. You'll find it in the list below." : esc(p.phase)} Started by ${esc(p.by)} ${timeEl(p.started)}.</div>`}</div>`;
  }).join(""));
  // add-a-model: server choice and that server's disk warning
  DL_NODE = DL_NODE && olSrv(DL_NODE).id ? DL_NODE : d.servers[0]?.id;
  setHTML("#dlServer", d.servers.map(x => `<button type="button" data-n="${x.id}" aria-pressed="${x.id === DL_NODE}">${esc(x.label)}</button>`).join(""));
  const sv = olSrv(DL_NODE), low = sv.disk_free != null && sv.disk_free < d.disk_reserve;
  setHTML("#dlDiskWarn", low ? `<div class="callout critical"><b>Downloads to ${esc(sv.label)} are paused.</b> The disk that stores its models (<code>${esc(sv.models_path)}</code>)
    has ${gbB(sv.disk_free)} free, and ${gbB(d.disk_reserve)} must stay free to keep the server healthy.</div>` : "");
  // your bookings
  const mine = myBookings();
  setHTML("#myBookings", mine.length ? `<h2 class="section-gap">Your models</h2><div class="bookings">` + mine.map(b => {
    const ending = b.end - now() < 15 * 60, ep = olSrv(b.node).endpoint || "";
    const curl = `curl ${ep}/api/chat -d '{"model": "${b.model}", "messages": [{"role": "user", "content": "Hello"}], "stream": false}'`;
    return `<div class="booking ${ending ? "ending" : ""}">
      <div class="row-between"><div><b>${esc(b.model)}</b> <span class="muted">on ${esc(b.node_label)}</span> &nbsp;${b.status === "loading" ? status("warning", "Loading…") : status("good", "Loaded")}
        <span class="muted">&nbsp;<span data-until="${b.end}" data-from="${b.start}">${dur(b.end - now())} left</span></span></div>
        <div class="row"><button class="btn small" data-copy="${esc(ep)}">Copy address</button>
          <button class="btn small" data-copy="${esc(curl)}">Copy curl example</button>
          <button class="btn small" data-extend="${b.id}">Add 1 hour</button>
          <button class="btn small" data-release="${b.id}" data-model="${esc(b.model)}">Unload</button></div></div>
      <div class="countdown" data-until="${b.end}" data-from="${b.start}"><div style="width:${Math.max(0, Math.min(100, 100 * (b.end - now()) / (b.end - b.start)))}%"></div></div>
      ${ending ? `<div class="small">${status("warning", "Ending soon")} Add time if you still need it.</div>` : ""}</div>`;
  }).join("") + "</div>" : "");
  // one list across both servers, grouped by what you can do now
  const fitsOn = m => m.free_mib == null || m.est_vram_mib <= m.free_mib;
  // find box and server filter
  MDL_NODE = d.servers.some(x => x.id === MDL_NODE) ? MDL_NODE : "";
  setHTML("#mdlNode", [["", "All servers"], ...d.servers.map(x => [x.id, x.label])].map(([id, l]) => `<button type="button" data-n="${id}" aria-pressed="${id === MDL_NODE}">${esc(l)}</button>`).join(""));
  const q = $("#mdlFind").value.trim().toLowerCase();
  const shown = d.models.filter(m => (!MDL_NODE || m.node === MDL_NODE) && (!q || m.name.toLowerCase().includes(q)));
  const loaded = shown.filter(m => m.state !== "available");
  const avail = shown.filter(m => m.state === "available");
  const fits = avail.filter(fitsOn).sort((a, b) => a.est_vram_mib - b.est_vram_mib || a.name.localeCompare(b.name));
  const tooBig = avail.filter(m => !fitsOn(m)).sort((a, b) => a.est_vram_mib - b.est_vram_mib);
  const group = (title, note, list) => list.length ? `<div class="group-h"><h2>${title}</h2><span class="muted small">${note}</span></div>
    <table class="table models"><colgroup><col><col style="width:100px"><col style="width:120px"><col style="width:210px"><col style="width:190px"><col style="width:170px"></colgroup>
    <thead><tr class="head"><th>Model</th><th>Server</th><th class="num">Download size</th><th>GPU memory needed</th><th>Status</th><th></th></tr></thead><tbody>${list.map(modelRow).join("")}</tbody></table>` : "";
  setHTML("#modelGroups", !shown.length && d.models.length ? `<p class="muted">No model matches “${esc(q)}”${MDL_NODE ? ` on ${esc(olSrv(MDL_NODE).label)}` : ""}. Try another name, or use “Add a model” to download it.</p>` : d.models.length ? group("Loaded now", "Book a loaded model to use it. It stays loaded while anyone has a booking.", loaded) +
    group("Fits now", "Can be loaded on that server right away.", fits) +
    group("Needs more GPU memory", "Wait for memory to free up on that server, or use the copy on the other server.", tooBig)
    : `<p class="muted section-gap">No models on either server yet. Use “Add a model” to download one.</p>`);
  setHTML("#olRecent", `<thead><tr class="head"><th>Model</th><th>Server</th><th>Who</th><th>From</th><th>Until</th><th>Result</th></tr></thead><tbody>` +
    (d.recent.length ? d.recent.map(b => `<tr><td>${esc(b.model)}</td><td>${esc(olSrv(b.node || "gpu1").label || b.node)}</td><td>${esc(b.username)}</td>
      <td>${timeEl(b.start)}</td><td>${esc(exact(b.end))}</td>
      <td>${status({active: "good", loading: "warning", failed: "critical", released: "idle", expired: "idle", unloaded_by_admin: "serious"}[b.status] || "idle",
        {active: "Active", loading: "Loading", failed: "Failed", released: "Unloaded", expired: "Time ran out", unloaded_by_admin: "Unloaded by an admin"}[b.status] || b.status)}
        ${b.note || b.purpose ? `<span class="sub">${esc(b.note || b.purpose)}</span>` : ""}</td></tr>`).join("")
      : `<tr><td colspan="6" class="empty">No bookings yet.</td></tr>`) + "</tbody>");
}
let MDL_NODE = "";
$("#mdlNode").addEventListener("click", e => { const b = e.target.closest("[data-n]"); if (!b) return; MDL_NODE = b.dataset.n; renderModels(); });
$("#mdlFind").addEventListener("input", () => renderModels());
function modelRow(m) {
  const free = m.free_mib;
  const ok = m.state !== "available" || free == null || m.est_vram_mib <= free;
  const pct = free ? Math.min(100, 100 * m.est_vram_mib / free) : 0;
  const my = m.bookings.find(b => b.mine), others = m.bookings.filter(b => !b.mine);
  let st;
  if (m.state === "loading") st = status("warning", "Loading…");
  else if (m.state === "available") st = status("idle", "Not loaded");
  else if (m.unbooked) st = status("serious", "Loaded without a booking");
  else st = status("good", `Loaded, ${gb(m.vram_mib)}${m.gpu_pct != null && m.gpu_pct < 100 ? ` (${m.gpu_pct}% on GPU)` : ""}`);
  const booked = others.length ? `<span class="sub">In use by ${others.map(b => esc(b.username)).join(", ")}</span>` : "";
  let act = "";
  if (my) act = `<span class="muted small">Booked by you</span>`;
  else if (m.state === "available") act = ok ? `<button class="btn small" data-load="${esc(mkey(m))}">Load…</button>` : "";
  else act = `<button class="btn small primary" data-load="${esc(mkey(m))}">Use…</button>`;
  if (ME.role === "admin" && m.state === "loaded") act += ` <button class="btn small quiet" data-force="${esc(mkey(m))}">Force unload…</button>`;
  const fit = m.state !== "available" ? `${gb(m.vram_mib ?? m.est_vram_mib)}`
    : ok ? `<div class="fit"><span>${gb(m.est_vram_mib)} <span class="muted small">of ${gb(free)} free</span></span><div class="meter" aria-hidden="true"><div style="width:${pct}%"></div></div></div>`
    : `${gb(m.est_vram_mib)}<span class="sub">${gb(m.est_vram_mib - free)} more than is free</span>`;
  return `<tr><td><b>${esc(m.name)}</b><span class="sub">${esc([m.params && `${m.params} parameters`, m.quant, m.family].filter(Boolean).join(", "))}</span></td>
    <td>${esc(m.node_label)}</td><td class="num">${gb(m.size_mib)}</td><td>${fit}</td><td>${st}${booked}</td><td class="actions">${act}</td></tr>`;
}
function openLoadDialog(key) {
  const m = OL.models.find(x => mkey(x) === key); if (!m) return;
  const loaded = m.state !== "available";
  const hours = [0.5, 1, 2, 4, 6, 8].filter(h => h <= OL.max_hours);
  openModal(`<h2 id="modalTitle">${loaded ? "Use" : "Load"} ${esc(m.name)} on ${esc(m.node_label)}</h2>
    <p class="muted" style="margin:0">${loaded ? "It's already loaded there. Your booking keeps it loaded until your time ends."
      : `Needs about ${gb(m.est_vram_mib)} of GPU memory. ${gb(m.free_mib)} is free on ${esc(m.node_label)} now.`}</p>
    <fieldset style="border:0;padding:0;margin:0"><legend style="font-weight:600;margin-bottom:6px">How long do you need it?</legend>
      <div class="chips">${hours.map(h => `<label><input type="radio" name="hrs" value="${h}" ${h === 2 ? "checked" : ""}><span>${h < 1 ? "30 min" : `${h} h`}</span></label>`).join("")}</div></fieldset>
    <label>What is it for? <span class="hint">Optional. Shown to other users.</span><input id="ldPurpose" maxlength="300" placeholder="For example: evaluating support answers"></label>
    <p class="small muted" style="margin:0">Your code reaches it at <code>${esc(olSrv(m.node).endpoint || "")}</code>.</p>
    <p id="ldErr" class="form-msg err" role="alert"></p>
    <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="ldGo">${loaded ? "Book model" : "Load model"}</button></div>`,
  () => {
    $("#modalBody input[name=hrs]:checked").setAttribute("autofocus", "");
    $("#ldGo").onclick = async () => {
      $("#ldGo").disabled = true;
      try {
        const r = await api("/api/ollama/load", {node: m.node, model: m.name, hours: +$("#modalBody input[name=hrs]:checked").value, purpose: $("#ldPurpose").value});
        closeModal(); toast(r.message); refresh(true);
      } catch (err) { $("#ldErr").textContent = err.message; $("#ldGo").disabled = false; }
    };
  });
}
$("#modelGroups").onclick = async e => {
  const l = e.target.closest("[data-load]"); if (l) return openLoadDialog(l.dataset.load);
  const f = e.target.closest("[data-force]");
  if (f) {
    const [node, model] = f.dataset.force.split("|");
    if (await confirmDialog({title: `Force-unload ${model} from ${olSrv(node).label}?`, body: "<p>This ends every booking for this model on that server and frees its GPU memory now.</p>", confirm: "Force unload", danger: true})) {
      try { toast((await api("/api/ollama/unload", {node, model})).message); } catch (err) { toast(err.message, true); }
      refresh(true);
    }
  }
};
$("#olServers").onclick = e => { const c = e.target.closest("[data-copy]"); if (c) copyText(c.dataset.copy).then(() => toast("Address copied"), () => {}); };
$("#myBookings").onclick = async e => {
  const c = e.target.closest("[data-copy]");
  if (c) { copyText(c.dataset.copy).then(() => toast(c.textContent.includes("curl") ? "Curl example copied" : "Address copied"), () => {}); return; }
  const x = e.target.closest("[data-extend]");
  if (x) { x.disabled = true; try { toast((await api("/api/ollama/extend", {id: +x.dataset.extend, hours: 1})).message); } catch (err) { toast(err.message, true); } return refresh(true); }
  const r = e.target.closest("[data-release]");
  if (r && await confirmDialog({title: `Unload ${r.dataset.model}?`, body: "<p>Your booking ends now. If nobody else has booked it, the model is removed from GPU memory.</p>", confirm: "Unload", danger: false})) {
    try { toast((await api("/api/ollama/release", {id: +r.dataset.release})).message); } catch (err) { toast(err.message, true); }
    refresh(true);
  }
};
function checkReminders() {
  if (!OL) return;
  for (const b of myBookings()) {
    const left = b.end - now();
    if (left > 0 && left < 15 * 60 && !REMINDED.has(b.id)) { REMINDED.add(b.id); toast(`${b.model} on ${b.node_label} unloads in ${dur(left)}. Use “Add 1 hour” in Models to keep it.`); }
  }
}

// ---------------- add a model
$("#addModelBtn").onclick = () => {
  const p = $("#addPanel"), open = p.classList.toggle("hidden") === false;
  $("#addModelBtn").setAttribute("aria-expanded", String(open));
  $("#addModelBtn").textContent = open ? "Close" : "Add a model";
  if (open) $("#dlName").focus();
};
$("#dlServer").onclick = e => { const b = e.target.closest("button[data-n]"); if (b) { DL_NODE = b.dataset.n; setHTML("#dlResult", ""); CHECKED = null; renderModels(); } };
let CHECKED = null;
$("#dlForm").onsubmit = async e => {
  e.preventDefault();
  const name = $("#dlName").value.trim(); if (!name) return;
  setHTML("#dlResult", `<span class="muted">Checking the Ollama library…</span>`); $("#dlCheck").disabled = true;
  try {
    const r = CHECKED = await api("/api/ollama/check", {model: name, node: DL_NODE});
    const head = r.found === true ? status("good", "Found in the Ollama library") : r.found === false ? status("critical", "Not in the Ollama library") : status("warning", "Can't check this one in advance");
    setHTML("#dlResult", `<div class="row-between" style="align-items:flex-start"><div>${head} &nbsp;<b class="mono">${esc(r.model)}</b>
        ${r.size ? `<div class="small muted">${gbB(r.size)} download. Needs about ${gbB(r.size * 1.15)} of GPU memory to run.</div>` : ""}
        ${r.note && r.found !== false ? `<div class="small muted">${esc(r.note)}</div>` : ""}
        ${!r.can_download ? `<div class="small ${r.already_local ? "muted" : "err"}">${esc(r.reason)}</div>` : ""}</div>
      ${r.can_download ? `<button class="btn primary" id="dlGo">Download to ${esc(olSrv(DL_NODE).label)}</button>` : ""}</div>`);
    if (r.can_download) $("#dlGo").onclick = async () => {
      $("#dlGo").disabled = true;
      try { toast((await api("/api/ollama/pull", {model: CHECKED.model, node: DL_NODE})).message); setHTML("#dlResult", ""); $("#dlName").value = ""; refresh(true); }
      catch (err) { toast(err.message, true); $("#dlGo").disabled = false; }
    };
  } catch (err) { setHTML("#dlResult", `<span class="err">${esc(err.message)}</span>`); }
  $("#dlCheck").disabled = false;
};
$("#dlName").addEventListener("input", () => { setHTML("#dlResult", ""); CHECKED = null; });
$("#dlList").onclick = async e => {
  const b = e.target.closest("[data-cancel]"); if (!b) return;
  if (!await confirmDialog({title: "Cancel this download?", body: "<p>Downloaded parts are kept, so starting again later resumes where it stopped.</p>", confirm: "Cancel download", danger: true})) return;
  try { toast((await api("/api/ollama/pull/cancel", {key: b.dataset.cancel})).message); } catch (err) { toast(err.message, true); }
  refresh(true);
};

// ================================================================ files (workspace on each server)
const FS = {node: null, user: null, path: "", hidden: false, data: null};
const FOLDER_SVG = `<svg width="16" height="14" viewBox="0 0 16 14" aria-hidden="true"><path d="M1 2.5A1.5 1.5 0 0 1 2.5 1H6l1.5 2h6A1.5 1.5 0 0 1 15 4.5v7a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 1 11.5z" fill="currentColor" opacity=".55"/></svg>`;
const FILE_SVG = `<svg width="14" height="16" viewBox="0 0 14 16" aria-hidden="true"><path d="M2 1h6.5L12 4.5V14a1 1 0 0 1-1 1H2a1 1 0 0 1-1-1V2a1 1 0 0 1 1-1z" fill="none" stroke="currentColor" opacity=".6"/><path d="M8.5 1v3.5H12" fill="none" stroke="currentColor" opacity=".6"/></svg>`;
const fsJoin = (a, b) => [a, b].filter(Boolean).join("/");
const fsQS = extra => new URLSearchParams({node: FS.node, user: FS.user, ...extra}).toString();
async function loadFiles() {
  if (!FS.node) {   // default: the first server this person can start sessions on
    const s = await api("/api/sessions").catch(() => null);
    FS.node = s?.servers?.find(x => x.allowed)?.id || "gpu1";
  }
  FS.user = FS.user || ME.username;
  try { FS.data = await api(`/api/files?${fsQS({path: FS.path, hidden: FS.hidden ? "1" : "0"})}`); FS.error = null; }
  catch (e) { FS.error = e.message; if (FS.path) { FS.path = ""; return loadFiles(); } }
  renderFiles();
}
function renderFiles() {
  const d = FS.data; if (!d) { if (FS.error) setHTML("#fsTbl", `<tbody><tr><td class="empty err">${esc(FS.error)}</td></tr></tbody>`); return; }
  setHTML("#fsNode", d.servers.map(x => `<button data-n="${x.id}" aria-pressed="${x.id === FS.node}">${esc(x.label)}</button>`).join(""));
  $("#fsNode").classList.toggle("hidden", d.servers.length < 2);      // nothing to choose with one server
  const admin = ME.role === "admin";
  $("#fsUserWrap").classList.toggle("hidden", !admin);
  if (admin && d.users) {
    const opts = d.users.map(u => `<option ${u === FS.user ? "selected" : ""}>${esc(u)}</option>`).join("");
    if ($("#fsUser")._opts !== opts) { $("#fsUser").innerHTML = opts; $("#fsUser")._opts = opts; }
  }
  const srv = d.servers.find(x => x.id === FS.node) || {};
  const whose = FS.user === ME.username ? "Your workspace" : `${esc(FS.user)}’s workspace`;
  setHTML("#fsSummary", d.exists === false
    ? `${whose} on ${esc(srv.label)} doesn't exist yet. It's created by the first session on that server, or by uploading a file here.`
    : `${whose} on ${esc(srv.label)} (${esc(srv.host)}) holds ${bytes(d.usage?.bytes)}${d.usage?.exact === false ? " or more" : ""}. It's the <code>/work</code> folder in JupyterLab, and it's kept when sessions end.` +
      (d.running_sessions?.length ? ` A session is running there now, so files can change while you look.` : ""));
  const parts = (d.path || "").split("/").filter(Boolean);
  setHTML("#fsCrumbs", `<button class="link" data-path="">/work</button>` + parts.map((p, i) => ` <span class="muted">/</span> <button class="link" data-path="${esc(parts.slice(0, i + 1).join("/"))}">${esc(p)}</button>`).join(""));
  $("#fsHidden").checked = FS.hidden;
  const rows = d.entries.map(e => {
    const rel = fsJoin(d.path, e.name);
    return `<tr><td>${e.dir ? `<button class="link fs-name" data-open="${esc(rel)}">${FOLDER_SVG}<span>${esc(e.name)}</span></button>`
        : `<span class="fs-name">${FILE_SVG}<span>${esc(e.name)}</span></span>`}${e.link ? ` <span class="muted small">(link)</span>` : ""}</td>
      <td class="num">${bytes(e.size)}${e.exact === false ? "+" : ""}</td><td>${timeEl(e.mtime)}</td>
      <td class="actions"><button class="btn small quiet" data-dl="${esc(rel)}" data-dir="${e.dir ? 1 : 0}">Download</button>
        <button class="btn small quiet" data-rename="${esc(rel)}">Rename…</button>
        <button class="btn small quiet" data-del="${esc(rel)}" data-isdir="${e.dir ? 1 : 0}">Delete…</button></td></tr>`;
  }).join("");
  setHTML("#fsTbl", `<thead><tr class="head"><th>Name</th><th class="num">Size</th><th>Modified</th><th></th></tr></thead><tbody>${
    (d.path ? `<tr><td colspan="4"><button class="link fs-name" data-open="${esc(parts.slice(0, -1).join("/"))}">${FOLDER_SVG}<span>.. (up one folder)</span></button></td></tr>` : "") +
    (rows || `<tr><td colspan="4" class="empty">This folder is empty. Drop files here or use “Upload files”.</td></tr>`)}</tbody>`);
}
$("#fsNode").onclick = e => { const b = e.target.closest("button[data-n]"); if (b) { FS.node = b.dataset.n; FS.path = ""; loadFiles(); } };
$("#fsUser").onchange = () => { FS.user = $("#fsUser").value; FS.path = ""; loadFiles(); };
$("#fsHidden").onchange = () => { FS.hidden = $("#fsHidden").checked; loadFiles(); };
$("#fsCrumbs").onclick = e => { const b = e.target.closest("[data-path]"); if (b) { FS.path = b.dataset.path; loadFiles(); } };
function fsDownload(rel, dir) {
  const a = document.createElement("a"); a.href = `api/files/download?${fsQS({path: rel, dir: dir ? "1" : "0"})}`; a.download = "";
  document.body.appendChild(a); a.click(); a.remove();
}
$("#fsZip").onclick = () => fsDownload(FS.data?.path || "", true);
$("#fsTbl").onclick = async e => {
  const o = e.target.closest("[data-open]"); if (o) { FS.path = o.dataset.open; return loadFiles(); }
  const dl = e.target.closest("[data-dl]"); if (dl) return fsDownload(dl.dataset.dl, dl.dataset.dir === "1");
  const rn = e.target.closest("[data-rename]");
  if (rn) {
    const old = rn.dataset.rename.split("/").pop();
    openModal(`<h2 id="modalTitle">Rename ${esc(old)}</h2><label>New name <input id="rnName" value="${esc(old)}" autofocus></label>
      <p id="rnErr" class="form-msg err" role="alert"></p><div class="foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="rnGo">Rename</button></div>`, () => {
      $("#rnName").select();
      $("#rnGo").onclick = async () => {
        try { toast((await api("/api/files/rename", {node: FS.node, user: FS.user, path: rn.dataset.rename, name: $("#rnName").value.trim()})).message); closeModal(); loadFiles(); }
        catch (err) { $("#rnErr").textContent = err.message; }
      };
    });
    return;
  }
  const del = e.target.closest("[data-del]");
  if (del) {
    const name = del.dataset.del.split("/").pop(), isDir = del.dataset.isdir === "1";
    if (!await confirmDialog({title: `Delete ${name}?`, body: `<p>${isDir ? "The folder and everything in it are" : "The file is"} removed from ${FS.user === ME.username ? "your" : `${esc(FS.user)}’s`} workspace on ${esc(nodeOf(FS.node).label || FS.node)}. This can't be undone.</p>`, confirm: "Delete", danger: true})) return;
    try { toast((await api("/api/files/delete", {node: FS.node, user: FS.user, path: del.dataset.del})).message); } catch (err) { toast(err.message, true); }
    loadFiles();
  }
};
$("#fsMkdir").onclick = () => {
  openModal(`<h2 id="modalTitle">New folder</h2><label>Folder name <input id="mkName" autofocus placeholder="For example: results"></label>
    <p id="mkErr" class="form-msg err" role="alert"></p><div class="foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="mkGo">Create folder</button></div>`, () => {
    $("#mkGo").onclick = async () => {
      const n = $("#mkName").value.trim();
      if (!n || n.includes("/")) { $("#mkErr").textContent = "Use a name without slashes."; return; }
      try { toast((await api("/api/files/mkdir", {node: FS.node, user: FS.user, path: fsJoin(FS.data?.path, n)})).message); closeModal(); loadFiles(); }
      catch (err) { $("#mkErr").textContent = err.message; }
    };
  });
};
$("#fsUpload").onclick = () => $("#fsPick").click();
$("#fsPick").onchange = () => { fsUpload([...$("#fsPick").files]); $("#fsPick").value = ""; };
const drop = $("#fsDrop");
drop.addEventListener("dragover", e => { e.preventDefault(); drop.classList.add("over"); });
drop.addEventListener("dragleave", () => drop.classList.remove("over"));
drop.addEventListener("drop", e => { e.preventDefault(); drop.classList.remove("over"); fsUpload([...e.dataTransfer.files]); });
function fsUpload(files) {
  const max = FS.data?.upload_max || 2 ** 30;
  for (const f of files) {
    const row = document.createElement("div"); row.className = "dl";
    const label = `${esc(f.name)} <span class="muted">${bytes(f.size)} to ${esc(nodeOf(FS.node).label || FS.node)}</span>`;
    if (f.size > max) { row.innerHTML = `<div>${label} &nbsp;${status("critical", "Too large")}<div class="small err">Files over ${gbB(max)} can't be uploaded here. Upload them from inside a JupyterLab session.</div></div>`; $("#fsUploads").appendChild(row); continue; }
    row.innerHTML = `<div class="row-between"><div>${label}</div><span class="small muted" data-pct>0%</span></div><div class="progress"><div style="width:0%"></div></div>`;
    $("#fsUploads").appendChild(row);
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", `api/files/upload?${fsQS({path: FS.data?.path || "", name: f.name})}`);
    xhr.upload.onprogress = ev => { if (ev.lengthComputable) { const p = 100 * ev.loaded / ev.total; row.querySelector(".progress div").style.width = `${p}%`; row.querySelector("[data-pct]").textContent = `${p.toFixed(0)}%`; } };
    xhr.onload = () => {
      let msg = ""; try { msg = JSON.parse(xhr.responseText).error || JSON.parse(xhr.responseText).message; } catch (e) { msg = xhr.statusText; }
      if (xhr.status === 200) { row.querySelector("[data-pct]").innerHTML = status("good", "Uploaded"); setTimeout(() => row.remove(), 4000); loadFiles(); }
      else row.querySelector("[data-pct]").innerHTML = `${status("critical", "Failed")} <span class="err">${esc(msg)}</span>`;
    };
    xhr.onerror = () => { row.querySelector("[data-pct]").innerHTML = status("critical", "Upload failed"); };
    xhr.send(f);
  }
}

// ---------------- admin: workspaces on every server
async function renderWorkspaces(force) {
  if ($("#wsBlock")._loaded && !force) return;
  $("#wsBlock")._loaded = true;
  setHTML("#wsBlock", `<h2 class="section-gap">Workspaces</h2><p class="muted small">Measuring disk use…</p>`);
  const d = await api("/api/admin/workspaces").catch(e => ({error: e.message}));
  if (d.error) return setHTML("#wsBlock", `<h2 class="section-gap">Workspaces</h2><p class="err">${esc(d.error)}</p>`);
  setHTML("#wsBlock", `<div class="row-between section-gap"><h2>Workspaces</h2><button class="btn small quiet" id="wsRefresh">Measure again</button></div>
    <table class="table"><thead><tr class="head"><th>Owner</th><th>Server</th><th class="num">Size</th><th>Last change</th><th></th></tr></thead><tbody>${
    d.servers.flatMap(s => s.workspaces.map(w => `<tr><td><b>${esc(w.user)}</b></td><td>${esc(s.label)}</td><td class="num">${bytes(w.bytes)}${w.exact ? "" : "+"}</td><td>${timeEl(w.mtime)}</td>
      <td class="actions"><button class="btn small quiet" data-wsopen="${esc(s.id)}|${esc(w.user)}">Open files</button>
        <button class="btn small quiet" data-wsdel="${esc(s.id)}|${esc(w.user)}">Delete workspace…</button></td></tr>`)).join("") ||
      `<tr><td colspan="5" class="empty">No workspaces yet. They're created by the first session on each server.</td></tr>`}</tbody></table>
    <p class="small muted">${d.servers.map(s => `${esc(s.label)}: ${s.disk_free != null ? `${gbB(s.disk_free)} free on its workspace disk` : esc(s.error || "")}`).join(". ")}.</p>`);
}
$("#wsBlock").addEventListener("click", async e => {
  if (e.target.closest("#wsRefresh")) return renderWorkspaces(true);
  const o = e.target.closest("[data-wsopen]"); if (o) { const [n, u] = o.dataset.wsopen.split("|"); return openFilesFor(n, u); }
  const d = e.target.closest("[data-wsdel]");
  if (d) {
    const [n, u] = d.dataset.wsdel.split("|");
    if (!await confirmDialog({title: `Delete ${u}’s workspace on ${nodeOf(n).label || n}?`, body: "<p>All their notebooks, files and installed packages on that server are removed. This can't be undone. Their files on other servers are not affected.</p>", confirm: "Delete workspace", danger: true})) return;
    try { toast((await api("/api/admin/workspaces/delete", {node: n, user: u})).message); } catch (err) { toast(err.message, true); }
    renderWorkspaces(true);
  }
});

// ================================================================ admin
const hrs = t => t.replace(/(\d+(?:\.\d+)?)h\b/g, (_, h) => dur(parseFloat(h) * 3600));   // "0.5h" -> "30 min"
const AUDIT_TEXT = {
  login: () => "Signed in", llm_renamed: d => `Renamed the model ${d}`, session_notice_sent: d => `Posted a new-session card to Google Chat (${d})`,
  session_notice_failed: d => `Couldn't post a new-session card: ${d}`, session_renamed: d => `Renamed ${d.replace(/^session \d+: /, "a session to ")}`, security_question_set: () => "Set their security question",
  password_reset_answer_failed: d => `Wrong security answer in a password reset (${d})`, password_changed: d => `Changed their password (${d})`, password_reset_requested: () => "Asked for a password reset link",
  password_reset_link: d => `Created a password reset link ${d}`, password_reset_dismissed: () => "Dismissed a password reset request", signup: d => `Requested an account${d ? ` (${d})` : ""}`,
  update_user: d => `Changed account ${d.replace(/: status=(\w+) role=(\w+)/, (m, st, r) => ` – now ${st}, ${ACCESS[r] || r}`)}`, reject_user: d => `Rejected sign-up from ${d}`,
  ollama_book: d => `Booked ${hrs(d)}`, ollama_loaded: d => `Loaded ${d}`, ollama_load_failed: d => `Couldn't load ${d}`,
  ollama_released: d => `Unloaded ${d.replace(/ \(booking \d+\)/, "")}`, ollama_expired: d => `Booking ran out: ${d.replace(/ \(booking \d+\)/, "")}`,
  ollama_extend: d => `Extended ${hrs(d.replace(" +", " by "))}`, ollama_force_unload: d => `Force-unloaded ${d}`, ollama_reloaded: d => `Reloaded ${d} after Ollama dropped it`,
  ollama_unloaded_by_admin: d => `Unloaded by an admin: ${d}`,
  stop_requested: d => { const m = d.match(/^(.*?) cmd=.* reason='(.*)'$/); return m ? `Asked to stop ${m[1]} – “${m[2]}”` : `Asked to stop ${d}`; },
  stop_done: d => `Stopped ${d.replace(/:.*$/, "")}`, stop_failed: d => `Couldn't stop ${d}`,
  session_requested: d => `Requested a Jupyter ${d.replace(/^session \d+: /, "session: ")}`, session_starting: d => `Started ${d}`,
  session_running: d => `${d.replace(/^s/, "S")} is running`, session_stopped: d => `Stopped ${d.replace(/: (\w+)$/, (m, r) => ` (${(REASON[r] || r).toLowerCase()})`)}`,
  session_cancelled: d => `Cancelled ${d}`, session_extended: d => `Extended ${d.replace(/: Added /, " by ").replace(/\.$/, "")}`,
  kernel_interrupt: d => `Interrupted a kernel in ${d.replace(/, kernel .*/, "")}`, kernel_restart: d => `Restarted a kernel in ${d.replace(/, kernel .*/, "")}`,
  kernel_shutdown: d => `Shut down a kernel in ${d.replace(/, kernel .*/, "")}`,
  idle_alert_sent: d => `Sent an idle alert to Google Chat: ${d}`, weekly_report_sent: d => `Posted the weekly LLM API report to Google Chat (${d.replace(/ \[\d+\]$/, "")})`,
  weekly_report_failed: d => `Couldn't post the weekly LLM API report: ${d}`, daily_report_sent: d => `Posted the daily LLM API cost saved card to Google Chat (${d.replace(/ \[\d+\]$/, "")})`,
  daily_report_failed: d => `Couldn't post the daily LLM API cost saved card: ${d}`, usage_report_sent: d => `Posted an LLM API usage report to Google Chat (${d})`,
 key_expiry_sent: d => `Posted an API key expiry card to Google Chat (${d})`,
  key_expiry_failed: d => `Couldn't post an API key expiry card: ${d}`, idle_alert_failed: d => `Couldn't send an idle alert: ${d}`, notify_test: d => `Google Chat test message ${d}`,
  health_alert_sent: d => `Posted a health alert to Google Chat: ${d}`, health_recovered: d => `Posted a health card to Google Chat: ${d}`,
  health_alert_failed: d => `Couldn't post a health alert: ${d}`,
  llm_start: d => `Started the LLM API model ${d}`, llm_stop: d => `Stopped the LLM API model ${d}`,
  llm_key_create: d => `Created API key ${d}`, llm_key_revoke: d => `Revoked API key ${d}`, llm_key_extend: d => `Changed expiry of API key ${d}`, llm_key_never: d => `Removed expiry of API key ${d}`,
  llm_key_input: d => `Changed input limit of API key ${d}`, llm_key_concurrency: d => `Changed requests at once of API key ${d}`,
  ollama_pull: d => `Started downloading ${d.replace(/ \((.*)\)$/, ", $1")}`, ollama_pull_done: d => `Downloaded ${d}`, ollama_pull_failed: d => `Download failed: ${d}`, ollama_pull_cancelled: d => `Cancelled download of ${d}`,
};
const AUDIT_TYPE = a => a.startsWith("llm") ? "llm" : a.startsWith("ollama_pull") ? "downloads" : a.startsWith("ollama") ? "models" : a.startsWith("stop") ? "processes"
  : /^(session|kernel|idle_alert|notify)/.test(a) ? "notebooks" : "accounts";
let auditPage = 0;
const AUDIT_PER_PAGE = 10;
const ACCESS = {user: "GPU user", llm_user: "LLM API only", admin: "Admin"};
const ACCESS_TEXT = {user: "Jupyter notebooks, files, Ollama models and the LLM API.",
  llm_user: "Only the LLM API: their own API keys and token usage. Everything else is hidden and refused.",
  admin: "Everything, plus approving accounts, stopping anyone's GPU processes and starting or stopping models."};
const accessOptions = cur => Object.entries(ACCESS).map(([k, l]) => `<option value="${k}" ${k === cur ? "selected" : ""}>${l}</option>`).join("");
let ADMIN_META = null;
const PERM_ORDER = ["monitor", "notebooks", "files", "models", "llm"];   // same order as the tabs
const PERM_HELP = {
  monitor: "See GPU use, history and who is running what",
  notebooks: "Start Jupyter sessions on",
  files: "Browse, upload and download files in their workspaces",
  models: "Load, book and download Ollama models",
  llm: "Create API keys, call the hosted model and see their token usage. Turning this off stops their keys working.",
};
const accessLabel = u => u.role === "admin" ? "Admin" : u.custom ? "Custom" : ACCESS[u.role] || u.role;
function permSummary(u) {
  const P = ADMIN_META?.perms || {};
  const parts = PERM_ORDER.filter(k => u.can.includes(k)).map(k => k === "notebooks" ? `${P[k]} (${u.servers.map(id => ADMIN_META.nodes.find(n => n.id === id)?.label || id).join(", ") || "no server"})` : P[k]);
  return parts.length ? parts.join(", ") : "No access to anything";
}
function openPermDialog(u) {
  const M = ADMIN_META, keys = PERM_ORDER.filter(k => k in M.perms);
  const presetOf = (perms, servers, admin) => admin ? "admin"
    : Object.entries(M.presets).find(([, ps]) => ps.length === perms.length && ps.every(x => perms.includes(x))
        && servers.slice().sort().join() === M.default_servers.slice().sort().join())?.[0] || "custom";
  const presetBtn = (k, l) => `<button type="button" data-preset="${k}">${l}</button>`;
  openModal(`<h2 id="modalTitle">Permissions for ${esc(u.username)}</h2>
    <div class="row"><span class="small muted">Start from</span><div class="seg" id="pmPreset" role="group" aria-label="Preset">
      ${presetBtn("user", "GPU user")}${presetBtn("llm_user", "LLM API only")}${presetBtn("admin", "Admin")}</div>
      <span class="small muted" id="pmCustom"></span></div>
    <div class="perm-list">${keys.map(k => `<div class="perm"><label class="perm-main"><input type="checkbox" data-perm="${k}"><span><b>${esc(M.perms[k])}</b>
      <span class="hint">${esc(PERM_HELP[k])}${k === "notebooks" ? ":" : ""}</span></span></label>
      ${k === "notebooks" ? `<div class="perm-servers" role="group" aria-label="Servers for notebooks">${M.nodes.map(n => `<label class="inline-label"><input type="checkbox" data-server="${n.id}"> ${esc(n.label)}</label>`).join("")}</div>` : ""}</div>`).join("")}</div>
    <p class="small muted" id="pmNote" style="margin:0"></p>
    <div class="foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="pmSave">Save permissions</button></div>`, () => {
    const box = $("#modalBody");
    const read = () => ({perms: keys.filter(k => box.querySelector(`[data-perm=${k}]`).checked),
      servers: M.nodes.map(n => n.id).filter(id => box.querySelector(`[data-server="${id}"]`).checked)});
    let admin = u.role === "admin";
    const set = (perms, servers) => {
      keys.forEach(k => { box.querySelector(`[data-perm=${k}]`).checked = perms.includes(k); });
      M.nodes.forEach(n => { box.querySelector(`[data-server="${n.id}"]`).checked = servers.includes(n.id); });
    };
    const sync = () => {
      const r = read(), pre = presetOf(r.perms, r.servers, admin);
      $$("#pmPreset button").forEach(b => b.setAttribute("aria-pressed", b.dataset.preset === pre));
      $("#pmCustom").textContent = pre === "custom" ? "Custom: switches changed by hand" : "";
      box.querySelectorAll("[data-perm]").forEach(i => { i.disabled = admin; });
      box.querySelectorAll("[data-server]").forEach(i => { i.disabled = admin || !box.querySelector("[data-perm=notebooks]").checked; });
      $("#pmNote").innerHTML = admin ? "Admins can use everything, approve accounts, change permissions, stop anyone's GPU processes and start or stop models."
        : !r.perms.length ? `${status("warning", "No access")} They can sign in but see nothing. To lock them out, disable the account instead.`
        : r.perms.includes("notebooks") && !r.servers.length ? `${status("warning", "No server")} Tick at least one server, or they can't start notebooks.` : "";
    };
    set(u.can, u.servers); sync();
    box.onchange = sync;
    $("#pmPreset").onclick = e => {
      const b = e.target.closest("[data-preset]"); if (!b) return;
      admin = b.dataset.preset === "admin";
      if (!admin) set(M.presets[b.dataset.preset], b.dataset.preset === "llm_user" ? [] : M.default_servers);
      else set(keys, M.nodes.map(n => n.id));
      sync();
    };
    $("#pmSave").onclick = async () => {
      const r = read();
      if (admin && u.role !== "admin" && !await confirmDialog({title: `Make ${u.username} an admin?`, danger: true, confirm: "Make admin",
        body: "<p>Admins can approve accounts, change anyone's permissions, stop anyone's GPU processes and start or stop models.</p>"})) return;
      try {
        toast((await api(`/api/admin/users/${u.id}`, admin ? {role: "admin"} : {role: "user", perms: r.perms, servers: r.servers})).message);
        closeModal();
      } catch (err) { toast(err.message, true); }
      refresh(true);
    };
  });
}
async function loadAdmin() {
  const [meta, {rows}] = await Promise.all([api("/api/admin/users"), api("/api/admin/audit")]);
  const users = meta.users;
  ADMIN_USERS = users; ADMIN_META = meta; AUD = rows; PENDING = users.filter(u => u.status === "pending").length; renderPending();
  // setup checklist
  const items = [];
  if (!ST?.kill_helper) items.push(`<div class="check-item">${status("warning", "To do")}<div><b>Allow stopping other users' processes.</b>
    Containers and the portal's own processes can already be stopped. Run this once on the server (asks for your sudo password):<br>
    <code>sudo bash ~/gpuhub/deploy/install-kill-helper.sh</code></div></div>`);
  if (OL && OL.disk_free != null && OL.disk_free < OL.disk_reserve) items.push(`<div class="check-item">${status("critical", "To do")}<div><b>Make room for Ollama models.</b>
    <code>${esc(OL.models_path)}</code> has ${gbB(OL.disk_free)} free, so model downloads are paused. Move Ollama's model storage to <code>/home</code> – see the README for the steps.</div></div>`);
  setHTML("#checklist", items.length ? `<h2 class="section-gap">Setup</h2><div class="checklist">${items.join("")}</div>`
    : `<p class="section-gap">${status("good", "Setup complete")}</p>`);
  // pending sign-ups
  const pend = users.filter(u => u.status === "pending");
  const resets = meta.resets || [];
  setHTML("#resetBlock", resets.length ? `<h2 class="section-gap">Password reset requests</h2><ul class="pending">${resets.map(r => `
    <li><div><b>${esc(r.username)}</b><span class="sub">Asked for a reset link ${timeEl(r.requested)}</span></div>
      <div class="row"><button class="btn small primary" data-uid="${r.user_id}" data-act="resetlink">Create reset link</button>
      <button class="btn small" data-rid="${r.id}" data-act="dismissreset">Dismiss</button></div></li>`).join("")}</ul>` : "");
  setHTML("#pendingBlock", pend.length ? `<h2 class="section-gap">Waiting for approval</h2><ul class="pending">${pend.map(u => `
    <li><div><b>${esc(u.username)}</b><span class="sub">Asked ${timeEl(u.created)}</span></div>
      <div class="row"><button class="btn small primary" data-uid="${u.id}" data-act="approve">Approve</button>
      <button class="btn small" data-uid="${u.id}" data-act="reject">Reject</button></div></li>`).join("")}</ul>` : "");
  // all users
  const others = users.filter(u => u.status !== "pending");
  setHTML("#userTbl", `<thead><tr class="head"><th>User</th><th>Access</th><th>Status</th><th>Joined</th><th></th></tr></thead><tbody>` + others.map(u => `
    <tr><td data-label="User"><b>${esc(u.username)}</b>${u.id === ME.id ? '<span class="sub">You</span>' : ""}</td>
    <td data-label="Access"><b>${u.role === "admin" ? "Admin" : "User"}</b><span class="sub">${u.role === "admin" ? "Everything" : "Notebooks, files, LLM API"}</span></td>
    <td data-label="Status">${status(u.status === "active" ? "good" : "idle", u.status === "active" ? "Active" : "Disabled")}</td>
    <td data-label="Joined">${timeEl(u.created)}</td>
    <td class="actions">${u.id === ME.id ? "" : `
      <button class="btn small quiet" data-uid="${u.id}" data-act="role">${u.role === "admin" ? "Remove admin…" : "Make admin…"}</button>
      ${u.status === "active" ? `<button class="btn small quiet" data-uid="${u.id}" data-act="resetlink">Reset password…</button>` : ""}
      <button class="btn small quiet" data-uid="${u.id}" data-act="${u.status === "active" ? "disable" : "enable"}">${u.status === "active" ? "Disable…" : "Enable"}</button>`}</td></tr>`).join("") + "</tbody>");
  $("#userTbl").classList.add("stack-sm");
  // audit filters
  const sel = $("#afUser"), cur = sel.value;
  const names = [...new Set(rows.map(r => r.username))].sort();
  const opts = `<option value="">Everyone</option>` + names.map(n => `<option ${n === cur ? "selected" : ""}>${esc(n)}</option>`).join("");
  if (sel._opts !== opts) { sel.innerHTML = opts; sel._opts = opts; }
  renderAudit();
}
function renderAudit() {
  if (!AUD) return;
  const u = $("#afUser").value, t = $("#afType").value, q = $("#afText").value.trim().toLowerCase(), logins = $("#afLogins").checked;
  const list = AUD.filter(r => (logins || r.action !== "login") && (!u || r.username === u) && (!t || AUDIT_TYPE(r.action) === t)
    && (!q || `${r.action} ${r.detail}`.toLowerCase().includes(q)));
  const pages = Math.max(1, Math.ceil(list.length / AUDIT_PER_PAGE));
  auditPage = Math.min(auditPage, pages - 1);
  const first = auditPage * AUDIT_PER_PAGE;
  setHTML("#auditTbl", `<colgroup><col style="width:120px"><col style="width:140px"><col></colgroup><thead><tr class="head"><th>When</th><th>Who</th><th>What happened</th></tr></thead><tbody>` +
    (list.length ? list.slice(first, first + AUDIT_PER_PAGE).map(r => `<tr><td data-label="When">${timeEl(r.ts)}</td><td data-label="Who">${esc(r.username)}</td>
      <td data-label="What happened">${esc((AUDIT_TEXT[r.action] || (d => `${r.action} ${d}`))(r.detail || ""))}</td></tr>`).join("")
      : `<tr><td colspan="3" class="empty">${AUD.length && !logins && AUD.every(r => r.action === "login") ? "Only sign-ins so far. Tick “Show sign-ins” to see them." : "Nothing matches these filters."}</td></tr>`) + "</tbody>");
  $("#auditTbl").classList.add("stack-sm");
  setHTML("#auditPager", list.length > AUDIT_PER_PAGE ? `<span class="small muted">${first + 1}–${Math.min(first + AUDIT_PER_PAGE, list.length)} of ${list.length}</span>
    <div class="row"><button class="btn small" data-page="prev" ${auditPage === 0 ? "disabled" : ""}>Previous</button>
      <span class="small">Page ${auditPage + 1} of ${pages}</span>
      <button class="btn small" data-page="next" ${auditPage >= pages - 1 ? "disabled" : ""}>Next</button></div>`
    : list.length ? `<span class="small muted">${list.length} entr${list.length === 1 ? "y" : "ies"}</span>` : "");
}
["#afUser", "#afType", "#afLogins"].forEach(s => $(s).addEventListener("change", () => { auditPage = 0; renderAudit(); }));
$("#afText").addEventListener("input", () => { auditPage = 0; renderAudit(); });
$("#auditPager").onclick = e => {
  const b = e.target.closest("[data-page]"); if (!b) return;
  auditPage += b.dataset.page === "next" ? 1 : -1; renderAudit();
};
async function resetLinkDialog(u) {
  if (!await confirmDialog({title: `Create a password reset link for ${u.username}?`, confirm: "Create link",
    body: `<p>You get a link to send to ${esc(u.username)}. It works once, for 24 hours. Their current password keeps working until they use it.</p>`})) return;
  try {
    const d = await api(`/api/admin/users/${u.id}/reset-link`, {});
    openModal(`<h2 id="modalTitle">Reset link for ${esc(d.username)}</h2>
      <p style="margin:0">Send this link to ${esc(d.username)} directly, for example in a private Google Chat message. It works once, for ${d.hours} hours.</p>
      <div class="reset-link"><code>${esc(d.link)}</code><button class="btn primary" id="rlCopy">Copy link</button></div>
      <p class="small muted" style="margin:0">Anyone with the link can set the password, so don't post it in a shared space.</p>
      <div class="foot"><button class="btn" data-close>Done</button></div>`,
      () => { $("#rlCopy").onclick = () => copyText(d.link).then(() => { toast("Link copied"); $("#rlCopy").textContent = "Copied"; }, () => {}); });
    refresh(true);
  } catch (err) { toast(err.message, true); }
}
async function userAction(e) {
  const rd = e.target.closest("button[data-act=dismissreset]");
  if (rd) { try { toast((await api(`/api/admin/resets/${rd.dataset.rid}/dismiss`, {})).message); } catch (err) { toast(err.message, true); } return refresh(true); }
  const b = e.target.closest("button[data-uid]"); if (!b) return;
  const u = ADMIN_USERS.find(x => x.id === +b.dataset.uid); if (!u) return;
  const act = b.dataset.act;
  let body;
  if (act === "perms") return openPermDialog(u);
  if (act === "resetlink") return resetLinkDialog(u);
  if (act === "approve") body = {status: "active"};
  if (act === "role") {
    const toAdmin = u.role !== "admin";
    if (!await confirmDialog({title: toAdmin ? `Make ${u.username} an admin?` : `Remove admin from ${u.username}?`, danger: toAdmin,
      confirm: toAdmin ? "Make admin" : "Remove admin",
      body: toAdmin ? "<p>Admins see every page: GPU usage, processes, Ollama models and Administration. They can approve accounts, stop anyone's sessions and processes, and start or stop models.</p>"
        : "<p>They keep their account as a user: notebooks, files and the LLM API.</p>"})) return;
    body = {role: toAdmin ? "admin" : "user"};
  }
  if (act === "enable") body = {status: "active"};
  if (act === "reject") {
    if (!await confirmDialog({title: `Reject ${u.username}?`, body: "<p>Their request is deleted. They can ask again later.</p>", confirm: "Reject", danger: true})) return;
    body = {reject: true};
  }
  if (act === "disable") {
    if (!await confirmDialog({title: `Disable ${u.username}?`, body: "<p>They can't sign in until an admin enables the account again.</p>", confirm: "Disable account", danger: true})) return;
    body = {status: "disabled"};
  }
  try { const r = await api(`/api/admin/users/${u.id}`, body); toast(act === "approve" ? `Approved ${u.username}` : r.message || "Done"); } catch (err) { toast(err.message, true); }
  refresh(true);
}
$("#userTbl").onclick = userAction;
$("#pendingBlock").onclick = userAction;
$("#resetBlock").onclick = userAction;

boot();

// ================================================================ LLM API (OpenAI-compatible, vLLM)
let USE_RPAGE = 0;
let LLM = null, USE = null, USE_HOURS = 24, USE_USER = "", USE_SORT = {k: "input", dir: "desc"}, LLM_SUB = "start";
// Thinking levels in the Quickstart. "effort" models (Qwen4) have their own levels in the chat template;
// "budget" models (Nemotron) think until done, so levels cap the thinking at a number of tokens.
const THINK = {};                              // chosen level per model
const BUDGETS = [["off", "Off", null], ["low", "Low", 256], ["medium", "Medium", 1024], ["high", "High", 4096], ["max", "Max", null]];
const EFFORT_LABEL = {off: "Off", none: "Off", minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max"};
const EFFORT_ORDER = ["off", "none", "minimal", "low", "medium", "high", "xhigh", "max"];
function thinkLevels(m) {
  const t = m?.think; if (!t) return [];
  if (t.kind === "effort") return [...t.values].sort((a, b) => EFFORT_ORDER.indexOf(a) - EFFORT_ORDER.indexOf(b)).map(v => [v, EFFORT_LABEL[v] || v]);
  return BUDGETS.filter(([k]) => k !== "off" || t.can_off).map(([k, l]) => [k, l]);
}
function thinkLevel(m) {
  const lv = thinkLevels(m).map(x => x[0]);
  if (lv.includes(THINK[m.model])) return THINK[m.model];
  return m.think?.kind === "effort" ? (lv.includes(m.think.default) ? m.think.default : lv.at(-1)) : "max";
}
// request parameters for the chosen level: {top} goes in the call itself, {extra} in extra_body
function thinkParams(m) {
  const t = m?.think, lv = t && thinkLevel(m);
  if (!t) return {};
  if (t.kind === "effort") return lv === t.default ? {} : {top: {reasoning_effort: lv}};
  if (lv === "off") return {extra: {chat_template_kwargs: {enable_thinking: false}}};
  const b = BUDGETS.find(x => x[0] === lv)[2];
  return b ? {extra: {thinking_budget: b}} : {};
}
function thinkHint(m) {
  const t = m?.think, lv = t && thinkLevel(m);
  if (!t) return "";
  if (t.kind === "effort") return lv === "off" ? "Answers straight away, without thinking first. Fastest."
    : `${m.model} thinks before answering, at its own “${EFFORT_LABEL[lv] || lv}” effort${lv === t.default ? " (its default, so the example sets nothing)" : ""}. Higher thinks longer: slower, but better on hard problems.`;
  if (lv === "off") return "Answers straight away, without thinking first. Fastest.";
  if (lv === "max") return `${m.model} thinks for as long as it needs (its default, so the example sets nothing). Slowest, best on hard problems.`;
  const b = BUDGETS.find(x => x[0] === lv)[2];
  return `Thinking stops after about ${b.toLocaleString()} tokens, then ${m.model} answers. Keep <code>max_tokens</code> above ${b.toLocaleString()} so the answer isn't cut off.`;
}
const pyVal = v => JSON.stringify(v).replace(/":/g, '": ').replace(/,"/g, ', "').replace(/\btrue\b/g, "True").replace(/\bfalse\b/g, "False").replace(/\bnull\b/g, "None");
const compact = n => n == null ? "–" : n >= 1e9 ? `${(n / 1e9).toFixed(n >= 1e10 ? 0 : 1)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M`
  : n >= 1e4 ? `${(n / 1e3).toFixed(0)}k` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : String(Math.round(n));
const full = n => (n ?? 0).toLocaleString();
const LLM_STATES = {ready: ["good", "Ready"], starting: ["warning", "Loading the model"], launching: ["warning", "Starting"],
  stopping: ["warning", "Stopping"], stopped: ["idle", "Stopped"], failed: ["critical", "Failed"], unknown: ["idle", "Checking"]};

function llmSub() {
  LLM_SUB = (location.hash.match(/^#\/llm\/(\w+)/) || [])[1] || "start";
  if (!["models", "start", "keys", "usage"].includes(LLM_SUB) || (LLM_SUB === "models" && ME.role !== "admin")) LLM_SUB = "start";
  $$("[data-llm]").forEach(x => x.classList.toggle("hidden", x.dataset.llm !== LLM_SUB));
  const title = {models: "LLM API models", start: "Quickstart", keys: "API keys", usage: "Usage"}[LLM_SUB];
  $("#h-llm").textContent = title;            // the sidebar is the only navigation, so the page names itself
  document.title = `${title} – LLM API – GPU Hub`;
  if (SUB !== LLM_SUB) { SUB = LLM_SUB; renderNav(); }
}
async function loadLLM(force) {
  llmSub();
  LLM = await api("/api/llm");
  renderLLM();
  if (LLM_SUB === "usage" && (force || !USE || now() - (USE._got || 0) > 15)) {
    USE = await api(`/api/llm/usage?hours=${USE_HOURS}&rpage=${USE_RPAGE}${USE_USER ? `&user=${encodeURIComponent(USE_USER)}` : ""}${USE_RKEY != null ? `&key=${USE_RKEY}` : ""}${USE_RFAILED ? "&failed=1" : ""}`);
    USE._got = now();
    renderUsage();
  }
  if (LLM_SUB === "models" && !LIVE_USE) loadUseLive();
}
/* Quickstart playground: send a real request with your key, watch the answer stream in, and copy the same request
   as Python or JavaScript (OpenAI SDK or LangChain) or curl. The code follows every setting in the form. */
let PG_LANG = localStorage.getItem("gpuhub.pgLang") || "python", PG_LIB = localStorage.getItem("gpuhub.pgLib") || "openai", PG_ABORT = null;
const PG_LANGS = [["python", "Python"], ["js", "JavaScript"], ["curl", "curl"]], PG_LIBS = [["openai", "OpenAI SDK"], ["langchain", "LangChain"]];
const PG_INSTALL = {python: "pip install openai langchain-openai", js: "npm install openai @langchain/openai"};
function pgOpts() {
  return {system: $("#pgSystem").value.trim(), msg: $("#pgMsg").value, max: Math.max(1, parseInt($("#pgMax").value, 10) || 1024), stream: $("#pgStream").checked};
}
function pgCode(d, m, o, lang, lib) {
  const ep = d.endpoint, tp = thinkParams(d.models.find(x => x.model === m)), s = JSON.stringify;
  const top = tp.top || {}, extra = tp.extra || {};
  if (lang === "curl") {
    const body = {model: m, messages: [...(o.system ? [{role: "system", content: o.system}] : []), {role: "user", content: o.msg}], max_tokens: o.max, ...top, ...extra, ...(o.stream ? {stream: true} : {})};
    return `curl${o.stream ? " -N" : ""} ${ep}/chat/completions \\
  -H "Authorization: Bearer $GPUHUB_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '${("{\n" + Object.entries(body).map(([k, v]) => k === "messages"
        ? `  "messages": [\n${v.map(x => `    ${JSON.stringify(x).replace(/":/g, '": ').replace(/,"/g, ', "')}`).join(",\n")}\n  ]`
        : `  ${JSON.stringify(k)}: ${JSON.stringify(v).replace(/":/g, '": ').replace(/,"/g, ', "')}`).join(",\n") + "\n}").replace(/'/g, "'\\''")}'`;
  }
  if (lang === "python") {
    const kw = Object.entries(top).map(([k, v]) => `\n    ${k}=${pyVal(v)},`).join("") + (Object.keys(extra).length ? `\n    extra_body=${pyVal(extra)},` : "");
    if (lib === "openai") {
      const msgs = `[${o.system ? `\n        {"role": "system", "content": ${s(o.system)}},` : ""}\n        {"role": "user", "content": ${s(o.msg)}},\n    ]`;
      const call = `client.chat.completions.create(\n    model=${s(m)},\n    messages=${msgs},\n    max_tokens=${o.max},${kw}${o.stream ? "\n    stream=True," : ""}\n)`;
      return `import os
from openai import OpenAI

client = OpenAI(
    base_url=${s(ep)},
    api_key=os.environ["GPUHUB_API_KEY"],
)
${o.stream ? `stream = ${call}
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
print()` : `r = ${call}
print(r.choices[0].message.content)`}`;
    }
    const msgs = o.system ? `[("system", ${s(o.system)}), ("human", ${s(o.msg)})]` : s(o.msg);
    return `import os
from langchain_openai import ChatOpenAI

llm = ChatOpenAI(
    base_url=${s(ep)},
    api_key=os.environ["GPUHUB_API_KEY"],
    model=${s(m)},
    max_tokens=${o.max},${kw}
)
messages = ${msgs}
${o.stream ? `for chunk in llm.stream(messages):
    print(chunk.content, end="", flush=True)
print()` : `print(llm.invoke(messages).content)`}`;
  }
  const js = v => JSON.stringify(v).replace(/"([A-Za-z_][A-Za-z0-9_]*)":/g, "$1: ").replace(/,(?=\S)/g, ", ").replace(/\{(?=\S)/g, "{ ").replace(/(?<=\S)\}/g, " }");
  const params = {...top, ...extra};
  if (lib === "openai") {
    const msgs = `[${o.system ? `\n    { role: "system", content: ${s(o.system)} },` : ""}\n    { role: "user", content: ${s(o.msg)} },\n  ]`;
    const kw = Object.entries(params).map(([k, v]) => `\n  ${k}: ${js(v)},`).join("");
    const call = `await client.chat.completions.create({\n  model: ${s(m)},\n  messages: ${msgs},\n  max_tokens: ${o.max},${kw}${o.stream ? "\n  stream: true," : ""}\n})`;
    return `// Save as hello.mjs, then run: node hello.mjs
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: ${s(ep)},
  apiKey: process.env.GPUHUB_API_KEY,
});
${o.stream ? `const stream = ${call};
for await (const chunk of stream) {
  process.stdout.write(chunk.choices[0]?.delta?.content ?? "");
}
process.stdout.write("\\n");` : `const r = ${call};
console.log(r.choices[0].message.content);`}`;
  }
  const msgs = o.system ? `[\n  ["system", ${s(o.system)}],\n  ["human", ${s(o.msg)}],\n]` : s(o.msg);
  return `// Save as hello.mjs, then run: node hello.mjs
import { ChatOpenAI } from "@langchain/openai";

const llm = new ChatOpenAI({
  model: ${s(m)},
  apiKey: process.env.GPUHUB_API_KEY,
  configuration: { baseURL: ${s(ep)} },
  maxTokens: ${o.max},${Object.keys(params).length ? `\n  modelKwargs: ${js(params)},` : ""}
});
const messages = ${msgs};
${o.stream ? `for await (const chunk of await llm.stream(messages)) {
  process.stdout.write(chunk.content);
}
process.stdout.write("\\n");` : `const r = await llm.invoke(messages);
console.log(r.content);`}`;
}
function renderPgCode() {
  const d = LLM; if (!d || !$("#pgCode")) return;
  const m = SNIP_MODEL || "MODEL_NAME", o = pgOpts(), code = pgCode(d, m, o, PG_LANG, PG_LIB);
  const pre = $("#pgCode"), prev = pre.dataset.code, key = `${PG_LANG}/${PG_LIB}`;
  if (prev !== code) {               // lines that changed since the last edit flash briefly, so the code visibly follows the form
    const old = prev != null && pre.dataset.key === key ? new Set(prev.split("\n")) : null;
    pre.innerHTML = code.split("\n").map(l => `<span class="ln${old && !old.has(l) ? " chg" : ""}">${esc(l) || " "}</span>`).join("\n");
    pre.dataset.code = code; pre.dataset.key = key;
  }
  setHTML("#pgCodeBar", `<div class="seg small" role="group" aria-label="Language">${PG_LANGS.map(([k, l]) => `<button type="button" data-pg-lang="${k}" aria-pressed="${k === PG_LANG}">${l}</button>`).join("")}</div>
    ${PG_LANG === "curl" ? "" : `<div class="seg small" role="group" aria-label="Library">${PG_LIBS.map(([k, l]) => `<button type="button" data-pg-lib="${k}" aria-pressed="${k === PG_LIB}">${l}</button>`).join("")}</div>`}
    <button class="btn small" type="button" data-pg-copy>Copy code</button>`);
  $("#pgCodeNote").innerHTML = PG_LANG === "curl" ? "Set <code>GPUHUB_API_KEY</code> in your shell first."
    : `Set <code>GPUHUB_API_KEY</code> in your environment first.${PG_LANG === "js" ? " Needs Node.js 18 or newer." : ""} Streaming, tool calling, JSON output and images work as with OpenAI.`;
  setHTML("#qsInstall", PG_LANG === "curl" ? `<p class="muted" style="margin:0">Nothing to install: curl comes with macOS, Linux and Windows.</p>`
    : `<div class="cmdline"><code>${PG_INSTALL[PG_LANG]}</code><button class="btn small" data-copy="${PG_INSTALL[PG_LANG]}" data-what="Command">Copy</button>
        <span class="small muted">${PG_LANG === "python" ? "Python 3.9 or newer" : "Node.js 18 or newer"}</span></div>`);
}
function renderPlayground(d, cur) {
  setHTML("#pgModel", !d.models.length ? `<span class="small">${status("idle", "No model is running right now")} Ask a GPU Hub admin to start one.</span>`
    : `<div class="mchips" role="radiogroup" aria-labelledby="pgModelLbl">${d.models.filter((m, i, a) => a.findIndex(x => x.model === m.model) === i).map(m => {
        const on = m.model === SNIP_MODEL, up = d.models.some(x => x.model === m.model && x.state === "ready");
        return `<button type="button" role="radio" class="mchip${up ? "" : " off"}" data-snip-model="${esc(m.model)}" aria-checked="${on}" tabindex="${on ? 0 : -1}"
          title="${up ? `Running. Up to ${compact(m.max_len)} tokens of input plus output` : "Not running right now: the code works, sending needs an admin to start it"}"><span class="dot" aria-hidden="true"></span>${esc(m.model)}${up ? "" : '<span class="tag">off</span>'}</button>`; }).join("")}</div>`);
  const lv = thinkLevels(cur);
  $("#pgThinkRow").classList.toggle("hidden", !lv.length);
  if (lv.length) setHTML("#pgThink", `<div class="seg small" role="group" aria-labelledby="pgThinkLbl">${lv.map(([k, l]) => `<button type="button" data-think="${k}" aria-pressed="${k === thinkLevel(cur)}">${esc(l)}</button>`).join("")}</div>
      <span class="small muted pg-hint">${thinkHint(cur)}</span>`);
  renderPgCode();
}
async function pgSend() {
  const d = LLM, out = $("#pgOut"), key = $("#pgKey").value.trim(), o = pgOpts(), m = SNIP_MODEL;
  const show = html => { $("#pgEmpty").classList.add("hidden"); $("#pgAnswer").innerHTML = html; };
  $("#pgThinking").classList.add("hidden"); $("#pgThinkText").textContent = ""; $("#pgStats").classList.add("hidden");
  if (!key) { show(`<div class="callout warning">Paste an API key above, or create one in step 1. It stays in this browser tab.</div>`); return $("#pgKey").focus(); }
  if (!m) return show(`<div class="callout warning">No model is running right now. Ask a GPU Hub admin to start one.</div>`);
  if (!o.msg.trim()) { show(`<div class="callout warning">Write a message to send.</div>`); return $("#pgMsg").focus(); }
  const body = {model: m, messages: [...(o.system ? [{role: "system", content: o.system}] : []), {role: "user", content: o.msg}], max_tokens: o.max,
    ...(thinkParams(d.models.find(x => x.model === m)).top || {}), ...(thinkParams(d.models.find(x => x.model === m)).extra || {}),
    ...(o.stream ? {stream: true, stream_options: {include_usage: true}} : {})};
  PG_ABORT = new AbortController();
  const hadFocus = document.activeElement === $("#pgSend") || $("#pgForm").contains(document.activeElement);
  $("#pgSend").disabled = true; $("#pgStop").classList.remove("hidden"); out.classList.add("busy");
  if (document.activeElement === $("#pgSend") || document.activeElement === document.body) $("#pgStop").focus();   // Send is disabled now
  show(`<span class="muted">Waiting for the model…</span>`);
  const t0 = performance.now(); let tFirst = null, answer = "", thinking = "", usage = null, finish = null, served = null, queued = 0;
  const paint = () => {
    if (thinking) { $("#pgThinking").classList.remove("hidden"); $("#pgThinkText").textContent = thinking.replace(/^\s+/, ""); }
    if (answer || tFirst) show(""), $("#pgAnswer").textContent = answer;
  };
  try {
    const r = await fetch("v1/chat/completions", {method: "POST", signal: PG_ABORT.signal,
      headers: {"Authorization": `Bearer ${key}`, "Content-Type": "application/json"}, body: JSON.stringify(body)});
    served = r.headers.get("x-gpuhub-replica"); queued = +(r.headers.get("x-gpuhub-queue-wait-ms") || 0);
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      throw new Error(`${r.status}: ${e.error?.message || r.statusText}`);
    }
    if (o.stream) {
      const rd = r.body.getReader(), dec = new TextDecoder(); let buf = "";
      for (;;) {
        const {done, value} = await rd.read(); if (done) break;
        buf += dec.decode(value, {stream: true});
        let i;
        while ((i = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
          if (!line.startsWith("data:")) continue;
          const data = line.slice(5).trim(); if (data === "[DONE]") continue;
          let c; try { c = JSON.parse(data); } catch { continue; }
          if (c.usage) usage = c.usage;
          const ch = c.choices?.[0]; if (!ch) continue;
          const dl = ch.delta || {};
          if (dl.reasoning_content || dl.content) tFirst ??= performance.now();
          if (dl.reasoning_content) thinking += dl.reasoning_content;
          if (dl.content) answer += dl.content;
          if (ch.finish_reason) finish = ch.finish_reason;
          paint();
        }
      }
    } else {
      const j = await r.json(); tFirst = performance.now();
      answer = j.choices?.[0]?.message?.content || ""; thinking = j.choices?.[0]?.message?.reasoning_content || "";
      usage = j.usage; finish = j.choices?.[0]?.finish_reason; paint();
    }
    if (!answer && finish === "length") show(`<div class="callout warning">The model used all ${full(o.max)} tokens ${thinking ? "thinking" : "of Max tokens"} and didn't get to the answer. Raise Max tokens${thinking ? ", or pick less thinking," : ""} and send again.</div>`);
    else if (!answer && !thinking) show(`<span class="muted">The model returned an empty answer.</span>`);
    const t1 = performance.now(), out_t = usage?.completion_tokens, think_t = usage?.completion_tokens_details?.reasoning_tokens;
    const gen = tFirst && out_t ? out_t / Math.max(0.001, (t1 - tFirst) / 1000) : null;
    const stat = (k, v) => v == null ? "" : `<div><dt>${k}</dt><dd>${v}</dd></div>`;
    setHTML("#pgStats", stat(o.stream ? "First token" : "Answer in", tFirst ? `${((tFirst - t0) / 1000).toFixed(1)} s` : null)
      + stat("Total time", `${((t1 - t0) / 1000).toFixed(1)} s`)
      + stat("Output", out_t != null ? `${full(out_t)} tokens${think_t ? `, ${full(think_t)} thinking` : ""}` : null)
      + stat("Speed", o.stream && gen ? `${Math.round(gen)} tokens/s` : null)
      + stat("Input", usage ? `${full(usage.prompt_tokens)} tokens${usage.prompt_tokens_details?.cached_tokens ? `, ${full(usage.prompt_tokens_details.cached_tokens)} cached` : ""}` : null)
      + stat("Served by", served ? esc(d.node_labels?.[served] || served) + (queued ? `, after ${(queued / 1000).toFixed(1)} s in the key's queue` : "") : null)
      + (finish === "length" ? stat("Stopped", "Reached max tokens. Raise it for a longer answer.") : ""));
    $("#pgStats").classList.remove("hidden");
  } catch (err) {
    if (err.name === "AbortError") {
      if (!answer) show(`<span class="muted">Stopped before the answer started.</span>`);
      setHTML("#pgStats", `<div><dt>Stopped</dt><dd>By you, after ${((performance.now() - t0) / 1000).toFixed(1)} s. The answer above is incomplete.</dd></div>`);
      $("#pgStats").classList.remove("hidden");
    }
    else show(`${answer ? `<div>${esc(answer)}</div>` : ""}<div class="callout critical">${esc(err.message)}</div>`);
  } finally {
    const onStop = document.activeElement === $("#pgStop") || document.activeElement === document.body;
    PG_ABORT = null; $("#pgSend").disabled = false; $("#pgStop").classList.add("hidden"); out.classList.remove("busy");
    if (hadFocus && onStop) $("#pgSend").focus();        // keyboard users land back on Send
  }
}
$("#pgKey").value = sessionStorage.getItem("gpuhub.pgKey") || "";
$("#pgKey").addEventListener("input", e => sessionStorage.setItem("gpuhub.pgKey", e.target.value.trim()));
$("#pgForm").addEventListener("submit", e => { e.preventDefault(); if (!PG_ABORT) pgSend(); });
$("#pgForm").addEventListener("input", e => { if (e.target.id !== "pgKey") renderPgCode(); });
$("#pgForm").addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); $("#pgForm").requestSubmit(); } });
$("#pgStop").addEventListener("click", () => PG_ABORT?.abort());
$("#pgModel").addEventListener("keydown", e => {               // model chips behave like radio buttons
  const items = [...$$("#pgModel [data-snip-model]")], i = items.indexOf(document.activeElement);
  if (i < 0 || !["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp", "Home", "End"].includes(e.key)) return;
  e.preventDefault();
  const n = e.key === "Home" ? 0 : e.key === "End" ? items.length - 1 : (i + (["ArrowRight", "ArrowDown"].includes(e.key) ? 1 : -1) + items.length) % items.length;
  items[n].click();
});
$("#pg").addEventListener("click", e => {
  const l = e.target.closest("[data-pg-lang]"), b = e.target.closest("[data-pg-lib]");
  if (l) { PG_LANG = l.dataset.pgLang; localStorage.setItem("gpuhub.pgLang", PG_LANG); renderPgCode(); $(`[data-pg-lang="${PG_LANG}"]`)?.focus(); }
  if (b) { PG_LIB = b.dataset.pgLib; localStorage.setItem("gpuhub.pgLib", PG_LIB); renderPgCode(); $(`[data-pg-lib="${PG_LIB}"]`)?.focus(); }
  if (e.target.closest("[data-pg-copy]")) copyText($("#pgCode").dataset.code || "").then(() => toast("Code copied"), () => {});
});
let SNIP_MODEL = null;                       // model used in the Quickstart example
/* LLM API models, admins: one block per model (its name once), a row per server copy, and the load-balancing switch
   on models that run on more than one server */
function llmModelsAdmin(d) {
  const order = [], by = {};
  d.models.forEach(m => { if (!by[m.model]) { by[m.model] = []; order.push(m.model); } by[m.model].push(m); });
  const andList = xs => xs.join(", ").replace(/, ([^,]*)$/, " and $1");
  const slots = cs => cs.reduce((a, c) => a + (c.max_seqs || 8), 0);
  const blocks = order.map((name, i) => {
    const copies = by[name], m0 = copies.find(c => c.library) || copies[0], multi = copies.length > 1;
    const offNode = m0.lb_off && copies.some(c => c.node === m0.lb_off && c.state === "ready") ? m0.lb_off : null;
    const lbId = `lb-${name.replace(/[^a-z0-9]/gi, "_")}`;
    const lbCtl = multi ? `<div class="lbc">
        <span class="lbc-name" id="${lbId}">Load balancing</span>
        <button type="button" class="switch" role="switch" aria-checked="${!m0.lb_off}" aria-labelledby="${lbId}" data-lb-toggle="${esc(name)}"><span></span></button>
        ${m0.lb_off ? `<label class="lbc-txt">Off. Up to ${copies.find(c => c.node === m0.lb_off)?.max_seqs || 8} at once, on <select data-lb-node="${esc(name)}" aria-label="Server that takes every request for ${esc(name)}">${
            copies.map(c => `<option value="${esc(c.node)}" ${c.node === m0.lb_off ? "selected" : ""}>${esc(c.node_label)}</option>`).join("")}</select></label>
          ${!offNode ? `<span class="small">${status("warning", "That copy isn't running: requests go to the others")}</span>` : ""}`
        : `<span class="lbc-txt" title="Each request goes to whichever server is least busy">On. Up to ${slots(copies)} requests at once: ${esc(andList(copies.map(c => `${c.max_seqs || 8} on ${c.node_label}`)))}</span>`}</div>` : "";
    const meta = m0.library ? `<span class="mmeta">${m0.size ? gbB(m0.size) : ""}${m0.bits ? `, ${m0.bits}-bit` : ""}${m0.type ? `, ${esc(m0.type)}` : ""}
        ${copies.every(c => c.library) ? `<button class="link small" data-llm-rename="${m0.id}">Rename</button>` : ""}</span>` : "";   // a hand-made copy keeps its fixed name
    const rows = copies.map(m => {
      const st = LLM_STATES[m.state] || ["idle", m.state], x = m.metrics || {};
      const running = ["ready", "starting", "launching"].includes(m.state);
      const standby = m.state === "ready" && offNode && m.node !== offNode;
      const skipped = m.state === "ready" && multi && m.lb?.down && !standby;
      const mates = m.group && !running ? d.models.filter(o => o.id !== m.id && o.group === m.group && ["ready", "starting", "launching"].includes(o.state)) : [];
      const where = m.library ? `Folder ${m.folder} in ${d.library?.dir || "the models folder"}` : m.repo || "";
      const stCell = standby ? `${status("idle", "Standby")}<span class="sub">Loaded, not taking requests</span>`
        : skipped ? `${status("warning", "Skipped for now")}<span class="sub">Until ${new Date(m.lb.until * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}: ${esc(m.lb.reason)}</span>`
        : `${status(...st)}${m.state !== "ready" && m.detail ? `<span class="sub">${esc(m.detail)}</span>` : ""}`
          + (m.missing ? `<span class="sub">${status("warning", "Folder removed")} Stop it to take it off this list.</span>` : "")
          + (m.mlx === false ? `<span class="sub">${status("warning", "Not in MLX format")}</span>` : "")
          + (mates.length ? `<span class="sub">Starting it stops ${mates.map(o => esc(o.model)).join(", ")}</span>` : "");
      return `<tr class="${standby ? "standby" : ""}"><td class="srv" title="${esc(where)}${m.engine ? `, ${esc(m.engine)}` : ""}">${esc(m.node_label || "")}</td>
        <td>${stCell}</td><td class="num">${compact(m.max_len)}</td>
        <td class="actions"><button class="btn small quiet" data-llm-logs="${m.id}">Server log</button>
          ${running ? `<button class="btn small" data-llm-stop="${m.id}">Stop</button>` : `<button class="btn small primary" data-llm-start="${m.id}">Start</button>`}</td></tr>`;
    }).join("");
    return `<tbody class="mblock">${i ? '<tr class="mgap" aria-hidden="true"><td colspan="4"></td></tr>' : ""}<tr class="mhead"><th colspan="4" scope="rowgroup"><div class="mhead-in">
        <div class="mname"><code>${esc(name)}</code><button class="btn small quiet" data-copy="${esc(name)}" data-what="Model name">Copy</button>${meta}</div>${lbCtl}</div></th></tr>${rows}</tbody>`;
  }).join("");
  return `<thead><tr class="head"><th>Server</th><th>Status</th><th class="num" title="Longest input plus output, in tokens">Context</th><th><span class="sr-only">Actions</span></th></tr></thead>${blocks}`;
}
/** Load balancing switch: on at once; off asks which server should take every request */
async function lbToggle(model, btn) {
  const copies = LLM.models.filter(m => m.model === model), on = btn.getAttribute("aria-checked") === "true";
  let body = {model, enabled: true};
  if (on) {
    const ready = copies.filter(c => c.state === "ready"), pick = (ready[ready.length - 1] || copies[copies.length - 1]).node;
    LB_PICK = null;
    setTimeout(() => $("#modalBody input[name=lbNode]:checked")?.focus(), 0);     // start on the preselected server
    const ok = await confirmDialog({title: `Use one server for ${model}?`, confirm: "Turn off load balancing",
      body: `<p style="margin-top:0">Every request for <code>${esc(model)}</code> goes to the server you pick. The other copy stays loaded,
          so turning load balancing back on takes effect at once.</p>
        <fieldset class="lb-pick"><legend>Server that takes every request</legend>${copies.map(c => `<label class="radio"><input type="radio" name="lbNode" value="${esc(c.node)}" ${c.node === pick ? "checked" : ""}>
          ${esc(c.node_label)}<span class="small muted">${c.state === "ready" ? `${compact(c.max_len)} tokens context` : "not running"}</span></label>`).join("")}</fieldset>
        <p class="small muted" style="margin-bottom:0">With load balancing on, ${esc(model)} runs up to ${copies.reduce((a, c) => a + (c.max_seqs || 8), 0)} requests at once
          (${esc(copies.map(c => `${c.max_seqs || 8} on ${c.node_label}`).join(", "))}); with one server, up to that server's number, and more wait in its queue.
          Turn it off to keep a Mac free for other work or tests; leave it on for busy periods. Users pinned to a server keep using theirs.</p>`});
    if (!ok) return;
    body = {model, enabled: false, node: LB_PICK || pick};
  }
  try { toast((await api("/api/llm/lb", body)).message); } catch (err) { toast(err.message, true); }
  await loadLLM(); $(`[data-lb-toggle="${CSS.escape(model)}"]`)?.focus();     // the list was redrawn
}
let LB_PICK = null;
document.addEventListener("change", e => { if (e.target.name === "lbNode") LB_PICK = e.target.value; });
function llmModelsTable(d, admin) {
  // copies of one model (replicas) sit together, in the order the model first appears
  const first = {}; d.models.forEach((m, i) => { if (!(m.model in first)) first[m.model] = i; });
  d = {...d, models: d.models.map((m, i) => [m, i]).sort((a, b) => first[a[0].model] - first[b[0].model] || a[1] - b[1]).map(x => x[0])};
  const lbNoted = new Set();
  const rows = d.models.map(m => {
    const st = LLM_STATES[m.state] || ["idle", m.state], x = m.metrics || {};
    const running = ["ready", "starting", "launching"].includes(m.state);
    const hit = x.pc_queries ? Math.round(100 * x.pc_hits / x.pc_queries) : null;
    const mates = admin && m.group ? d.models.filter(o => o.id !== m.id && o.group === m.group) : [];
    const busy = x.running ?? m.lb?.inflight;            // the server's own count, else the requests GPU Hub has sent it
    const load = m.state === "ready" && admin ? (busy ? `${busy} request${busy === 1 ? "" : "s"} running${x.waiting ? `, ${x.waiting} waiting` : ""}` : "Idle") : "";
    const out = admin && m.state === "ready" && m.replicas > 1 && m.lb?.down;
    const copies = admin && m.replicas > 1 ? d.models.filter(o => o.model === m.model) : [];
    const lbNote = copies.length && !lbNoted.has(m.model) && copies[copies.length - 1] === m ? (lbNoted.add(m.model), `<tr class="note-row"><td colspan="6"><span class="small muted">Load balanced: requests for <code>${esc(m.model)}</code> go to whichever of ${copies.map(o => esc(o.node_label)).join(", ").replace(/, ([^,]*)$/, " and $1")} is least busy. A conversation stays on the same server while it isn't much busier, so its prompt is reused from memory. A server that fails is skipped for 30 seconds or more.</span></td></tr>`) : "";
    return `<tr>
      <td><div class="mname"><code>${esc(m.model)}</code><button class="btn small quiet" data-copy="${esc(m.model)}" data-what="Model name">Copy</button></div>
        ${admin ? m.library ? `<span class="sub">Folder <code>${esc(m.folder)}</code>${m.size ? `, ${gbB(m.size)}` : ""}${m.bits ? `, ${m.bits}-bit` : ""}${m.type ? `, ${esc(m.type)}` : ""}
            <button class="link small" data-llm-rename="${m.id}">Rename</button></span>
            ${m.missing ? `<span class="sub">${status("warning", "Folder removed")} Stop it to take it off this list.</span>` : ""}
            ${m.mlx === false ? `<span class="sub">${status("warning", "Not in MLX format")} It may fail to load: prefer an mlx-community copy.</span>` : ""}`
          : `<span class="sub">${esc(m.repo || "")}</span>` : ""}</td>
      <td>${out ? status("warning", "Skipped for now") : status(...st)}${m.state !== "ready" ? `<span class="sub">${admin ? esc(m.detail || "") : running ? "Usable in a few minutes" : "Ask a GPU Hub admin to start it"}</span>` : ""}
        ${out ? `<span class="sub">Requests go to the other ${m.replicas > 2 ? "copies" : "copy"} until ${new Date(m.lb.until * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"})}. ${esc(m.lb.reason)}</span>` : ""}</td>
      ${admin ? `<td>${esc(m.node_label || "")}<span class="sub">${esc(m.engine || "")}</span></td>` : ""}
      <td class="num">${compact(m.max_len)}<span class="sub">tokens</span></td>
      ${admin ? `<td class="num">${m.gpu_mib ? gb(m.gpu_mib) : "–"}${load ? `<span class="sub">${esc(load)}</span>` : ""}${hit != null && m.state === "ready" ? `<span class="sub">${hit}% input reused</span>` : ""}</td>
      <td class="actions"><button class="btn small quiet" data-llm-logs="${m.id}">Server log</button>
        ${running ? `<button class="btn small" data-llm-stop="${m.id}">Stop</button>` : `<button class="btn small primary" data-llm-start="${m.id}">Start</button>`}</td>` : ""}
    </tr>${lbNote}${mates.length ? `<tr class="note-row grp"><td colspan="6"><span class="small muted">Shares ${esc(m.node_label)}'s memory with ${mates.map(o => `<code>${esc(o.model)}</code>`).join(", ")}. Starting one stops the other.</span></td></tr>` : ""}`;
  });
  // one shared-memory note per group, not per row
  const seen = new Set();
  const html = rows.map((r, i) => { const g = d.models[i].group; if (g && seen.has(g)) return r.replace(/<tr class="note-row grp">[\s\S]*$/, ""); if (g) seen.add(g); return r; }).join("");
  return `<thead><tr class="head"><th>Model name for <code>model=</code></th><th>Status</th>${admin ? "<th>Runs on</th>" : ""}<th class="num">Longest input + output</th>${admin ? '<th class="num">Memory</th><th></th>' : ""}</tr></thead><tbody>${html}</tbody>`;
}
function renderLLM() {
  const d = LLM; if (!d) return;
  const admin = ME.role === "admin";
  const ready = d.models.filter(m => m.state === "ready");
  if (!d.models.some(m => m.model === SNIP_MODEL)) SNIP_MODEL = (ready[0] || d.models[0])?.model;
  const cur = d.models.find(m => m.model === SNIP_MODEL) || {};
  // the models and their controls live on their own page
  setHTML("#llmModels", admin ? llmModelsAdmin(d) : llmModelsTable(d, false));
  const lib = admin && d.library;
  $("#llmLib").classList.toggle("hidden", !lib);
  if (lib) {
    const dirs = lib.dirs || [{dir: lib.dir, node_label: lib.node_label}], same = dirs.every(x => x.dir === dirs[0].dir);
    const where = same ? `<code>${esc(dirs[0].dir)}</code> on ${dirs.map(x => esc(x.node_label)).sort().join(" or ")}`
      : dirs.map(x => `<code>${esc(x.dir)}</code> on ${esc(x.node_label)}`).join(" or ");
    setHTML("#llmLib", `<span class="small muted">To add a model, copy an MLX model folder into ${where}; it appears within a minute.${dirs.length > 1 ? " Copy it to both to run it on both." : ""}
        ${lib.error ? status("critical", lib.error) : lib.scanned ? `Checked ${timeEl(lib.scanned)}.` : "Not checked yet."}</span>
      <button class="btn small quiet" data-llm-rescan>Check now</button>`);
    setHTML("#llmLibProblems", lib.problems.length ? `<h2 class="section-gap">Folders that can't be used yet</h2>
      <table class="table"><thead><tr class="head"><th>Folder</th><th>Server</th><th>What to fix</th></tr></thead><tbody>${lib.problems.map(p =>
        `<tr><td><code>${esc(p.folder)}</code>${p.size ? `<span class="sub">${gbB(p.size)}</span>` : ""}</td><td>${esc(p.node_label || lib.node_label)}</td><td>${esc(p.problem)}</td></tr>`).join("")}</tbody></table>` : "");
  } else setHTML("#llmLibProblems", "");
  // quickstart
  setHTML("#qsKey", d.keys.length
    ? `<p class="muted" style="margin:0">You have ${d.keys.length} key${d.keys.length === 1 ? "" : "s"}${d.keys.some(k => k.expires <= now()) ? ` (${d.keys.filter(k => k.expires <= now()).length} expired)` : ""}. Set one as <code>GPUHUB_API_KEY</code> in your environment, or <button class="link" data-newkey>create another</button>. <a href="#/llm/keys">Manage keys</a></p>`
    : `<p class="muted" style="margin:0">A key identifies you to the API. You see it once, so store it as <code>GPUHUB_API_KEY</code> in your environment.</p>
       <div><button class="btn primary" data-newkey>Create API key</button></div>`);
  renderPlayground(d, cur);
  // keys: admins get the full list with search, filters and one Manage menu per key; everyone else a simple list
  $("#keyBar").classList.toggle("hidden", !admin);
  $("#keyChips").classList.toggle("hidden", !admin);
  $("#keyTtlNote").classList.toggle("hidden", admin);
  if (admin) renderAdminKeys(d);
  else {
    const list = d.keys;
    setHTML("#keyTbl", `<thead><tr class="head"><th>Name</th><th>Key</th><th>Created</th><th>Expires</th><th class="num" title="The most input tokens one request with this key may send">Input limit</th><th class="num" title="Requests of this key that run at the same time; more wait in the key's queue">At once</th><th>Last used</th><th></th></tr></thead><tbody>${
      list.length ? list.map(k => `<tr${k.expires <= now() ? ' class="muted"' : ""}><td><b>${esc(k.name)}</b></td><td><code>${esc(k.prefix)}…</code></td>
        <td>${timeEl(k.created)}</td><td>${keyExpiry(k.expires)}</td><td class="num">${keyInput(k, false)}</td><td class="num">${keyConc(k, false)}</td><td>${k.last_used ? timeEl(k.last_used) : '<span class="muted">Never</span>'}</td>
        <td class="actions"><button class="btn small" data-revoke="${k.id}" data-name="${esc(k.name)}" data-owner="${esc(ME.username)}">Revoke</button></td></tr>`).join("")
        : `<tr><td colspan="8" class="empty">No keys yet. Create one to start calling the API.</td></tr>`}</tbody>`);
    $("#keyTtlNote").textContent = `Keys stop working ${dur(d.key_ttl)} after they are created, unless an admin extends them or removes the expiry. Create a new key before yours expires. `
      + `One request can send up to ${full(d.key_input_default || 70000)} input tokens unless an admin raises the key's input limit; longer requests are refused. `
      + `Each key runs ${d.key_conc_default || 4} requests at once unless an admin raises it; more wait in the key's queue and start, oldest first, as soon as one finishes.`;
  }
  // whose usage: admins pick a user, everyone else sees only their own (set every time - the same page can change accounts)
  if (!admin) USE_USER = "";
  setHTML("#useScope", admin && d.users ? `<label class="scope">Usage for <select id="useUser" aria-label="Whose usage">
      <option value="">Everyone</option>${d.users.map(u => `<option ${u === USE_USER ? "selected" : ""}>${esc(u)}</option>`).join("")}</select></label>` : "Your usage");
}
/* API keys, admins: everyone's keys (or only theirs), searchable, with filter chips and a Manage menu per key */
let KEYS_SCOPE = "all", KEYS_Q = "", KEYS_F = "all", KEYS_SORT = {k: "owner", dir: "asc"};
const KEY_SOON = 3 * 86400;
const keyRaised = k => !!(k.max_input || k.max_concurrent || LLM.user_nodes?.[k.username]);
const KEY_FILTERS = [
  ["all", "All", k => !k.revoked],
  ["soon", "Expiring in 3 days", k => !k.revoked && !keyNever(k.expires) && k.expires > now() && k.expires - now() <= KEY_SOON],
  ["expired", "Expired", k => !k.revoked && !keyNever(k.expires) && k.expires <= now()],
  ["raised", "Changed limits", k => !k.revoked && keyRaised(k)],
  ["unused", "Never used", k => !k.revoked && !k.last_used],
  ["revoked", "Revoked", k => !!k.revoked],
];
const keyFind = id => [...(LLM.all_keys || []), ...LLM.keys.map(k => ({...k, username: ME.username}))].find(k => k.id === id);
function keyExpiryCell(k) {
  if (k.revoked) return `<span class="muted" title="${esc(exact(k.revoked))}">Revoked ${ago(k.revoked)}</span>`;
  if (keyNever(k.expires)) return `<span class="muted">Never</span>`;
  const left = k.expires - now(), t = `title="${esc(exact(k.expires))}"`;
  if (left <= 0) return `<span ${t}>${status("critical", "Expired")}</span>`;
  const txt = left < 86400 ? `in ${Math.max(1, Math.round(left / 3600))} h` : `in ${Math.round(left / 86400)} day${Math.round(left / 86400) === 1 ? "" : "s"}`;
  return left <= KEY_SOON ? `<span ${t}>${status("warning", txt)}</span>` : `<span ${t}>${txt}</span>`;
}
function keyLimitsCell(k) {                 // "Default", or only what differs from the defaults
  const parts = [];
  if (k.max_input) parts.push(`${compact(k.max_input)} tokens`);
  if (k.max_concurrent) parts.push(`${k.max_concurrent} at once`);
  const node = LLM.user_nodes?.[k.username];
  if (node) parts.push(`${node} only`);
  return parts.length ? `<span class="kl-raised">${esc(parts.join(", "))}</span>` : '<span class="muted">Default</span>';
}
function renderAdminKeys(d) {
  const all = d.all_keys || [];
  $$("#keyScope [data-ks]").forEach(b => b.setAttribute("aria-pressed", b.dataset.ks === KEYS_SCOPE));
  $("#keyDefaults").textContent = `New keys: ${Math.round(d.key_ttl / 86400)} days, ${compact(d.key_input_default || 70000)} input tokens per request, ${d.key_conc_default || 4} requests at once`;
  const q = KEYS_Q.trim().toLowerCase();
  const scoped = all.filter(k => (KEYS_SCOPE === "all" || k.username === ME.username)
    && (!q || k.name.toLowerCase().includes(q) || k.username.toLowerCase().includes(q) || (k.prefix || "").toLowerCase().includes(q)));
  setHTML("#keyChips", KEY_FILTERS.map(([id, label, fn]) => {
    const n = scoped.filter(fn).length;
    return `<button type="button" class="kchip${KEYS_F === id ? " on" : ""}${id === "soon" && n ? " warn" : ""}${id === "expired" && n ? " bad" : ""}" data-kf="${id}" aria-pressed="${KEYS_F === id}">${label}<span class="n">${n}</span></button>`;
  }).join(""));
  const rows = scoped.filter(KEY_FILTERS.find(f => f[0] === KEYS_F)[2]);
  const val = {owner: k => k.username.toLowerCase() + "\u0000" + k.name.toLowerCase(), expires: k => k.revoked || k.expires, used: k => k.last_used || 0, name: k => k.name.toLowerCase()}[KEYS_SORT.k];
  rows.sort((a, b) => { const x = val(a), y = val(b); return (x < y ? -1 : x > y ? 1 : 0) * (KEYS_SORT.dir === "asc" ? 1 : -1); });
  const th = (k, label) => {
    const on = KEYS_SORT.k === k, dir = on ? KEYS_SORT.dir : null;
    return `<th ${on ? `aria-sort="${dir === "asc" ? "ascending" : "descending"}"` : ""}><button type="button" class="sort${on ? " on" : ""}" data-ksort="${k}">${label}${sortIcon(dir === "asc" ? "asc" : dir === "desc" ? "desc" : null)}</button></th>`;
  };
  const empty = q ? `No keys match “${esc(KEYS_Q.trim())}”.` : KEYS_F === "all" ? (KEYS_SCOPE === "mine" ? "You have no keys. Create one to start calling the API." : "No keys yet.")
    : `No keys in “${KEY_FILTERS.find(f => f[0] === KEYS_F)[1]}”.`;
  setHTML("#keyTbl", `<thead><tr class="head">${th("name", "Key")}${th("owner", "Owner")}${th("expires", "Expires")}<th class="klim">Limits</th>${th("used", "Last used")}<th class="actions"><span class="sr-only">Actions</span></th></tr></thead><tbody>${
    rows.length ? rows.map(k => `<tr class="${k.revoked ? "muted" : ""}">
      <td class="kname"><b>${esc(k.name)}</b><code class="kpre">${esc(k.prefix)}…</code></td>
      <td>${esc(k.username)}</td><td>${keyExpiryCell(k)}</td><td class="klim">${keyLimitsCell(k)}</td>
      <td>${k.last_used ? timeEl(k.last_used) : '<span class="muted">Never</span>'}</td>
      <td class="actions">${k.revoked ? "" : `<button type="button" class="btn small kmenu-btn" data-kmenu="${k.id}" aria-haspopup="menu" aria-expanded="false">Manage<svg viewBox="0 0 12 12" width="10" height="10" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button>`}</td></tr>`).join("")
      : `<tr><td colspan="6" class="empty">${empty}</td></tr>`}</tbody>`);
}
/** The Manage menu of one key: opens under its button, closes on Escape, a click outside or a choice */
function closeKeyMenu(focus) {
  const m = $("#keyMenu"); if (!m) return;
  const b = $(`[data-kmenu="${m.dataset.key}"]`); m.remove();
  if (b) { b.setAttribute("aria-expanded", "false"); if (focus) b.focus(); }
}
function openKeyMenu(btn) {
  const k = keyFind(+btn.dataset.kmenu); if (!k) return;
  closeKeyMenu();
  btn.scrollIntoView({block: "nearest", inline: "nearest"}); KEY_MENU_AT = Date.now();
  const m = document.createElement("div");
  m.id = "keyMenu"; m.className = "acct-menu key-menu"; m.setAttribute("role", "menu"); m.dataset.key = k.id;
  m.setAttribute("aria-label", `Manage ${k.name}`);
  m.innerHTML = `<div class="km-head"><b>${esc(k.name)}</b><span>${esc(k.username)}, created ${ago(k.created)}</span></div>
    <button role="menuitem" data-extend-key="${k.id}">${keyNever(k.expires) ? "Set an expiry" : "Extend expiry"}</button>
    <button role="menuitem" data-input-key="${k.id}">Input limit<span class="km-v">${compact(k.max_input || LLM.key_input_default || 70000)}</span></button>
    <button role="menuitem" data-conc-key="${k.id}">Requests at once<span class="km-v">${k.max_concurrent || LLM.key_conc_default || 4}</span></button>
    <hr><button role="menuitem" class="km-danger" data-revoke="${k.id}" data-name="${esc(k.name)}" data-owner="${esc(k.username)}">Revoke key</button>`;
  document.body.appendChild(m);
  const r = btn.getBoundingClientRect(), mw = m.offsetWidth, mh = m.offsetHeight;
  const top = r.bottom + 6 + mh > innerHeight - 8 ? r.top - 6 - mh : r.bottom + 6;
  m.style.left = `${Math.max(8, r.right - mw)}px`; m.style.top = `${Math.max(8, top)}px`;
  btn.setAttribute("aria-expanded", "true");
  m.querySelector("button").focus();
  m.addEventListener("keydown", e => {
    const items = [...m.querySelectorAll("button")], i = items.indexOf(document.activeElement);
    if (e.key === "Escape") { e.preventDefault(); closeKeyMenu(true); }
    else if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); items[(i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus(); }
    else if (e.key === "Home" || e.key === "End") { e.preventDefault(); items[e.key === "Home" ? 0 : items.length - 1].focus(); }
    else if (e.key === "Tab") closeKeyMenu(true);        // back on its button, so Tab moves on from there
  });
  m.addEventListener("click", e => {             // run the same actions as before, from the menu
    const b = e.target.closest("button"); if (!b) return;
    closeKeyMenu(true);                          // focus back on Manage first: dialogs return focus to it when they close
    $("section[data-view=llm]").dispatchEvent(new CustomEvent("keyaction", {detail: b}));
  });
}
document.addEventListener("click", e => { if ($("#keyMenu") && !e.target.closest("#keyMenu, [data-kmenu]")) closeKeyMenu(); });
addEventListener("scroll", e => { if (!e.target.closest?.("#keyMenu") && Date.now() - (KEY_MENU_AT || 0) > 300) closeKeyMenu(); }, true);
let KEY_MENU_AT = 0;
addEventListener("resize", () => closeKeyMenu());
/** Stacked bars per time bucket. series: [{label, color, values}] */
function barChart(el, ts, series, {win, bucket, height = 200, label}) {
  const W = el.clientWidth, H = height, P = {l: 44, r: 10, t: 8, b: 22};
  if (W < 160) return;
  const tot = ts.map((_, i) => series.reduce((a, s) => a + s.values[i], 0));
  if (!tot.some(v => v > 0)) { setHTML(el, `<div class="nodata" style="height:${H}px">No requests in this period</div>`); return; }
  const ymax = niceMax(Math.max(...tot) * 1.05);
  const {X, Y, axes} = frame(el, {W, H, P, ymax, fmt: compact, win});
  const bw = Math.max(2, X(win.since + bucket) - X(win.since) - 2);
  let bars = "";
  ts.forEach((t, i) => {
    let base = 0;
    const x = Math.max(P.l, X(t) + 1), w = Math.min(bw, W - P.r - x);
    series.forEach((s, k) => {
      const v = s.values[i]; if (!v) return;
      const y0 = Y(base), y1 = Y(base + v); base += v;
      const h = Math.max(1, y0 - y1 - (k && base > v ? 2 : 0));       // 2px surface gap between stacked segments
      bars += `<rect x="${x.toFixed(1)}" y="${y1.toFixed(1)}" width="${w.toFixed(1)}" height="${h.toFixed(1)}" rx="${Math.min(2, w / 3)}" fill="${s.color}"/>`;
    });
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="${esc(label)}">${axes}${bars}
    <line class="xh" y1="${P.t}" y2="${H - P.b}" stroke="var(--ink-2)" visibility="hidden"/>
    <rect x="${P.l}" y="0" width="${W - P.l - P.r}" height="${H}" fill="transparent"/></svg><div class="tip hidden"></div>`;
  el._html = null;
  hover(el, W, X, ts.map(t => t + bucket / 2), i => {
    const when = bucket >= 86400 ? new Date(ts[i] * 1000).toLocaleDateString([], {weekday: "short", day: "numeric", month: "short"})
      : `${new Date(ts[i] * 1000).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"})} to ${new Date((ts[i] + bucket) * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}`;
    return `<div class="muted">${esc(when)}</div>` + series.slice().reverse().map(s =>
      `<div class="trow"><span class="key" style="background:${s.color}"></span><span class="tv">${full(s.values[i])}</span><span>${esc(s.label)}</span></div>`).join("") +
      (series.length > 1 ? `<div class="trow"><span class="key"></span><span class="tv">${full(tot[i])}</span><span>in total</span></div>` : "");
  });
}
/** Arrow for a sortable header: up/down pair when unsorted, one arrow for the current direction */
const sortIcon = dir => `<svg class="sort-i" viewBox="0 0 10 14" width="10" height="14" aria-hidden="true">${
  dir ? `<path d="${dir === "asc" ? "M5 2 L5 12 M1.5 5.5 L5 2 L8.5 5.5" : "M5 2 L5 12 M1.5 8.5 L5 12 L8.5 8.5"}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`
  : `<path d="M2 5.5 L5 2.5 L8 5.5 M2 8.5 L5 11.5 L8 8.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>`}</svg>`;
/* Usage > Right now: a card per server copy of a model (the load balancer at work) and one for the key queues */
let LIVE_USE = null, LIVE_KEYS_OPEN = null;      // null: open the key list by itself only while something waits
async function loadUseLive() {
  if (!ME || ROUTE !== "llm" || LLM_SUB !== "models" || document.hidden) return;
  try { LIVE_USE = await api("/api/llm/live"); renderUseLive(); } catch (e) { /* the next poll retries */ }
}
setInterval(loadUseLive, 3000);
function slotCells(r) {
  const run = r.running ?? 0, wait = r.waiting ?? 0, cells = [];
  for (let i = 0; i < r.slots; i++) cells.push(`<i class="${i < run ? "run" : ""}"></i>`);
  const extraRun = Math.max(0, run - r.slots);            // more running than slots: shouldn't happen, but show it
  const shownWait = Math.min(wait + extraRun, r.slots);
  if (shownWait) cells.push(`<span class="gap"></span>` + Array(shownWait).fill(`<i class="wait"></i>`).join(""));
  if (wait + extraRun > shownWait) cells.push(`<span class="more">+${wait + extraRun - shownWait}</span>`);
  const label = r.running == null ? "No live count from this server" : `${run} of ${r.slots} slots in use, ${wait} waiting`;
  return `<span class="slots${r.running == null ? " unknown" : ""}" role="img" aria-label="${label}" title="${label}">${cells.join("")}</span>`;
}
function renderUseLive() {
  const box = $("#useLive"), d = LIVE_USE, reps = d?.replicas || [], keys = d?.keys || [], admin = ME.role === "admin";
  box.classList.toggle("hidden", !reps.length && !keys.length);
  if (!reps.length && !keys.length) return;
  const models = new Set(reps.map(r => r.model));
  const cards = reps.map(r => {
    const off = r.state !== "ready" || r.skipped;
    const st = r.standby ? status("idle", "Standby") : r.state !== "ready" ? status("idle", "Loading")
      : r.skipped ? `<span title="${esc(r.reason || "")}">${status("warning", `Skipped until ${new Date(r.until * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}`)}</span>`
      : r.running == null ? status("idle", "No live count") : "";
    return `<article class="lv-card${off ? " off" : ""}">
      <header><b>${esc(r.label)}</b>${models.size > 1 ? `<code class="small muted">${esc(r.model)}</code>` : ""}${st}</header>
      ${slotCells(r)}
      <p class="lv-now"><b>${r.running ?? "–"}</b> of ${r.slots} busy${r.waiting ? ` <span class="lv-wait">${r.waiting} waiting</span>` : ""}</p>
      <p class="small muted">${full(r.last_hour)} answered in the last hour</p></article>`;
  });
  const kwait = keys.reduce((a, k) => a + k.waiting, 0), busy = keys.filter(k => k.running).length;
  const open = LIVE_KEYS_OPEN ?? kwait > 0;
  cards.push(`<article class="lv-card lv-q${kwait ? " busy" : ""}">
    <header><b>${admin ? "Key queues" : "Your key queues"}</b></header>
    <p class="lv-big"><b>${kwait}</b> waiting</p>
    <p class="small muted">${busy ? `${busy} key${busy > 1 ? "s" : ""} running requests` : "No requests running"}</p>
    ${keys.length ? `<button type="button" class="btn small" id="lvKeysBtn" aria-expanded="${open}" aria-controls="lvKeys">${open ? "Hide keys" : "Show keys"}</button>` : ""}</article>`);
  const list = keys.length && open ? `<table class="table lv-keys" id="lvKeys"><thead><tr class="head"><th>Key</th>${admin ? "<th>Owner</th>" : ""}<th>Its slots</th><th class="num">Running</th><th class="num">Waiting</th></tr></thead><tbody>${
    keys.map(k => `<tr><td><b>${esc(k.name)}</b></td>${admin ? `<td>${esc(k.username || "")}</td>` : ""}<td>${slotCells({running: k.running, waiting: k.waiting, slots: k.limit})}</td>
      <td class="num">${k.running} of ${k.limit}</td><td class="num${k.waiting ? " lv-wait" : ""}">${k.waiting}</td></tr>`).join("")}</tbody></table>` : "";
  setHTML("#useLiveBody", `<div class="lv-row">${cards.join("")}</div>${list}`);
}
/* Usage: Overview (4 numbers, one chart, top keys) and Requests (the log, with details in an opened row) */
let USE_TAB = "overview", USE_METRIC = "requests", USE_ALLKEYS = false, USE_RKEY = null, USE_RFAILED = false, USE_OPEN = new Set();
const USE_TOP = 8;
const pct = (a, b) => b ? Math.round(100 * a / b) : 0;
function useTab(t, focus) {
  USE_TAB = t;
  $$("[data-utab]").forEach(b => { const on = b.dataset.utab === t; b.setAttribute("aria-selected", on); b.tabIndex = on ? 0 : -1; if (on && focus) b.focus(); });
  $("#usePaneO").classList.toggle("hidden", t !== "overview");
  $("#usePaneR").classList.toggle("hidden", t !== "requests");
  if (t === "overview") renderUsage();             // the chart needs its width
}
function renderUsage() {
  const u = USE; if (!u || LLM_SUB !== "usage") return;
  const t = u.totals, admin = ME.role === "admin", failPct = t.requests ? 100 * t.errors / t.requests : 0;
  const pctTxt = failPct && failPct < 1 ? "<1%" : `${Math.round(failPct)}%`;
  setHTML("#useTiles", `<div><dt>Requests</dt><dd>${full(t.requests)}</dd>
      <span class="sub">${t.avg_ms != null ? `${(t.avg_ms / 1000).toFixed(1)} s on average` : "&nbsp;"}</span></div>
    <div class="${failPct >= 5 ? "bad" : ""}"><dt>Failed</dt><dd>${t.errors ? pctTxt : "None"}</dd>
      <span class="sub">${t.errors ? `${full(t.errors)} requests <button type="button" class="linkish" data-ufailed>See them</button>` : "&nbsp;"}</span></div>
    <div><dt>Input tokens</dt><dd title="${full(t.input)}">${compact(t.input)}</dd>
      <span class="sub" title="${full(t.cached)} cached. Reuse works on shared prefixes at least 1,568 tokens long (system prompts, documents, chat history).">${pct(t.cached, t.input)}% reused from cache</span></div>
    <div><dt>Output tokens</dt><dd title="${full(t.output)}">${compact(t.output)}</dd>
      <span class="sub">${t.reasoning ? `${pct(t.reasoning, t.output)}% thinking` : "&nbsp;"}</span></div>`);
  if (USE_TAB === "overview") useChart(u);
  // top keys: the largest first, 8 unless "show all"; Requests, Input and Output sort by their header
  $("#useTblH").textContent = "Top keys";
  const rows = u.by_key.slice();
  if (USE_SORT) rows.sort((a, b) => (USE_SORT.dir === "asc" ? 1 : -1) * ((a[USE_SORT.k] || 0) - (b[USE_SORT.k] || 0))
    || a.username.localeCompare(b.username) || a.key_name.localeCompare(b.key_name));
  const shown = USE_ALLKEYS ? rows : rows.slice(0, USE_TOP);
  const sortTh = (k, label) => {
    const on = USE_SORT?.k === k, dir = on ? USE_SORT.dir : null;
    return `<th class="num" ${on ? `aria-sort="${dir === "asc" ? "ascending" : "descending"}"` : ""}><button type="button" class="sort${on ? " on" : ""}" data-usort="${k}"
      title="${on && dir === "desc" ? "Sort least first" : "Sort most first"}">${sortIcon(dir)}${label}</button></th>`;
  };
  setHTML("#useTbl", `<thead><tr class="head">${admin ? "<th>User</th>" : ""}<th>Key</th>${sortTh("requests", "Requests")}<th class="num">Failed</th>${sortTh("input", "Input")}${sortTh("output", "Output")}<th>Last request</th></tr></thead><tbody>${
    shown.length ? shown.map(r => `<tr>${admin ? `<td class="u" title="${esc(r.username)}">${esc(r.username)}</td>` : ""}
      <td class="k"><button type="button" class="linkish" data-ukey="${r.key_id ?? ""}" title="See this key's requests${r.prefix ? ` (${esc(r.prefix)}…)` : ""}">${esc(r.key_name)}</button>${r.revoked ? ' <span class="muted small">revoked</span>' : ""}</td>
      <td class="num">${full(r.requests)}</td>
      <td class="num">${r.errors ? `<span class="${r.errors / r.requests >= .05 ? "bad-ink" : ""}" title="${pct(r.errors, r.requests)}% of its requests">${full(r.errors)}</span>` : '<span class="muted">0</span>'}</td>
      <td class="num" title="${full(r.input)} input tokens, ${full(r.cached)} cached (${pct(r.cached, r.input)}%)">${compact(r.input)}</td>
      <td class="num" title="${full(r.output)} output tokens">${compact(r.output)}</td><td>${timeEl(r.last)}</td></tr>`).join("")
    : `<tr><td colspan="${admin ? 7 : 6}" class="empty">No requests in this period. Pick a longer time range above.</td></tr>`}</tbody>`);
  setHTML("#useMore", rows.length > USE_TOP ? `<button type="button" class="btn small" data-uall>${USE_ALLKEYS ? `Show the top ${USE_TOP}` : `Show all ${rows.length} keys`}</button>` : "");
  renderRequests(u);
}
function useChart(u) {
  const byT = new Map(u.series.map(r => [r.t, r]));
  const anchor = u.series[0]?.t ?? Math.floor(u.now / u.bucket) * u.bucket, ts = [];
  for (let t = anchor - Math.ceil((anchor - u.since) / u.bucket) * u.bucket; t <= u.now; t += u.bucket) ts.push(t);
  const col = k => ts.map(t => byT.get(t)?.[k] || 0);
  const win = {since: ts[0], now: Math.max(u.now, ts[ts.length - 1] + u.bucket), bucket: u.bucket};
  const sub = (a, b) => a.map((v, i) => Math.max(0, v - b[i]));
  const M = {
    requests: {h: "Requests", series: [{label: "answered", color: "var(--s0)", values: sub(col("requests"), col("errors"))}, {label: "failed", color: "var(--s7)", values: col("errors")}]},
    input: {h: "Input tokens", series: [{label: "new", color: "var(--s0)", values: sub(col("input"), col("cached"))}, {label: "cached", color: "color-mix(in srgb, var(--s1) 80%, var(--ink))", values: col("cached")}]},
    output: {h: "Output tokens", series: [{label: "answer", color: "var(--s6)", values: sub(col("output"), col("reasoning"))}, {label: "thinking", color: "var(--s5)", values: col("reasoning")}]},
  }[USE_METRIC];
  $("#useChartH").textContent = M.h;
  $$("#useMetric [data-m]").forEach(b => b.setAttribute("aria-pressed", b.dataset.m === USE_METRIC));
  const series = M.series.filter((s, i) => i === 0 || s.values.some(v => v));     // no empty second series in the legend
  barChart($("#useChart"), ts, series, {win, bucket: u.bucket, height: Math.round(Math.min(420, Math.max(240, innerHeight * .26))), label: `${M.h} over time, ${series.map(s => s.label).join(" and ")}`});
  setHTML("#useLegend", series.length > 1 ? series.map(s => `<span><span class="swatch" style="background:${s.color}"></span>${s.label[0].toUpperCase() + s.label.slice(1)}</span>`).join("") : "");
}
function renderRequests(u) {
  const admin = ME.role === "admin";
  const keyRow = USE_RKEY != null ? u.by_key.find(k => k.key_id === USE_RKEY) : null;
  setHTML("#useRFilter", `<div class="seg small" role="group" aria-label="Which requests">
      <button type="button" data-rf="all" aria-pressed="${!USE_RFAILED}">All</button><button type="button" data-rf="failed" aria-pressed="${USE_RFAILED}">Failed only</button></div>
    ${USE_RKEY != null ? `<span class="chip">Key: ${esc(keyRow?.key_name || USE_RKEY_NAME || "selected key")}<button type="button" data-rkclear aria-label="Show every key's requests">✕</button></span>` : ""}
    <span class="small muted rf-note">${(() => { const h = Math.round((u.detail_secs || 7200) / 3600), kept = `${h} hour${h === 1 ? "" : "s"}`;
      return u.hours === 0 || u.hours * 3600 > (u.detail_secs || 7200) ? `Each request is kept for ${kept}, so this list shows the last ${kept}. The totals and charts cover the whole period.` : `Each request is kept for ${kept}.`; })()}</span>`);
  const res = s => s >= 400 ? status(s === 499 ? "idle" : "critical", s === 499 ? "Cancelled by the caller" : `Error ${s}`) : status("good", "OK");
  const cols = admin ? 8 : 7;
  const detail = r => `<tr class="detail"><td></td><td colspan="${cols - 1}"><dl class="rq-d">
      <div><dt>Call</dt><dd><code>${esc(r.endpoint.replace("/v1/", ""))}</code>${r.stream ? ", streamed" : ""}</dd></div>
      <div><dt>Model</dt><dd><code>${esc(r.model || "–")}</code></dd></div>
      <div><dt>Input</dt><dd>${full(r.prompt_tokens)} tokens, ${full(r.cached_tokens)} cached</dd></div>
      <div><dt>Output</dt><dd>${full(r.completion_tokens)} tokens${r.reasoning_tokens != null ? `, ${full(r.reasoning_tokens)} thinking` : ""}</dd></div>
      <div><dt>Waited in the key's queue</dt><dd>${r.queued_ms ? `${(r.queued_ms / 1000).toFixed(1)} s` : "No"}</dd></div>
      <div><dt>Exact time</dt><dd>${esc(exact(r.ts))}</dd></div></dl></td></tr>`;
  setHTML("#useRecent", `<thead><tr class="head"><th class="x"><span class="sr-only">Details</span></th><th>When</th>${admin ? "<th>User</th>" : ""}<th>Key</th><th>Served by</th><th class="num">Tokens in → out</th><th class="num">Time</th><th>Result</th></tr></thead><tbody>${
    u.recent.length ? u.recent.map(r => {
      const id = `${r.ts}-${r.key_name}-${r.ms}`, open = USE_OPEN.has(id);
      return `<tr class="rq${open ? " open" : ""}"><td class="x"><button type="button" class="rq-x" data-ropen="${esc(id)}" aria-expanded="${open}" aria-label="Details">${open ? "▾" : "▸"}</button></td>
      <td>${timeEl(r.ts)}</td>${admin ? `<td>${esc(r.username)}</td>` : ""}<td>${esc(r.key_name)}</td>
      <td>${r.node ? esc(u.node_labels?.[r.node] || r.node) : '<span class="muted" title="Not answered by a model server">–</span>'}</td>
      <td class="num" title="${full(r.prompt_tokens)} in, ${full(r.completion_tokens)} out">${compact(r.prompt_tokens)} → ${compact(r.completion_tokens)}</td>
      <td class="num">${(r.ms / 1000).toFixed(1)} s${r.queued_ms ? ' <span class="q-dot" title="Waited in the key\'s queue first">queued</span>' : ""}</td><td>${res(r.status)}</td></tr>${open ? detail(r) : ""}`;
    }).join("") : `<tr><td colspan="${cols}" class="empty">${USE_RFAILED ? "No failed requests in this period." : "No requests in this period."}${USE_RFAILED || USE_RKEY != null ? " Clear the filters to see more." : ""}</td></tr>`}</tbody>`);
  const total = u.recent_total ?? 0, per = u.recent_per || 25, pages = Math.max(1, Math.ceil(total / per)), first = (u.recent_page || 0) * per;
  setHTML("#usePager", total > per ? `<span class="small muted">${first + 1}–${Math.min(first + per, total)} of ${full(total)}</span>
    <div class="row"><button class="btn small" data-rpage="prev" ${first === 0 ? "disabled" : ""}>Previous</button>
      <span class="small">Page ${first / per + 1} of ${pages}</span>
      <button class="btn small" data-rpage="next" ${first / per >= pages - 1 ? "disabled" : ""}>Next</button></div>` : "");
  if (first > 0 && !u.recent.length) { USE_RPAGE = pages - 1; loadLLM(true); }   // fewer requests now (period changed)
}
let USE_RKEY_NAME = "";
$("#usePager").addEventListener("click", e => {
  const b = e.target.closest("[data-rpage]"); if (!b) return;
  USE_RPAGE = Math.max(0, USE_RPAGE + (b.dataset.rpage === "next" ? 1 : -1)); loadLLM(true);
});
const keyNever = ts => !!LLM?.key_never && ts >= LLM.key_never;
function keyExpiry(ts) {             // "in 13 d", warning in the last 2 days, "Expired" after
  if (!ts) return "–";
  if (keyNever(ts)) return "Never";
  const left = ts - now(), t = `title="${esc(exact(ts))}"`;
  if (left <= 0) return `<span ${t}>${status("critical", "Expired")}</span>`;
  return left < 2 * 86400 ? `<span ${t}>${status("warning", `in ${dur(left)}`)}</span>` : `<span ${t}>in ${dur(left)}</span>`;
}
/** Input limit cell: tokens one request may send; admins get a Change button */
function keyInput(k, admin) {
  const def = LLM.key_input_default || 70000, v = k.max_input || def;
  const tip = `${full(v)} input tokens per request${k.max_input ? `, raised from the default ${full(def)}` : " (the default)"}`;
  const val = admin ? `<button type="button" class="lim-btn${k.max_input ? " raised" : ""}" data-input-key="${k.id}" title="${tip}. Click to change." aria-label="Input limit of ${esc(k.name)}: ${tip}. Change">${compact(v)}</button>`
    : `<span class="${k.max_input ? "raised" : ""}" title="${tip}">${compact(v)}</span>`;
  return val + (k.max_input ? '<span class="sub">raised</span>' : "");
}
/** At once cell: requests of the key that run at the same time; admins get a Change button */
function keyConc(k, admin) {
  const def = LLM.key_conc_default || 4, v = k.max_concurrent || def;
  const tip = `${v} request${v === 1 ? "" : "s"} at once${k.max_concurrent ? `, changed from the default ${def}` : " (the default)"}; more wait in the key's queue`;
  const val = admin ? `<button type="button" class="lim-btn${k.max_concurrent ? " raised" : ""}" data-conc-key="${k.id}" title="${tip}. Click to change." aria-label="Requests at once for ${esc(k.name)}: ${tip}. Change">${v}</button>`
    : `<span class="${k.max_concurrent ? "raised" : ""}" title="${tip}">${v}</span>`;
  return val + (k.max_concurrent ? `<span class="sub">${v > def ? "raised" : "lowered"}</span>` : "");
}
function concDialog(k) {                // admins: requests of one key that run at once (key_conc_min..key_conc_max)
  const def = LLM.key_conc_default || 4, lo = LLM.key_conc_min || 1, hi = LLM.key_conc_max || 16;
  let v = Math.min(hi, Math.max(lo, k.max_concurrent || def));
  openModal(`<h2 id="modalTitle">Requests at once for “${esc(k.name)}”</h2>
    <p style="margin:0">Owned by <b>${esc(k.username)}</b>. Extra requests are never refused: they wait in this key's queue and start, oldest first, as soon as one of its requests finishes.</p>
    <form id="ccForm" class="stack">
      <div class="cc-read"><span class="cc-n" id="ccN"></span><span id="ccWord"></span></div>
      <div class="cc-cells" id="ccCells" role="slider" tabindex="0" autofocus aria-label="Requests at once" aria-valuemin="${lo}" aria-valuemax="${hi}">${
        Array.from({length: hi}, (_, i) => `<button type="button" tabindex="-1" data-cc="${i + 1}" aria-hidden="true"><span>${i + 1}</span></button>`).join("")}</div>
      <div class="cc-scale" aria-hidden="true"><span style="left:${100 * (def - 0.5) / hi}%">Default</span>${hi >= 16 ? `<span style="left:${100 * 7.5 / hi}%">One Mac Studio full</span>` : ""}</div>
      <p class="small muted" style="margin:0" id="ccNote"></p>
      <p class="form-msg err" id="ccErr" role="alert"></p>
      <div class="foot">${k.max_concurrent ? '<button type="button" class="btn" id="ccReset" style="margin-right:auto">Reset to default</button>' : ""}<button type="button" class="btn" data-close>Cancel</button><button class="btn primary" id="ccGo">Save</button></div></form>`, () => {
    const cells = $("#ccCells");
    const show = () => {
      $$("#ccCells [data-cc]").forEach(b => b.classList.toggle("on", +b.dataset.cc <= v));
      $("#ccN").textContent = v; $("#ccWord").textContent = v === 1 ? " request at once" : " requests at once";
      cells.setAttribute("aria-valuenow", v); cells.setAttribute("aria-valuetext", `${v} at once`);
      $("#ccNote").textContent = `Request ${v + 1} and later wait in the queue.` + (v > 8 ? " Above 8, this key alone can fill a whole Mac Studio while others wait." : "")
        + (v === def ? " This is the default." : "");
    };
    let drag = false;
    const at = e => { const b = document.elementFromPoint(e.clientX, e.clientY)?.closest("[data-cc]"); if (b) { v = +b.dataset.cc; show(); } };
    cells.onpointerdown = e => { drag = true; cells.setPointerCapture(e.pointerId); at(e); cells.focus(); };
    cells.onpointermove = e => drag && at(e);
    cells.onpointerup = () => drag = false;
    cells.onkeydown = e => {
      const d = {ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1}[e.key];
      if (d) v = Math.min(hi, Math.max(lo, v + d)); else if (e.key === "Home") v = lo; else if (e.key === "End") v = hi; else return;
      e.preventDefault(); show();
    };
    const save = async body => {
      const go = $("#ccGo"); go.disabled = true;
      try { toast((await api(`/api/llm/keys/${k.id}/concurrency`, body)).message); closeModal(); loadLLM(); }
      catch (err) { $("#ccErr").textContent = err.message; go.disabled = false; }
    };
    if ($("#ccReset")) $("#ccReset").onclick = () => save({max_concurrent: null});
    $("#ccForm").onsubmit = e => { e.preventDefault(); save({max_concurrent: v}); };
    show();
  });
}
function inputLimitDialog(k) {           // admins: input tokens per request for one key, between key_input_min and key_input_max
  const def = LLM.key_input_default || 70000, lo = LLM.key_input_min || 1000, hi = LLM.key_input_max || 131072;
  const val = k.max_input || def;
  const presets = [[def, "Default"], ...(hi > 96000 && def < 96000 ? [[96000, ""]] : []), [hi, "Most"]].filter(([v], i, a) => a.findIndex(x => x[0] === v) === i);
  openModal(`<h2 id="modalTitle">Input limit for “${esc(k.name)}”</h2>
    <p style="margin:0">Owned by <b>${esc(k.username)}</b>. A request with more input tokens than this is refused before it reaches the model.</p>
    <form id="ilForm" class="stack">
      <div class="seg il-presets" role="group" aria-label="Common limits">${presets.map(([v, l]) =>
        `<button type="button" data-il="${v}"><b>${compact(v)}</b>${l ? ` <span class="il-tag">${l}</span>` : ""}</button>`).join("")}</div>
      <label class="field">Input tokens per request
        <input id="ilVal" type="number" inputmode="numeric" min="${lo}" max="${hi}" step="1000" required autofocus value="${val}">
        <span class="hint small">Between ${full(lo)} and ${full(hi)}, the longest context the model is served with.</span></label>
      <div class="il-meter" aria-hidden="true"><span class="il-in"></span></div>
      <p class="small muted" style="margin:0" id="ilRoom"></p>
      <p class="form-msg err" id="ilErr" role="alert"></p>
      <div class="foot">${k.max_input ? '<button type="button" class="btn" id="ilReset" style="margin-right:auto">Reset to default</button>' : ""}<button type="button" class="btn" data-close>Cancel</button><button class="btn primary" id="ilGo">Save limit</button></div></form>`, () => {
    const f = $("#ilForm"), inp = $("#ilVal");
    const show = () => {
      const v = +inp.value, ok = Number.isInteger(v) && v >= lo && v <= hi;
      $$("[data-il]").forEach(b => b.setAttribute("aria-pressed", +b.dataset.il === v));
      $(".il-meter .il-in").style.width = `${ok ? 100 * v / hi : 0}%`;
      $("#ilRoom").textContent = !ok ? "" : v >= hi ? "Input and output share the model's context, so a request this long leaves almost no room for the answer."
        : `A request this long still leaves room for about ${compact(hi - v)} output tokens.`;
      $("#ilGo").disabled = !ok;
      $("#ilErr").textContent = inp.value && !ok ? `Choose a whole number between ${full(lo)} and ${full(hi)}.` : "";
    };
    $$("[data-il]").forEach(b => b.onclick = () => { inp.value = b.dataset.il; show(); });
    inp.oninput = show;
    const save = async body => {
      const go = $("#ilGo"); go.disabled = true;
      try { toast((await api(`/api/llm/keys/${k.id}/input-limit`, body)).message); closeModal(); loadLLM(); }
      catch (err) { $("#ilErr").textContent = err.message; go.disabled = false; }
    };
    if ($("#ilReset")) $("#ilReset").onclick = () => save({max_input: null});
    f.onsubmit = e => { e.preventDefault(); save({max_input: +inp.value}); };
    show();
  });
}
function extendKeyDialog(k) {            // admins: add 1–14 days to a key (from its expiry, or from now if expired)
  const never = keyNever(k.expires);     // already never expires: the days then count from now and put an expiry back
  const base = never ? now() : Math.max(k.expires || now(), now()), expired = (k.expires || 0) <= now();
  const cap = LLM.key_max_extend || 365, room = Math.floor((now() + cap * 86400 - base) / 86400);
  const max = Math.min(LLM.key_extend_step || 14, room);
  let days = Math.min(7, max), forever = !never && max < 1;
  const at = d => new Date((base + d * 86400) * 1000);
  const fmt = (d, o) => at(d).toLocaleString([], o);
  const cells = Array.from({length: Math.max(max, 0)}, (_, i) => {
    const d = i + 1, dt = at(d), first = d === 1 || dt.getDate() === 1;
    return `<span class="dp-day${dt.getDay() === 1 && d > 1 ? " wk" : ""}" data-d="${d}">
      <span class="dp-mon">${first ? esc(fmt(d, {month: "short"})) : ""}</span>
      <span class="dp-num">${dt.getDate()}</span><span class="dp-wd">${esc(fmt(d, {weekday: "narrow"}))}</span></span>`;
  }).join("");
  openModal(`<h2 id="modalTitle">${never ? "Set expiry for" : "Extend"} “${esc(k.name)}”</h2>
    <p style="margin:0">Owned by <b>${esc(k.username)}</b>. ${expired ? `${status("critical", "Expired")} ${esc(exact(k.expires))}. Extending turns it back on from now.` : never ? "It <b>never expires</b>." : `Works until <b>${esc(exact(k.expires))}</b>.`}</p>
    <form id="ekForm" class="stack">
      ${never || max < 1 ? "" : `<div class="seg ek-mode" role="group" aria-label="New validity"><button type="button" data-ek-mode="days">Add days</button><button type="button" data-ek-mode="never">Never expires</button></div>`}
      ${max >= 1 ? `<div class="stack" id="ekDaysBox">
      <div class="dp-head"><span id="ekLbl">Pick the new last day</span><span class="dp-out" aria-hidden="true"><b id="ekDays"></b> <span id="ekNew" class="muted"></span></span></div>
      <div class="dp" id="ekPick" role="slider" tabindex="0" autofocus aria-labelledby="ekLbl" aria-valuemin="1" aria-valuemax="${max}" style="--n:${max}">${cells}</div>
      <p class="small muted" style="margin:0">Click or drag across the days, or use the arrow keys. Up to ${max} day${max === 1 ? "" : "s"} at a time.</p></div>` : ""}
      ${never ? "" : `<p id="ekNeverBox" style="margin:0">The key keeps working until someone revokes it or an admin sets an expiry again. No expiry reminders are sent for it.</p>`}
      <p class="form-msg err" id="ekErr" role="alert"></p>
      <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary" id="ekGo"></button></div></form>`, () => {
    const f = $("#ekForm");
    const pick = $("#ekPick"), all = pick ? [...pick.children] : [];
    const show = () => {
      $$("[data-ek-mode]").forEach(b => b.setAttribute("aria-pressed", (b.dataset.ekMode === "never") === forever));
      $("#ekDaysBox")?.classList.toggle("hidden", forever); $("#ekNeverBox")?.classList.toggle("hidden", !forever);
      if (forever) { $("#ekGo").textContent = "Remove expiry"; return; }
      const n = `${days} day${days === 1 ? "" : "s"}`, until = fmt(days, {weekday: "short", day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit"});
      all.forEach((c, i) => { c.classList.toggle("on", i < days); c.classList.toggle("end", i === days - 1); });
      $("#ekDays").textContent = `+${n}`; $("#ekNew").textContent = `until ${until}`;
      $("#ekGo").textContent = never ? `Expire in ${n}` : `Extend by ${n}`;
      pick.setAttribute("aria-valuenow", days); pick.setAttribute("aria-valuetext", `${n}, until ${until}`);
    };
    const set = d => { d = Math.max(1, Math.min(max, d)); if (d !== days) { days = d; show(); } };
    const fromPt = (x, y) => {           // nearest day to the pointer (rows wrap on small screens), so gaps and edges still pick a day
      let best = 1, dist = Infinity;
      all.forEach((c, i) => { const r = c.getBoundingClientRect(), dx = x - (r.left + r.width / 2), dy = (y - (r.top + r.height / 2)) * 3, m = dx * dx + dy * dy;
        if (m < dist) { dist = m; best = i + 1; } });
      return best;
    };
    $$("[data-ek-mode]").forEach(b => b.onclick = () => { forever = b.dataset.ekMode === "never"; $("#ekErr").textContent = ""; show(); });
    if (pick) {
    pick.addEventListener("pointerdown", e => { e.preventDefault(); pick.focus(); pick.setPointerCapture(e.pointerId); pick.classList.add("drag"); set(fromPt(e.clientX, e.clientY)); });
    pick.addEventListener("pointermove", e => { if (pick.hasPointerCapture(e.pointerId)) set(fromPt(e.clientX, e.clientY)); });
    const stop = e => { pick.classList.remove("drag"); if (pick.hasPointerCapture(e.pointerId)) pick.releasePointerCapture(e.pointerId); };
    pick.addEventListener("pointerup", stop); pick.addEventListener("pointercancel", stop);
    pick.addEventListener("keydown", e => {
      const step = {ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1, PageUp: 7, PageDown: -7}[e.key];
      if (step) set(days + step); else if (e.key === "Home") set(1); else if (e.key === "End") set(max); else return;
      e.preventDefault();
    });
    }
    f.onsubmit = async e => {
      e.preventDefault(); const go = $("#ekGo"); go.disabled = true;
      try { toast((await api(`/api/llm/keys/${k.id}/extend`, forever ? {never: true} : never ? {days, from_never: true} : {days})).message); closeModal(); loadLLM(); }
      catch (err) { $("#ekErr").textContent = err.message; go.disabled = false; }
    };
    show();
  });
}
function newKeyDialog() {
  openModal(`<h2 id="modalTitle">Create API key</h2>
    <form id="nkForm" class="stack"><label class="field">Name<input id="nkName" maxlength="60" placeholder="For example: rag-notebook" autocomplete="off" autofocus>
      <span class="hint small">Helps you tell keys apart in the usage numbers.</span></label>
    <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Create key</button></div></form>`, () => {
    $("#nkForm").onsubmit = async e => {
      e.preventDefault();
      try {
        const d = await api("/api/llm/keys", {name: $("#nkName").value});
        openModal(`<h2 id="modalTitle">Save your key</h2>
          <p style="margin:0">Copy “${esc(d.name)}” now and keep it somewhere safe. <b>You won’t be able to see it again.</b> If you lose it, create a new one.</p>
          <div class="newkey"><code>${esc(d.key)}</code><button class="btn primary" id="copyKey">Copy</button></div>
          <p class="small muted" style="margin:0">Use it as an environment variable: <code>export GPUHUB_API_KEY=…</code></p>
          <p class="small" style="margin:0">It works until <b>${esc(exact(d.expires))}</b>, then calls with it fail. Create a new key before then.</p>
          <div class="foot"><button class="btn" data-close>Done</button></div>`,
          () => { if ($("#pgKey")) { $("#pgKey").value = d.key; sessionStorage.setItem("gpuhub.pgKey", d.key); }   // ready to try in the Quickstart
            $("#copyKey").onclick = () => copyText(d.key).then(() => { toast("Key copied"); $("#copyKey").textContent = "Copied"; }, () => {}); });
        loadLLM();
      } catch (err) { toast(err.message, true); }
    };
  });
}
$("section[data-view=llm]").addEventListener("click", async e => {
  const c = e.target.closest("[data-copy]");
  if (c) { copyText(c.dataset.copy).then(() => toast(`${c.dataset.what} copied`), () => {}); return; }
  if (e.target.closest("[data-newkey]") || e.target.id === "newKeyBtn") return newKeyDialog();
  const lt = e.target.closest("[data-lb-toggle]");
  if (lt) return lbToggle(lt.dataset.lbToggle, lt);
  const km = e.target.closest("[data-kmenu]");
  if (km) { return $("#keyMenu")?.dataset.key === km.dataset.kmenu ? closeKeyMenu() : openKeyMenu(km); }
  const kf = e.target.closest("[data-kf]");
  if (kf) { KEYS_F = kf.dataset.kf; return renderAdminKeys(LLM); }
  const ksc = e.target.closest("[data-ks]");
  if (ksc) { KEYS_SCOPE = ksc.dataset.ks; return renderAdminKeys(LLM); }
  const kso = e.target.closest("[data-ksort]");
  if (kso) {
    const k = kso.dataset.ksort;
    KEYS_SORT = {k, dir: KEYS_SORT.k === k ? (KEYS_SORT.dir === "asc" ? "desc" : "asc") : (k === "used" ? "desc" : "asc")};
    renderAdminKeys(LLM); return $(`[data-ksort="${k}"]`)?.focus();
  }
  return keyAction(e.target);
});
$("section[data-view=llm]").addEventListener("keyaction", e => keyAction(e.detail));
$("#keyQ").addEventListener("input", e => { KEYS_Q = e.target.value; renderAdminKeys(LLM); });
async function keyAction(target) {
  const e = {target};
  const ek = e.target.closest("[data-extend-key]");
  if (ek) { const id = +ek.dataset.extendKey; return extendKeyDialog(keyFind(id)); }
  const ik = e.target.closest("[data-input-key]");
  if (ik) { const id = +ik.dataset.inputKey; return inputLimitDialog(keyFind(id)); }
  const cc = e.target.closest("[data-conc-key]");
  if (cc) { const id = +cc.dataset.concKey; return concDialog(keyFind(id)); }
  const rv = e.target.closest("[data-revoke]");
  if (rv) {
    const other = rv.dataset.owner !== ME.username;
    if (!await confirmDialog({title: `Revoke “${rv.dataset.name}”?`, danger: true, confirm: "Revoke key",
      body: `<p>Programs using this key${other ? ` (owned by ${esc(rv.dataset.owner)})` : ""} get a 401 error from now on. Its usage history is kept.</p>`})) return;
    try { toast((await api(`/api/llm/keys/${rv.dataset.revoke}/revoke`, {})).message); } catch (err) { toast(err.message, true); }
    return loadLLM();
  }
  const id = e.target.id;
  const sm = e.target.closest("[data-snip-model]");
  if (sm) { SNIP_MODEL = sm.dataset.snipModel; renderLLM(); return $(`#pgModel [data-snip-model="${CSS.escape(SNIP_MODEL)}"]`)?.focus(); }
  const tk = e.target.closest("[data-think]");
  if (tk) { THINK[SNIP_MODEL] = tk.dataset.think; renderLLM(); return $(`#pgThink [data-think="${tk.dataset.think}"]`)?.focus(); }
  const go = e.target.closest("[data-llm-start], [data-llm-stop]");
  if (go) {
    const bid = go.dataset.llmStart || go.dataset.llmStop, m = LLM.models.find(x => x.id === bid), stop = !!go.dataset.llmStop;
    if (stop && !await confirmDialog({title: `Stop ${m.model}?`, danger: true, confirm: "Stop model",
      body: `<p>Programs calling <code>${esc(m.model)}</code> get errors until it is started again, which takes a few minutes.${m.gpu_mib ? ` This frees ${gb(m.gpu_mib)} on ${esc(m.node_label)}.` : ""}</p>`})) return;
    go.disabled = true;
    try { toast((await api(`/api/llm/${stop ? "stop" : "start"}`, {id: bid})).message); } catch (err) { toast(err.message, true); }
    return loadLLM();
  }
  if (e.target.closest("[data-llm-rescan]")) {
    e.target.disabled = true;
    try { toast((await api("/api/llm/rescan", {})).message); } catch (err) { toast(err.message, true); }
    return loadLLM();
  }
  const rn = e.target.closest("[data-llm-rename]");
  if (rn) {
    const m = LLM.models.find(x => x.id === rn.dataset.llmRename);
    openModal(`<h2 id="modalTitle">Rename ${esc(m.model)}</h2>
      <form id="lrForm" class="stack"><label class="field">Name used in <code>model=</code>
        <input id="lrName" maxlength="80" value="${esc(m.model)}" autocomplete="off" spellcheck="false" autofocus>
        <span class="hint small">Letters, digits, “.”, “_”, “-”, “:” and “/”. The folder <code>${esc(m.folder)}</code> isn't renamed.</span></label>
        <p class="small muted" style="margin:0">Programs using <code>${esc(m.model)}</code> get “model not found” errors after this, until they switch to the new name. Past usage stays under the old name.</p>
        <p class="form-msg err" id="lrErr" role="alert"></p>
        <div class="foot"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Rename model</button></div></form>`, () => {
      $("#lrName").select();
      $("#lrForm").onsubmit = async ev => {
        ev.preventDefault();
        try { toast((await api("/api/llm/rename", {id: m.id, name: $("#lrName").value})).message); closeModal(); loadLLM(); }
        catch (err) { $("#lrErr").textContent = err.message; }
      };
    });
    return;
  }
  const lg = e.target.closest("[data-llm-logs]");
  if (lg) {
    const m = LLM.models.find(x => x.id === lg.dataset.llmLogs);
    const d = await api(`/api/llm/logs?id=${encodeURIComponent(m.id)}`).catch(err => ({log: err.message}));
    openModal(`<h2 id="modalTitle">Server log: ${esc(m.model)} on ${esc(m.node_label)}</h2><pre class="logbox">${esc(d.log)}</pre>
      <div class="foot"><button class="btn" data-close>Close</button></div>`);
    $("#modalBody").classList.add("wide");
    const box = $("#modalBody .logbox"); box.scrollTop = box.scrollHeight;
    return;
  }
  const r = e.target.closest("#useRange [data-h]");
  if (r) { USE_RPAGE = 0; USE_HOURS = +r.dataset.h; $$("#useRange button").forEach(x => x.setAttribute("aria-pressed", x === r)); return loadLLM(true); }
  const ut = e.target.closest("[data-utab]");
  if (ut) return useTab(ut.dataset.utab);
  const um = e.target.closest("#useMetric [data-m]");
  if (um) { USE_METRIC = um.dataset.m; return useChart(USE); }
  if (e.target.closest("[data-uall]")) { USE_ALLKEYS = !USE_ALLKEYS; return renderUsage(); }
  if (e.target.closest("#lvKeysBtn")) { LIVE_KEYS_OPEN = !(LIVE_KEYS_OPEN ?? $("#lvKeysBtn").getAttribute("aria-expanded") === "true"); renderUseLive(); return $("#lvKeysBtn")?.focus(); }
  const uk = e.target.closest("[data-ukey]");
  if (uk && uk.dataset.ukey) { USE_RKEY = +uk.dataset.ukey; USE_RKEY_NAME = uk.textContent; USE_RFAILED = false; USE_RPAGE = 0; useTab("requests"); return loadLLM(true); }
  if (e.target.closest("[data-ufailed]")) { USE_RFAILED = true; USE_RKEY = null; USE_RPAGE = 0; useTab("requests"); return loadLLM(true); }
  const rf = e.target.closest("[data-rf]");
  if (rf) { USE_RFAILED = rf.dataset.rf === "failed"; USE_RPAGE = 0; return loadLLM(true); }
  if (e.target.closest("[data-rkclear]")) { USE_RKEY = null; USE_RPAGE = 0; return loadLLM(true); }
  const ro = e.target.closest("[data-ropen]");
  if (ro) { const id = ro.dataset.ropen; USE_OPEN.has(id) ? USE_OPEN.delete(id) : USE_OPEN.add(id); renderRequests(USE); return $(`[data-ropen="${CSS.escape(id)}"]`)?.focus(); }
  const so = e.target.closest("#useTbl [data-usort]");
  if (so) {                          // first click: most first; again: least first
    const k = so.dataset.usort;
    USE_SORT = {k, dir: USE_SORT?.k === k && USE_SORT.dir === "desc" ? "asc" : "desc"};
    renderUsage(); $(`#useTbl [data-usort="${k}"]`)?.focus(); return;
  }
}
$("section[data-view=llm]").addEventListener("keydown", e => {     // arrow keys move between the Overview and Requests tabs
  const b = e.target.closest("[data-utab]"); if (!b || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
  e.preventDefault(); useTab(b.dataset.utab === "overview" ? "requests" : "overview", true);
});
$("section[data-view=llm]").addEventListener("change", async e => {
  const ln = e.target.closest("[data-lb-node]");
  if (ln) {
    try { toast((await api("/api/llm/lb", {model: ln.dataset.lbNode, enabled: false, node: ln.value})).message); } catch (err) { toast(err.message, true); }
    await loadLLM(); return $(`[data-lb-node="${CSS.escape(ln.dataset.lbNode)}"]`)?.focus();
  }
  if (e.target.id === "useUser") { USE_USER = e.target.value; USE_RPAGE = 0; USE_RKEY = null; loadLLM(true); }
});
