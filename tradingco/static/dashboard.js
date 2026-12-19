// Trading Co owner dashboard. Plain JS, no dependencies.
// Everything an agent wrote (thesis, notes) is inserted with textContent only.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
let token = sessionStorage.getItem("tc_owner") || "";

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json" },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) { signOut(); throw new Error("Signed out: token not accepted"); }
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

function money(v) {
  if (v === null || v === undefined) return "";
  const n = Number(v);
  return (n < 0 ? "-$" : "$") + Math.abs(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function signOut() {
  token = ""; sessionStorage.removeItem("tc_owner");
  $("#app").hidden = true; $("#signin").hidden = false; $("#killAll").hidden = true;
  $("#status").textContent = "not signed in";
}

// ---------------------------------------------------------------- tabs
document.querySelectorAll("nav button").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll("nav button").forEach(x => x.classList.toggle("on", x === b));
  document.querySelectorAll("main > section").forEach(s => s.hidden = s.id !== "tab-" + b.dataset.tab);
  refresh();
}));
const activeTab = () => $("nav button.on").dataset.tab;

// ----------------------------------------------------------- approvals
async function loadApprovals() {
  const list = await api("/owner/approvals");
  $("#approvalCount").textContent = list.length || "";
  const box = $("#approvals");
  box.replaceChildren();
  if (!list.length) { box.append(el("p", "Nothing waiting.", "hint")); return; }
  for (const p of list) {
    const card = $("#approvalCard").content.cloneNode(true).firstElementChild;
    $(".what", card).textContent = `${p.action} ${p.qty} ${p.symbol} (${p.order_type}${p.limit_price ? " @ " + p.limit_price : ""})`;
    $(".who", card).textContent = `${p.agent_id} · ${p.portfolio_id}`;
    $(".thesis", card).textContent = p.thesis || "(no reason given)";
    const facts = $(".facts", card);
    if (p.quote) facts.append(el("li", `Price when proposed: bid ${p.quote.bid} / ask ${p.quote.ask}`));
    if (p.target_price) facts.append(el("li", `Target ${p.target_price}` + (p.stop_price ? `, stop ${p.stop_price}` : "")));
    if (p.risk && p.risk.expected_net_profit) facts.append(el("li", `Expected net profit after costs: ${money(p.risk.expected_net_profit)}`));
    if (p.risk && p.risk.estimated_cost) facts.append(el("li", `Estimated cost: ${money(p.risk.estimated_cost)}`));
    if (p.confidence) facts.append(el("li", `Agent confidence: ${Math.round(Number(p.confidence) * 100)}%`));
    const checks = $(".checks", card);
    for (const c of (p.risk && p.risk.checks) || []) checks.append(el("li", `${c.ok ? "✓" : "✗"} ${c.name}: ${c.detail}`, c.ok ? "ok" : "fail"));
    const qty = $(".qty", card); qty.value = p.qty; qty.max = p.qty;
    const msg = $(".msg", card);
    $(".approve", card).addEventListener("click", async () => {
      msg.textContent = "Checking risk with a fresh price…";
      try {
        const r = await api(`/owner/approvals/${p.id}/approve`, { method: "POST", body: { qty: qty.value, note: $(".note", card).value } });
        msg.textContent = r.status === "approved" ? "Approved and sent." : `Not sent: ${failures(r)}`;
        setTimeout(refresh, 1200);
      } catch (e) { msg.textContent = e.message; }
    });
    $(".decline", card).addEventListener("click", async () => {
      try { await api(`/owner/approvals/${p.id}/decline`, { method: "POST", body: { note: $(".note", card).value } }); refresh(); }
      catch (e) { msg.textContent = e.message; }
    });
    box.append(card);
  }
}

function failures(p) {
  return ((p.risk && p.risk.checks) || []).filter(c => !c.ok).map(c => c.detail).join("; ") || p.status;
}

// ----------------------------------------------------------- standings
async function loadStandings() {
  const rows = await api("/owner/standings");
  const t = $("#standings"); t.replaceChildren();
  const head = el("tr");
  for (const h of ["Portfolio", "Agent", "Mode", "Start", "Equity", "Net P&L", "Return", "Fees", "Closed trades", "Win rate"])
    head.append(el("th", h, ["Start", "Equity", "Net P&L", "Return", "Fees", "Closed trades", "Win rate"].includes(h) ? "num" : ""));
  t.append(head);
  for (const r of rows) {
    const tr = el("tr");
    const pnlCls = Number(r.net_pnl) > 0 ? "num pos" : Number(r.net_pnl) < 0 ? "num neg" : "num";
    tr.append(el("td", r.portfolio_id), el("td", r.agent_id), el("td", r.mode), el("td", money(r.starting_cash), "num"),
      el("td", money(r.equity), "num"), el("td", money(r.net_pnl), pnlCls), el("td", r.return_pct + "%", pnlCls),
      el("td", money(r.fees_paid), "num"), el("td", r.closing_fills, "num"), el("td", r.win_rate_pct ? r.win_rate_pct + "%" : "–", "num"));
    tr.addEventListener("click", () => { $("#portfolioPick").value = r.portfolio_id; $('nav button[data-tab="portfolio"]').click(); });
    t.append(tr);
  }
  const pick = $("#portfolioPick");
  if (!pick.options.length) for (const r of rows) pick.append(new Option(r.portfolio_id, r.portfolio_id));
}

