from __future__ import annotations

from decimal import Decimal

import pytest

from conftest import buy, make_core, refresh, sell
from tradingco.core import ProposalIn, TradingError
from tradingco.models import Mode, OrderStatus, ProposalStatus


def failed(prop) -> set[str]:
    return {c["name"] for c in prop.risk_report["checks"] if not c["ok"]}


def view(core, pid="claude-3k"):
    return core.portfolio_view(pid)


# ---------------------------------------------------------------- happy path
def test_paper_auto_buy_fills_and_updates_ledger(core):
    prop = core.submit_proposal("claude", buy(qty="5"))
    assert prop.status == ProposalStatus.APPROVED
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.FILLED
    assert order.client_order_id.startswith(f"tc-{order.id}-claude-3k")
    fills = core.fills_for("claude-3k")
    assert len(fills) == 1 and fills[0].qty == 5
    v = view(core)
    assert Decimal(v["cash"]) == Decimal("3000") - (fills[0].qty * fills[0].price + fills[0].fees).quantize(Decimal("0.01"))
    assert v["positions"][0]["symbol"] == "AAPL" and v["positions"][0]["qty"] == "5"
    assert v["cash_available"] == v["cash"]  # nothing reserved after the fill


def test_hold_is_recorded(core):
    prop = core.submit_proposal("claude", ProposalIn(portfolio_id="claude-3k", action="HOLD", thesis="no edge"))
    assert prop.status == ProposalStatus.HOLD
    assert core.orders_for("claude-3k") == []


# ------------------------------------------------------------- the $1 rule
def test_missing_target_price_is_rejected(core):
    prop = core.submit_proposal("claude", buy(target=None))
    assert prop.status == ProposalStatus.REJECTED
    assert "expected_net_profit" in failed(prop)


def test_tiny_edge_is_rejected(core):
    # 1 share, target only a few cents above the ask: costs eat the profit.
    prop = core.submit_proposal("claude", buy(qty="1", target="200.30"))
    assert "expected_net_profit" in failed(prop)


def test_losing_exit_is_allowed(core, market, now):
    core.submit_proposal("claude", buy(qty="5"))
    market.set("AAPL", "180.00", "180.04", at=now())
    prop = core.submit_proposal("claude", sell(qty="5"))
    assert prop.status == ProposalStatus.APPROVED
    v = view(core)
    assert v["positions"] == []
    assert Decimal(v["realized_pnl"]) < 0


# -------------------------------------------------------------- cash only
def test_cash_only(core):
    prop = core.submit_proposal("claude", buy(qty="20", target="230"))  # ~$4,000 > $3,000
    assert "cash_only" in failed(prop)


def test_max_position_size(core):
    prop = core.submit_proposal("claude", buy(qty="8", target="230"))  # ~$1,600 > 50% of $3,000
    assert failed(prop) == {"max_position_size"}


def test_cash_is_isolated_between_agents(core):
    core.submit_proposal("claude", buy(qty="2", target="230"))
    assert view(core, "muse-3k")["cash"] == "3000.00"
    with pytest.raises(TradingError):
        core.submit_proposal("claude", buy(portfolio_id="muse-3k"))


# --------------------------------------------------------- data fails closed
def test_stale_quote_rejected(core, now):
    now.advance(seconds=30)
    prop = core.submit_proposal("claude", buy())
    assert "quote_fresh" in failed(prop)


def test_missing_quote_rejected(core):
    prop = core.submit_proposal("claude", buy(symbol="ZZZZ"))
    assert "quote_available" in failed(prop)


def test_market_closed_rejected(core, market, now):
    now.advance(hours=8)  # 7 PM New York
    refresh(market, now)
    prop = core.submit_proposal("claude", buy())
    assert "market_open" in failed(prop)


def test_penny_stock_rejected(core):
    prop = core.submit_proposal("claude", buy(symbol="PENNY", qty="100", target="5"))
    assert "min_share_price" in failed(prop)


