"use strict";
// Lulzycast settings page. No framework: h() builds DOM nodes, every
// text goes through textContent (never innerHTML), so names/logs can't inject markup.

const $app = document.getElementById("app");
let CSRF = null, HOST = "", TAB = "status";
let orig = null, draft = null, status = null, pending = null, REV = null;
let timer = null, modalOpen = false;
const TRACKS = ["mp2", "ac3", "aac"];
const TRACK_LABEL = { mp2: "MP2 (set-top boxes)", ac3: "AC-3", aac: "AAC (copied from source)" };

// ------------------------------------------------------------------ helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const clone = (o) => JSON.parse(JSON.stringify(o));
const isDirty = () => JSON.stringify(orig) !== JSON.stringify(draft);
const getp = (o, p) => p.split(".").reduce((x, k) => (x == null ? undefined : x[k]), o);
function setp(o, p, v) {
  const ks = p.split(".");
  let x = o;
  for (const k of ks.slice(0, -1)) { if (x[k] == null || typeof x[k] !== "object") x[k] = {}; x = x[k]; }
  const last = ks[ks.length - 1];
  if (v === undefined) delete x[last]; else x[last] = v;
}
const mbps = (b) => (b ? (b / 1e6).toFixed(b % 100000 ? 2 : 1) + " Mb/s" : "–");
const ago = (t) => { const s = Math.max(0, Math.round(Date.now() / 1000 - t)); return s < 90 ? s + " s ago" : Math.round(s / 60) + " min ago"; };

async function api(method, path, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  if (method !== "GET" && CSRF) opt.headers["X-CSRF"] = CSRF;
  const r = await fetch(path, opt);
  if (r.status === 401) { showLogin(); throw new Error("login required"); }
  let d;
  try { d = await r.json(); } catch { d = { error: "HTTP " + r.status }; }
  if (!r.ok && d.error) throw new Error(d.error);
  return d;
}

function toast(text, bad) {
  const t = h("div", { class: "toast" + (bad ? " bad" : "") }, text);
  document.body.append(t);
  setTimeout(() => t.remove(), bad ? 7000 : 3500);
}

function modal(title, body, buttons) {
  modalOpen = true;
  const bg = h("div", { class: "modal-bg" });
  const close = () => { bg.remove(); modalOpen = false; };
  const btns = (buttons || [{ label: "Close" }]).map((b) =>
    h("button", { class: "b" + (b.primary ? " primary" : "") + (b.danger ? " danger" : ""),
      onclick: async (e) => { if (b.onclick) { e.target.disabled = true; try { if ((await b.onclick(close)) === false) e.target.disabled = false; } catch (err) { e.target.disabled = false; toast(err.message, true); } } else close(); } }, b.label));
  bg.append(h("div", { class: "modal" }, h("h2", {}, title), body, h("div", { class: "row", style: "justify-content:flex-end;margin-top:14px" }, btns)));
  bg.addEventListener("click", (e) => { if (e.target === bg && !buttons) close(); });
  document.body.append(bg);
  return close;
}

// ------------------------------------------------------------------ fields
// Every input writes straight into `draft` and refreshes the save bar.
function field(obj, path, label, o = {}) {
  const cur = getp(obj, path);
  const hint = o.hint ? h("span", { class: "hint" }, o.hint) : null;
  const done = () => { updateSavebar(); if (o.after) o.after(); };
  let input;
  if (o.type === "bool") {
    const def = o.def !== undefined ? o.def : false;
    const wasUnset = cur === undefined;
    // back to the default on a key that wasn't set: remove it again, so the
    // config (and the channel's restart fingerprint) doesn't change for nothing
    return h("label", { class: "chk" + (o.wide ? " wide" : "") },
      h("input", { type: "checkbox", checked: wasUnset ? def : !!cur,
        onchange: (e) => { setp(obj, path, wasUnset && e.target.checked === def ? undefined : e.target.checked); done(); } }), label);
  }
  if (o.type === "lines") {
    input = h("textarea", { rows: o.rows || 2, placeholder: o.placeholder || "", spellcheck: "false",
      oninput: (e) => { const v = e.target.value.split("\n").map((s) => s.trim()).filter(Boolean); setp(obj, path, v.length ? v : undefined); done(); } });
    input.value = (cur || []).join("\n");
  } else if (o.type === "mbps") {
    input = h("input", { type: "number", step: "0.1", min: "0.5", value: cur ? cur / 1e6 : "",
      oninput: (e) => { const v = parseFloat(e.target.value); setp(obj, path, isNaN(v) ? undefined : Math.round(v * 1e6)); done(); } });
  } else if (o.type === "db") {
    // audio level in dB (decimals allowed); empty removes the key (= inherit / 0 dB)
    input = h("input", { type: "number", step: "0.5", min: "-30", max: "12", value: cur ?? "", placeholder: o.placeholder || "0",
      oninput: (e) => { const v = parseFloat(e.target.value); setp(obj, path, isNaN(v) ? undefined : v); done(); } });
  } else if (o.type === "number") {
    input = h("input", { type: "number", value: cur ?? "", placeholder: o.placeholder || "",
      oninput: (e) => { const v = parseInt(e.target.value, 10); setp(obj, path, isNaN(v) ? undefined : v); done(); } });
  } else if (o.type === "select") {
    // options: "value" or ["value", "label"]; value "" removes the key; "true"/"false" are stored as booleans
    const toVal = (v) => (v === "" ? undefined : v === "true" ? true : v === "false" ? false : v);
    input = h("select", { onchange: (e) => { setp(obj, path, toVal(e.target.value)); done(); } },
      o.options.map((x) => { const [v, l] = Array.isArray(x) ? x : [x, x];
        return h("option", { value: v, selected: v === String(cur ?? "") ? "selected" : null }, l); }));
  } else {
    input = h("input", { type: o.type === "password" ? "password" : "text", value: cur ?? "", placeholder: o.placeholder || "",
      readonly: o.readonly ? "readonly" : null, spellcheck: "false", autocomplete: "off",
      oninput: (e) => { const v = e.target.value; setp(obj, path, v === "" && o.optional ? undefined : v); done(); } });
  }
  return h("label", { class: "f" + (o.wide ? " wide" : "") }, label, input, o.extra || null, hint);
}

function tracksField(obj, inheritFrom) {
  const cur = obj.audio_tracks;
  const set = new Set(cur || []);
  const inherited = !cur && inheritFrom && inheritFrom.audio_tracks;
  const box = h("div", {}, TRACKS.map((t) => h("label", { class: "chk" },
    h("input", { type: "checkbox", checked: set.has(t), onchange: (e) => {
      if (e.target.checked) set.add(t); else set.delete(t);
      const v = TRACKS.filter((x) => set.has(x));
      if (v.length) obj.audio_tracks = v; else delete obj.audio_tracks;
      updateSavebar();
    } }), TRACK_LABEL[t])));
  return h("label", { class: "f wide" }, "Audio tracks in the output (MP2 keeps the main audio PID)", box,
    h("span", { class: "hint" }, inherited ? "None ticked: uses the global default (" + inheritFrom.audio_tracks.join(", ") + ")."
      : "None ticked: two separate outputs (AAC for SRT, MP2 for HTTP)."));
}

function probeButton(getUrls, out) {
  return h("button", { class: "b sm", type: "button", onclick: async (e) => {
    const urls = getUrls().filter(Boolean);
    out.replaceChildren();
    if (!urls.length) return;
    e.target.disabled = true;
    for (const u of urls) {
      const line = h("div", { class: "probe" }, "testing " + u.split("?")[0] + "…");
      out.append(line);
      try {
        const r = await api("POST", "/api/probe", { url: u });
        line.className = "probe " + (r.ok ? "ok" : "bad");
        line.textContent = (r.ok ? "✓ " + r.summary : "✗ " + r.error) + (urls.length > 1 ? "  (" + u.split("?")[0] + ")" : "");
      } catch (err) { line.className = "probe bad"; line.textContent = "✗ " + err.message; }
    }
    e.target.disabled = false;
  } }, "Test");
}

// ------------------------------------------------------------------ login
async function boot() {
  let s;
  try { s = await api("GET", "/api/session"); } catch (e) { $app.replaceChildren(h("p", { class: "pad" }, e.message)); return; }
  HOST = s.host;
  if (!s.authed) return showLogin(s);
  CSRF = s.csrf;
  await loadState();
  render();
  clearInterval(timer);
  timer = setInterval(refreshStatus, 10000);
}

