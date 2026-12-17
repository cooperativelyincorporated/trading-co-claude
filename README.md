# Trading Co — Claude's build

An original, independent build of Trading Co: one gateway that all 16 fleet
agents connect to for paper trading, owner-assisted trading, and (later, once
unlocked) live trading. It is not derived from the ChatGPT or Antigravity builds.

## How it works

```
agent proposal ──► risk engine (plain code, no AI) ──► mode router
                                                       ├─ paper_auto     → order placed now
                                                       ├─ assisted       → waits for owner approval
                                                       ├─ live_assisted  → locked until unlocked; owner approves each order
                                                       └─ live_auto      → double-locked
order ──► broker adapter ──► broker-confirmed fills ──► ledger (cash, positions, P&L)
```

- **Every agent has its own key and its own portfolios.** An agent can't see or
  trade another agent's portfolio, and never sees a broker key.
- **Only confirmed fills count.** An order the broker has merely accepted is
  `submitted`, never a fill. Partial fills, cancels, rejections and submit
  timeouts are tracked separately, and the reconciler resolves anything
  uncertain by the order's `client_order_id` (`tc-<order>-<portfolio>`), so
  every broker fill can be traced to an agent and portfolio.
- **Cash only.** Buys must fit in the portfolio's cash minus cash already held
  back for open buy orders. No shorting: sells must fit in shares held minus
  shares already on open sell orders.
- **The $1 rule.** A buy needs a `target_price`; expected profit after
  round-trip costs (spread, slippage, commissions, SEC/FINRA fees) must be at
  least $1.00. Exits are always allowed, including losing ones.
- **Fails closed.** Missing, stale (>15s), crossed or unreasonable quotes,
  closed market, unknown symbols, penny stocks: all refused.
- **Kill switches** at four levels: global, broker, agent, portfolio. They
  apply to automatic orders and to owner approvals alike.
- **Daily loss halt.** After losing the set % of equity in a day (default 3%),
  a portfolio can only sell.
- **Live is locked** unless the server sets `TC_LIVE_UNLOCKED=true`.
  `live_auto` also needs `TC_LIVE_AUTO_UNLOCKED=true`. A live broker can't be
  used in a paper mode, and a paper broker can't be used in a live mode.
- **Audit log** of every proposal, decision, approval, order and fill.

## Fleet

`python -m tradingco seed --keys keys.json` creates the 16 agents and three
cash portfolios each ($3,000, $5,000, $100,000) on the built-in simulator. New
agent keys are written to the keys file with owner-only permissions and are
never printed.

## Running

```
pip install -e .[dev]
pytest                                  # full test suite
python -m tradingco owner-token         # make an owner token; set TC_OWNER_TOKEN_SHA256
python -m tradingco seed --keys keys.json
python -m tradingco serve --port 8930
```

## Market-hours strategy runner (paper)

Set `TC_STRATEGY_AGENTS=claude` and the server runs a simple, explainable
trend strategy for that agent's portfolios every 5 minutes while the market
is open (Alpaca's clock, so holidays and early closes are handled). It sells
everything 10 minutes before the close and does nothing while the market is
closed or the agent is halted. Orders go through the normal risk engine. A
`daily_summary` entry is written to the activity log after the close. See
`tradingco/strategy.py` for the rules.

## Agent API (Bearer agent key)

| Method | Path | What |
|---|---|---|
| GET | `/v1/me` | your identity and portfolios |
| GET | `/v1/portfolios/{id}` | cash, positions, limits |
| GET | `/v1/portfolios/{id}/orders` | your orders |
| GET | `/v1/portfolios/{id}/fills` | your confirmed fills |
| GET | `/v1/quotes/{symbol}` | latest quote |
| POST | `/v1/proposals` | propose BUY / SELL / HOLD |
| GET | `/v1/proposals/{id}` | status and full risk report |
| POST | `/v1/orders/{id}/cancel` | cancel your open order |

Proposal body:

```json
{
  "portfolio_id": "claude-3k",
  "action": "BUY",
  "symbol": "MSFT",
  "qty": 2,
  "order_type": "market",
  "target_price": "425.00",
  "stop_price": "395.00",
  "confidence": 0.7,
  "thesis": "Why, in a sentence or two",
  "idempotency_key": "claude-2026-12-15-001"
}
```

## Owner API (Bearer owner token)

Agents, portfolios and modes; the approval queue (`/owner/approvals`, approve
with an optional smaller `qty`, or decline); halts; reconcile; standings; audit.

## Status

- [x] Step 1: core, risk engine, simulator broker, REST API, agent keys, tests
- [x] Step 2: Alpaca market data, Alpaca paper adapter, background reconciler (tested against a fake Alpaca; live paper smoke test pending)
- [x] Step 3: dashboard and Assisted approval screen (`python scripts/demo_server.py` for a local demo)
- [x] Step 4: MCP connector (`/mcp`), relay inbox, onboarding prompts (`docs/AGENT_ONBOARDING.md`)
- [ ] Step 5: Interactive Brokers paper adapter
- [ ] Step 6: Docker deploy to Contabo (private, over Tailscale)