# -------------------------------------------------------------------- halts
def test_global_halt_blocks_everyone_until_resumed(core):
    core.halt("global", reason="test")
    assert "not_halted" in failed(core.submit_proposal("claude", buy()))
    assert "not_halted" in failed(core.submit_proposal("muse", buy(portfolio_id="muse-3k")))
    core.resume("global")
    assert core.submit_proposal("claude", buy()).status == ProposalStatus.APPROVED


def test_agent_halt_only_blocks_that_agent(core):
    core.halt("agent", "claude")
    assert "not_halted" in failed(core.submit_proposal("claude", buy()))
    assert core.submit_proposal("muse", buy(portfolio_id="muse-3k")).status == ProposalStatus.APPROVED


def test_halt_applies_to_assisted_approval_too(core):
    core.set_mode("claude-3k", Mode.ASSISTED)
    prop = core.submit_proposal("claude", buy())
    assert prop.status == ProposalStatus.PENDING_APPROVAL
    core.halt("global")
    prop = core.approve(prop.id)
    assert prop.status == ProposalStatus.REJECTED and "not_halted" in failed(prop)
    assert core.orders_for("claude-3k") == []


# --------------------------------------------------------------- no shorts
def test_no_short_selling(core):
    prop = core.submit_proposal("claude", sell(qty="1"))
    assert "no_short_selling" in failed(prop)


def test_open_sell_reserves_shares(core, sim):
    core.submit_proposal("claude", buy(qty="5"))
    sim.hold_fills = True
    assert core.submit_proposal("claude", sell(qty="3")).status == ProposalStatus.APPROVED
    prop = core.submit_proposal("claude", sell(qty="3"))
    assert "no_short_selling" in failed(prop)


# ---------------------------------------------------------------- assisted
def test_assisted_waits_for_owner_then_fills(core):
    core.set_mode("claude-3k", Mode.ASSISTED)
    prop = core.submit_proposal("claude", buy(qty="5"))
    assert prop.status == ProposalStatus.PENDING_APPROVAL
    assert core.orders_for("claude-3k") == []
    assert [p.id for p in core.pending_approvals()] == [prop.id]
    prop = core.approve(prop.id, qty=Decimal("3"), note="smaller")
    assert prop.status == ProposalStatus.APPROVED
    assert core.orders_for("claude-3k")[0].filled_qty == 3


def test_assisted_owner_cannot_increase_size(core):
    core.set_mode("claude-3k", Mode.ASSISTED)
    prop = core.submit_proposal("claude", buy(qty="2"))
    with pytest.raises(TradingError):
        core.approve(prop.id, qty=Decimal("3"))


def test_assisted_decline_and_expiry(core, now):
    core.set_mode("claude-3k", Mode.ASSISTED)
    p1 = core.submit_proposal("claude", buy(qty="1", target="230"))
    p2 = core.submit_proposal("claude", buy(qty="2", target="230"))
    assert core.decline(p1.id).status == ProposalStatus.DECLINED
    now.advance(seconds=901)
    assert core.expire_stale() == 1
    assert core.get_proposal(p2.id).status == ProposalStatus.EXPIRED


# -------------------------------------------------------------------- live
def test_live_is_locked_by_default(core):
    with pytest.raises(TradingError, match="locked"):
        core.create_portfolio("live-1", "claude", "3000", broker="live_sim", mode=Mode.LIVE_ASSISTED)
    with pytest.raises(TradingError):
        core.set_mode("claude-3k", Mode.LIVE_ASSISTED)  # paper broker can't go live


def test_paper_mode_cannot_use_live_broker(market, sim, now):
    c = make_core(market, sim, now, live_unlocked=True)
    c.create_agent("claude", "Claude")
    with pytest.raises(TradingError, match="live broker can only"):
        c.create_portfolio("x", "claude", "3000", broker="live_sim", mode=Mode.PAPER_AUTO)


def test_live_assisted_when_unlocked_still_needs_owner(market, sim, now):
    c = make_core(market, sim, now, live_unlocked=True)
    c.create_agent("claude", "Claude")
    c.create_portfolio("live-1", "claude", "3000", broker="live_sim", mode=Mode.LIVE_ASSISTED)
    prop = c.submit_proposal("claude", buy(portfolio_id="live-1", qty="2"))
    assert prop.status == ProposalStatus.PENDING_APPROVAL
    with pytest.raises(TradingError, match="autonomous"):
        c.set_mode("live-1", Mode.LIVE_AUTO)