function showLogin(s) {
  clearInterval(timer);
  CSRF = null;
  const pw = h("input", { type: "password", autocomplete: "current-password", autofocus: true });
  const msg = h("div");
  const go = async (e) => {
    e.preventDefault();
    msg.replaceChildren();
    try {
      const r = await api("POST", "/api/login", { password: pw.value });
      CSRF = r.csrf; boot();
    } catch (err) { msg.replaceChildren(h("div", { class: "msg bad" }, err.message)); }
  };
  $app.replaceChildren(h("div", { class: "login card" },
    h("h1", {}, "Lulzycast"), h("p", { class: "muted" }, HOST || (s && s.host) || ""),
    s && s.password_set === false ? h("div", { class: "msg warn" }, "No password set yet. On the server run:\n  lulzycastctl web-password") : null,
    h("form", { onsubmit: go }, h("label", { class: "f" }, "Password", pw), h("div", { style: "height:10px" }),
      h("button", { class: "b primary", type: "submit" }, "Log in")), msg));
  pw.focus();
}

async function loadState() {
  const d = await api("GET", "/api/state");
  orig = d.config; draft = clone(d.config); status = d.status; pending = d.pending; REV = d.rev || null;
}

async function refreshStatus() {
  if (modalOpen || document.hidden) return;
  try {
    status = await api("GET", "/api/status");
    if (TAB === "status") renderMain();
  } catch { /* shown by api() */ }
}

// ------------------------------------------------------------------ shell
const TABS = [["status", "Status"], ["channels", "Channels"], ["muxes", "Multiplexes"], ["tuners", "Tuners"], ["settings", "Settings"], ["alerts", "Alerts"],
  ["access", "Access"], ["fault", "Fault screen"], ["history", "History"], ["raw", "Raw JSON"]];
let $main, $savebar;

function render() {
  $main = h("main");
  $savebar = h("div");
  const nav = h("nav", {}, TABS.map(([k, label]) => h("button", { class: k === TAB ? "on" : "", onclick: () => { TAB = k; render(); } }, label)));
  $app.replaceChildren(
    h("header", {}, h("h1", {}, "Lulzycast"), h("span", { class: "host" }, HOST), nav,
      h("div", { class: "right" }, h("button", { class: "b sm", onclick: async () => { await api("POST", "/api/logout"); showLogin(); } }, "Log out"))),
    $main, $savebar);
  renderMain();
  updateSavebar();
}

function renderMain() {
  const y = window.scrollY;
  $main.replaceChildren(...({ status: pageStatus, channels: pageChannels, muxes: pageMuxes, tuners: pageTuners, settings: pageSettings, alerts: pageAlerts,
    access: pageAccess, fault: pageFault, history: pageHistory, raw: pageRaw }[TAB])());
  window.scrollTo(0, y);
}

function updateSavebar() {
  if (!$savebar) return;
  if (!isDirty()) { $savebar.replaceChildren(); return; }
  $savebar.replaceChildren(h("div", { class: "savebar" }, h("span", { class: "txt" }, "Unsaved changes"),
    h("button", { class: "b", onclick: () => { draft = clone(orig); renderMain(); updateSavebar(); } }, "Discard"),
    h("button", { class: "b primary", onclick: review }, "Review & apply…")));
}

function planText(p) {
  if (!p) return [];
  const out = [];
  if (p.restart.length) out.push(h("div", { class: "msg warn" }, "Will restart: " + p.restart.join(", ") +
    "\nEach restarted channel is off air for about 5–10 s." + (p.global_changed ? "\n(A global playout setting changed, so every channel restarts.)" : "")));
  if (p.start.length) out.push(h("div", { class: "msg ok" }, "Will start (new): " + p.start.join(", ")));
  if (p.stop.length) out.push(h("div", { class: "msg warn" }, "Will stop (removed or disabled): " + p.stop.join(", ")));
  if ((p.mux_restart || []).length) out.push(h("div", { class: "msg warn" }, "Multiplex will restart if running: " + p.mux_restart.join(", ") +
    "\nViewers of the multiplex lose the picture for a few seconds; the single channels are not affected."));
  if ((p.mux_start || []).length) out.push(h("div", { class: "msg ok" }, "New multiplex: " + p.mux_start.join(", ")));
  if ((p.mux_stop || []).length) out.push(h("div", { class: "msg warn" }, "Multiplex will stop (removed or disabled): " + p.mux_stop.join(", ")));
  if (!out.length) out.push(h("div", { class: "msg ok" }, "No channel restarts needed."));
  return out;
}

async function review() {
  let r;
  try { r = await api("POST", "/api/check", { config: draft }); } catch (e) { return toast(e.message, true); }
  if (!r.ok) return modal("Can't save yet", h("div", { class: "msg bad" }, r.error));
  const body = h("div", {}, (r.warnings || []).map((w) => h("div", { class: "msg warn" }, w)), planText(r.plan));
  const save = (apply) => async (close) => {
    const res = await api("POST", "/api/save", { config: draft, apply, rev: REV });
    close();
    if (!res.ok) return modal(res.conflict ? "Changed on the server" : "Not saved", h("div", { class: "msg bad" }, res.error),
      res.conflict ? [{ label: "Close" }, { label: "Reload now", primary: true, onclick: () => location.reload() }] : undefined);
    await loadState(); render();
    if (apply) modal(res.applied ? "Saved and applied" : "Saved, but apply reported a problem",
      h("pre", { class: "mono" }, res.apply_output || "(no output)"));
    else toast("Saved. Apply later from the Status page.");
  };
  modal("Review changes", body, [{ label: "Cancel" }, { label: "Save only", onclick: save(false) },
    { label: "Save & apply", primary: true, onclick: save(true) }]);
}

// ------------------------------------------------------------------ status
function svcBadge(state) { return h("span", { class: "badge " + (state === "active" ? "ok" : state === "activating" ? "warn" : "bad") }, state); }

function pageStatus() {
  const st = status || { channels: {}, services: {} };
  const out = [h("h2", {}, "Status")];
  if (pending && ["restart", "start", "stop", "mux_restart", "mux_start", "mux_stop"].some((k) => (pending[k] || []).length)) {
    out.push(h("div", { class: "card changed" }, h("h3", {}, "Saved changes not applied yet"), planText(pending),
      h("button", { class: "b primary", onclick: () => modal("Apply saved changes?", h("div", {}, planText(pending)), [{ label: "Cancel" },
        { label: "Apply", primary: true, onclick: async (close) => { const r = await api("POST", "/api/apply"); close(); await loadState(); render();
          modal(r.applied ? "Applied" : "Apply reported a problem", h("pre", { class: "mono" }, r.apply_output)); } }]) }, "Apply now…")));
  }
  out.push(h("div", { class: "card" }, h("div", { class: "row" },
    Object.entries(st.services).map(([k, v]) => h("span", {}, k.replace("lulzycast-", ""), " ", svcBadge(v))),
    h("span", { class: "muted small", style: "margin-left:auto" }, st.monitor_checked_at ? "monitor checked " + ago(st.monitor_checked_at) : "monitor: no results yet"))));
  const rows = Object.entries(orig.channels || {}).map(([k, c]) => {
    const s = st.channels[k] || {};
    const m = s.monitor;
    let src = "live";
    if (s.on_fault_screen) src = h("span", { class: "badge bad" }, "fault screen");
    else if (s.source_index > 0) src = h("span", { class: "badge warn" }, "backup " + s.source_index);
    const health = c.enabled === false ? h("span", { class: "badge" }, "disabled")
      : !m ? h("span", { class: "badge" }, "–") : m.ok ? h("span", { class: "badge ok" }, "OK") : h("span", { class: "badge bad" }, "problem");
    return h("tr", {},
      h("td", {}, h("div", {}, c.service_name || k), h("div", { class: "muted small mono" }, k)),
      h("td", {}, svcBadge(s.state || "unknown"), " ", health, m && !m.ok ? h("div", { class: "problems" }, m.problems.join("; ")) : null),
      h("td", { class: "small" }, mbps(c.muxrate), m && m.stuffing ? h("div", { class: "muted" }, "stuffing " + mbps(m.stuffing)) : null),
      h("td", {}, src),
      h("td", { style: "text-align:right;white-space:nowrap" },
        h("button", { class: "b sm", onclick: () => showLogs(k) }, "Logs"), " ",
        h("button", { class: "b sm", onclick: () => modal("Restart " + (c.service_name || k) + "?",
          h("p", {}, "The channel is off air for about 5–10 s."), [{ label: "Cancel" },
            { label: "Restart", danger: true, onclick: async (close) => { const r = await api("POST", "/api/restart", { channel: k }); close();
              toast(r.ok ? "Restarted " + k : "Restart failed: " + r.output, !r.ok); } }]) }, "Restart")));
  });
  out.push(h("div", { class: "card", style: "padding:4px 6px" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", {}, "Channel"), h("th", {}, "State"), h("th", {}, "Bitrate"), h("th", {}, "Source"), h("th", {}))),
    h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { colspan: 5, class: "muted" }, "No channels yet: add one on the Channels page."))))));
  const feeds = Object.entries(st.epg_feeds || {});
  if (feeds.length) {
    const users = (u) => Object.entries(orig.channels || {}).filter(([, c]) => c.epg_url === u).map(([k]) => k).join(", ") || "global";
    out.push(h("div", { class: "card" }, h("h3", {}, "EPG feeds"), feeds.map(([u, f]) => h("div", { class: "msg " + (f.ok ? "ok" : "bad") },
      (f.ok ? "OK " : "FAILING ") + "(" + users(u) + "): " + u + "\n" +
      (f.ok ? f.programmes + " programmes, fetched " + ago(f.at) : f.error + " (retried every 5 min; " + ago(f.at) + ")")))));
  }
  const muxes = Object.entries(orig.multiplexes || {});
  if (muxes.length) out.push(h("div", { class: "card", style: "padding:4px 6px" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", {}, "Multiplex"), h("th", {}, "State"), h("th", {}, "Channels"))),
    h("tbody", {}, muxes.map(([k, m]) => {
      const state = (st.muxes || {})[k] || "unknown";
      const od = m.on_demand !== false;
      return h("tr", {},
        h("td", {}, h("div", {}, m.name || k), h("div", { class: "muted small mono" }, "/ts/" + k + ".ts")),
        h("td", {}, m.enabled === false ? h("span", { class: "badge" }, "disabled")
          : od && state !== "active" ? h("span", { class: "badge" }, "idle (starts when watched)") : svcBadge(state)),
        h("td", { class: "small" }, (m.channels || []).join(", ")));
    })))));
  return out;
}