// ----------------------------------------------------------- portfolio
async function loadPortfolio() {
  const pick = $("#portfolioPick");
  if (!pick.options.length) await loadStandings();
  if (!pick.value) return;
  const [p, orders] = await Promise.all([api(`/owner/portfolios/${pick.value}`), api(`/owner/portfolios/${pick.value}/orders`)]);
  const box = $("#portfolio"); box.replaceChildren();
  const facts = el("ul", undefined, "facts");
  for (const [k, v] of [["Agent", p.agent_id], ["Broker", p.broker], ["Cash", money(p.cash)], ["Cash free to use", money(p.cash_available)],
    ["Equity", money(p.equity)], ["Net P&L", money(p.net_pnl)], ["Fees paid", money(p.fees_paid)]]) facts.append(el("li", `${k}: ${v}`));
  box.append(facts);

  const modeRow = el("div", undefined, "row");
  const sel = el("select");
  for (const [v, label] of [["paper_auto", "Paper, automatic"], ["assisted", "Paper, I approve each trade"],
    ["live_assisted", "Live, I approve each trade"], ["live_auto", "Live, automatic"]]) sel.append(new Option(label, v));
  sel.value = p.mode;
  const save = el("button", "Change mode", "secondary");
  const msg = el("span", "", "msg");
  save.addEventListener("click", async () => {
    try { await api(`/owner/portfolios/${p.id}/mode`, { method: "POST", body: { mode: sel.value } }); msg.textContent = "Saved."; }
    catch (e) { msg.textContent = e.message; sel.value = p.mode; }
  });
  modeRow.append(el("span", "Mode:"), sel, save, msg);
  box.append(modeRow);

  box.append(el("h2", "Positions"));
  const pt = el("table");
  pt.append(rowOf(["Symbol", "Shares", "Avg cost", "Market value"], "th"));
  for (const x of p.positions) pt.append(rowOf([x.symbol, x.qty, money(x.avg_cost), money(x.market_value)]));
  if (!p.positions.length) box.append(el("p", "No positions.", "hint")); else box.append(pt);

  box.append(el("h2", "Orders"));
  const ot = el("table");
  ot.append(rowOf(["#", "Side", "Symbol", "Qty", "Filled", "Status", "Detail", ""], "th"));
  for (const o of orders) {
    const tr = rowOf([o.id, o.side, o.symbol, o.qty, o.filled_qty, o.status, o.status_detail || ""]);
    const td = el("td");
    if (["submitted", "partially_filled", "unknown", "new"].includes(o.status)) {
      const b = el("button", "Cancel", "secondary");
      b.addEventListener("click", async () => { await api(`/owner/orders/${o.id}/cancel`, { method: "POST" }); loadPortfolio(); });
      td.append(b);
    }
    tr.append(td); ot.append(tr);
  }
  if (!orders.length) box.append(el("p", "No orders yet.", "hint"));
  else { const wrap = el("div", undefined, "scroll"); wrap.append(ot); box.append(wrap); }
}

function rowOf(cells, tag = "td") { const tr = el("tr"); for (const c of cells) tr.append(el(tag, c)); return tr; }

// --------------------------------------------------------------- relay
let agentList = [];
async function loadRelay() {
  if (!agentList.length) {
    agentList = await api("/owner/agents");
    const a = $("#relayAgent"); a.replaceChildren();
    for (const x of agentList) a.append(new Option(x.agent_id, x.agent_id));
    fillRelayPortfolios();
  }
}
function fillRelayPortfolios() {
  const agent = agentList.find(x => x.agent_id === $("#relayAgent").value);
  const p = $("#relayPortfolio"); p.replaceChildren();
  for (const id of (agent ? agent.portfolios : [])) p.append(new Option(id, id));
}
$("#relayAgent").addEventListener("change", fillRelayPortfolios);
$("#relayForm").addEventListener("submit", async e => {
  e.preventDefault();
  const box = $("#relayResult"); box.replaceChildren();
  try {
    const results = await api("/owner/relay", { method: "POST", body: {
      agent_id: $("#relayAgent").value, default_portfolio_id: $("#relayPortfolio").value, text: $("#relayText").value } });
    for (const r of results) {
      if (r.error) { box.append(el("p", "Skipped: " + r.error, "fail")); continue; }
      const ok = r.status === "approved" || r.status === "pending_approval" || r.status === "hold";
      box.append(el("p", `${r.action} ${r.qty || ""} ${r.symbol || ""} → ${r.status}${ok ? "" : ": " + failures(r)}`, ok ? "ok" : "fail"));
    }
    $("#relayText").value = "";
  } catch (err) { box.append(el("p", err.message, "fail")); }
});

