from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from conftest import OPEN_TIME, FakeNow, buy, sell
from tradingco.brokers import SimulatorBroker
from tradingco.config import Settings
from tradingco.core import TradingCore
from tradingco.marketdata import StaticMarketData
from tradingco.promotion import PromotionReview, PromotionRules

TRADING_DAYS = [0, 1, 2, 3, 6, 7]  # Tue 15 .. Fri 18, Mon 21, Tue 22 Dec 2026


def setup():
    now = FakeNow(OPEN_TIME)
    m = StaticMarketData()
    m.set("AAPL", "199.98", "200.02", at=now())
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    brokers = {"sim": SimulatorBroker(m, now=now), "alpaca_paper": SimulatorBroker(m, now=now, name="alpaca_paper")}
    c = TradingCore(Settings(), m, brokers, now=now, engine=engine)
    c.create_agent("claude", "Claude")
    c.create_agent("muse", "Muse")
    for pid, agent, cash in [("claude-3k", "claude", "3000"), ("muse-3k", "muse", "3000"),
                             ("claude-100k", "claude", "100000")]:
        c.create_portfolio(pid, agent, cash, max_position_pct=Decimal("50"))
    return c, m, now


def trade(c, m, now, pid, exit_bid):
    m.set("AAPL", "199.98", "200.02", at=now())
    c.submit_proposal(pid.split("-")[0], buy(portfolio_id=pid, idempotency_key=f"{pid}-{now()}-b"))
    now.advance(minutes=10)
    m.set("AAPL", exit_bid, Decimal(exit_bid) + Decimal("0.04"), at=now())
    c.submit_proposal(pid.split("-")[0], sell(portfolio_id=pid, idempotency_key=f"{pid}-{now()}-s"))
    now.advance(minutes=10)


def run_week(c, m, now, results):
    start = now()
    for d in TRADING_DAYS:
        now.t = start + timedelta(days=d)
        for _ in range(2):
            for pid, bid in results.items():
                trade(c, m, now, pid, bid)
    # Tue 22 Dec, 16:30 New York: after the close.
    now.t = start + timedelta(days=7, hours=5, minutes=30)


def test_good_week_promotes_small_portfolio_only():
    c, m, now = setup()
    run_week(c, m, now, {"claude-3k": "202", "muse-3k": "199", "claude-100k": "202"})
    review = PromotionReview(c, PromotionRules())
    assert review.due(now())
    decisions = {d["portfolio_id"]: d for d in review.maybe_run()}
    brokers = {r["portfolio_id"]: r["broker"] for r in c.standings()}
    assert brokers["claude-3k"] == "alpaca_paper"
    assert decisions["claude-3k"]["promote"] is True
    assert brokers["muse-3k"] == "sim"  # losing week
    assert brokers["claude-100k"] == "sim"  # too big for the shared account
    assert "starting cash" in decisions["claude-100k"]["eligible_but"][0]
    assert review.maybe_run() is None  # once a day


def test_not_a_full_week_yet():
    c, m, now = setup()
    for _ in range(6):
        trade(c, m, now, "claude-3k", "202")
    now.t = OPEN_TIME + timedelta(hours=5, minutes=30)
    PromotionReview(c).run(now())
    assert {r["portfolio_id"]: r["broker"] for r in c.standings()}["claude-3k"] == "sim"


def test_budget_and_demotion():
    c, m, now = setup()
    run_week(c, m, now, {"claude-3k": "202", "muse-3k": "202"})
    PromotionReview(c, PromotionRules(paper_budget=Decimal("3000"))).run(now())
    brokers = {r["portfolio_id"]: r["broker"] for r in c.standings()}
    assert sorted(brokers[p] for p in ("claude-3k", "muse-3k")) == ["alpaca_paper", "sim"]
    promoted = "claude-3k" if brokers["claude-3k"] == "alpaca_paper" else "muse-3k"
    # Next day it loses more than 3% of starting cash on Alpaca paper: back to the simulator.
    now.t = now.t + timedelta(hours=18)  # Wed 23 Dec, 10:30
    for _ in range(4):
        trade(c, m, now, promoted, "180")
    now.t = now.t.replace(hour=21, minute=30)
    d = PromotionReview(c).run(now())
    assert any(x.get("demote") for x in d)
    assert {r["portfolio_id"]: r["broker"] for r in c.standings()}[promoted] == "sim"


def test_halted_portfolio_is_not_promoted():
    c, m, now = setup()
    run_week(c, m, now, {"claude-3k": "202"})
    c.halt("portfolio", "claude-3k", "test")
    d = PromotionReview(c).run(now())
    assert d[0]["eligible_but"] == ["halted"]