async function showLogs(ch) {
  const pre = h("pre", { class: "log mono" }, "loading…");
  const load = async () => { try { const r = await api("GET", "/api/logs?channel=" + encodeURIComponent(ch)); pre.textContent = r.lines.join("\n") || "(empty)"; pre.scrollTop = pre.scrollHeight; } catch (e) { pre.textContent = e.message; } };
  modal("Log: " + ch, pre, [{ label: "Refresh", onclick: async () => { await load(); return false; } }, { label: "Close" }]);
  load();
}

// ------------------------------------------------------------------ channels
// What each channel's source sends ("720x576 25i MPEG-2"), from /api/formats (cached and
// probed in the background on the server). Badges are filled in place, so typing in a
// card is never interrupted by a redraw.
let FORMATS = {}, formatsTimer = null;
function fillFormatBadges() {
  for (const el of document.querySelectorAll("[data-fmt]")) {
    const f = FORMATS[el.dataset.fmt];
    el.textContent = f || (f === "" ? "format unknown" : "probing…");
    el.title = f ? "What the source sends: resolution, frame rate i (interlaced) / p (progressive), codec" : "";
  }
}
async function loadFormats() {
  clearTimeout(formatsTimer);
  try {
    const r = await api("GET", "/api/formats");
    FORMATS = r.formats || {};
    fillFormatBadges();
    if (r.refreshing && TAB === "channels") formatsTimer = setTimeout(loadFormats, 6000);
  } catch { /* badges stay as they are */ }
}

function pageChannels() {
  setTimeout(loadFormats, 0);
  const chans = draft.channels || (draft.channels = {});
  const out = [h("div", { class: "row spread" }, h("h2", {}, "Channels"), h("span", { class: "muted small" }, Object.keys(chans).length + " channel(s)"))];
  out.push(addChannelCard());
  for (const [k, c] of Object.entries(chans)) out.push(channelCard(k, c));
  return out;
}

function addChannelCard() {
  const v = { key: "", name: "", source: "", muxrate: "", tracks: new Set(draft.audio_tracks ? [] : ["mp2", "ac3", "aac"]) };
  const msg = h("div");
  const inp = (k, ph) => h("input", { type: k === "muxrate" ? "number" : "text", step: "0.1", placeholder: ph, spellcheck: "false", oninput: (e) => { v[k] = e.target.value.trim(); } });
  return h("details", { class: "card" }, h("summary", { class: "b primary", style: "display:inline-block;margin:0" }, "+ Add a channel"),
    h("div", { class: "grid", style: "margin-top:12px" },
      h("label", { class: "f" }, "Id (short, lowercase)", inp("key", "e.g. jazz"), h("span", { class: "hint" }, "Used in URLs and service names; can't be changed later.")),
      h("label", { class: "f" }, "Channel name", inp("name", "e.g. Example Jazz")),
      h("label", { class: "f wide" }, "Source URL", inp("source", "srt://127.0.0.1:8890?streamid=read:jazz_master&mode=caller"),
        h("span", { class: "hint" }, "Empty = srt://127.0.0.1:8890?streamid=read:<id>_master&mode=caller (local MediaMTX).")),
      h("label", { class: "f" }, "Output bitrate (Mb/s, CBR)", inp("muxrate", "e.g. 10.5"),
        h("span", { class: "hint" }, "Source video + audio tracks + ~10 % headroom. HD 8 Mb/s video: 10.5. SD: 4.")),
      draft.audio_tracks ? null : h("label", { class: "f wide" }, "Audio tracks", h("div", {}, TRACKS.map((t) =>
        h("label", { class: "chk" }, h("input", { type: "checkbox", checked: v.tracks.has(t), onchange: (e) => { e.target.checked ? v.tracks.add(t) : v.tracks.delete(t); } }), TRACK_LABEL[t]))))),
    msg,
    h("div", { class: "row", style: "margin-top:10px" }, h("button", { class: "b primary", onclick: async () => {
      msg.replaceChildren();
      const body = { config: draft, key: v.key, name: v.name, source: v.source };
      if (v.muxrate) body.muxrate = Math.round(parseFloat(v.muxrate) * 1e6);
      try {
        const r = await api("POST", "/api/add-channel", body);
        if (!r.ok) return msg.replaceChildren(h("div", { class: "msg bad" }, r.error));
        draft = r.config;
        if (!draft.audio_tracks && v.tracks.size) draft.channels[v.key].audio_tracks = TRACKS.filter((t) => v.tracks.has(t));
        renderMain(); updateSavebar();
        toast("Added " + v.key + " to the draft. Review & apply to start it.");
      } catch (e) { msg.replaceChildren(h("div", { class: "msg bad" }, e.message)); }
    } }, "Add to draft")));
}