// -------------------------------------------------------------- agents
let showingKey = false;
async function loadAgents() {
  if (showingKey) return;  // don't redraw while a new key is on screen
  const [agents, rows] = await Promise.all([api("/owner/agents"), api("/owner/standings")]);
  const broker = Object.fromEntries(rows.map(r => [r.portfolio_id, r.broker]));
  const t = $("#agents"); t.replaceChildren(rowOf(["Agent", "Portfolios", ""], "th"));
  for (const a of agents) {
    const tr = rowOf([a.agent_id, a.portfolios.map(p => `${p} (${broker[p] || "?"})`).join(", ")]);
    const td = el("td"); const b = el("button", "Issue key", "secondary");
    b.addEventListener("click", async () => {
      if (b.dataset.armed !== "1") { b.dataset.armed = "1"; b.textContent = "Click again: old key stops working"; return; }
      b.disabled = true;
      try {
        const r = await api(`/owner/agents/${encodeURIComponent(a.agent_id)}/rotate`, { method: "POST" });
        showingKey = true;
        $("#agentKeyWho").textContent = "New key for " + a.agent_id;
        $("#agentKeyValue").value = r.key;
        $("#agentKeyBase").textContent = location.origin;
        $("#agentKeyMcp").textContent = location.origin;
        $("#agentKey").hidden = false;
      } catch (err) { b.textContent = err.message; }
    });
    td.append(b); tr.append(td); t.append(tr);
  }
}
$("#agentKeyCopy").addEventListener("click", () => navigator.clipboard.writeText($("#agentKeyValue").value));
$("#agentKeyDone").addEventListener("click", () => {
  $("#agentKeyValue").value = ""; $("#agentKey").hidden = true; showingKey = false; loadAgents();
});

// --------------------------------------------------------------- halts
async function loadHalts() {
  const halts = await api("/owner/halts");
  updateStatus(halts);
  const box = $("#halts"); box.replaceChildren();
  if (!halts.length) { box.append(el("p", "Nothing is stopped. Trading runs normally.", "hint")); return; }
  for (const h of halts) {
    const card = el("div", undefined, "card");
    card.append(el("b", h.scope === "global" ? "Everything is stopped" : `${h.scope}: ${h.target}`), el("p", h.reason || "", "hint"));
    const b = el("button", "Resume", "secondary");
    b.addEventListener("click", async () => { await api("/owner/halts/resume", { method: "POST", body: { scope: h.scope, target: h.target } }); refresh(); });
    card.append(b); box.append(card);
  }
}

function updateStatus(halts) {
  const s = $("#status");
  const global = halts.some(h => h.scope === "global");
  s.textContent = global ? "ALL TRADING STOPPED" : halts.length ? `${halts.length} switch(es) on` : "running";
  s.classList.toggle("halted", halts.length > 0);
  $("#killAll").hidden = global;
}

$("#haltForm").addEventListener("submit", async e => {
  e.preventDefault();
  const scope = $("#haltScope").value;
  await api("/owner/halts", { method: "POST", body: { scope, target: scope === "global" ? "*" : $("#haltTarget").value.trim(), reason: $("#haltReason").value } });
  refresh();
});

$("#killAll").addEventListener("click", async () => {
  await api("/owner/halts", { method: "POST", body: { scope: "global", reason: "Stopped from dashboard" } });
  refresh();
});

// ------------------------------------------------------------ activity
async function loadActivity() {
  const rows = await api("/owner/audit?limit=150");
  const t = $("#activity"); t.replaceChildren();
  t.append(rowOf(["When", "Who", "What", "Portfolio", "Ref", "Details"], "th"));
  for (const r of rows) t.append(rowOf([new Date(r.at).toLocaleString(), r.actor, r.kind, r.portfolio_id || "", r.ref || "", JSON.stringify(r.data).slice(0, 160)]));
}

// --------------------------------------------------------------- main
async function refresh() {
  if (!token) return;
  try {
    const halts = await api("/owner/halts"); updateStatus(halts);
    const tab = activeTab();
    if (tab === "approvals") await loadApprovals();
    else { await api("/owner/approvals").then(l => $("#approvalCount").textContent = l.length || ""); }
    if (tab === "standings") await loadStandings();
    if (tab === "portfolio") await loadPortfolio();
    if (tab === "halts") await loadHalts();
    if (tab === "relay") await loadRelay();
    if (tab === "agents") await loadAgents();
    if (tab === "activity") await loadActivity();
  } catch (e) { console.warn(e); }
}

$("#portfolioPick").addEventListener("change", loadPortfolio);

$("#signinForm").addEventListener("submit", async e => {
  e.preventDefault();
  token = $("#token").value.trim(); $("#token").value = "";
  try { await api("/owner/halts"); } catch (err) { $("#signin .hint, #signin p").textContent = err.message; return; }
  sessionStorage.setItem("tc_owner", token);
  start();
});

function start() {
  $("#signin").hidden = true; $("#app").hidden = false;
  refresh();
  setInterval(refresh, 10000);
}

if (token) start();
