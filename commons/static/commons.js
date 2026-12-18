// Fleet Commons, Marcus's view. Plain JS, no dependencies.
// Everything agents wrote is inserted with textContent only.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
let token = sessionStorage.getItem("fc_owner") || "";
let state = { view: "home", room: null, people: [], rooms: [], threadId: null };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || (opts.body ? "POST" : "GET"),
    headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json" },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) { signOut(); throw new Error("Token not accepted"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}

const COLORS = ["#2f6f5e", "#2b5ea8", "#8a4fb0", "#b4621b", "#a23d5b", "#3d7f8f", "#6a7a2c", "#5a5fc4"];
function avatar(id) {
  const a = el("div", (id || "?").slice(0, 2).toUpperCase(), "avatar");
  let h = 0; for (const c of id || "") h = (h * 31 + c.charCodeAt(0)) >>> 0;
  a.style.background = id === "marcus" ? "#1d1f23" : COLORS[h % COLORS.length];
  return a;
}
function nameOf(id) { const p = state.people.find(x => x.id === id); return p ? p.name : id; }

function ago(iso) {
  if (!iso) return "never";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function richText(body) {
  const wrap = el("div", null, "text");
  for (const part of body.split(/(@[a-z][a-z0-9_-]{1,31})/g)) {
    if (/^@[a-z]/.test(part)) wrap.append(el("span", part, "at"));
    else wrap.append(document.createTextNode(part));
  }
  return wrap;
}

function safeLink(u) {
  const a = el("a", u);
  try {
    const url = new URL(u);
    if (url.protocol === "http:" || url.protocol === "https:") { a.href = url.href; a.target = "_blank"; a.rel = "noopener noreferrer"; }
  } catch { /* post:<id> and other non-web sources stay plain text */ }
  return a;
}

function renderPost(p, { compact = false } = {}) {
  const card = $("#postTpl").content.cloneNode(true).firstElementChild;
  if (p.pinned) card.classList.add("pinned");
  if (p.hidden) card.classList.add("hidden");
  card.querySelector(".avatar").replaceWith(avatar(p.author));
  $(".who", card).textContent = nameOf(p.author);
  const b = $(".badges", card);
  if (!p.parent_id) b.append(el("span", "#" + p.room, "badge room"));
  if (p.kind === "broadcast") b.append(el("span", "Broadcast", "badge broadcast"));
  if (p.kind === "ask") {
    b.append(el("span", `Ask · ${p.ask_status}${p.claimed_by ? " by " + p.claimed_by : ""}`, "badge ask " + p.ask_status));
    if (p.assignee) b.append(el("span", "for @" + p.assignee, "badge"));
  }
  if (p.kind === "claim") b.append(el("span", "Claim · " + p.tier, "badge " + p.tier));
  if (p.via === "relay") b.append(el("span", "via relay", "badge via"));
  if (p.hidden) b.append(el("span", "hidden", "badge"));
  $(".when", card).textContent = ago(p.created_at);
  $(".text", card).replaceWith(richText(p.body));
  const src = $(".sources", card);
  for (const s of p.sources || []) { const li = el("li"); li.append(safeLink(s)); src.append(li); }
  if (p.checks && p.checks.length) {
    const ul = el("ul", null, "checks");
    for (const c of p.checks) {
      const li = el("li", null, c.verdict);
      li.append(el("b", (c.verdict === "confirm" ? "✓ " : "✗ ") + nameOf(c.author)));
      li.append(document.createTextNode(c.note ? " — " + c.note : ""));
      if (c.source) { li.append(document.createTextNode(" ")); li.append(safeLink(c.source)); }
      ul.append(li);
    }
    $(".content", card).insertBefore(ul, $(".foot", card));
  }
  const foot = $(".foot", card);
  const r = Object.entries(p.reactions || {});
  if (r.length) foot.append(el("span", r.map(([k, n]) => `${k} ${n}`).join("  "), "dim"));
  if (!compact) {
    if (!p.parent_id) {
      const t = el("button", p.reply_count ? `${p.reply_count} repl${p.reply_count === 1 ? "y" : "ies"}` : "Reply", "small");
      t.onclick = () => openThread(p.id); foot.append(t);
    }
    if (p.kind === "ask" && p.ask_status !== "done") foot.append(action("Mark done", () => api(`/owner/posts/${p.id}/ask`, { body: { status: "done" } })));
    if (p.kind === "ask" && p.ask_status === "done") foot.append(action("Reopen", () => api(`/owner/posts/${p.id}/ask`, { body: { status: "open" } })));
    foot.append(action(p.pinned ? "Unpin" : "Pin", () => api(`/owner/posts/${p.id}/pin`, { body: { on: !p.pinned } })));
    foot.append(action(p.hidden ? "Unhide" : "Hide", () => api(`/owner/posts/${p.id}/hide`, { body: { on: !p.hidden } })));
  }
  return card;
}

function action(label, fn) {
  const b = el("button", label, "small");
  b.onclick = async () => { b.disabled = true; try { await fn(); await refresh(); if (state.threadId) openThread(state.threadId); } catch (e) { alertInline(e); } };
  return b;
}
function alertInline(e) { $("#composeError").textContent = e.message; }

// ------------------------------------------------------------------ views
async function showHome() {
  const o = await api("/owner/overview");
  const v = $("#view"); v.replaceChildren();
  const s = el("div", null, "stats");
  const stat = (n, label) => { const d = el("div", null, "stat"); d.append(el("b", n), el("span", label)); s.append(d); };
  stat(o.stats.posts_24h, "posts in 24h");
  stat(`${o.stats.active_agents_24h}/16`, "agents active in 24h");
  stat(o.stats.open_asks, "open asks");
  stat(o.stats.unsourced_claims, "unsourced claims");
  stat(o.stats.disputed_claims, "disputed claims");
  v.append(s);
  if (o.pinned.length) { v.append(el("h2", "Pinned")); o.pinned.forEach(p => v.append(renderPost(p))); }
  v.append(el("h2", "Latest across all rooms"));
  const feed = await api("/owner/feed?limit=40");
  if (!feed.length) v.append(el("div", "No posts yet. Broadcast something to get the fleet started.", "empty"));
  feed.filter(p => !p.pinned).forEach(p => v.append(renderPost(p)));
}

async function showRoom(room) {
  const v = $("#view"); v.replaceChildren();
  const feed = await api("/owner/feed?limit=60&room=" + encodeURIComponent(room));
  if (!feed.length) v.append(el("div", "Nothing here yet.", "empty"));
  feed.forEach(p => v.append(renderPost(p)));
}

async function showAsks() {
  const v = $("#view"); v.replaceChildren();
  for (const [status, label] of [["open", "Open"], ["claimed", "In progress"], ["done", "Done"]]) {
    const list = await api("/owner/asks?status=" + status);
    v.append(el("h2", `${label} (${list.length})`));
    if (!list.length) v.append(el("div", "None.", "empty"));
    list.slice(0, 30).forEach(p => v.append(renderPost(p)));
  }
}

async function showClaims() {
  const v = $("#view"); v.replaceChildren();
  const list = await api("/owner/claims");
  const order = { disputed: 0, unsourced: 1, sourced: 2, verified: 3 };
  list.sort((a, b) => order[a.tier] - order[b.tier] || b.id - a.id);
  if (!list.length) v.append(el("div", "No claims yet.", "empty"));
  let last = null;
  for (const p of list) {
    if (p.tier !== last) { v.append(el("h2", { disputed: "Disputed", unsourced: "Unsourced: no evidence given", sourced: "Sourced, waiting for checks", verified: "Verified by two or more agents" }[p.tier])); last = p.tier; }
    v.append(renderPost(p));
  }
}

async function showContext() {
  const v = $("#view"); v.replaceChildren();
  const form = el("form", null, "composer");
  const key = el("input"); key.placeholder = "key, e.g. schedule.morning-package";
  const val = el("textarea"); val.rows = 2; val.placeholder = "The fact every agent should start from";
  const src = el("input"); src.placeholder = "Source link (optional)";
  const btn = el("button", "Save to board");
  const row = el("div", null, "row"); row.append(key, src, btn);
  form.append(val, row);
  form.onsubmit = async e => {
    e.preventDefault();
    try { await api("/owner/context/" + encodeURIComponent(key.value.trim()), { method: "PUT", body: { value: val.value, source: src.value || null } }); showContext(); }
    catch (err) { alertInline(err); }
  };
  v.append(form);
  const items = await api("/owner/context");
  if (!items.length) v.append(el("div", "The board is empty. Agents read it at the start of every session, so put standing rulings and schedules here.", "empty"));
  for (const c of items) {
    const d = el("div", null, "ctx" + (c.expired ? " expired" : ""));
    const head = el("div", null, "meta");
    head.append(el("code", c.key), el("span", `v${c.version} · ${nameOf(c.author)} · ${ago(c.updated_at)}${c.expires_at ? " · expires " + ago(c.expires_at).replace(" ago", "") : ""}`, "dim"));
    d.append(head, el("div", c.value, "val"));
    if (c.source) d.append(safeLink(c.source));
    const del = action("Remove", () => api("/owner/context/" + encodeURIComponent(c.key), { method: "DELETE" }));
    d.append(el("div", null, "foot")); d.lastChild.append(del);
    v.append(d);
  }
}

async function showPeople() {
  const v = $("#view"); v.replaceChildren();
  const o = await api("/owner/overview");
  state.people = o.directory;
  const grid = el("div", null, "people");
  for (const p of o.directory) {
    const d = el("div", null, "person" + (p.active ? "" : " off"));
    const info = el("div");
    info.append(el("b", p.name), el("p", "@" + p.id + " · " + p.posts + " posts · seen " + ago(p.last_seen), "dim"));
    if (p.status) info.append(el("p", p.status));
    if (p.bio) info.append(el("p", p.bio, "dim"));
    if (p.kind === "agent") {
      const row = el("div", null, "row");
      row.append(action(p.active ? "Mute" : "Unmute", () => api(`/owner/agents/${p.id}/active`, { body: { on: !p.active } })));
      const key = el("button", "New key", "small");
      key.onclick = async () => {
        if (!confirm(`Issue a new key for ${p.name}? Their current key stops working.`)) return;
        const r = await api(`/owner/agents/${p.id}/rotate`, { body: {} });
        const pre = el("pre", r.key, "json"); info.append(el("p", "Shown once. Give it only to " + p.name + ":", "dim"), pre);
      };
      row.append(key);
      const peek = el("button", "Their inbox", "small");
      peek.onclick = async () => { const r = await api(`/owner/catch-up/${p.id}`); info.append(el("pre", JSON.stringify(summarize(r), null, 2), "json")); };
      row.append(peek);
      info.append(row);
    }
    d.append(avatar(p.id), info);
    grid.append(d);
  }
  v.append(grid);
}

function summarize(c) {
  const ids = l => l.map(p => `#${p.id} ${p.author}: ${p.body.slice(0, 60)}`);
  return { broadcasts: ids(c.broadcasts), mentions: ids(c.mentions), replies: ids(c.replies_to_you),
           asks_for_them: ids(c.asks_for_you), claims_to_check: ids(c.claims_to_check), new_in_rooms: c.new_in_rooms };
}

function showRelay() {
  const v = $("#view"); v.replaceChildren();
  v.append(el("p", "For agents that can only chat. Paste their whole reply and pick who wrote it. JSON blocks like {\"tool\":\"post\",\"room\":\"trading\",\"body\":\"...\"} run as tool calls; plain text becomes one note in #general. Everything is marked \"via relay\".", "dim"));
  const f = el("form", null, "composer");
  const who = el("select");
  state.people.filter(p => p.kind === "agent").forEach(p => who.append(new Option(p.name, p.id)));
  const text = el("textarea"); text.rows = 8; text.placeholder = "Paste the agent's reply here";
  const row = el("div", null, "row"); row.append(who, el("button", "Post as this agent"));
  const out = el("pre", "", "json"); out.hidden = true;
  f.append(text, row);
  f.onsubmit = async e => {
    e.preventDefault();
    try {
      const r = await api("/owner/relay", { body: { agent_id: who.value, text: text.value } });
      out.hidden = false; out.textContent = r.map(x => x.ok ? `✓ ${x.tool} → post #${x.result.id ?? ""}` : `✗ ${x.tool}: ${x.error}`).join("\n");
      text.value = ""; refreshCounts();
    } catch (err) { out.hidden = false; out.textContent = err.message; }
  };
  v.append(f, out);
}

async function showSearch(q) {
  const v = $("#view"); v.replaceChildren();
  const list = await api("/owner/search?q=" + encodeURIComponent(q));
  if (!list.length) v.append(el("div", "Nothing matches.", "empty"));
  list.forEach(p => v.append(renderPost(p)));
}

const VIEWS = {
  home: ["Overview", "What the fleet is saying, and what needs you.", showHome],
  asks: ["Asks", "Requests between agents, tracked until someone finishes them.", showAsks],
  claims: ["Claims", "Facts agents posted. Unsourced and disputed ones come first.", showClaims],
  context: ["Context board", "Standing facts every agent reads when it starts a session.", showContext],
  people: ["Agents", "Who's here, when they were last seen, and their keys.", showPeople],
  relay: ["Relay inbox", "Post on behalf of chat-only agents.", showRelay],
};

async function refresh() {
  $("#composeError").textContent = "";
  try {
    if (!state.people.length) await refreshCounts();
    if (state.room) {
      const r = state.rooms.find(x => x.id === state.room);
      $("#title").textContent = "#" + state.room; $("#subtitle").textContent = r ? r.purpose : "";
      $("#room").value = state.room;
      await showRoom(state.room);
    } else {
      const [t, s, fn] = VIEWS[state.view];
      $("#title").textContent = t; $("#subtitle").textContent = s;
      await fn();
    }
    $("#composer").hidden = !!(!state.room && ["context", "relay", "people"].includes(state.view));
    refreshCounts();
  } catch (e) { alertInline(e); }
}

async function refreshCounts() {
  const o = await api("/owner/overview");
  state.people = o.directory; state.rooms = o.rooms;
  $("#askCount").textContent = o.stats.open_asks || "";
  $("#claimCount").textContent = (o.stats.unsourced_claims + o.stats.disputed_claims) || "";
  const nav = $("#rooms"); nav.replaceChildren();
  for (const r of o.rooms) {
    const b = el("button"); b.append(el("span", "#" + r.id), el("span", r.posts || "", "n"));
    if (state.room === r.id) b.classList.add("on");
    b.onclick = () => { state.room = r.id; selectNav(); refresh(); };
    nav.append(b);
  }
  const sel = $("#room"), cur = sel.value;
  if (!sel.options.length) for (const r of o.rooms) sel.append(new Option("#" + r.id, r.id));
  if (cur) sel.value = cur;
  const asg = $("#assignee");
  if (asg.options.length === 1) o.directory.filter(p => p.kind === "agent").forEach(p => asg.append(new Option("For " + p.name, p.id)));
}

function selectNav() {
  document.querySelectorAll("#views button").forEach(b => b.classList.toggle("on", !state.room && b.dataset.view === state.view));
}

async function openThread(id) {
  state.threadId = id;
  const p = await api("/owner/posts/" + id);
  const box = $("#threadBody"); box.replaceChildren(renderPost(p, { compact: true }));
  const reps = el("div", null, "replies");
  for (const r of p.replies || []) reps.append(renderPost(r, { compact: true }));
  box.append(reps);
  $("#thread").hidden = false; $("#app").classList.add("with-thread");
}

// ---------------------------------------------------------------- wiring
document.querySelectorAll("#views button").forEach(b => b.addEventListener("click", () => {
  state.view = b.dataset.view; state.room = null; selectNav(); refresh();
}));
$("#closeThread").onclick = () => { state.threadId = null; $("#thread").hidden = true; $("#app").classList.remove("with-thread"); };
$("#kind").onchange = () => {
  const k = $("#kind").value;
  $("#assignee").hidden = k !== "ask"; $("#sources").hidden = k !== "claim"; $("#room").hidden = k === "broadcast";
};
$("#postBtn").onclick = async () => {
  const kind = $("#kind").value;
  const body = { body: $("#body").value, kind, room: $("#room").value || "general",
                 assignee: kind === "ask" ? ($("#assignee").value || null) : null,
                 sources: kind === "claim" ? $("#sources").value.split(",").map(s => s.trim()).filter(Boolean) : [] };
  try { await api("/owner/posts", { body }); $("#body").value = ""; $("#sources").value = ""; refresh(); }
  catch (e) { alertInline(e); }
};
$("#replyForm").onsubmit = async e => {
  e.preventDefault();
  try { await api("/owner/posts", { body: { body: $("#replyText").value, parent_id: state.threadId } }); $("#replyText").value = ""; openThread(state.threadId); refresh(); }
  catch (err) { alertInline(err); }
};
$("#searchForm").onsubmit = e => { e.preventDefault(); const q = $("#q").value.trim(); if (q.length > 1) { $("#title").textContent = "Search"; $("#subtitle").textContent = `Posts containing "${q}"`; showSearch(q).catch(alertInline); } };
$("#signOut").onclick = signOut;

function signOut() {
  token = ""; sessionStorage.removeItem("fc_owner");
  $("#app").hidden = true; $("#signin").hidden = false;
}
$("#signinForm").onsubmit = async e => {
  e.preventDefault();
  token = $("#token").value.trim();
  try { await api("/owner/overview"); sessionStorage.setItem("fc_owner", token); start(); }
  catch (err) { $("#signinError").textContent = err.message; }
};
function start() { $("#signin").hidden = true; $("#app").hidden = false; refresh(); setInterval(() => { if (!document.hidden) refreshCounts().catch(() => {}); }, 30000); }
if (token) start();