function channelCard(k, c) {
  const changed = JSON.stringify((orig.channels || {})[k]) !== JSON.stringify(c);
  const srcOut = h("div"), bakOut = h("div");
  const isNew = !(orig.channels || {})[k];
  const addrs = ["udp_mcast", "http_mcast", "control_port", "srt_port"]
    .filter((x) => c[x] !== undefined).map((x) => x + " " + c[x]).join(" · ");
  const vp = Number(c.video_pid), tracks = c.audio_tracks || draft.audio_tracks || [];
  const auto = (off) => (isNaN(vp) ? "auto" : "auto (" + (vp + off) + ")");
  const pidHint = "32–8190, unique within the channel (and its multiplex). Applying a change restarts the channel.";
  return h("div", { class: "card" + (changed ? " changed" : "") },
    h("div", { class: "row spread" },
      h("h3", {}, c.service_name || k, " ", h("span", { class: "muted mono small" }, k), " ",
        h("span", { class: "badge", style: "margin-left:6px", "data-fmt": k }, FORMATS[k] || "probing…"), isNew ? h("span", { class: "badge ok", style: "margin-left:8px" }, "new") : changed ? h("span", { class: "badge warn", style: "margin-left:8px" }, "edited") : null),
      h("div", { class: "row" }, field(c, "enabled", "On air", { type: "bool", def: true }),
        h("button", { class: "b sm danger", onclick: () => {
          const inMux = Object.entries(draft.multiplexes || {}).filter(([, m]) => (m.channels || []).includes(k));
          const empty = inMux.filter(([, m]) => m.channels.length === 1).map(([n]) => n);
          modal("Remove " + k + "?", h("div", {}, h("p", {}, "It is removed from the draft; Review & apply stops it."),
            inMux.length ? h("p", {}, "It is also taken out of: " + inMux.map(([n]) => n).join(", ") + "." +
              (empty.length ? " " + empty.join(", ") + " would be empty and is removed too." : "")) : null), [{ label: "Cancel" },
            { label: "Remove", danger: true, onclick: (close) => { delete draft.channels[k];
              for (const [n, m] of Object.entries(draft.multiplexes || {})) if (Array.isArray(m.channels)) {
                m.channels = m.channels.filter((x) => x !== k);
                if (!m.channels.length) delete draft.multiplexes[n];
              }
              close(); renderMain(); updateSavebar(); } }]);
        } }, "Remove"))),
    h("div", { class: "grid" },
      field(c, "service_name", "Channel name (shown on receivers)"),
      field(c, "muxrate", "Output bitrate (Mb/s, CBR)", { type: "mbps" }),
      field(c, "aspect_ratio", "Aspect ratio", { type: "select", options: [["", "as the source signals"], ["16:9", "16:9"], ["4:3", "4:3"]],
        hint: "Rewritten in the video stream (no re-encode). SD widescreen: set 16:9." }),
      field(c, "source_audio", "Source audio", { type: "select", options: [["", "AAC (most encoders)"], ["mp2", "MP2 (TV channels)"], ["ac3", "AC-3 / Dolby (TV channels)"], ["eac3", "E-AC-3"], ["other", "something else"]],
        hint: "What the source sends. Not AAC: the AAC track is made from it instead of copied. The Tuners scan shows it." }),
      field(c, "source", "Source", { wide: true, placeholder: "srt://…, rtmp://…, https://…/index.m3u8, a YouTube/Twitch link, or /path/file.mp4",
        hint: "Video is copied as it comes. HLS and web pages take the best quality; add #720p to pick another. A file loops.", extra: h("div", { class: "row" }, probeButton(() => [c.source], srcOut), srcOut) }),
      field(c, "backup_sources", "Backup sources (one per line, tried in order)", { type: "lines", wide: true, placeholder: "any source, e.g. srt://… or /path/to/loop.mp4",
        hint: "Used when the source stops; switches back automatically when it returns.",
        extra: h("div", { class: "row" }, probeButton(() => c.backup_sources || [], bakOut), bakOut) }),
      field(c, "source_one_connection", "Source allows only one connection (only the playout ever opens it; no format checks)", { type: "bool", wide: true }),
      field(c, "source_realtime", "Read the source at normal speed (-re): for sources that send a burst when you connect", { type: "bool", wide: true }),
      tracksField(c, draft),
      field(c, "http_audio_bitrate", "MP2 bitrate", { type: "select",
        options: [["", "global (" + ((draft.http || {}).audio_bitrate || "256k") + ")"], "128k", "160k", "192k", "224k", "256k", "320k", "384k"] }),
      field(c, "ac3_bitrate", "AC-3 bitrate", { type: "select",
        options: [["", "global (" + (draft.ac3_bitrate || "256k") + ")"], "128k", "160k", "192k", "224k", "256k", "320k", "384k", "448k", "640k"],
        hint: "AAC is copied from the source, so it has no bitrate here. Raising a bitrate may need a higher output bitrate." }),
      field(c, "mp2_gain_db", "MP2 level (dB)", { type: "db", placeholder: "global (" + (draft.mp2_gain_db ?? 0) + ")",
        hint: "Negative = quieter than the source, e.g. -3. Above 0 a limiter prevents clipping. Empty = the global default." }),
      field(c, "ac3_gain_db", "AC-3 level (dB)", { type: "db", placeholder: "global (" + (draft.ac3_gain_db ?? 0) + ")",
        hint: "AAC is copied untouched, so it has no level here: this sets MP2/AC-3 relative to it. Changing a level restarts the channel." }),
      field(c, "epg_url", "EPG source for this channel (XMLTV URL)", { optional: true, wide: true, placeholder: "empty = the global EPG (Settings)",
        hint: "Another XMLTV feed (plain or .gz), e.g. for a channel from a different provider, or tuner://<tuner> for the guide off a tuner (Tuners tab). The EPG channel id below is looked up in it. Changing it restarts nothing." }),
      field(c, "xmltv_id", "EPG channel id (XMLTV)", { optional: true, hint: "The channel=\"…\" id in the XMLTV file." }),
      field(c, "teletext", "Teletext", { type: "select",
        options: [["", "as the global setting (" + ((draft.teletext || {}).enabled ? "on" : "off") + ")"], ["true", "on"], ["false", "off"]],
        hint: "Off: no teletext PID in this channel (or in its slot of a multiplex). Changing it restarts the channel once." }),
      field(c, "teletext_file", "Own teletext pages file (.t42)", { optional: true, placeholder: "empty = the global file" }),
      field(c, "teletext_guide_page", "Teletext guide page", { type: "number",
        hint: "This channel's today page (and 7-day schedule) on every channel that carries teletext." }),
      field(c, "nowplaying_url", "Now-playing URL", { optional: true, placeholder: "https://…/nowplaying.txt" }),
      field(c, "nowplaying_file", "Now-playing file", { optional: true })),
    h("details", {}, h("summary", {}, "IDs and PIDs"),
      h("div", { class: "grid", style: "margin-top:6px" },
        field(c, "service_id", "Service ID (program number)", { type: "number", hint: "Unique per multiplex. Receivers may need a rescan after a change." }),
        field(c, "ts_id", "Transport stream ID", { type: "number", placeholder: "global (" + (draft.ts_id ?? "") + ")" }),
        field(c, "pmt_pid", "PMT PID", { type: "number", hint: pidHint }),
        field(c, "video_pid", "Video PID", { type: "number" }),
        field(c, "audio_pid", tracks.includes("mp2") || !tracks.length ? "Audio PID (MP2 / main audio)" : "Audio PID", { type: "number" }),
        field(c, "teletext_pid", "Teletext PID", { type: "number", placeholder: auto(2) }),
        tracks.includes("ac3") ? field(c, "ac3_pid", "AC-3 PID", { type: "number", placeholder: auto(3) }) : null,
        tracks.includes("aac") ? field(c, "aac_pid", "AAC PID", { type: "number", placeholder: auto(4) }) : null),
      h("div", { class: "mono muted small", style: "margin-top:6px" }, "Addresses (Raw JSON page): " + (addrs || "—"))));
}

// ------------------------------------------------------------------ multiplexes
const effTs = (c) => Number(c.ts_id ?? draft.ts_id);

function pageMuxes() {
  const muxes = draft.multiplexes || {};
  const out = [h("div", { class: "row spread" }, h("h2", {}, "Multiplexes"), h("span", { class: "muted small" }, Object.keys(muxes).length + " multiplex(es)")),
    h("p", { class: "muted" }, "A multiplex carries several channels in one stream, like a satellite transponder: one URL, and the receiver lists all its channels. " +
      "The single channels keep running as they are. Channels in a multiplex share one TS ID; ticking a channel moves it onto the multiplex's TS ID (that channel restarts once).")];
  out.push(addMuxCard());
  for (const [k, m] of Object.entries(muxes)) out.push(muxCard(k, m));
  return out;
}

function memberBoxes(chosen, onToggle) {
  return h("div", {}, Object.entries(draft.channels || {}).map(([ck, c]) =>
    h("label", { class: "chk" + (c.enabled === false ? " muted" : "") }, h("input", { type: "checkbox", checked: chosen.has(ck), disabled: c.enabled === false,
      onchange: (e) => onToggle(ck, e.target.checked, e.target) }), (c.service_name || ck) + " ", h("span", { class: "muted small mono" }, "TS " + effTs(c)))));
}

function addMuxCard() {
  const v = { key: "", name: "", variant: "mp2", always_on: false, chans: new Set() };
  const msg = h("div");
  const inp = (k, ph) => h("input", { type: "text", placeholder: ph, spellcheck: "false", oninput: (e) => { v[k] = e.target.value.trim(); } });
  return h("details", { class: "card" }, h("summary", { class: "b primary", style: "display:inline-block;margin:0" }, "+ Add a multiplex"),
    h("div", { class: "grid", style: "margin-top:12px" },
      h("label", { class: "f" }, "Id (short, lowercase)", inp("key", "e.g. lulzycast_hd"), h("span", { class: "hint" }, "Becomes /ts/<id>.ts; can't be changed later.")),
      h("label", { class: "f" }, "Name", inp("name", "e.g. Example HD")),
      h("label", { class: "f wide" }, "Channels", memberBoxes(v.chans, (ck, on) => { on ? v.chans.add(ck) : v.chans.delete(ck); }),
        h("span", { class: "hint" }, "Usually channels of one kind (all HD, or all SD). If they have different TS IDs, the most common one is used and the others move to it.")),
      h("label", { class: "f" }, "Audio of channels without extra tracks", h("select", { onchange: (e) => { v.variant = e.target.value; } },
        h("option", { value: "mp2" }, "MP2 (HTTP feed)"), h("option", { value: "aac" }, "AAC (SRT feed)")),
        h("span", { class: "hint" }, "Channels with audio tracks set always bring all their tracks.")),
      h("label", { class: "chk" }, h("input", { type: "checkbox", onchange: (e) => { v.always_on = e.target.checked; } }), "Always on (default: runs only while someone watches)")),
    msg,
    h("div", { class: "row", style: "margin-top:10px" }, h("button", { class: "b primary", onclick: async () => {
      msg.replaceChildren();
      const chans = Object.keys(draft.channels || {}).filter((x) => v.chans.has(x));
      try {
        const r = await api("POST", "/api/add-mux", { config: draft, key: v.key, name: v.name, channels: chans, variant: v.variant, always_on: v.always_on });
        if (!r.ok) return msg.replaceChildren(h("div", { class: "msg bad" }, r.error));
        draft = r.config; renderMain(); updateSavebar();
        toast("Added " + v.key + " to the draft." + (r.note ? " " + r.note + "." : "") + " Review & apply to start it.");
      } catch (e) { msg.replaceChildren(h("div", { class: "msg bad" }, e.message)); }
    } }, "Add to draft")));
}