def test_relocking_live_blocks_pending_approval(market, sim, now):
    c = make_core(market, sim, now, live_unlocked=True)
    c.create_agent("claude", "Claude")
    c.create_portfolio("live-1", "claude", "3000", broker="live_sim", mode=Mode.LIVE_ASSISTED)
    prop = c.submit_proposal("claude", buy(portfolio_id="live-1", qty="2"))
    c.settings = type(c.settings)(live_unlocked=False)
    with pytest.raises(TradingError, match="locked"):
        c.approve(prop.id)


# -------------------------------------------------------- fills & reconcile
def test_partial_fill_then_complete(core, sim):
    sim.partial_fill_fraction = Decimal("0.4")
    core.submit_proposal("claude", buy(qty="5"))
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.PARTIALLY_FILLED and order.filled_qty == 2
    assert order.reserved_cash > 0
    v = view(core)
    assert Decimal(v["cash_available"]) < Decimal(v["cash"])
    sim.partial_fill_fraction = None
    sim.step()
    core.reconcile()
    order = core.get_order(order.id)
    assert order.status == OrderStatus.FILLED and order.filled_qty == 5
    assert order.reserved_cash == 0
    assert len(core.fills_for("claude-3k")) == 2
    v = view(core)
    assert v["cash_available"] == v["cash"]


def test_submitted_is_not_a_fill(core, sim):
    sim.hold_fills = True
    core.submit_proposal("claude", buy(qty="5"))
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.SUBMITTED and order.filled_qty == 0
    v = view(core)
    assert v["cash"] == "3000.00" and v["positions"] == []
    assert Decimal(v["cash_available"]) < 3000  # held back, not spent


def test_timeout_after_broker_recorded_is_reconciled_once(core, sim):
    sim.timeout_next_submit = "after"
    core.submit_proposal("claude", buy(qty="5"))
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.UNKNOWN
    core.reconcile()
    core.reconcile()  # idempotent
    order = core.get_order(order.id)
    assert order.status == OrderStatus.FILLED
    assert len(core.fills_for("claude-3k")) == 1
    assert view(core)["positions"][0]["qty"] == "5"


def test_timeout_before_broker_recorded_releases_cash(core, sim, now):
    sim.timeout_next_submit = "before"
    core.submit_proposal("claude", buy(qty="5"))
    assert view(core)["cash_available"] != "3000.00"
    core.reconcile()  # too soon to give up: the broker may just be slow
    assert core.orders_for("claude-3k")[0].status == OrderStatus.UNKNOWN
    now.advance(seconds=61)
    core.reconcile()
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.REJECTED
    assert view(core)["cash_available"] == "3000.00"


def test_broker_rejection(core, sim):
    sim.reject_next_submit = "insufficient buying power"
    core.submit_proposal("claude", buy())
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.REJECTED and order.status_detail == "insufficient buying power"
    assert view(core)["cash_available"] == "3000.00"


def test_idempotency_key_prevents_duplicate_orders(core):
    p1 = core.submit_proposal("claude", buy(idempotency_key="abc"))
    p2 = core.submit_proposal("claude", buy(idempotency_key="abc"))
    assert p1.id == p2.id
    assert len(core.orders_for("claude-3k")) == 1


def test_limit_order_rests_and_cancel_releases_cash(core, sim):
    prop = core.submit_proposal("claude", buy(qty="2", order_type="limit", limit_price=Decimal("195"),
                                              target="215"))
    assert prop.status == ProposalStatus.APPROVED
    order = core.orders_for("claude-3k")[0]
    assert order.status == OrderStatus.SUBMITTED
    core.cancel_order("claude", order.id)
    order = core.get_order(order.id)
    assert order.status == OrderStatus.CANCELED and order.reserved_cash == 0
    with pytest.raises(TradingError):
        core.cancel_order("muse", order.id)  # can't touch another agent's order


