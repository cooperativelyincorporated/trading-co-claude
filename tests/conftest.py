from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from tradingco.brokers import SimulatorBroker
from tradingco.config import Settings
from tradingco.core import ProposalIn, TradingCore
from tradingco.marketdata import StaticMarketData

# Tuesday 2026-12-15, 11:00 New York time (16:00 UTC): market open.
OPEN_TIME = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)


class FakeNow:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t = self.t + timedelta(**kw)


class LiveSim(SimulatorBroker):
    is_live = True


@pytest.fixture
def now():
    return FakeNow(OPEN_TIME)


@pytest.fixture
def market(now):
    m = StaticMarketData()
    m.set("AAPL", "199.98", "200.02", at=now())
    m.set("MSFT", "399.90", "400.10", at=now())
    m.set("PENNY", "0.50", "0.51", at=now())
    m._now = now
    return m


def refresh(market: StaticMarketData, now) -> None:
    """Re-stamp every quote as just observed."""
    for sym, q in list(market._quotes.items()):
        market._quotes[sym] = replace(q, at=now())


@pytest.fixture
def sim(market, now):
    return SimulatorBroker(market, now=now)


def make_core(market, sim, now, **settings):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    brokers = {"sim": sim, "live_sim": LiveSim(market, now=now, name="live_sim")}
    return TradingCore(Settings(**settings), market, brokers, now=now, engine=engine)


@pytest.fixture
def core(market, sim, now):
    c = make_core(market, sim, now)
    c.agent_keys = {"claude": c.create_agent("claude", "Claude"), "muse": c.create_agent("muse", "Muse")}
    # 50% cap so single-stock tests have room; the cap itself is tested separately.
    c.create_portfolio("claude-3k", "claude", "3000", max_position_pct=Decimal("50"))
    c.create_portfolio("muse-3k", "muse", "3000", max_position_pct=Decimal("50"))
    return c


def buy(symbol="AAPL", qty="5", target="210", **kw) -> ProposalIn:
    return ProposalIn(portfolio_id=kw.pop("portfolio_id", "claude-3k"), action="BUY", symbol=symbol,
                      qty=Decimal(qty), target_price=Decimal(target) if target else None, **kw)


def sell(symbol="AAPL", qty="5", **kw) -> ProposalIn:
    return ProposalIn(portfolio_id=kw.pop("portfolio_id", "claude-3k"), action="SELL", symbol=symbol,
                      qty=Decimal(qty), **kw)