function muxCard(k, m) {
  const changed = JSON.stringify((orig.multiplexes || {})[k]) !== JSON.stringify(m);
  const isNew = !(orig.multiplexes || {})[k];
  const chosen = new Set(m.channels || []);
  const toggle = (ck, on, box) => {
    const c = draft.channels[ck];
    if (on) {
      const t = Number(m.ts_id);
      if (effTs(c) !== t) {
        const clash = Object.entries(draft.multiplexes).find(([n, o]) => n !== k && (o.channels || []).includes(ck) && Number(o.ts_id) !== t);
        if (clash) { box.checked = false; return toast(ck + " is in " + clash[0] + " (TS ID " + clash[1].ts_id + "). A channel's multiplexes must share one TS ID.", true); }
        c.ts_id = t;
        toast(ck + " moves to TS ID " + t + ": it restarts once when applied.");
      }
      m.channels = Object.keys(draft.channels).filter((x) => x === ck || (m.channels || []).includes(x));
    } else {
      m.channels = (m.channels || []).filter((x) => x !== ck);
    }
    renderMain(); updateSavebar();
  };
  return h("div", { class: "card" + (changed ? " changed" : "") },
    h("div", { class: "row spread" },
      h("h3", {}, m.name || k, " ", h("span", { class: "muted mono small" }, k), isNew ? h("span", { class: "badge ok", style: "margin-left:8px" }, "new") : changed ? h("span", { class: "badge warn", style: "margin-left:8px" }, "edited") : null),
      h("div", { class: "row" }, field(m, "enabled", "On", { type: "bool", def: true }),
        h("button", { class: "b sm danger", onclick: () => modal("Remove multiplex " + k + "?", h("p", {}, "Its channels stay on air as single channels. Review & apply stops the multiplex."),
          [{ label: "Cancel" }, { label: "Remove", danger: true, onclick: (close) => { delete draft.multiplexes[k]; close(); renderMain(); updateSavebar(); } }]) }, "Remove"))),
    h("div", { class: "grid" },
      field(m, "name", "Name"),
      field(m, "variant", "Audio of channels without extra tracks", { type: "select", options: [["mp2", "MP2 (HTTP feed)"], ["aac", "AAC (SRT feed)"]] }),
      h("label", { class: "f wide" }, "Channels", memberBoxes(chosen, toggle)),
      field(m, "on_demand", "Only while someone watches", { type: "bool", def: true, hint: "Off = runs all the time." }),
      field(m, "idle_stop_seconds", "Stop after idle (s)", { type: "number", placeholder: "60" })),
    h("details", {}, h("summary", {}, "TS ID, group and port (assigned automatically; edit on the Raw JSON page)"),
      h("div", { class: "mono muted", style: "margin-top:6px" }, "ts_id " + m.ts_id + " · mcast " + m.mcast + " · control_port " + m.control_port)));
}

// ------------------------------------------------------------------ settings
function section(title, ...fields) { return h("div", { class: "card" }, h("h3", {}, title), h("div", { class: "grid" }, fields)); }

function pageSettings() {
  const d = draft;
  return [h("h2", {}, "Settings"),
    section("Network and provider",
      field(d, "network_name", "Network name"), field(d, "service_provider", "Provider name"),
      field(d, "original_network_id", "Original network id", { type: "number" }), field(d, "network_id", "Network id", { type: "number" }),
      field(d, "ts_id", "Transport stream id", { type: "number" }), field(d, "country_code", "Country code (3 letters)"),
      field(d, "parental_age", "Parental rating (age)", { type: "number" })),
    section("Programme guide (EPG)",
      field(d, "epg_url", "XMLTV URL", { wide: true, placeholder: "https://…/epg.xml", hint: "Fetched every poll interval. Empty = use the local file only." }),
      field(d, "epg_xml", "Local XMLTV file"), field(d, "epg_poll_seconds", "Poll interval (s)", { type: "number" })),
    section("Audio defaults",
      tracksField(d, null),
      field(d, "ac3_bitrate", "AC-3 bitrate", { placeholder: "256k", optional: true, hint: "Default for all channels; each channel can override it." }),
      field(d, "http.audio_bitrate", "MP2 bitrate", { placeholder: "256k" }),
      field(d, "http.audio_codec", "MP2 encoder", { type: "select", options: ["libtwolame", "mp2"] }),
      field(d, "mp2_gain_db", "MP2 level (dB)", { type: "db", hint: "Default for all channels (each can override it). Negative = quieter than the source/AAC. Changing it restarts all channels." }),
      field(d, "ac3_gain_db", "AC-3 level (dB)", { type: "db", hint: "Default for all channels; AAC is copied from the source and keeps its level." })),
    section("HTTP (VLC, tvheadend, set-top boxes)",
      field(d, "http.enabled", "HTTP output on", { type: "bool", def: true, wide: true }),
      field(d, "http.public_base_url", "Public base URL", { wide: true, hint: "What operators use, e.g. http://your-server:5555" }),
      field(d, "http.relay_port", "Relay port", { type: "number" }), field(d, "http.relay_address", "Relay listens on", { placeholder: "0.0.0.0" }),
      field(d, "http.m3u_group", "Playlist group name", { optional: true, placeholder: "network name", hint: "The group the channels appear under in IPTV players." })),
    section("SRT for operators",
      field(d, "srt.enabled", "SRT output on", { type: "bool", def: true, wide: true }),
      field(d, "srt.shared_port", "Shared SRT port", { type: "number" }), field(d, "srt.latency_ms", "Latency (ms)", { type: "number" }),
      field(d, "srt.max_clients", "Max clients", { type: "number" }),
      field(d, "srt.passphrase", "Passphrase (empty = none)", { type: "password", hint: "10–79 characters if set. Operators need it too." })),
    section("Teletext",
      field(d, "teletext.enabled", "Teletext on", { type: "bool", wide: true }),
      field(d, "teletext.file", "Pages file (.t42)"), field(d, "teletext.clock_timezone", "Clock time zone", { placeholder: "Europe/London" }),
      field(d, "teletext.header", "Name in the header row (12 chars)", { optional: true, placeholder: "network name" }),
      field(d, "teletext.schedule.enabled", "Multi-day schedule pages", { type: "bool", def: true, wide: true }),
      field(d, "teletext.schedule.page", "Schedule index page", { type: "number", placeholder: "200",
        hint: "Channel 1 on page+10 (today) to page+16, channel 2 on page+20 ... Channels with a guide page are included." }),
      field(d, "teletext.schedule.days", "Days", { type: "number", placeholder: "7" })),
    section("Monitoring",
      field(d, "monitor.enabled", "Monitor on", { type: "bool", def: true, wide: true }),
      field(d, "monitor.interval_seconds", "Check every (s)", { type: "number", placeholder: "60" }),
      field(d, "monitor.alert_after", "Alert after bad checks in a row", { type: "number", placeholder: "2" })),
    section("This settings page",
      field(d, "web.port", "Port", { type: "number", placeholder: "8088" }),
      field(d, "web.allow", "Allowed client networks (one per line)", { type: "lines", wide: true, rows: 3,
        placeholder: "192.168.0.0/16", hint: "Empty = loopback + private LAN ranges. Changes apply when lulzycast-web restarts. Don't open this page to the internet." }))];
}