# ------------------------------------------------------------ other limits
def test_daily_loss_limit_blocks_entries_not_exits(core, market, now):
    core.submit_proposal("claude", buy(qty="3"))
    market.set("AAPL", "150", "150.04", at=now())  # ~$150 loss = 5% of $3,000
    assert "daily_loss_limit" in failed(core.submit_proposal("claude", buy(symbol="MSFT", qty="1", target="420")))
    assert core.submit_proposal("claude", sell(qty="3")).status == ProposalStatus.APPROVED


def test_rate_limit(core, market, now):
    for _ in range(10):
        core.submit_proposal("claude", buy(qty="1", target="230"))
        core.submit_proposal("claude", sell(qty="1"))
        refresh(market, now)
    assert "rate_limit" in failed(core.submit_proposal("claude", buy(qty="1", target="230")))


def test_symbol_allowlist(market, sim, now):
    c = make_core(market, sim, now)
    c.create_agent("claude", "Claude")
    c.create_portfolio("p", "claude", "3000", symbol_allowlist=["MSFT"])
    assert "symbol_allowed" in failed(c.submit_proposal("claude", buy(portfolio_id="p")))


# ------------------------------------------------------------- keys & views
def test_agent_keys(core):
    key = core.agent_keys["claude"]
    assert core.authenticate(key).id == "claude"
    new = core.rotate_agent_key("claude")
    assert core.authenticate(key) is None and core.authenticate(new).id == "claude"
    core.set_agent_active("claude", False)
    assert core.authenticate(new) is None
    assert core.authenticate("") is None


def test_standings_and_audit(core, market, now):
    core.submit_proposal("claude", buy(qty="5"))
    market.set("AAPL", "220", "220.04", at=now())
    core.submit_proposal("claude", sell(qty="5"))
    rows = {r["portfolio_id"]: r for r in core.standings()}
    assert Decimal(rows["claude-3k"]["net_pnl"]) > 90
    assert rows["claude-3k"]["win_rate_pct"] == "100.0"
    assert rows["muse-3k"]["net_pnl"] == "0.00"
    kinds = [e["kind"] for e in core.audit_log()]
    assert "fill" in kinds and "order_submitted" in kinds


def test_sim_ids_survive_restart(core, market, now):
    from tradingco.brokers import SimulatorBroker
    core.submit_proposal("claude", buy(qty="2", target="230"))
    core.brokers["sim"] = SimulatorBroker(market, now=now)  # simulate a restart
    core.submit_proposal("claude", sell(qty="2"))
    assert view(core)["positions"] == []
    assert len(core.fills_for("claude-3k")) == 2


def test_rejected_idempotency_key_can_be_retried(core):
    core.halt("agent", "claude")
    p1 = core.submit_proposal("claude", buy(idempotency_key="k"))
    assert p1.status == ProposalStatus.REJECTED
    core.resume("agent", "claude")
    p2 = core.submit_proposal("claude", buy(idempotency_key="k"))
    assert p2.id != p1.id and p2.status == ProposalStatus.APPROVED
    assert core.submit_proposal("claude", buy(idempotency_key="k")).id == p2.id


def test_unrecorded_fill_is_a_mismatch(core, sim):
    from tradingco.brokers.base import OrderState
    sim.hold_fills = True
    core.submit_proposal("claude", buy(qty="2", target="230"))
    order = core.orders_for("claude-3k")[0]
    real = sim.get_order
    sim.get_order = lambda cid: OrderState(cid, "x", OrderStatus.FILLED, Decimal("2"))
    sim.fills = lambda cid: []
    core.reconcile()
    o = core.get_order(order.id)
    assert o.status == OrderStatus.UNKNOWN and "mismatch" in o.status_detail
    assert any(h["scope"] == "portfolio" for h in core.list_halts())
    sim.get_order = real


def test_void_lost_order(core):
    core.submit_proposal("claude", buy(qty="2", target="230"))
    o = core.void_lost_order(core.orders_for("claude-3k")[0].id, "test")
    assert o.status == OrderStatus.CANCELED and "voided" in o.status_detail