// ------------------------------------------------------------------ tuners
// SAT>IP boxes and HDHomeRuns: one tuner per multiplex, tick the channels to split
// out; each goes to MediaMTX (tuners.json, run by lulzycast-tuners).
const SYSTEMS = [["dvbs2", "Satellite DVB-S2"], ["dvbs", "Satellite DVB-S"], ["dvbt2", "Terrestrial DVB-T2"], ["dvbt", "Terrestrial DVB-T"], ["dvbc", "Cable DVB-C"]];
function pageTuners() {
  const box = h("div", {}, h("p", { class: "muted" }, "loading…"));
  api("GET", "/api/tuners").then((r) => {
    const cfg = JSON.parse(JSON.stringify(r.config));
    cfg.tuners = cfg.tuners || {};
    const st = (r.status && r.status.tuners) || {};
    const scans = {};
    const msg = h("div");
    const say = (t, bad) => msg.replaceChildren(h("div", { class: "msg " + (bad ? "bad" : "ok") }, t));
    const dirty = h("span", { class: "muted" });
    let saved = JSON.stringify(cfg);
    const touch = () => { dirty.textContent = JSON.stringify(cfg) === saved ? "" : "unsaved changes"; };
    const inp = (obj, key, ph, o = {}) => h("input", { type: o.number ? "number" : "text", value: obj[key] ?? "", placeholder: ph || "",
      style: o.w ? `width:${o.w}` : "",
      oninput: (e) => { const v = e.target.value.trim(); if (v === "") delete obj[key]; else obj[key] = o.number ? Number(v) : v; touch(); } });
    const sel = (obj, key, opts, def) => { const el = h("select", { onchange: (e) => { obj[key] = e.target.value; touch(); draw(); } },
      ...opts.map(([v, l]) => h("option", { value: v, selected: (obj[key] ?? def) === v }, l))); return el; };
    const lab = (t, el, hint) => h("label", { class: "f" }, t, el, hint ? h("span", { class: "hint" }, hint) : null);
    const outHost = () => { try { return new URL((cfg.output || r.output_default).replace("{name}", "x").replace(/^srt:/, "http:")).hostname; } catch (e) { return "127.0.0.1"; } };
    const list = h("div");

    function tuningFields(t) {
      if (t.type === "hdhomerun") return [
        lab("Box address", inp(t, "host", "192.168.1.60")),
        lab("Frequency (Hz)", inp(t, "channel", "474000000"), "The multiplex's frequency, e.g. 474000000 for 474 MHz.")];
      if (t.type === "hdhomerun_legacy") return [
        lab("Box address or device id", inp(t, "host", "192.168.1.60 or 1010ABCD")),
        lab("Frequency (Hz)", inp(t, "channel", "474000000"), "The multiplex's frequency, e.g. 474000000 for 474 MHz."),
        lab("Tuner", sel(t, "tuner", [["auto", "any free one"], ["0", "tuner 0"], ["1", "tuner 1"], ["2", "tuner 2"], ["3", "tuner 3"]], "auto"),
          "Needs hdhomerun_config on this server: apt install hdhomerun-config")];
      if (t.type === "url") return [lab("URL", inp(t, "url", "http://…  or  satip://…/?freq=…"), "Any address that gives a whole multiplex as raw MPEG-TS.")];
      t.tuning = t.tuning || {};
      const tu = t.tuning; const sys = tu.msys || "dvbs2";
      const f = [lab("Box address", inp(t, "host", "192.168.1.50")),
        lab("System", sel(tu, "msys", SYSTEMS, "dvbs2")),
        lab("Frequency (MHz)", inp(tu, "freq", sys.startsWith("dvbs") ? "11494" : "474", { number: true }))];
      if (sys.startsWith("dvbs")) f.push(
        lab("Satellite input", inp(tu, "src", "1", { number: true }), "Which dish/LNB input on the box (DiSEqC position): usually 1."),
        lab("Polarisation", sel(tu, "pol", [["h", "Horizontal"], ["v", "Vertical"], ["l", "Left"], ["r", "Right"]], "h")),
        lab("Symbol rate (kS/s)", inp(tu, "sr", "22000", { number: true })));
      if (sys.startsWith("dvbt")) f.push(lab("Bandwidth (MHz)", inp(tu, "bw", "8", { number: true })));
      if (sys === "dvbc") f.push(lab("Symbol rate (kS/s)", inp(tu, "sr", "6900", { number: true })),
        lab("Modulation", sel(tu, "mtype", [["256qam", "256-QAM"], ["64qam", "64-QAM"], ["128qam", "128-QAM"]], "256qam")));
      f.push(lab("Connection", sel(t, "transport", [["udp", "UDP (normal)"], ["tcp", "TCP (if UDP gets blocked)"]], "udp")));
      return f;
    }

    function svcTable(tid, t) {
      t.services = t.services || {};
      const sc = scans[tid];
      const rows = new Map();
      for (const [sid, s] of Object.entries(t.services)) rows.set(sid, { sid, cfg: s });
      if (sc && sc.services) for (const s of sc.services) {
        const k = String(s.sid); const e = rows.get(k) || { sid: k }; e.scan = s; rows.set(k, e);
      }
      if (!rows.size) return h("p", { class: "muted" }, "No channels yet. Press Scan to see what's on this multiplex.");
      const sst = (st[tid] && st[tid].services) || {};
      const gs = (st[tid] && st[tid].epg) || {};
      const body = [...rows.values()].sort((a, b) => a.sid - b.sid).map((e) => {
        const s = e.scan || {};
        const on = !!(e.cfg && e.cfg.enabled !== false);
        const name = h("input", { type: "text", value: (e.cfg && e.cfg.name) || s.suggested_name || "", style: "width:12em",
          oninput: (ev) => { if (e.cfg) { e.cfg.name = ev.target.value.trim(); touch(); } } });
        const cb = h("input", { type: "checkbox", checked: on, onchange: (ev) => {
          if (!e.cfg) { e.cfg = t.services[e.sid] = { name: name.value.trim() || s.suggested_name || ("service_" + e.sid), enabled: true }; }
          if (s.name && !e.cfg.title) e.cfg.title = s.name;
          e.cfg.enabled = ev.target.checked; touch(); } });
        const run = sst[e.sid];
        // BISS-1: one fixed key per channel, for feeds that give you one
        const biss = (s.scrambled || (e.cfg && e.cfg.biss)) ? h("input", { type: "text", value: (e.cfg && e.cfg.biss) || "", placeholder: "BISS key (12 or 16 hex)",
          spellcheck: "false", autocomplete: "off", style: "width:12em;display:block;margin-top:4px", class: "mono",
          oninput: (ev) => { const v = ev.target.value.trim();
            if (!e.cfg) e.cfg = t.services[e.sid] = { name: name.value.trim() || s.suggested_name || ("service_" + e.sid), enabled: false, ...(s.name ? { title: s.name } : {}) };
            if (v) e.cfg.biss = v; else delete e.cfg.biss; touch(); } }) : null;
        const audio = s.audio ? s.audio.join(", ") : "";
        const a0 = (s.audio && s.audio[0] || "").split(" ")[0];
        return h("tr", {},
          h("td", {}, cb), h("td", { class: "mono" }, e.sid), h("td", {}, s.name || "", s.scrambled ? h("span", { class: "badge bad", title: "encrypted: plays only if it's BISS and you have the key" }, " scrambled") : null, biss),
          h("td", {}, (s.video || []).join("/")), h("td", {}, audio),
          h("td", {}, name),
          h("td", {}, run ? h("span", { class: "badge " + (run.running ? "ok" : "bad") }, run.running ? "sending" : "stopped") : ""),
          h("td", { class: "muted", style: "font-size:12px" }, on && e.cfg && e.cfg.name ? [
            h("div", {}, `srt://${outHost()}:8890?streamid=read:${e.cfg.name}&mode=caller`),
            a0 && a0 !== "aac" ? h("div", {}, `Source audio: ${a0}`) : null,
            (t.epg !== "off" || t.epg_from) ? h("div", {}, `EPG source: tuner://${tid}, EPG channel id: ${e.cfg.name}` +
              (gs.events && gs.events[e.sid] !== undefined ? ` (${gs.events[e.sid]} programmes)` : "")) : null] : ""));
      });
      return h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "On"), h("th", {}, "ID"), h("th", {}, "Channel"), h("th", {}, "Video"), h("th", {}, "Audio"),
        h("th", {}, "Stream name"), h("th", {}, ""), h("th", {}, "Use as a channel's source"))), h("tbody", {}, ...body));
    }

    function tunerCard(tid) {
      const t = cfg.tuners[tid];
      const ts = st[tid];
      const scanOut = h("span", { class: "muted" });
      const scanBtn = h("button", { class: "b", onclick: async () => {
        scanBtn.disabled = true; scanOut.textContent = "scanning, about 10 seconds…";
        try {
          const unsaved = JSON.stringify(cfg.tuners[tid]) !== JSON.stringify((JSON.parse(saved).tuners || {})[tid]);
          const res = await api("POST", "/api/tuners/scan", unsaved ? { spec: { ...t, services: {} } } : { tuner: tid });
          if (!res.ok) { scanOut.textContent = res.error || "scan failed"; return; }
          scans[tid] = res; draw();
        } catch (e) { scanOut.textContent = e.message; } finally { scanBtn.disabled = false; }
      } }, "Scan");
      const sc = scans[tid];
      return h("div", { class: "card" },
        h("h3", {}, tid, " ", ts ? h("span", { class: "badge " + (ts.running ? "ok" : "") }, ts.running ? "tuned" : "idle") : null,
          ts && ts.restarts ? h("span", { class: "muted" }, ` ${ts.restarts} restarts`) : null),
        h("div", { class: "grid" },
          lab("Type", sel(t, "type", [["satip", "SAT>IP box"], ["hdhomerun", "HDHomeRun"], ["hdhomerun_legacy", "HDHomeRun (older, e.g. HDHR3)"], ["url", "Other (URL)"]], "satip")),
          ...tuningFields(t),
          lab("TV guide", sel(t, "epg", [["dvb", "standard (Freeview, most satellite, cable)"], ["sky_uk", "Sky UK 7-day (28.2°E)"],
            ["freesat", "Freesat 7-day (28.2°E)"], ["off", "off"]], "dvb"), guideNote(tid, t, ts)),
          lab("Guide from another tuner", (() => {
            const others = Object.keys(cfg.tuners).filter((x) => x !== tid && !cfg.tuners[x].epg_from && cfg.tuners[x].epg !== "off").sort();
            return h("select", { onchange: (e) => { if (e.target.value) t.epg_from = e.target.value; else delete t.epg_from; touch(); draw(); } },
              h("option", { value: "" }, "no"), ...others.map((x) => h("option", { value: x, selected: t.epg_from === x }, x)),
              t.epg_from && !others.includes(t.epg_from) ? h("option", { value: t.epg_from, selected: true }, t.epg_from + " (can't be used)") : null);
          })(), "e.g. the Sky 7-day guide is only on 11778V: add a tuner on 11778V with Sky UK, no channels ticked, and pick it here"),
          lab("On", h("input", { type: "checkbox", checked: t.enabled !== false, onchange: (e) => { t.enabled = e.target.checked; touch(); } }))),
        h("div", { class: "row", style: "margin:8px 0" }, scanBtn, scanOut,
          sc ? h("span", { class: "muted" }, ` ${sc.services.length} channels, ${(sc.bitrate / 1e6).toFixed(1)} Mb/s`) : null,
          h("button", { class: "b sm", style: "margin-left:auto", onclick: () => { delete cfg.tuners[tid]; touch(); draw(); } }, "Remove tuner")),
        svcTable(tid, t));
    }

    function guideNote(tid, t, ts) {
      const g = ts && ts.epg;
      const guideOnly = !Object.values(t.services || {}).some((s) => s.enabled !== false);
      const users = Object.keys(cfg.tuners).filter((x) => cfg.tuners[x].epg_from === tid);
      if (!g || !g.at) {
        if (guideOnly && users.length) return `no channels ticked: borrows a free tuner on the box for about a minute every hour, for ${users.join(", ")}`;
        return "read every 15 minutes while the tuner's on";
      }
      return `last read ${new Date(g.at * 1000).toLocaleTimeString()}` + (g.borrowed ? " (borrowed a free tuner)" : "") +
        (g.error ? `: ${g.error}` : (g.schedule ? ", full schedule" : ", now/next only") + (g.for ? `, for ${g.for.join(", ")}` : ""));
    }

    function draw() { list.replaceChildren(...Object.keys(cfg.tuners).sort().map(tunerCard)); }

    const newId = h("input", { type: "text", placeholder: "e.g. astra_11494h", style: "width:14em" });
    const outIn = h("input", { type: "text", value: cfg.output || "", placeholder: r.output_default, style: "width:100%",
      oninput: (e) => { const v = e.target.value.trim(); if (v) cfg.output = v; else delete cfg.output; touch(); draw(); } });
    draw();
    box.replaceChildren(
      h("div", { class: "card" }, h("h3", {}, "Where the channels go"),
        h("p", { class: "muted" }, "Each ticked channel is sent here as its own stream; {name} becomes its stream name. " +
          "MediaMTX on this machine is the default. For MediaMTX somewhere else use its address, e.g. srt://192.168.1.10:8890?streamid=publish:{name}"),
        outIn),
      list,
      h("div", { class: "card" }, h("h3", {}, "Add a tuner"),
        h("p", { class: "muted" }, "One tuner per multiplex (a satellite transponder, or a DVB-T/C frequency). It uses one tuner on the box however many of its channels you tick."),
        h("div", { class: "row" }, newId, h("button", { class: "b", onclick: () => {
          const id = newId.value.trim().toLowerCase();
          if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(id)) return say("Id: lowercase letters, digits, - and _ only.", true);
          if (cfg.tuners[id]) return say("There's already a tuner called " + id + ".", true);
          cfg.tuners[id] = { type: "satip", tuning: { msys: "dvbs2", src: 1, pol: "h" }, services: {} };
          newId.value = ""; msg.replaceChildren(); touch(); draw();
        } }, "Add"))),
      msg,
      h("div", { class: "row" }, h("button", { class: "b primary", onclick: async () => {
        try {
          const res = await api("POST", "/api/tuners", { config: cfg });
          if (!res.ok) return say(res.error, true);
          Object.assign(cfg, res.config); saved = JSON.stringify(cfg); touch();
          say("Saved. Tuners start and stop within a few seconds; channels that didn't change keep running.");
        } catch (e) { say(e.message, true); }
      } }, "Save"), dirty),
      h("div", { class: "card muted" }, "Scrambled (encrypted) channels can't be used: there's no decoder card. " +
        "Channels from TV usually have MP2 or AC-3 audio: when you make a channel from one, set its Source audio to match (shown next to it once it's on)."));
  }).catch((e) => box.replaceChildren(h("div", { class: "msg bad" }, e.message)));
  return [h("h2", {}, "Tuners"), box];
}

// ------------------------------------------------------------------ alerts
function pageAlerts() {
  const box = h("div", {}, h("p", { class: "muted" }, "loading…"));
  api("GET", "/api/alerts").then((a) => {
    const tok = h("input", { type: "password", placeholder: a.token_set ? "saved (…" + a.token_hint + ") — leave empty to keep" : "123456789:AA…", autocomplete: "off" });
    const chat = h("input", { type: "text", value: a.chat_id, placeholder: "e.g. 123456789" });
    const msg = h("div");
    const say = (t, bad) => msg.replaceChildren(h("div", { class: "msg " + (bad ? "bad" : "ok") }, t));
    box.replaceChildren(
      h("div", { class: "card" }, h("h3", {}, "Telegram"),
        h("ol", { class: "muted" }, h("li", {}, "In Telegram, talk to @BotFather, send /newbot, copy the token."),
          h("li", {}, "Paste it below and press Save."), h("li", {}, "Send any message to your new bot (or add it to a group and write there)."),
          h("li", {}, "Press Find chat id, pick yours, Save, then Send test.")),
        h("div", { class: "grid" }, h("label", { class: "f" }, "Bot token", tok), h("label", { class: "f" }, "Chat id", chat)),
        msg,
        h("div", { class: "row", style: "margin-top:10px" },
          h("button", { class: "b primary", onclick: async () => { try { const r = await api("POST", "/api/alerts", { token: tok.value, chat_id: chat.value });
            r.ok ? (say("Saved."), tok.value = "", tok.placeholder = "saved — leave empty to keep") : say(r.error, true); } catch (e) { say(e.message, true); } } }, "Save"),
          h("button", { class: "b", onclick: async () => { try { const r = await api("POST", "/api/alerts/find-chat", {});
            if (!r.ok) return say(r.error, true);
            if (!r.chats.length) return say("No messages yet: send your bot a message, then try again.", true);
            msg.replaceChildren(h("div", { class: "msg" }, "Chats that wrote to the bot:", r.chats.map((c) =>
              h("div", { class: "row", style: "margin-top:6px" }, h("span", { class: "mono" }, String(c.id)), c.name,
                h("button", { class: "b sm", onclick: () => { chat.value = c.id; say("Chat id filled in: press Save."); } }, "Use")))));
          } catch (e) { say(e.message, true); } } }, "Find chat id"),
          h("button", { class: "b", onclick: async () => { try { const r = await api("POST", "/api/alerts/test", {}); r.ok ? say("Test message sent.") : say(r.error || "failed", true); } catch (e) { say(e.message, true); } } }, "Send test"))),
      h("div", { class: "card muted" }, "Alerts are sent when a channel is off air, has stream errors, loses an audio track, goes silent, " +
        "switches to a backup or shows the fault screen — and again when it is resolved."));
  }).catch((e) => box.replaceChildren(h("div", { class: "msg bad" }, e.message)));
  return [h("h2", {}, "Alerts"), box];
}

// ------------------------------------------------------------------ access (geoblocking)
const REGION_NAMES = (() => { try { return new Intl.DisplayNames(["en"], { type: "region" }); } catch { return null; } })();
function countryName(c) { const n = REGION_NAMES && REGION_NAMES.of(c); return n && n !== c ? n : c; }
const ALL_COUNTRIES = (() => {
  const out = [];
  for (let a = 65; a <= 90; a++) for (let b = 65; b <= 90; b++) {
    const c = String.fromCharCode(a, b), n = REGION_NAMES && REGION_NAMES.of(c);
    if (n && n !== c && !/unknown/i.test(n)) out.push([c, n]);
  }
  return out.sort((x, y) => x[1].localeCompare(y[1]));
})();

function pageAccess() {
  const box = h("div", {}, h("p", { class: "muted" }, "loading…"));
  api("GET", "/api/access").then((a) => {
    const st = { countries: [...a.countries], ips: a.ips.map((e) => ({ ...e })) };
    const saved = JSON.stringify(st);
    const msg = h("div");
    const say = (t, bad) => msg.replaceChildren(h("div", { class: "msg " + (bad ? "bad" : "ok") }, t));
    const dirty = h("span", { class: "muted" });
    const touch = () => { dirty.textContent = JSON.stringify(st) === saved ? "" : "unsaved changes"; };
    const cbox = h("div", { class: "row", style: "flex-wrap:wrap;gap:6px" });
    const ibody = h("tbody");
    const drawC = () => {
      cbox.replaceChildren(...(st.countries.length ? st.countries.map((c) => h("span", { class: "badge" }, `${countryName(c)} (${c}) `,
        h("button", { class: "b sm", title: "remove", onclick: () => { st.countries = st.countries.filter((x) => x !== c); drawC(); touch(); } }, "✕")))
        : [h("span", { class: "muted" }, "No countries: only whitelisted IPs can watch.")]));
    };
    const drawI = () => {
      ibody.replaceChildren(...st.ips.map((e, i) => h("tr", {},
        h("td", { class: "mono" }, e.ip), h("td", {}, e.note || ""),
        h("td", {}, h("button", { class: "b sm", onclick: () => { st.ips.splice(i, 1); drawI(); touch(); } }, "Remove")))));
      if (!st.ips.length) ibody.append(h("tr", {}, h("td", { colspan: 3, class: "muted" }, "No whitelisted IPs.")));
    };
    const sel = h("select", {}, h("option", { value: "" }, "Add a country…"),
      ...ALL_COUNTRIES.map(([c, n]) => h("option", { value: c }, `${n} (${c})`)));
    sel.onchange = () => { const c = sel.value; if (c && !st.countries.includes(c)) { st.countries.push(c); st.countries.sort(); drawC(); touch(); } sel.value = ""; };
    const ipIn = h("input", { type: "text", placeholder: "203.0.113.7 or 203.0.113.0/24" });
    const noteIn = h("input", { type: "text", placeholder: "note, e.g. office London", maxlength: 80 });
    const addIp = (ip, note) => {
      ip = ip.trim(); if (!ip) return;
      if (st.ips.some((e) => e.ip === ip)) return say(ip + " is already on the list.", true);
      st.ips.push({ ip, note: note.trim() }); drawI(); touch(); ipIn.value = ""; noteIn.value = ""; msg.replaceChildren();
    };
    const you = a.you || {};
    const youLine = h("p", { class: "muted" }, `You are connecting from ${you.ip || "?"}` + (you.country ? ` (${countryName(you.country)})` : "") + ". ",
      h("button", { class: "b sm", onclick: () => addIp(you.ip || "", "added from the settings page") }, "Add my IP"));
    drawC(); drawI();
    box.replaceChildren(
      h("div", { class: "card" }, h("h3", {}, "Allowed countries"),
        h("p", { class: "muted" }, "Viewers in these countries can watch the player and the /ts/ streams. Everyone else gets “not available in your region”, unless their IP is whitelisted below."),
        cbox, h("div", { class: "row", style: "margin-top:10px" }, sel)),
      h("div", { class: "card" }, h("h3", {}, "Whitelisted IPs"),
        h("p", { class: "muted" }, "Always allowed, whatever country they are in. Single addresses or ranges (CIDR)."),
        youLine,
        h("div", { class: "card", style: "padding:4px 6px" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "IP / range"), h("th", {}, "Note"), h("th", {}))), ibody)),
        h("div", { class: "row", style: "margin-top:10px" }, ipIn, noteIn, h("button", { class: "b", onclick: () => addIp(ipIn.value, noteIn.value) }, "Add"))),
      msg,
      h("div", { class: "row" },
        h("button", { class: "b primary", onclick: async () => {
          try {
            const r = await api("POST", "/api/access", st);
            say(`Applied: ${r.countries.length} countries, ${r.ips.length} whitelisted IPs. nginx reloaded.`);
            TAB = "access"; setTimeout(renderMain, 1200);
          } catch (e) { say(e.message, true); }
        } }, "Save and apply"), dirty),
      h("div", { class: "card muted" }, "Saving rewrites the nginx access rules, checks them with nginx -t and reloads nginx (viewers already watching are not cut off). " +
        "If nginx rejects the change nothing is applied. This settings page itself is never geoblocked."));
  }).catch((e) => box.replaceChildren(h("div", { class: "msg bad" }, e.message)));
  return [h("h2", {}, "Access"), box];
}

// ------------------------------------------------------------------ fault screen
function pageFault() {
  const box = h("div", {}, h("p", { class: "muted" }, "loading…"));
  const load = () => api("GET", "/api/fault-screen").then((f) => {
    const file = h("input", { type: "file", accept: "video/*,image/png,image/jpeg,.ts,.mkv" });
    const bar = h("div", { class: "muted small" });
    const upload = h("button", { class: "b primary", onclick: () => {
      const fl = file.files[0];
      if (!fl) return toast("Pick a file first", true);
      upload.disabled = true;
      const x = new XMLHttpRequest();
      x.open("POST", "/api/fault-screen");
      x.setRequestHeader("X-CSRF", CSRF);
      x.setRequestHeader("X-Filename", encodeURIComponent(fl.name));
      x.upload.onprogress = (e) => { if (e.lengthComputable) bar.textContent = "uploading " + Math.round(e.loaded / e.total * 100) + " %"; };
      x.onload = () => { upload.disabled = false; let r = {}; try { r = JSON.parse(x.responseText); } catch {}
        if (x.status === 200 && r.ok) { bar.textContent = ""; toast("Uploaded (" + r.resolution + "). Screens are being made for every channel."); setTimeout(load, 1500); }
        else { bar.textContent = ""; toast(r.error || "upload failed", true); } };
      x.onerror = () => { upload.disabled = false; toast("upload failed", true); };
      x.send(fl);
    } }, "Upload");
    const rows = Object.entries(f.screens).map(([c, t]) => h("tr", {}, h("td", { class: "mono" }, c),
      h("td", {}, t ? (f.mtime && t < f.mtime ? h("span", { class: "badge warn" }, "old version, updating") : h("span", { class: "badge ok" }, "ready")) : h("span", { class: "badge" }, "not made yet"))));
    box.replaceChildren(
      h("div", { class: "card" }, h("h3", {}, "Current"),
        f.exists ? h("p", {}, h("span", { class: "mono" }, f.path), " · ", (f.size / 1048576).toFixed(1) + " MB · uploaded " + new Date(f.mtime * 1000).toLocaleString())
          : h("p", { class: "muted" }, "None: channels show black with silence when the picture is lost."),
        h("p", { class: "muted small" }, "Shown when a channel's source and all its backups are gone, so operators keep a picture and their connection. " +
          "A short video (with or without sound) or an image. It is converted once per channel format (HD/SD) — a few seconds per channel, no restart."),
        h("div", { class: "row" }, file, upload, bar)),
      h("div", { class: "card", style: "padding:4px 6px" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Channel"), h("th", {}, "Fault screen"))),
        h("tbody", {}, rows))));
  }).catch((e) => box.replaceChildren(h("div", { class: "msg bad" }, e.message)));
  load();
  return [h("h2", {}, "Fault screen"), box];
}

// ------------------------------------------------------------------ history
function pageHistory() {
  const box = h("div", { class: "card", style: "padding:4px 6px" }, h("p", { class: "muted pad" }, "loading…"));
  api("GET", "/api/history").then((r) => {
    const fmt = (id) => id.replace(/^(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)(\d\d)$/, "$1-$2-$3 $4:$5:$6");
    box.replaceChildren(h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Saved before the change at"), h("th", {}))),
      h("tbody", {}, r.items.length ? r.items.map((it) => h("tr", {}, h("td", {}, fmt(it.id)),
        h("td", { style: "text-align:right" }, h("button", { class: "b sm", onclick: async () => {
          const d = await api("GET", "/api/history/get?id=" + it.id);
          draft = d.config; TAB = "channels"; render();
          toast("Loaded the config from " + fmt(it.id) + ". Review & apply to restore it.");
        } }, "Load into editor")))) : h("tr", {}, h("td", { class: "muted" }, "Nothing yet: every save keeps the previous version here.")))));
  }).catch((e) => box.replaceChildren(h("div", { class: "msg bad" }, e.message)));
  return [h("h2", {}, "History"), h("p", { class: "muted" }, "Every save from this page keeps the config it replaced (last 50)."), box];
}

// ------------------------------------------------------------------ raw
function pageRaw() {
  const ta = h("textarea", { class: "mono", rows: 30, spellcheck: "false" });
  ta.value = JSON.stringify(draft, null, 2);
  const msg = h("div");
  return [h("h2", {}, "Raw JSON"), h("p", { class: "muted" }, "Everything, including IDs, PIDs, multiplexes and settings without a form field."),
    h("div", { class: "card" }, ta, msg, h("div", { class: "row", style: "margin-top:10px" },
      h("button", { class: "b primary", onclick: () => { try { draft = JSON.parse(ta.value); msg.replaceChildren(h("div", { class: "msg ok" }, "Taken into the draft. Review & apply to save.")); updateSavebar(); }
        catch (e) { msg.replaceChildren(h("div", { class: "msg bad" }, "Not valid JSON: " + e.message)); } } }, "Use this JSON"),
      h("button", { class: "b", onclick: () => { ta.value = JSON.stringify(draft, null, 2); msg.replaceChildren(); } }, "Reset")))];
}

boot();
